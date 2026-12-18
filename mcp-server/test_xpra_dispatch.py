"""Integration boundaries for the desktop actions. No real hosts or credentials."""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import server


class DesktopPanelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, RDA_CONFIG_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.app = server.App()
        self.addCleanup(self.app.close)
        device = server.Device(id="a", name="Board", kind="ssh")
        self.s = server.SSHSession("session", device, self.app.credentials)
        self.app.sessions.sessions[self.s.id] = self.s
        self.s.connected = True
        self.args = dict(session_id=self.s.id, device_id=device.id, panel_token=self.s.panel_input_token)

    def test_only_current_panel_session(self):
        for name in ("remote_xpra_check", "remote_xpra_install"):
            descriptor = next(d for d in server.tools() if d["name"] == name)
            self.assertEqual(["app"], descriptor["_meta"]["ui"]["visibility"])
            for patch_args in ({"session_id": "closed"}, {"device_id": "b"}, {"panel_token": "other"}):
                with self.assertRaises(server.RDAError):
                    self.app.dispatch_tool(name, {**self.args, **patch_args})
        with patch("xpra_support.check_xpra", return_value={"state": "missing"}) as check:
            self.app.dispatch_tool("remote_xpra_check", {**self.args, "confirm_serial": "false"})
            check.assert_called_once_with(self.s, confirm_serial=False)
            self.s.connected = False
            with self.assertRaises(server.RDAError):
                self.app.dispatch_tool("remote_xpra_check", self.args)
            self.assertEqual(1, check.call_count)

    def test_only_confirmed_plan_no_duplicate_install(self):
        request = dict(self.args, plan_id="example", confirmed=True, command="never pass this")
        with patch("xpra_support.install_xpra", return_value={"state": "ready"}) as install:
            for invalid in ({"confirmed": 1}, {"confirmed": False}, {"plan_id": ""}):
                with self.assertRaises(server.RDAError):
                    self.app.dispatch_tool("remote_xpra_install", {**request, **invalid})
            with self.s.xpra_install_lock, self.assertRaises(server.RDAError):
                self.app.dispatch_tool("remote_xpra_install", request)
            install.assert_not_called()
            self.app.dispatch_tool("remote_xpra_install", request)
            install.assert_called_once_with(self.s, plan_id="example")

    def test_privilege_channel_never_echoes_or_interpolates_password(self):
        self.s.client = MagicMock()
        stdin, stdout, stderr = MagicMock(), MagicMock(), MagicMock()
        stdout.read.return_value = stderr.read.return_value = b""
        stdout.channel.recv_exit_status.return_value = 0
        self.s.client.exec_command.return_value = stdin, stdout, stderr
        secret = "example-one-time-credential"
        self.s.elevate(self.app.credentials, password=secret)
        self.s.admin_exec("true", "/", 5, use_lease_secret=True)
        self.assertEqual(2, stdin.write.call_count)
        self.assertEqual(2, stdin.channel.shutdown_write.call_count)
        for call in self.s.client.exec_command.call_args_list:
            self.assertFalse(call.kwargs["get_pty"])
            self.assertNotIn(secret, call.args[0])
        self.assertIn("exec </dev/null", self.s.client.exec_command.call_args.args[0])
        self.s.lock_privilege()
        self.assertIsNone(self.s.session_admin_password)
        with self.assertRaises(server.RDAError):
            self.s.admin_exec("true", "/", 5, use_lease_secret=True)

    def test_failed_auth_does_not_save_password(self):
        self.s.client = MagicMock()
        with patch.object(self.app.credentials, "set") as save, patch.object(
                self.s, "_exec_with_input", return_value={"exit_code": 1, "stdout": "bad-password"}):
            with self.assertRaises(server.RDAError) as caught:
                self.s.elevate(self.app.credentials, password="bad-password", save_credential=True)
            self.assertNotIn("bad-password", str(caught.exception))
            self.assertIsNone(self.s.session_admin_password)
            save.assert_not_called()
