"""Real local HTTP and MCP dispatch, temporary profiles, no device connections."""

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from integration.remote_agent import Agent, AgentError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import local_web
import server


class AgentTests(unittest.TestCase):
    def setUp(self):
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        env = patch.dict(os.environ, RDA_CONFIG_DIR=config.name, HTTP_PROXY="http://example.invalid")
        env.start()
        self.addCleanup(env.stop)
        self.app = server.App()
        self.addCleanup(self.app.close)
        self.sessions = {}
        for name in ("alpha", "beta", "gamma", "offline"):
            d = self.app.devices.upsert({"id": name, "name": name, "kind": "ssh", "host": "example.invalid"})
            if name == "offline":
                continue
            stub = server.BaseSession("session-" + name, d)
            stub.connected = True
            stub.exec = Mock(return_value={"exit_code": 0, "stdout": name, "stderr": ""})
            self.sessions[name] = self.app.sessions.sessions[stub.id] = stub
        self.select(["beta", "gamma"], active="alpha")
        web, self.token = local_web.create_server(self.app)
        thread = threading.Thread(target=web.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        self.port = web.server_port
        self.agent = Agent(self.port, self.token)
        self.devices = {d.device_id: d for d in self.agent.devices()}

    def select(self, ids, active):
        self.app.dispatch_tool("remote_set_target_selection", {"device_ids": ids, "active_device_id": active})

    def test_checked_targets_override_focus_even_when_offline(self):
        self.assertEqual([d.device_id for d in self.agent.targets()], ["beta", "gamma"])
        self.select(["offline"], active="alpha")
        self.assertEqual([d.device_id for d in self.agent.targets()], ["offline"])
        self.select([], active="gamma")
        self.assertEqual([d.device_id for d in self.agent.targets()], ["gamma"])

    def test_discovery_example_does_not_run_commands_or_show_token(self):
        env = {**os.environ, "RDA_PORT": str(self.port), "RDA_TOKEN": self.token}
        result = subprocess.run([sys.executable, "-m", "integration.example"], env=env,
                                cwd=Path(__file__).resolve().parents[1], text=True,
                                capture_output=True, check=True, timeout=10)
        self.assertIn("connected active", result.stdout)
        self.assertNotIn(self.token, result.stdout + result.stderr)
        for session in self.sessions.values():
            session.exec.assert_not_called()

    def test_active_only_never_fans_out(self):
        d = self.devices["alpha"]
        self.assertTrue(d.active)
        self.assertFalse(d.selected)
        self.assertIsNone(self.devices["offline"].session_id)
        row, = self.agent.run([d], "uname -m", timeout=4)
        self.assertEqual(row, {"device_id": "alpha", "status": "ok", "exit_code": 0, "stdout": "alpha", "stderr": ""})
        self.sessions["alpha"].exec.assert_called_once_with("uname -m", 4)
        self.sessions["beta"].exec.assert_not_called()
        self.sessions["gamma"].exec.assert_not_called()

    def test_checked_targets_stay_in_order_and_fail_independently(self):
        self.sessions["gamma"].exec.side_effect = RuntimeError("failed")
        self.sessions["beta"].exec.return_value["exit_code"] = 1
        rows = self.agent.run([self.devices["gamma"], self.devices["beta"]], "hostname")
        self.assertEqual([(r["device_id"], r["status"]) for r in rows],
                         [("gamma", "error"), ("beta", "exit_nonzero")])
        self.sessions["alpha"].exec.assert_not_called()

    def test_risky_command_stops_at_confirmation(self):
        checked = [d for d in self.devices.values() if d.selected]
        rows = self.agent.run(checked, "reboot")
        self.assertEqual([row["status"] for row in rows], ["needs_confirmation"] * 2)
        for session in self.sessions.values():
            session.exec.assert_not_called()

    def test_reject_bad_scope_or_changed_session_before_submission(self):
        a, b = self.devices["alpha"], self.devices["beta"]
        for targets in ([], [b, b]):
            with self.assertRaises(ValueError):
                self.agent.run(targets, "uname")
        for targets in ([a, b], [self.devices["offline"]]):
            with self.assertRaises(AgentError):
                self.agent.run(targets, "uname")
        self.select(["gamma"], active="gamma")
        for targets in ([a], [b]):
            with self.assertRaises(AgentError):
                self.agent.run(targets, "uname")
        self.select(["beta"], active="alpha")
        self.sessions["beta"].id = "replacement"
        with self.assertRaises(AgentError):
            self.agent.run([b], "uname")
        for session in self.sessions.values():
            session.exec.assert_not_called()

    def test_loopback_only_and_no_credential_in_errors(self):
        for port, token in (("example.invalid", "sample"), (0, "sample"), (123, "X\r\n")):
            with self.assertRaises(ValueError):
                Agent(port, token)
        with self.assertRaisesRegex(AgentError, "HTTP 401"):
            Agent(self.port, "wrong").devices()
        with patch.object(self.app, "dispatch_tool", side_effect=server.RDAError(self.token)):
            with self.assertRaises(AgentError) as caught:
                self.agent.devices()
            self.assertNotIn(self.token, str(caught.exception))

    @patch("integration.remote_agent.HTTPConnection")
    def test_no_redirect_or_automatic_retry(self, connection):
        peer = connection.return_value
        peer.getresponse.return_value.__enter__.return_value.status = 307
        with self.assertRaisesRegex(AgentError, "HTTP 307"):
            self.agent.devices()
        connection.assert_called_once_with("127.0.0.1", self.port, timeout=5)
        peer.request.assert_called_once()
        peer.getresponse.side_effect = TimeoutError(self.token)
        with self.assertRaises(AgentError) as caught:
            self.agent.devices()
        self.assertNotIn(self.token, str(caught.exception))
        self.assertEqual(peer.request.call_count, 2)
        self.assertEqual(peer.close.call_count, 2)
