"""Exercise the task's actual loopback server with ephemeral profiles and stub SSH."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import local_web
import server
from task_panel import TaskPanel


class TaskPanelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, RDA_CONFIG_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.app = server.App()
        self.addCleanup(self.app.close)
        self.panel = self.app._task_panel = TaskPanel(self.app)
        self.addCleanup(self.panel.close)

    def api(self, name, **arguments):
        return self.app.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })["result"]

    def endpoint(self):
        parsed = urlsplit(self.panel.url())
        self.assertEqual(parsed.hostname, "127.0.0.1")
        self.assertEqual(parsed.scheme, "http")
        self.assertGreater(parsed.port, 0)
        query = parse_qs(parsed.query)
        self.assertEqual(query["standalone"], ["1"])
        self.assertEqual(query["task"], ["1"])
        self.assertTrue(query["token"][0])
        return parsed.port, query["token"][0]

    @staticmethod
    def web(port, token, name, **arguments):
        connection = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["X-RDA-Token"] = token
            data = json.dumps({"id": 2, "name": name, "arguments": arguments}).encode()
            connection.request("POST", "/api/tools/call", body=data, headers=headers)
            with connection.getresponse() as response:
                return response.status, json.load(response)
        finally:
            connection.close()

    def test_lazy_single_listener_and_idempotent_shutdown(self):
        with patch.object(local_web, "create_server", wraps=local_web.create_server) as create:
            panel = TaskPanel(self.app)
            panel.close()
            panel.close()
            with self.assertRaises(RuntimeError):
                panel.url()
            create.assert_not_called()
            with ThreadPoolExecutor(max_workers=4) as pool:
                urls = list(pool.map(lambda _: self.panel.url(), range(12)))
            self.assertEqual(len(set(urls)), 1)
            create.assert_called_once_with(self.app, host="127.0.0.1", port=0)
            port, _ = self.endpoint()
            self.panel.close()
            self.panel.close()
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
            with self.assertRaises(RuntimeError):
                self.panel.url()

    def test_mcp_capability_is_private_and_dies_with_app(self):
        result = self.api("remote_open_panel")
        self.assertTrue(result["_meta"]["remote_web"]["url"] == self.panel.url())
        port, token = self.endpoint()
        for visible in (result["content"], result["structuredContent"], self.api("remote_list_devices")):
            self.assertFalse(token in json.dumps(visible))
        self.app.close()
        with self.assertRaises(RuntimeError):
            self.panel.url()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=0.3).close()

    def test_start_failure_releases_socket_and_allows_retry(self):
        httpd, token = local_web.create_server(self.app)
        self.addCleanup(httpd.server_close)
        with patch.object(local_web, "create_server", return_value=(httpd, token)), \
                patch("task_panel.threading.Thread.start", side_effect=RuntimeError("thread unavailable")):
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                self.panel.url()
        self.assertEqual(httpd.fileno(), -1)
        port, new_token = self.endpoint()
        self.assertTrue(token != new_token)
        self.assertEqual(self.web(port, new_token, "remote_list_devices")[0], 200)

    def test_stdio_entrypoint_only_publishes_panel_in_private_metadata(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "remote_open_panel", "arguments": {}}}
        proc = subprocess.run([sys.executable, server.__file__],
                              input=(json.dumps(request) + "\n").encode(), capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 0)
        reply = json.loads(proc.stdout)
        url = urlsplit(reply["result"]["_meta"].pop("remote_web")["url"])
        self.assertEqual(url.hostname, "127.0.0.1")
        secret = parse_qs(url.query)["token"][0]
        self.assertFalse(secret in json.dumps(reply))
        self.assertFalse(secret.encode() in proc.stderr)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", url.port), timeout=0.3).close()

    def test_missing_or_different_task_token_denied(self):
        port, token = self.endpoint()
        other = server.App()
        self.addCleanup(other.close)
        other_panel = TaskPanel(other)
        self.addCleanup(other_panel.close)
        other_url = urlsplit(other_panel.url())
        other_token = parse_qs(other_url.query)["token"][0]
        self.assertTrue(token != other_token)
        with patch.object(self.app, "handle", wraps=self.app.handle) as handle:
            for invalid in (None, "", "not-a-key", other_token):
                status, error = self.web(port, invalid, "remote_set_target_selection", device_ids=[])
                self.assertEqual(status, 401)
                self.assertFalse(token in json.dumps(error))
            handle.assert_not_called()
        self.assertEqual(self.web(other_url.port, token, "remote_list_devices")[0], 401)

    def test_dead_ssh_transport_is_retired_before_reconnect(self):
        device = self.app.devices.upsert({"id": "a", "name": "A", "kind": "ssh"})
        session = server.SSHSession("lost", device, self.app.credentials)
        session.connected = True
        session.client = Mock()
        session.client.get_transport.return_value.is_active.return_value = False
        self.app.sessions.sessions[session.id] = session
        status = self.api("remote_session_status", session_id="lost")["structuredContent"]
        self.assertFalse(status["connected"])
        self.assertTrue(status["transport_lost"])
        self.assertNotIn(session.id, self.app.sessions.sessions)

    def test_same_sessions_and_selection_in_browser_and_mcp(self):
        sessions = {}
        for key in ("alpha", "beta", "gamma", "offline"):
            device = self.app.devices.upsert({
                "id": key, "name": key, "kind": "ssh", "host": key + ".invalid",
            })
            if key == "offline":
                continue
            session = server.SSHSession("session-" + key, device, self.app.credentials)
            session.connected = True
            session.exec = Mock(return_value={"exit_code": 0, "stdout": key, "stderr": ""})
            sessions[key] = self.app.sessions.sessions[session.id] = session
        port, token = self.endpoint()
        checked = ["gamma", "offline", "beta"]
        status, reply = self.web(port, token, "remote_set_target_selection",
                                 device_ids=checked, active_device_id="alpha")
        self.assertEqual(status, 200)
        self.assertFalse(reply["result"].get("isError"))
        selection = self.api("remote_get_target_selection")["structuredContent"]["selection"]
        self.assertEqual(selection["active_device_id"], "alpha")
        self.assertEqual(selection["session_ids"], ["session-gamma", "session-beta"])
        self.assertEqual(selection["agent_scope"], "checked")
        self.assertEqual([item["device_id"] for item in selection["agent_targets"]], checked)
        self.assertEqual(selection["agent_session_ids"], ["session-gamma", "session-beta"])
        batch = self.api("remote_exec_batch", command="hostname")["structuredContent"]
        self.assertEqual([row["device_id"] for row in batch["results"]], checked)
        self.assertEqual([row["status"] for row in batch["results"]], ["ok", "not_connected", "ok"])
        sessions["alpha"].exec.assert_not_called()
        self.web(port, token, "remote_set_target_selection", device_ids=["offline"], active_device_id="alpha")
        offline = self.api("remote_list_devices")["structuredContent"]["target_selection"]
        self.assertEqual(offline["agent_scope"], "checked")
        self.assertEqual([item["device_id"] for item in offline["agent_targets"]], ["offline"])
        self.assertEqual(offline["agent_session_ids"], [])
        self.api("remote_set_target_selection", device_ids=[], active_device_id="alpha")
        status, reply = self.web(port, token, "remote_list_devices")
        self.assertEqual(status, 200)
        listed = reply["result"]["structuredContent"]
        self.assertEqual(listed["selected_device_ids"], [])
        self.assertEqual(listed["active_target"]["session_id"], "session-alpha")
        focused = listed["target_selection"]
        self.assertEqual(focused["agent_scope"], "focused")
        self.assertEqual(focused["agent_targets"], [listed["active_target"]])
        self.assertEqual(focused["agent_session_ids"], ["session-alpha"])
        self.assertFalse(token in json.dumps(reply))
        self.panel.close()
        # Closing the companion listener must not disconnect the task's SSH channels.
        self.assertIs(self.app.sessions.get("session-alpha"), sessions["alpha"])
