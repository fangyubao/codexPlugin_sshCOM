"""Loopback standalone panel with two distinct SSH workspaces on a temporary SFTP peer."""

import hashlib
import json
import os
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import local_web
import server
from test_drop_upload import DropUploadTests


def inventory(root):
    return {item.relative_to(root).as_posix():
            None if item.is_dir() else hashlib.sha256(item.read_bytes()).hexdigest()
            for item in root.rglob("*")}


def main():
    with ExitStack() as stack:
        peer = DropUploadTests()
        stack.callback(peer.doCleanups)
        peer.setUp()
        stack.enter_context(patch.dict(os.environ, RDA_CONFIG_DIR=stack.enter_context(TemporaryDirectory())))
        destination = peer.directory / "板卡 子目录"
        destination.mkdir()
        second = peer.directory.parent / "other"
        second.mkdir()
        local = Path(stack.enter_context(TemporaryDirectory()))
        folder = local / "项目"
        (folder / "嵌套" / "empty").mkdir(parents=True)
        (folder / "嵌套" / "零字节").touch()
        for index in range(101):
            (folder / f"{index}.txt").write_bytes(str(index).encode())
        blob = local / "data file.bin"
        blob.write_bytes(bytes(range(256)) * 4096 + b"tail")

        app = server.App()
        stack.callback(app.close)
        for name in ("target", "other"):
            device = app.devices.upsert({"id": name, "name": name, "kind": "ssh",
                                         "host": "example.invalid", "workspace": "/" + name})
            session = server.SSHSession("session-" + name, device, app.credentials)
            session.client = peer.session.client
            session.sftp = session.client.open_sftp()
            session.shell = Mock(closed=False)
            session.shell.recv_ready.return_value = False
            session.connected = True
            app.sessions.sessions[session.id] = session
        app.dispatch_tool("remote_set_target_selection", {"device_ids": [], "active_device_id": "target"})

        httpd, token = local_web.create_server(app)
        stack.callback(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        stack.callback(httpd.shutdown)
        print(json.dumps({"url": f"http://127.0.0.1:{httpd.server_port}/?standalone=1&token={token}",
                          "paths": [str(folder), str(blob)]}), flush=True)
        for command in sys.stdin:
            if command.strip() == "verify":
                peer.assertEqual(inventory(destination), inventory(local))
                peer.assertEqual(list(peer.directory.iterdir()), [destination])
                peer.assertEqual(list(second.iterdir()), [])
                print("verified", flush=True)


if __name__ == "__main__":
    main()
