"""Isolated standalone web server and encrypted SSH peer for test-drag-roundtrip.js."""

import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import local_web
import server
from ssh_transfer import BLOCK, TransferJob
from test_transfer_channel import EncryptedChannelTest


WORKSPACE = "/work/projects"


def inventory(root):
    return {
        item.relative_to(root).as_posix():
            None if item.is_dir() else hashlib.sha256(item.read_bytes()).hexdigest()
        for item in root.rglob("*")
    }


def send_archive(peer, name):
    channel = peer.board.accept(timeout=10)
    peer.assertIsNotNone(channel, "missing SSH download channel")
    with channel:
        channel.settimeout(10)
        requested, command = peer.peer.requests.get(timeout=10)
        peer.assertIs(requested, channel)
        peer.assertEqual(shlex.split(command.split("; cd ", 1)[1]),
                         [WORKSPACE, "&&", "exec", "tar", "-cf", "-", "./" + name])
        peer.assertEqual(channel.recv(1), b"")
        # Never execute arbitrary SSH input. Only stream the expected fixture entry.
        with subprocess.Popen(["tar", "-cf", "-", "./" + name], cwd=peer.path(WORKSPACE),
                              stdout=subprocess.PIPE) as tar:
            with tar.stdout:
                while chunk := tar.stdout.read(BLOCK):
                    channel.sendall(chunk)
            channel.send_exit_status(tar.wait(timeout=10))
            channel.shutdown_write()


def main():
    with ExitStack() as stack:
        peer = EncryptedChannelTest()
        stack.callback(peer.doCleanups)
        peer.setUp()
        stack.enter_context(patch.dict(os.environ, RDA_CONFIG_DIR=str(peer.local / "config")))
        source = peer.path(WORKSPACE)
        source.mkdir()
        blob = source / "large blob.bin"
        blob.write_bytes(bytes(range(256)) * 8192 + b"tail")
        folder = source / "source tree"
        (folder / "src" / "嵌套").mkdir(parents=True)
        (folder / "src" / "嵌套" / "示例.c").write_bytes("/* 开发板 */\n".encode())
        (folder / "空白.dat").touch()
        (folder / "empty").mkdir()
        expected = inventory(source)
        destination = peer.local / "downloads"
        destination.mkdir()
        stack.enter_context(patch.object(TransferJob, "choose", return_value=str(destination)))

        app = server.App()
        stack.callback(app.close)
        device = app.devices.upsert({"id": "drag", "name": "Drag", "kind": "ssh",
                                     "host": "example.invalid", "workspace": WORKSPACE})
        session = server.SSHSession("drag-session", device, app.credentials)
        session.client = peer.ssh
        session.sftp = peer.ssh.open_sftp.return_value
        session.sftp.listdir_attr.side_effect = lambda path: [
            paramiko.SFTPAttributes.from_stat(p.stat(), filename=p.name)
            for p in peer.path(path).iterdir()
        ]
        session.shell = Mock(closed=False)
        session.shell.recv_ready.return_value = False
        session.connected = True
        # Explicitly exercise the in-panel fallback even on a Windows host.
        original_status = session.status
        session.status = lambda: {**original_status(), "native_file_drag": False}
        app.sessions.sessions[session.id] = session
        app.dispatch_tool("remote_set_target_selection", {"device_ids": [], "active_device_id": device.id})

        httpd, token = local_web.create_server(app)
        stack.callback(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        stack.callback(httpd.shutdown)
        names = [blob.name, folder.name]
        print(json.dumps({"url": f"http://127.0.0.1:{httpd.server_port}/?standalone=1&token={token}",
                          "names": names}), flush=True)
        for name in names:
            if sys.stdin.readline().strip() != "dropped":
                return
            send_archive(peer, name)
        if sys.stdin.readline().strip() == "verify":
            peer.assertEqual(inventory(destination), expected)
            print("verified", flush=True)


if __name__ == "__main__":
    main()
