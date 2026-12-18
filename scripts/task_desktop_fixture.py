"""Run the stdio entrypoint with two isolated SSH endpoints. No command is executed."""

import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from contextlib import ExitStack

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import server


class Board(paramiko.ServerInterface):
    def __init__(self, name, user_key):
        self.name, self.user_key = name, user_key

    def check_auth_publickey(self, username, key):
        if username == "fixture" and key == self.user_key:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, channel, *args):
        return True

    def check_channel_shell_request(self, channel):
        return True  # The PTY is inert, with no local shell or subprocess.

    def check_channel_exec_request(self, channel, command):
        reply = {b"pwd": b"/work", b"uname -s": b"Linux",
                 b"cd -- /work && hostname": self.name.encode()}.get(command, b"")
        if reply:
            channel.sendall(reply)
        channel.send_exit_status(0 if reply else 127)
        channel.shutdown_write()
        return True

    def serve(self, listener, host_key):
        with listener.accept()[0] as connection, paramiko.Transport(connection) as transport:
            transport.add_server_key(host_key)
            transport.start_server(server=self)
            channels = []
            while transport.is_active():
                channel = transport.accept(timeout=0.5)
                if channel:
                    channels.append(channel)  # Keep each PTY alive until the client disconnects.


def main():
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        os.environ.update(HOME=str(root), USERPROFILE=str(root), RDA_CONFIG_DIR=str(root))
        os.environ.pop("SSH_AUTH_SOCK", None)
        server.keyring = None
        user_key = paramiko.RSAKey.generate(2048)
        identity = root / "test_identity"
        user_key.write_private_key_file(str(identity))
        store = server.DeviceStore()
        known = root / "test_hosts"
        for name in ("alpha", "beta"):
            listener = stack.enter_context(socket.socket())
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            host_key = paramiko.RSAKey.generate(2048)
            with known.open("a", encoding="ascii") as out:
                out.write(f"[127.0.0.1]:{port} {host_key.get_name()} {host_key.get_base64()}\n")
            board = Board(name, user_key)
            threading.Thread(target=board.serve, args=(listener, host_key), daemon=True).start()
            store.upsert({
                "id": name, "name": name, "kind": "ssh", "host": "127.0.0.1", "port": port,
                "username": "fixture", "known_hosts": str(known), "auth_method": "key",
                "private_key_path": str(identity),
                "metadata": {"terminal_encoding": "utf-8", "xpra": {"url": f"https://{name}.invalid/"}},
            })
        store.upsert({"id": "offline", "name": "offline", "kind": "ssh", "host": "offline.invalid"})
        return server.main()


if __name__ == "__main__":
    raise SystemExit(main())
