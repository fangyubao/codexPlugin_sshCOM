"""Browser upload protocol against an isolated Paramiko SSH/SFTP peer."""

import base64
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import paramiko

from drop_upload import MAX_CHUNK, dispatch


class Peer(paramiko.ServerInterface):
    def check_auth_none(self, username):
        return paramiko.AUTH_SUCCESSFUL if username == "test" else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class TemporarySFTP(paramiko.SFTPServerInterface):
    def __init__(self, server, root):
        super().__init__(server)
        self.root = root

    def path(self, name):
        path = (self.root / name.lstrip("/")).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Outside fixture")
        return path

    def lstat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(self.path(path).lstat())
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def list_folder(self, path):
        return [paramiko.SFTPAttributes.from_stat(p.lstat(), filename=p.name)
                for p in self.path(path).iterdir()]

    def mkdir(self, path, attr):
        self.path(path).mkdir(mode=attr.st_mode)
        return paramiko.SFTP_OK

    def open(self, path, flags, attr):
        if not flags & os.O_EXCL or not flags & os.O_CREAT or not flags & os.O_RDWR:
            return paramiko.SFTP_PERMISSION_DENIED
        handle = paramiko.SFTPHandle(flags)
        handle.writefile = self.path(path).open("xb")
        return handle

    def rename(self, src, dst):
        if self.path(dst).exists():
            return paramiko.SFTP_FAILURE
        self.path(src).rename(self.path(dst))
        return paramiko.SFTP_OK

    def rmdir(self, path):
        self.path(path).rmdir()
        return paramiko.SFTP_OK

    def remove(self, path):
        self.path(path).unlink()
        return paramiko.SFTP_OK


class DropUploadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.directory = root / "target"
        self.directory.mkdir()
        left, right = socket.socketpair()
        board, client = paramiko.Transport(left), paramiko.Transport(right)
        self.addCleanup(board.close)
        self.addCleanup(client.close)
        board.add_server_key(paramiko.ECDSAKey.generate())
        board.set_subsystem_handler("sftp", paramiko.SFTPServer, TemporarySFTP, root)
        board.start_server(event=threading.Event(), server=Peer())
        client.start_client(timeout=10)
        client.auth_none("test")
        self.session = SimpleNamespace(
            lock=threading.RLock(), transfer=None, _ensure_sftp=Mock(),
            client=SimpleNamespace(open_sftp=client.open_sftp_client),
        )
        self.addCleanup(lambda: self.session.transfer and self.session.transfer.cancel())

    def begin(self, name="root", kind="directory", remote="/target"):
        result = dispatch(self.session, dict(action="begin", kind=kind, remote_path=remote, name=name))
        self.assertEqual(result["status"], "running")
        self.job_id = result["job_id"]

    def send(self, action, **kw):
        return dispatch(self.session, dict(action=action, job_id=self.job_id, **kw))

    def chunk(self, data, path="", offset=0, final=True):
        return self.send("chunk", offset=offset, final=final, path=path,
                         content_base64=base64.b64encode(data).decode())

    def test_folder_with_empty_children_utf8_and_multiple_chunks(self):
        self.begin("项目 1")
        self.send("directory", path="子目录")
        self.send("directory", path="子目录/empty")
        self.chunk(b"", "子目录/零.txt")
        block = bytes(range(256)) * (MAX_CHUNK // 256)
        for i in range(4):
            progress = self.chunk(block, "子目录/data.bin", i * len(block), final=False)
            self.assertEqual(progress["bytes_transferred"], (i + 1) * len(block))
        self.chunk(b"tail", "子目录/data.bin", 4 * len(block))
        folder = self.directory / "项目 1"
        self.assertFalse(folder.exists())
        done = self.send("finish")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["files_transferred"], 2)
        self.assertEqual(done["bytes_transferred"], len(block) * 4 + 4)
        self.assertEqual(list(self.directory.iterdir()), [folder])
        self.assertTrue((folder / "子目录/empty").is_dir())
        self.assertEqual((folder / "子目录/零.txt").read_bytes(), b"")
        self.assertEqual((folder / "子目录/data.bin").read_bytes(), block * 4 + b"tail")
        self.assertFalse(self.session.transfer.active)

    def test_root_file_and_empty_directory(self):
        self.begin("空 文件", "file")
        self.chunk(b"")
        self.send("finish")
        self.assertEqual((self.directory / "空 文件").read_bytes(), b"")
        self.begin()
        self.send("finish")
        self.assertEqual(list((self.directory / "root").iterdir()), [])

    def test_no_overwrite_before_or_during_transfer(self):
        target = self.directory / "root"
        target.write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            self.begin()
        self.assertFalse(self.session.transfer.active)
        self.assertEqual(target.read_bytes(), b"original")
        self.begin("sample", "file")
        self.chunk(b"new")
        late = self.directory / "sample"
        late.write_bytes(b"existing")
        with self.assertRaises(OSError):
            self.send("finish")
        self.assertEqual(late.read_bytes(), b"existing")
        self.assertEqual(set(self.directory.iterdir()), {target, late})

    def test_failed_pipelined_write_is_not_hidden_by_a_later_success(self):
        self.begin("blob", "file")
        write = paramiko.SFTPHandle.write

        def fail_one_packet(handle, offset, data):
            if offset == 32768:
                return paramiko.SFTP_FAILURE
            return write(handle, offset, data)

        with patch.object(paramiko.SFTPHandle, "write", fail_one_packet):
            with self.assertRaises(OSError):
                self.chunk(b"x" * MAX_CHUNK)
        self.assertEqual(self.session.transfer.status, "failed")
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_cancel_and_abandoned_panel_cleanup(self):
        self.begin()
        self.send("directory", path="src")
        self.chunk(b"x", "src/partial", final=False)
        job = self.session.transfer
        job.cancel()
        self.assertEqual(job.snapshot()["status"], "cancelled")
        self.assertEqual(list(self.directory.iterdir()), [])
        with self.assertRaises(ValueError):
            self.send("finish")
        self.begin("blob", "file")
        self.chunk(b"x", final=False)
        job = self.session.transfer
        with patch("drop_upload.time.monotonic", return_value=job.deadline + 1):
            job._expire()
        self.assertEqual(job.status, "failed")
        self.assertIn("超时", job.error)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_job_ownership_and_busy_session(self):
        self.begin()
        job = self.session.transfer
        with self.assertRaises(ValueError):
            self.begin("other")
        with self.assertRaises(ValueError):
            dispatch(self.session, dict(action="finish", job_id="unrelated"))
        self.assertIs(self.session.transfer, job)
        self.assertTrue(job.active)
        self.send("finish")
        self.session.transfer = Mock(active=True)
        with self.assertRaises(ValueError):
            self.begin()

    def test_path_validation_and_cleanup(self):
        for remote in ("relative", "/target/../other", "//share", "/target\0", "C:\\tmp"):
            with self.subTest(remote=remote), self.assertRaises(ValueError):
                self.begin(remote=remote)
        for name in ("", "../sibling", "/absolute", "x\\y", "con", "file:alt", "x" * 256, None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.begin(name=name)
        for path in ("", "//file", "../escape", "foo/../bar", "/absolute", "a//b", "a\\b", "c:drive"):
            with self.subTest(path=path):
                self.begin()
                with self.assertRaises(ValueError):
                    self.chunk(b"data", path)
                self.assertEqual(list(self.directory.iterdir()), [])

    def test_chunk_bounds_base64_and_sequence(self):
        for args in ({"offset": -1}, {"offset": 1}, {"offset": False}, {"final": 1},
                     {"content_base64": "!"}, {"content_base64": "", "final": False},
                     {"content_base64": base64.b64encode(b"a" * (MAX_CHUNK + 1)).decode()},
                     {"path": "other"}):
            with self.subTest(fields=list(args)):
                self.begin("a", "file")
                request = dict(path="", offset=0, content_base64="AA==", final=True)
                request.update(args)
                with self.assertRaises(ValueError):
                    self.send("chunk", **request)
                self.assertEqual(list(self.directory.iterdir()), [])
        self.begin()
        self.chunk(b"abc", "file", final=False)
        with self.assertRaises(ValueError):
            self.chunk(b"abc", "other", offset=3)
        self.begin()
        self.chunk(b"abc", "file", final=False)
        with self.assertRaises(ValueError):
            self.send("finish")
        self.assertEqual(list(self.directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
