"""Exercise both tar streams over actual encrypted SSH channels on a socket pair."""

import queue
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

import paramiko

from ssh_transfer import BLOCK, TransferJob


class TarPeer(paramiko.ServerInterface):
    """Accept exactly one exec request per channel, without running a shell."""

    def __init__(self):
        self.requests = queue.Queue()

    def check_auth_none(self, username):
        return paramiko.AUTH_SUCCESSFUL if username == "test" else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        self.requests.put((channel, command.decode()))
        return True


@unittest.skipUnless(shutil.which("tar"), "local tar required to emulate the remote endpoint")
class EncryptedChannelTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.local = Path(temp.name)
        self.remote = self.local / "board"
        self.remote.mkdir()
        left, right = socket.socketpair()
        # Make the receive window smaller than the archive block on both ends.
        self.board = paramiko.Transport(left, default_window_size=65536)
        self.client = paramiko.Transport(right, default_window_size=65536)
        self.addCleanup(self.board.close)
        self.addCleanup(self.client.close)
        self.board.add_server_key(paramiko.RSAKey.generate(2048))
        self.peer = TarPeer()
        self.board.start_server(event=threading.Event(), server=self.peer)
        self.client.start_client(timeout=10)
        self.client.auth_none("test")
        self.ssh = Mock()
        self.ssh.get_transport.return_value = self.client
        sftp = self.ssh.open_sftp.return_value
        sftp.lstat.side_effect = lambda name: self.path(name).lstat()
        sftp.mkdir.side_effect = lambda name, mode: self.path(name).mkdir(mode=mode)
        sftp.rename.side_effect = lambda src, dst: self.path(src).rename(self.path(dst))
        sftp.rmdir.side_effect = lambda name: self.path(name).rmdir()

    def path(self, name):
        self.assertTrue(name.startswith("/work/"))
        result = (self.remote / name[len("/work/"):]).resolve()
        self.assertTrue(result.is_relative_to(self.remote))
        return result

    def stream(self, job, chosen):
        job.choose = lambda: str(chosen)
        runner = threading.Thread(target=job.run, daemon=True)
        runner.start()
        try:
            channel = self.board.accept(timeout=10)
            self.assertIsNotNone(channel, job.error)
            with channel:
                channel.settimeout(10)
                requested, command = self.peer.requests.get(timeout=10)
                self.assertIs(requested, channel)
                tokens = shlex.split(command.split("; cd ", 1)[1])
                directory = self.path(tokens[0])
                self.assertEqual(tokens[1:4], ["&&", "exec", "tar"])
                if job.direction == "upload":
                    self.assertEqual(tokens[4:], ["-xf", "-"])
                    with subprocess.Popen(["tar", "-xf", "-"], cwd=directory, stdin=subprocess.PIPE) as tar:
                        with tar.stdin:
                            while chunk := channel.recv(BLOCK):
                                tar.stdin.write(chunk)
                        code = tar.wait(timeout=10)
                else:
                    self.assertEqual(tokens[4:], ["-cf", "-", "./test project"])
                    self.assertEqual(channel.recv(1), b"")
                    with subprocess.Popen(["tar", "-cf", "-", "./test project"], cwd=directory, stdout=subprocess.PIPE) as tar:
                        with tar.stdout:
                            while chunk := tar.stdout.read(BLOCK):
                                channel.sendall(chunk)
                        code = tar.wait(timeout=10)
                channel.send_exit_status(code)
                channel.shutdown_write()
        finally:
            # A Windows Shell recipient may still be copying the staged tree
            # after the final SSH byte, especially on loaded CI machines.
            runner.join(timeout=30 if hasattr(job, "phase") else 10)
            if runner.is_alive():
                job.cancel()
                runner.join(timeout=2)
                self.fail("SSH transfer did not finish")
        self.assertEqual(job.status, "completed", job.error)

    def test_tar_directory_streams_both_ways_across_multiple_ssh_windows(self):
        source = self.local / "test project"
        (source / "src").mkdir(parents=True)
        (source / "empty").touch()
        data = bytes(range(256)) * 8192 + b"tail"
        (source / "src" / "data.bin").write_bytes(data)
        (self.remote / "dir with space").mkdir()
        destination = self.local / "out"
        destination.mkdir()

        remote = "/work/dir with space"
        upload = TransferJob(self.ssh, "upload", "directory", remote)
        self.stream(upload, source)
        self.assertEqual([p.name for p in self.path(remote).iterdir()], [source.name])
        self.assertEqual((self.path(remote) / source.name / "src" / "data.bin").read_bytes(), data)
        download = TransferJob(self.ssh, "download", "directory", remote + "/" + source.name)
        self.stream(download, destination)
        self.assertEqual((destination / source.name / "src" / "data.bin").read_bytes(), data)
        self.assertEqual((destination / source.name / "empty").read_bytes(), b"")
        for job in (upload, download):
            self.assertEqual(job.bytes_transferred, len(data))
            self.assertEqual(job.files_transferred, 2)
            self.assertIsNone(job.channel)


if __name__ == "__main__":
    unittest.main()
