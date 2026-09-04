import json
import os
import socket
import stat
import struct
import tempfile
import threading
import time
import unittest
import base64
from pathlib import Path
from unittest.mock import patch

import server


class RemoteDeviceAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        os.environ["RDA_CONFIG_DIR"] = self.temp.name
        self.app = server.App()

    def tearDown(self):
        server.CredentialStore().delete("rda-test-profile-password")
        server.CredentialStore().delete("rda-test-admin-password")
        self.temp.cleanup()
        os.environ.pop("RDA_CONFIG_DIR", None)

    def test_initialize_and_tools(self):
        response = self.app.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(response["result"]["serverInfo"]["name"], server.SERVER_NAME)
        tools = self.app.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        names = {item["name"] for item in tools}
        self.assertIn("remote_connect", names)
        self.assertIn("remote_list_files", names)
        self.assertIn("remote_bootstrap_ssh", names)
        clipboard = next(item for item in tools if item["name"] == "remote_clipboard_read")
        self.assertEqual(clipboard["_meta"]["ui"]["visibility"], ["app"])
        self.assertTrue(clipboard["annotations"]["readOnlyHint"])
        shell_read = next(item for item in tools if item["name"] == "remote_shell_read")
        self.assertIn("low_latency", shell_read["inputSchema"]["properties"])
        self.assertIn("poll_only", shell_read["inputSchema"]["properties"])

    def test_profile_never_accepts_plaintext_secret(self):
        with self.assertRaises(server.RDAError):
            self.app.dispatch_tool("remote_upsert_device", {"device": {"id": "one", "name": "one", "kind": "ssh", "password": "not-safe"}})
        self.app.dispatch_tool("remote_store_credential", {"credential_ref": "rda-test-profile-password", "secret": "safe"})
        device = self.app.dispatch_tool("remote_upsert_device", {"device": {"id": "one", "name": "one", "kind": "ssh", "password_ref": "rda-test-profile-password"}})["device"]
        self.assertNotIn("password", device)
        self.assertEqual(device["password_ref"], "rda-test-profile-password")

    def test_profile_rejects_nested_plaintext_secret_without_echoing_value(self):
        with self.assertRaises(server.RDAError) as caught:
            self.app.dispatch_tool(
                "remote_upsert_device",
                {
                    "device": {
                        "id": "nested-secret",
                        "name": "nested-secret",
                        "kind": "ssh",
                        "metadata": {"bootstrap": [{"accessToken": "do-not-persist"}]},
                    }
                },
            )
        self.assertNotIn("do-not-persist", str(caught.exception))
        self.assertIn("metadata", str(caught.exception))

    def test_exec_resource_cleanup_closes_wrappers_and_shared_channel(self):
        class Channel:
            def __init__(self):
                self.shutdown = False
                self.closed = False

            def shutdown_write(self):
                self.shutdown = True

            def close(self):
                self.closed = True

        class Stream:
            def __init__(self, channel):
                self.channel = channel
                self.closed = False

            def close(self):
                self.closed = True

        channel = Channel()
        streams = [Stream(channel), Stream(channel), Stream(channel)]
        server.SSHSession._close_exec_resources(*streams)
        self.assertTrue(channel.shutdown)
        self.assertTrue(channel.closed)
        self.assertTrue(all(stream.closed for stream in streams))

    def test_risk_gate(self):
        self.assertIsNotNone(server.risk_reason("sudo rm -rf /tmp/cache"))
        self.assertIsNone(server.risk_reason("uname -a"))
        self.assertIsNotNone(server.risk_reason("timeout 30s rknn_common_test model.rknn image.jpg 100000"))

    def test_resource_exists(self):
        resource = self.app.resource_read(server.UI_URI)
        self.assertEqual(resource["contents"][0]["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("远程连接", resource["contents"][0]["text"])
        self.assertTrue(resource["contents"][0]["_meta"]["ui"]["prefersBorder"])
        # Ask MCP Apps hosts to grant the panel's copy path clipboard-write capability.  Clipboard
        # reads still use a trusted paste event/API and must not be silently assumed here.
        self.assertEqual(resource["contents"][0]["_meta"]["ui"]["permissions"], {"clipboardWrite": {}})
        self.assertIn("openai/widgetDescription", resource["contents"][0]["_meta"])
        listed = self.app.handle({"jsonrpc": "2.0", "id": 8, "method": "resources/list"})["result"]["resources"][0]
        self.assertEqual(listed["_meta"]["ui"]["permissions"], {"clipboardWrite": {}})

    def test_open_panel_is_render_tool(self):
        descriptor = next(item for item in server.tools() if item["name"] == "remote_open_panel")
        self.assertEqual(descriptor["_meta"]["ui"]["resourceUri"], server.UI_URI)
        self.assertIn("app", descriptor["_meta"]["ui"]["visibility"])
        self.assertEqual({entry["type"] for entry in descriptor["_meta"]["openai/ui"]["entrypoints"]}, {"thread"})
        self.assertTrue(descriptor["annotations"]["readOnlyHint"])
        response = self.app.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "remote_open_panel", "arguments": {}}})
        self.assertEqual(response["result"]["_meta"]["ui"]["resourceUri"], server.UI_URI)

    def test_local_clipboard_read_requires_panel_token_and_hides_text(self):
        """Clipboard text is app-only and must never be copied into model-visible content."""

        device = server.Device(id="clipboard-device", name="Clipboard board", kind="ssh")
        session = server.BaseSession("clipboard-session", device)
        session.connected = True
        self.app.sessions.sessions[session.id] = session
        with patch.object(server, "_read_local_clipboard_text", return_value="敏感\n命令"):
            data = self.app.dispatch_tool("remote_clipboard_read", {"session_id": session.id, "panel_token": session.panel_input_token})
        self.assertEqual(data["text"], "敏感\n命令")
        with self.assertRaisesRegex(server.RDAError, "面板权限"):
            self.app.dispatch_tool("remote_clipboard_read", {"session_id": session.id, "panel_token": "wrong"})

        with patch.object(server, "_read_local_clipboard_text", return_value="do-not-leak"):
            response = self.app.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 77,
                    "method": "tools/call",
                    "params": {
                        "name": "remote_clipboard_read",
                        "arguments": {"session_id": session.id, "panel_token": session.panel_input_token},
                    },
                }
            )
        result = response["result"]
        self.assertNotIn("do-not-leak", json.dumps(result.get("content", []), ensure_ascii=False))
        self.assertNotIn("do-not-leak", json.dumps(result.get("structuredContent", {}), ensure_ascii=False))
        self.assertEqual(result["_meta"]["remote_clipboard"]["text"], "do-not-leak")

    def test_local_clipboard_read_rejects_oversized_payload(self):
        device = server.Device(id="clipboard-large", name="Clipboard board", kind="ssh")
        session = server.BaseSession("clipboard-large-session", device)
        session.connected = True
        self.app.sessions.sessions[session.id] = session
        oversized = "x" * (server.MAX_CLIPBOARD_BYTES + 1)
        with patch.object(server, "_read_local_clipboard_text", return_value=oversized):
            with self.assertRaisesRegex(server.RDAError, "终端.*限制"):
                self.app.dispatch_tool("remote_clipboard_read", {"session_id": session.id, "panel_token": session.panel_input_token})

    def test_one_time_credentials_are_not_persisted(self):
        class MemoryCredentials:
            def __init__(self):
                self.values = {}
            def set(self, ref, value):
                self.values[ref] = value
            def get(self, ref):
                return self.values.get(ref)

        class Stream:
            channel = None
            def __init__(self, data=b""):
                self.data, self.channel = data, self
            def read(self, *_args): return self.data
            def recv_exit_status(self): return 0

        class FakeClient:
            seen = []
            def load_host_keys(self, *_args): pass
            def load_system_host_keys(self): pass
            def set_missing_host_key_policy(self, *_args): pass
            def connect(self, **kwargs): self.seen.append(kwargs)
            def open_sftp(self): return type("Sftp", (), {"close": lambda _self: None})()
            def exec_command(self, *_args, **_kwargs): return Stream(), Stream(b"/home/test\n"), Stream()
            def close(self): pass
        class Policy: pass
        fake_paramiko = type("FakeParamiko", (), {"SSHClient": FakeClient, "AutoAddPolicy": Policy, "RejectPolicy": Policy})
        creds = MemoryCredentials()
        creds.set("transient:password", "old-secret")
        device = server.Device(id="transient", name="test", kind="ssh", host="board", auth_method="password", password_ref="transient:password")
        with patch.object(server, "paramiko", fake_paramiko):
            session = server.SSHSession("transient-session", device, creds)
            session.connect(password="new-secret", save_credential=False)
        self.assertEqual(FakeClient.seen[-1]["password"], "new-secret")
        self.assertEqual(creds.get("transient:password"), "old-secret")
        session.close()

    def test_device_profiles_are_json_and_secret_free(self):
        self.app.dispatch_tool("remote_upsert_device", {"device": {"id": "serial-1", "name": "Board", "kind": "serial", "serial_port": "/dev/ttyUSB0"}})
        profile_path = Path(self.temp.name) / "devices.json"
        content = json.loads(profile_path.read_text(encoding="utf-8"))
        self.assertEqual(content["devices"][0]["kind"], "serial")
        self.assertNotIn("password", content["devices"][0])

    def test_ui_base64_transfer_preserves_filename(self):
        device = server.Device(id="ssh-1", name="test", kind="ssh")
        session = server.SSHSession("session-1", device, self.app.credentials)
        session.connected = True
        session.client = object()

        class FakeAttr:
            def __init__(self, mode, size=0):
                self.st_mode, self.st_size, self.st_mtime, self.filename = mode, size, 0, ""

        class FakeSftp:
            def __init__(self):
                self.files = {}
                self.source_paths = []
                self.list_paths = []

            def stat(self, path):
                if path == "/workspace":
                    return FakeAttr(stat.S_IFDIR)
                if path in self.files:
                    return FakeAttr(stat.S_IFREG, len(self.files[path]))
                raise FileNotFoundError(path)

            def put(self, source, target):
                self.source_paths.append(Path(source).resolve())
                self.files[target] = Path(source).read_bytes()

            def getfo(self, source, target):
                target.write(self.files[source])

            def listdir_attr(self, path):
                self.list_paths.append(path)
                return []

        session.sftp = FakeSftp()
        session.login_cwd = "/home/developer"
        listed = session.list_files("~")
        self.assertEqual(listed["path"], "/home/developer")
        self.assertEqual(session.sftp.list_paths, ["/home/developer"])
        uploaded = session.upload(None, "/workspace", content_base64="aGVsbG8=", filename="..\\..\\hello.txt")
        self.assertEqual(uploaded["remote_path"], "/workspace/hello.txt")
        transfer_root = (Path(self.temp.name) / "transfers").resolve()
        self.assertIn(transfer_root, session.sftp.source_paths[0].parents)
        downloaded = session.download("/workspace/hello.txt", None, as_base64=True)
        self.assertEqual(downloaded["content_base64"], "aGVsbG8=")

    def test_sftp_is_optional_for_ssh_terminal(self):
        class Stream:
            def __init__(self, data=b"", code=0):
                self.data = data
                self.channel = self
                self.code = code

            def read(self, *_args):
                return self.data

            def recv_exit_status(self):
                return self.code

        class FakeClient:
            def __init__(self):
                self.closed = False
                self.commands = []

            def load_host_keys(self, *_args):
                pass

            def load_system_host_keys(self):
                pass

            def set_missing_host_key_policy(self, *_args):
                pass

            def connect(self, **_kwargs):
                pass

            def open_sftp(self):
                raise RuntimeError("subsystem request failed")

            def exec_command(self, command, **_kwargs):
                self.commands.append(command)
                if command == "pwd":
                    return Stream(), Stream(b"/home/developer\n"), Stream()
                if command == "cd -- /opt/project && pwd":
                    return Stream(), Stream(b"/opt/project\n"), Stream()
                return Stream(), Stream(), Stream()

            def close(self):
                self.closed = True

        class Policy:
            pass

        fake_paramiko = type("FakeParamiko", (), {"SSHClient": FakeClient, "AutoAddPolicy": Policy, "RejectPolicy": Policy})
        device = server.Device(id="ssh-sftpless", name="test", kind="ssh", host="board", workspace="/opt/project")
        with patch.object(server, "paramiko", fake_paramiko):
            session = server.SSHSession("session-sftpless", device, self.app.credentials)
            status = session.connect()

        self.assertTrue(status["connected"])
        self.assertFalse(status["sftp_available"])
        self.assertEqual(status["cwd"], "/opt/project")
        self.assertIn("sftp_error", status)
        with self.assertRaisesRegex(server.RDAError, "file operations are unavailable.*SFTP"):
            session.list_files("/opt/project")
        session.close()

    def test_shell_read_preserves_utf8_character_split_across_polls(self):
        class SplitShell:
            closed = False

            def __init__(self):
                self.chunks = []

            def add(self, value):
                self.chunks.append(value)

            def recv_ready(self):
                return bool(self.chunks)

            def recv(self, _size):
                return self.chunks.pop(0)

        device = server.Device(id="utf8-shell", name="test", kind="ssh", host="board")
        session = server.SSHSession("session-utf8-shell", device, self.app.credentials)
        session.connected = True
        session.client = object()
        shell = SplitShell()
        session.shell = shell
        shell.add(b"\xe4")
        self.assertEqual(session.shell_read(wait_ms=40), "")
        # The remaining two bytes arrive in a later MCP poll.  A stateless decode would emit
        # replacement characters here; the incremental decoder must reconstruct the code point.
        shell.add(b"\xb8\xad\n")
        self.assertEqual(session.shell_read(wait_ms=100), "中\n")
        self.assertEqual(session.status()["terminal_encoding"], "utf-8")
        session.close()

    def test_shell_read_low_latency_is_non_blocking_and_drains_buffer(self):
        class BufferedShell:
            closed = False

            def __init__(self):
                self.chunks = []

            def recv_ready(self):
                return bool(self.chunks)

            def recv(self, _size):
                return self.chunks.pop(0)

        device = server.Device(id="low-latency-shell", name="test", kind="ssh", host="board")
        session = server.SSHSession("session-low-latency-shell", device, self.app.credentials)
        session.connected = True
        session.client = object()
        shell = BufferedShell()
        session.shell = shell

        started = time.perf_counter()
        self.assertEqual(session.shell_read(wait_ms=500, low_latency=True), "")
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.05, "low-latency PTY polls must not sleep for wait_ms")

        shell.chunks.append(b"echo-ready\n")
        self.assertEqual(session.shell_read(wait_ms=500, low_latency=True), "echo-ready\n")
        shell.chunks.append(b"poll-alias\n")
        self.assertEqual(session.shell_read(wait_ms=500, poll_only=True), "poll-alias\n")
        session.close()

    def test_terminal_encoding_aliases(self):
        self.assertEqual(server.SSHSession._normalize_terminal_encoding("UTF-8"), "utf-8")
        self.assertEqual(server.SSHSession._normalize_terminal_encoding("ANSI_X3.4-1968"), "utf-8")
        self.assertEqual(server.SSHSession._normalize_terminal_encoding("GBK"), "gb18030")
        self.assertEqual(server.SSHSession._normalize_terminal_encoding("BIG5"), "big5")
        self.assertEqual(server.SSHSession._normalize_terminal_encoding("unknown-board-codepage"), "utf-8")

    def test_serial_read_preserves_utf8_character_split_across_polls(self):
        class FakePort:
            def __init__(self):
                self.chunks = []

            @property
            def in_waiting(self):
                return len(self.chunks[0]) if self.chunks else 0

            def read(self, _size):
                return self.chunks.pop(0)

        device = server.Device(id="serial-utf8", name="serial", kind="serial")
        session = server.SerialSession("session-serial-utf8", device)
        session.connected = True
        port = FakePort()
        session.port = port
        port.chunks.append(b"\xe4")
        self.assertEqual(session.read(wait_ms=40), "")
        port.chunks.append(b"\xb8\xad\n")
        self.assertEqual(session.read(wait_ms=100), "中\n")
        session.close()

    def test_serial_read_low_latency_is_non_blocking_and_drains_buffer(self):
        class BufferedPort:
            def __init__(self):
                self.chunks = []

            @property
            def in_waiting(self):
                return len(self.chunks[0]) if self.chunks else 0

            def read(self, _size):
                return self.chunks.pop(0)

            def close(self):
                pass

        device = server.Device(id="low-latency-serial", name="serial", kind="serial")
        session = server.SerialSession("session-low-latency-serial", device)
        session.connected = True
        port = BufferedPort()
        session.port = port

        started = time.perf_counter()
        self.assertEqual(session.read(wait_ms=500, low_latency=True), "")
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.05, "low-latency serial polls must not sleep for wait_ms")

        port.chunks.append(b"serial-ready\n")
        self.assertEqual(session.read(wait_ms=500, low_latency=True), "serial-ready\n")
        port.chunks.append(b"poll-alias\n")
        self.assertEqual(session.read(wait_ms=500, poll_only=True), "poll-alias\n")
        session.close()

    def test_workspace_falls_back_to_login_directory(self):
        class Stream:
            def __init__(self, data=b"", code=0):
                self.data = data
                self.channel = self
                self.code = code

            def read(self, *_args):
                return self.data

            def recv_exit_status(self):
                return self.code

        class FakeClient:
            def load_host_keys(self, *_args):
                pass

            def load_system_host_keys(self):
                pass

            def set_missing_host_key_policy(self, *_args):
                pass

            def connect(self, **_kwargs):
                pass

            def open_sftp(self):
                return type("Sftp", (), {"close": lambda _self: None})()

            def exec_command(self, command, **_kwargs):
                if command == "pwd":
                    return Stream(), Stream(b"/home/developer\n"), Stream()
                return Stream(), Stream(b"", code=1), Stream(b"no such directory")

            def close(self):
                pass

        class Policy:
            pass

        fake_paramiko = type("FakeParamiko", (), {"SSHClient": FakeClient, "AutoAddPolicy": Policy, "RejectPolicy": Policy})
        device = server.Device(id="ssh-bad-workspace", name="test", kind="ssh", host="board", workspace="/missing")
        with patch.object(server, "paramiko", fake_paramiko):
            session = server.SSHSession("session-bad-workspace", device, self.app.credentials)
            status = session.connect()

        self.assertTrue(status["connected"])
        self.assertEqual(status["cwd"], "/home/developer")
        self.assertIn("workspace_error", status)
        session.close()

    def test_saved_default_password_is_reused_on_next_connect(self):
        class MemoryCredentials:
            def __init__(self):
                self.values = {}

            def set(self, ref, value):
                self.values[ref] = value

            def get(self, ref):
                return self.values.get(ref)

        class Stream:
            def __init__(self, data=b""):
                self.data = data
                self.channel = self

            def read(self, *_args):
                return self.data

            def recv_exit_status(self):
                return 0

        class FakeClient:
            seen = []

            def load_host_keys(self, *_args):
                pass

            def load_system_host_keys(self):
                pass

            def set_missing_host_key_policy(self, *_args):
                pass

            def connect(self, **kwargs):
                FakeClient.seen.append(kwargs)

            def open_sftp(self):
                return type("Sftp", (), {"close": lambda _self: None})()

            def exec_command(self, *_args, **_kwargs):
                return Stream(), Stream(b"/home/developer\n"), Stream()

            def close(self):
                pass

        class Policy:
            pass

        fake_paramiko = type("FakeParamiko", (), {"SSHClient": FakeClient, "AutoAddPolicy": Policy, "RejectPolicy": Policy})
        credentials = MemoryCredentials()
        credentials.set("prompted-device:password", "unit-test-secret")
        device = server.Device(id="prompted-device", name="test", kind="ssh", host="board", username="developer", auth_method="agent")
        with patch.object(server, "paramiko", fake_paramiko):
            session = server.SSHSession("session-password", device, credentials)
            status = session.connect()

        self.assertTrue(status["connected"])
        self.assertEqual(FakeClient.seen[-1]["password"], "unit-test-secret")
        self.assertFalse(FakeClient.seen[-1]["allow_agent"])
        session.close()

        # A one-time replacement must take precedence over, and must not overwrite, an older
        # remembered value for the same profile.
        credentials.set("prompted-device:password", "old-secret")
        with patch.object(server, "paramiko", fake_paramiko):
            replacement = server.SSHSession("session-password-replacement", device, credentials)
            replacement.connect(password="fresh-secret", save_credential=False)
        self.assertEqual(FakeClient.seen[-1]["password"], "fresh-secret")
        self.assertEqual(credentials.get("prompted-device:password"), "old-secret")
        replacement.close()

    def test_one_time_admin_password_does_not_overwrite_saved_value(self):
        class MemoryCredentials:
            def __init__(self):
                self.values = {}

            def set(self, ref, value):
                self.values[ref] = value

            def get(self, ref):
                return self.values.get(ref)

        credentials = MemoryCredentials()
        credentials.set("admin-ref", "old-admin-secret")
        device = server.Device(id="admin-replacement", name="test", kind="ssh", admin_password_ref="admin-ref")
        session = server.SSHSession("session-admin-replacement", device, credentials)
        session.connected = True
        session.client = object()
        with patch.object(session, "_exec_with_input", return_value={"stdout": "", "stderr": "", "exit_code": 0, "cwd": "."}) as mocked:
            session.elevate(credentials, password="fresh-admin-secret", save_credential=False)
        self.assertEqual(mocked.call_args.args[1], "fresh-admin-secret")
        self.assertEqual(credentials.get("admin-ref"), "old-admin-secret")
        session.close()

    def test_session_manager_closes_failed_session(self):
        class FailingSession(server.SSHSession):
            def connect(self, **_kwargs):
                self.client = type("Client", (), {"close": lambda _self: setattr(_self, "closed", True)})()
                raise server.RDAError("post-auth failure")

        device = server.Device(id="ssh-failing", name="test", kind="ssh", host="board")
        self.app.devices.upsert(device.to_dict())
        with patch.object(server, "SSHSession", FailingSession):
            with self.assertRaises(server.RDAError):
                self.app.sessions.connect(device.id)
        self.assertFalse(self.app.sessions.sessions)

    def test_admin_lease_is_session_scoped(self):
        device = server.Device(id="ssh-admin", name="test", kind="ssh", admin_password_ref="rda-test-admin-password")
        session = server.SSHSession("session-admin", device, self.app.credentials)
        session.connected = True
        session.client = object()
        with patch.object(session, "_exec_with_input", return_value={"stdout": "", "stderr": "", "exit_code": 0, "cwd": "."}):
            status = session.elevate(self.app.credentials, password="admin-secret", remember_seconds=60)
        self.assertTrue(status["admin_active"])
        with patch.object(session, "exec", return_value={"stdout": "ok", "stderr": "", "exit_code": 0, "cwd": "."}) as mocked:
            result = session.admin_exec("id", ".", 10)
        self.assertEqual(result["stdout"], "ok")
        self.assertIn("sudo -n", mocked.call_args.args[0])
        session.lock_privilege()
        self.assertFalse(session.status()["admin_active"])

    def test_shell_write_supports_raw_bytes_special_keys_and_partial_writes(self):
        class PartialShell:
            closed = False

            def __init__(self):
                self.payload = bytearray()

            def send(self, value):
                # Simulate Paramiko accepting only one byte per call.  A terminal control sequence
                # must still arrive intact at the remote PTY.
                chunk = bytes(value[:1])
                self.payload.extend(chunk)
                return len(chunk)

        device = server.Device(id="shell-input", name="test", kind="ssh", host="board")
        session = server.SSHSession("session-shell-input", device, self.app.credentials)
        session.connected = True
        session.client = object()
        shell = PartialShell()
        session.shell = shell
        self.assertEqual(session.shell_write(key="ctrl-c"), 1)
        self.assertEqual(bytes(shell.payload), b"\x03")
        shell.payload.clear()
        payload = b"printf '\xe4\xb8\xad'"
        encoded = base64.b64encode(payload).decode("ascii")
        self.assertEqual(session.shell_write(data_base64=encoded, append_newline=True), len(payload) + 1)
        self.assertEqual(bytes(shell.payload), payload + b"\n")
        with self.assertRaisesRegex(server.RDAError, "unknown terminal key"):
            session.shell_write(key="not-a-real-key")
        session.close()

    def test_shell_write_rejects_conflicting_payloads(self):
        with self.assertRaises(server.RDAError):
            server.encode_shell_input(data="x", key="enter")
        with self.assertRaises(server.RDAError):
            server.encode_shell_input(data_base64="not-base64!")
        self.assertEqual(server.encode_shell_input(key="backspace", serial=True), b"\x08")
        self.assertEqual(server.encode_shell_input(key="backspace"), b"\x7f")

    def test_remove_device_disconnects_and_removes_unshared_credentials(self):
        class MemoryCredentials:
            backend = "test-memory"

            def __init__(self):
                self.values = {}

            def set(self, ref, value):
                self.values[ref] = value

            def get(self, ref):
                return self.values.get(ref)

            def delete(self, ref):
                self.values.pop(ref, None)

        credentials = MemoryCredentials()
        self.app.credentials = credentials
        self.app.sessions.credentials = credentials
        device = {
            "id": "delete-me",
            "name": "Delete me",
            "kind": "ssh",
            "password_ref": "delete-me:password",
            "passphrase_ref": "shared-key",
            "admin_password_ref": "delete-me:admin-password",
        }
        self.app.dispatch_tool("remote_upsert_device", {"device": device})
        self.app.dispatch_tool("remote_upsert_device", {"device": {"id": "keep-me", "name": "Keep me", "kind": "ssh", "passphrase_ref": "shared-key"}})
        for ref in ("delete-me:password", "shared-key", "delete-me:admin-password"):
            credentials.set(ref, "secret")
        blocked = self.app.dispatch_tool("remote_remove_device", {"device_id": "delete-me"})
        self.assertTrue(blocked["needs_confirmation"])
        result = self.app.dispatch_tool("remote_remove_device", {"device_id": "delete-me", "approved": True})
        self.assertTrue(result["removed"])
        self.assertNotIn("delete-me:password", credentials.values)
        self.assertNotIn("delete-me:admin-password", credentials.values)
        self.assertIn("shared-key", credentials.values)
        self.assertEqual(self.app.dispatch_tool("remote_list_devices", {})["devices"][0]["id"], "keep-me")

    def test_shell_write_requires_guard_for_model_command_payloads(self):
        device = server.Device(id="shell-gate", name="shell-gate", kind="ssh", host="127.0.0.1")
        session = server.SSHSession("shell-gate-session", device, self.app.credentials)
        session.connected = True
        session.open_shell = lambda *args, **kwargs: {"session_id": session.id, "shell_open": True}
        session.shell_write = lambda *args, **kwargs: len(str(kwargs.get("data") or (args[0] if args else "")))
        self.app.sessions.sessions[session.id] = session
        blocked = self.app.dispatch_tool("remote_shell_write", {"session_id": session.id, "data": "rm -rf /"})
        self.assertTrue(blocked["needs_confirmation"])
        opened = self.app.dispatch_tool("remote_open_shell", {"session_id": session.id})
        with self.assertRaises(server.RDAError):
            self.app.dispatch_tool("remote_shell_write", {"session_id": session.id, "data": "echo x", "interactive": True, "panel_token": "wrong"})
        allowed = self.app.dispatch_tool("remote_shell_write", {"session_id": session.id, "data": "rm -rf /", "interactive": True, "panel_token": opened["panel_token"]})
        self.assertEqual(allowed["bytes_written"], len("rm -rf /"))

    def test_panel_capabilities_are_hidden_in_model_visible_results(self):
        device = server.Device(id="panel-meta", name="panel-meta", kind="serial", serial_port="/dev/null")
        session = server.SerialSession("panel-meta-session", device)
        session.connected = True
        self.app.sessions.sessions[session.id] = session
        response = self.app.handle({"jsonrpc": "2.0", "id": 31, "method": "tools/call", "params": {"name": "remote_open_shell", "arguments": {"session_id": session.id}}})
        structured = response["result"]["structuredContent"]
        content = response["result"]["content"][0]["text"]
        self.assertNotIn(session.panel_input_token, structured)
        self.assertNotIn(session.panel_input_token, content)
        self.assertEqual(response["result"]["_meta"]["remote_shell"]["panel_token"], session.panel_input_token)

    def test_proxy_lan_bind_requires_server_side_approval(self):
        device = server.Device(id="proxy-gate", name="proxy-gate", kind="ssh", host="127.0.0.1")
        session = server.SSHSession("proxy-gate-session", device, self.app.credentials)
        session.connected = True
        self.app.sessions.sessions[session.id] = session
        blocked = self.app.dispatch_tool("remote_proxy_start", {"session_id": session.id, "device_id": device.id, "listen_host": "0.0.0.0", "listen_port": 0})
        self.assertTrue(blocked["needs_confirmation"])
        started = self.app.dispatch_tool("remote_proxy_start", {"session_id": session.id, "device_id": device.id, "listen_host": "0.0.0.0", "listen_port": 0, "approved": True})
        self.assertTrue(started["active"])
        self.app.dispatch_tool("remote_proxy_stop", {"session_id": session.id, "device_id": device.id, "proxy_id": started["proxy_id"]})

    def test_socks5_proxy_auth_relay_and_stop(self):
        echo_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo_listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        echo_listener.bind(("127.0.0.1", 0))
        echo_listener.listen(1)
        echo_port = echo_listener.getsockname()[1]
        echo_done = threading.Event()

        def echo_worker():
            try:
                conn, _ = echo_listener.accept()
                with conn:
                    while True:
                        data = conn.recv(4096)
                        if not data:
                            break
                        conn.sendall(data)
            finally:
                echo_done.set()
                echo_listener.close()

        threading.Thread(target=echo_worker, daemon=True).start()
        proxy = server.Socks5Proxy("127.0.0.1", 0, "unit-test-token", max_connections=2, idle_timeout=10)
        proxy.start()
        client = socket.create_connection(("127.0.0.1", proxy.port), timeout=2)
        with client:
            client.sendall(b"\x05\x01\x02")
            self.assertEqual(client.recv(2), b"\x05\x02")
            token = b"unit-test-token"
            client.sendall(b"\x01\x03rda" + bytes((len(token),)) + token)
            self.assertEqual(client.recv(2), b"\x01\x00")
            client.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", echo_port))
            reply = client.recv(10)
            self.assertEqual(reply[0:2], b"\x05\x00")
            client.sendall(b"proxy-vpn-test")
            self.assertEqual(client.recv(len(b"proxy-vpn-test")), b"proxy-vpn-test")
        proxy.stop()
        self.assertFalse(proxy.status()["running"])
        echo_done.wait(2)

    def test_socks5_bad_client_does_not_mark_listener_failed(self):
        proxy = server.Socks5Proxy("127.0.0.1", 0, "unit-test-token", max_connections=2, idle_timeout=10)
        proxy.start()
        client = socket.create_connection(("127.0.0.1", proxy.port), timeout=2)
        with client:
            client.sendall(b"\x05\x01\x02")
            self.assertEqual(client.recv(2), b"\x05\x02")
            token = b"wrong-token"
            client.sendall(b"\x01\x03rda" + bytes((len(token),)) + token)
            self.assertEqual(client.recv(2), b"\x01\x01")
        time.sleep(0.05)
        status = proxy.status()
        self.assertTrue(status["running"])
        self.assertIsNone(status["error"])
        self.assertGreaterEqual(status["client_errors"], 1)
        proxy.stop()

    def test_proxy_manager_session_binding_and_idempotent_stop(self):
        manager = server.ProxyManager()
        device = server.Device(id="proxy-device", name="proxy", kind="ssh", host="127.0.0.1")
        session = server.SSHSession("proxy-session", device, self.app.credentials)
        session.connected = True
        result = manager.start(session.id, session, {"listen_host": "127.0.0.1", "listen_port": 0, "idle_timeout": 10})
        self.assertTrue(result["running"])
        self.assertTrue(result["token"])
        self.assertIn("ALL_PROXY", result["environment"])
        self.assertEqual(result["endpoint_host"], "127.0.0.1")
        with self.assertRaises(server.RDAError):
            manager.status("other-session", result["proxy_id"])
        with self.assertRaises(server.RDAError):
            manager.stop(session.id, "wrong-proxy")
        stopped = manager.stop(session.id, result["proxy_id"])
        self.assertTrue(stopped["stopped"])
        self.assertTrue(manager.stop(session.id)["stopped"])
        self.assertTrue(manager.stop(session.id)["already_stopped"])

    def test_proxy_redaction_handles_split_stream_tokens(self):
        manager = server.ProxyManager()
        device = server.Device(id="split-proxy", name="split", kind="ssh", host="127.0.0.1")
        session = server.SSHSession("split-session", device, self.app.credentials)
        session.connected = True
        started = manager.start(session.id, session, {"listen_host": "127.0.0.1", "listen_port": 0, "idle_timeout": 10})
        token = started["token"]
        first = manager.redact_stream(token[:8], session.id)
        second = manager.redact_stream(token[8:], session.id)
        self.assertNotIn(token, first + second)
        self.assertIn("<proxy-token-redacted>", first + second)
        manager.stop(session.id)

    def test_proxy_tools_are_exposed(self):
        descriptors = {item["name"]: item for item in server.tools()}
        self.assertIn("remote_proxy_start", descriptors)
        self.assertIn("remote_proxy_stop", descriptors)
        self.assertIn("remote_proxy_status", descriptors)
        self.assertIn("key", descriptors["remote_shell_write"]["inputSchema"]["properties"])

    def test_app_proxy_wiring_and_disconnect_cleanup(self):
        device = server.Device(id="wired-proxy", name="wired", kind="ssh", host="127.0.0.1")
        session = server.SSHSession("wired-session", device, self.app.credentials)
        session.connected = True
        self.app.sessions.sessions[session.id] = session
        started = self.app.dispatch_tool(
            "remote_proxy_start",
            {"session_id": session.id, "device_id": device.id, "mode": "socks5", "local_port": 0, "listen_host": "127.0.0.1", "idle_timeout": 10},
        )
        self.assertTrue(started["active"])
        status = self.app.dispatch_tool("remote_proxy_status", {"session_id": session.id, "device_id": device.id})
        self.assertEqual(status["proxy_id"], started["proxy_id"])
        session.exec = lambda *args, **kwargs: {"stdout": "__RDA_PROXY_HEALTH__ rc=0 code=204\n", "stderr": "", "exit_code": 0, "cwd": "."}
        health = self.app.dispatch_tool("remote_proxy_check", {"session_id": session.id, "device_id": device.id, "proxy_id": started["proxy_id"]})
        self.assertTrue(health["ok"])
        response = self.app.handle({"jsonrpc": "2.0", "id": 32, "method": "tools/call", "params": {"name": "remote_proxy_start", "arguments": {"session_id": session.id, "device_id": device.id, "listen_host": "127.0.0.1", "listen_port": 0, "approved": True}}})
        # The second start is idempotent and must keep the credential in app metadata only.
        public_text = response["result"]["content"][0]["text"]
        self.assertNotIn(started["token"], public_text)
        self.assertNotIn(started["token"], response["result"]["structuredContent"])
        self.app.sessions.disconnect(session.id)
        self.assertFalse(self.app.proxies.status(session.id)["active"])

    def test_proxy_applies_to_remote_exec_and_redacts_output(self):
        device = server.Device(id="exec-proxy", name="exec-proxy", kind="ssh", host="127.0.0.1")
        session = server.SSHSession("exec-proxy-session", device, self.app.credentials)
        session.connected = True
        seen = []
        session.exec = lambda command, *args, **kwargs: (seen.append(command) or {"stdout": command, "stderr": "", "exit_code": 0, "cwd": "."})
        self.app.sessions.sessions[session.id] = session
        started = self.app.dispatch_tool("remote_proxy_start", {"session_id": session.id, "device_id": device.id, "listen_host": "127.0.0.1", "listen_port": 0})
        result = self.app.dispatch_tool("remote_exec", {"session_id": session.id, "command": "env", "timeout": 5})
        self.assertTrue(seen and "ALL_PROXY" in seen[-1])
        self.assertIn("<proxy-token-redacted>", result["stdout"])
        self.assertNotIn(started["token"], result["stdout"])
        self.assertIn("NO_PROXY=", seen[-1])
        self.app.sessions.disconnect(session.id)

    def test_change_directory_can_sync_live_shell(self):
        device = server.Device(id="cwd-sync", name="cwd-sync", kind="ssh", host="127.0.0.1")
        session = server.SSHSession("cwd-sync-session", device, self.app.credentials)
        session.connected = True
        session.client = object()
        sent = []
        session.shell = type("Shell", (), {"closed": False, "send": lambda _self, payload: (sent.append(payload) or len(payload))})()

        class Stream:
            channel = None
            def __init__(self, data=b""):
                self.data, self.channel = data, self
            def read(self, *_args): return self.data
            def recv_exit_status(self): return 0

        session.client = type("Client", (), {"exec_command": lambda _self, *_args, **_kwargs: (Stream(), Stream(b"/tmp\n"), Stream())})()
        self.assertEqual(session.change_directory("/tmp"), "/tmp")
        self.assertTrue(sent and b"cd -- /tmp" in sent[-1])
        sent.clear()
        session.change_directory("/tmp", sync_shell=False)
        self.assertFalse(sent)

        session.cwd = "/home/test"
        commands = []
        session.client = type("Client", (), {"exec_command": lambda _self, command, **_kwargs: (commands.append(command) or (Stream(), Stream(b"/home/test/sub\n"), Stream()))})()
        self.assertEqual(session.change_directory("sub"), "/home/test/sub")
        self.assertIn("/home/test/sub", commands[-1])


if __name__ == "__main__":
    unittest.main()
