"""Regression tests for the multi-device execution boundary.

These tests intentionally exercise the server-side primitives that a multi-tab panel and a
multi-select command UI depend on.  They do not prescribe the browser-side state model, but they
do require every operation, privilege lease, panel capability, and proxy to remain bound to an
explicit session.
"""

import os
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import server


class _FakeSSHSession(server.BaseSession):
    def __init__(self, session_id, device, _credentials, _trust_on_first_use=False):
        super().__init__(session_id, device)

    def connect(self, **_kwargs):
        self.connected = True
        return self.status()


class _FakeSerialSession(server.BaseSession):
    def connect(self):
        self.connected = True
        return self.status()


class _FailOneSSHSession(_FakeSSHSession):
    failed_closed = False

    def connect(self, **_kwargs):
        if self.device.id == "ssh-bad":
            raise server.RDAError("simulated connection failure")
        return super().connect(**_kwargs)

    def close(self):
        if self.device.id == "ssh-bad":
            type(self).failed_closed = True
        super().close()


class MultiDeviceBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        os.environ["RDA_CONFIG_DIR"] = self.temp.name
        self.app = server.App()

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()
        os.environ.pop("RDA_CONFIG_DIR", None)

    def _add(self, device_id, kind="ssh"):
        raw = {
            "id": device_id,
            "name": device_id,
            "kind": kind,
            "host": f"{device_id}.invalid" if kind == "ssh" else "",
            "serial_port": f"/dev/{device_id}" if kind == "serial" else None,
        }
        return self.app.devices.upsert(raw)

    def test_distinct_devices_keep_parallel_ssh_and_serial_sessions(self):
        for device_id, kind in (("ssh-a", "ssh"), ("ssh-b", "ssh"), ("serial-a", "serial")):
            self._add(device_id, kind)

        with patch.object(server, "SSHSession", _FakeSSHSession), patch.object(server, "SerialSession", _FakeSerialSession):
            ssh_a = self.app.dispatch_tool("remote_connect", {"device_id": "ssh-a"})
            ssh_b = self.app.dispatch_tool("remote_connect", {"device_id": "ssh-b"})
            serial_a = self.app.dispatch_tool("remote_connect", {"device_id": "serial-a"})
            # Reconnecting an already connected profile must reuse that profile's session without
            # disturbing any sibling tab/session.
            ssh_a_again = self.app.dispatch_tool("remote_connect", {"device_id": "ssh-a"})

        self.assertEqual(ssh_a_again["session_id"], ssh_a["session_id"])
        self.assertEqual(len({ssh_a["session_id"], ssh_b["session_id"], serial_a["session_id"]}), 3)
        statuses = {row["device_id"]: row for row in self.app.sessions.list_status()}
        self.assertEqual(set(statuses), {"ssh-a", "ssh-b", "serial-a"})
        self.assertTrue(all(row["connected"] for row in statuses.values()))

        self.app.dispatch_tool("remote_disconnect", {"session_id": ssh_b["session_id"]})
        remaining = {row["device_id"] for row in self.app.sessions.list_status()}
        self.assertEqual(remaining, {"ssh-a", "serial-a"})

    def test_failed_new_connection_does_not_tear_down_connected_sibling(self):
        self._add("ssh-good")
        self._add("ssh-bad")
        _FailOneSSHSession.failed_closed = False

        with patch.object(server, "SSHSession", _FailOneSSHSession):
            good = self.app.dispatch_tool("remote_connect", {"device_id": "ssh-good"})
            with self.assertRaisesRegex(server.RDAError, "simulated connection failure"):
                self.app.dispatch_tool("remote_connect", {"device_id": "ssh-bad"})

        self.assertTrue(_FailOneSSHSession.failed_closed)
        self.assertEqual(self.app.sessions.get(good["session_id"]).device.id, "ssh-good")
        self.assertEqual({row["device_id"] for row in self.app.sessions.list_status()}, {"ssh-good"})

    def test_remote_exec_routes_by_session_id_and_keeps_errors_isolated(self):
        device_a = self._add("route-a")
        device_b = self._add("route-b")
        session_a = server.SSHSession("route-session-a", device_a, self.app.credentials)
        session_b = server.SSHSession("route-session-b", device_b, self.app.credentials)
        session_a.connected = session_b.connected = True
        calls = []

        def exec_a(command, *_args, **_kwargs):
            calls.append(("route-a", command))
            return {"stdout": "a-ok", "stderr": "", "exit_code": 0, "cwd": "~"}

        def exec_b(command, *_args, **_kwargs):
            calls.append(("route-b", command))
            raise server.RDAError("route-b command failed")

        session_a.exec = exec_a
        session_b.exec = exec_b
        self.app.sessions.sessions.update({session_a.id: session_a, session_b.id: session_b})

        result = self.app.dispatch_tool("remote_exec", {"session_id": session_a.id, "command": "hostname"})
        self.assertEqual(result["stdout"], "a-ok")
        with self.assertRaisesRegex(server.RDAError, "route-b command failed"):
            self.app.dispatch_tool("remote_exec", {"session_id": session_b.id, "command": "hostname"})

        self.assertEqual([device for device, _command in calls], ["route-a", "route-b"])
        self.assertTrue(self.app.sessions.get(session_a.id).connected)
        self.assertTrue(self.app.sessions.get(session_b.id).connected)

    def test_admin_lease_and_panel_keyboard_capability_are_session_scoped(self):
        device_a = self._add("secure-a")
        device_b = self._add("secure-b")
        session_a = server.SSHSession("secure-session-a", device_a, self.app.credentials)
        session_b = server.SSHSession("secure-session-b", device_b, self.app.credentials)
        session_a.connected = session_b.connected = True
        session_a.client = session_b.client = object()
        session_a._exec_with_input = lambda *_args, **_kwargs: {"stdout": "", "stderr": "", "exit_code": 0, "cwd": "~"}
        session_a.open_shell = lambda *_args, **_kwargs: {"session_id": session_a.id, "shell_open": True}
        session_b.open_shell = lambda *_args, **_kwargs: {"session_id": session_b.id, "shell_open": True}
        session_a.shell_write = lambda data="", *_args, **_kwargs: len(data)
        session_b.shell_write = lambda data="", *_args, **_kwargs: len(data)
        self.app.sessions.sessions.update({session_a.id: session_a, session_b.id: session_b})

        elevated = self.app.dispatch_tool(
            "remote_elevate",
            {"session_id": session_a.id, "password": "unit-test-only", "remember_seconds": 60},
        )
        self.assertTrue(elevated["admin_active"])
        self.assertFalse(session_b.status()["admin_active"])
        blocked = self.app.dispatch_tool(
            "remote_exec",
            {"session_id": session_b.id, "command": "id", "as_admin": True},
        )
        self.assertTrue(blocked["needs_privilege"])
        self.assertEqual(blocked["session_id"], session_b.id)

        token_a = self.app.dispatch_tool("remote_open_shell", {"session_id": session_a.id})["panel_token"]
        token_b = self.app.dispatch_tool("remote_open_shell", {"session_id": session_b.id})["panel_token"]
        self.assertNotEqual(token_a, token_b)
        with self.assertRaisesRegex(server.RDAError, "current panel capability"):
            self.app.dispatch_tool(
                "remote_shell_write",
                {"session_id": session_b.id, "data": "x", "interactive": True, "panel_token": token_a},
            )
        allowed = self.app.dispatch_tool(
            "remote_shell_write",
            {"session_id": session_b.id, "data": "x", "interactive": True, "panel_token": token_b},
        )
        self.assertEqual(allowed["bytes_written"], 1)

    def test_proxy_listener_is_owned_by_one_session_only(self):
        device_a = self._add("proxy-a")
        device_b = self._add("proxy-b")
        session_a = server.SSHSession("proxy-session-a", device_a, self.app.credentials)
        session_b = server.SSHSession("proxy-session-b", device_b, self.app.credentials)
        session_a.connected = session_b.connected = True
        self.app.sessions.sessions.update({session_a.id: session_a, session_b.id: session_b})

        proxy_a = self.app.dispatch_tool(
            "remote_proxy_start",
            {"session_id": session_a.id, "device_id": device_a.id, "listen_host": "127.0.0.1", "listen_port": 0},
        )
        proxy_b = self.app.dispatch_tool(
            "remote_proxy_start",
            {"session_id": session_b.id, "device_id": device_b.id, "listen_host": "127.0.0.1", "listen_port": 0},
        )
        self.assertNotEqual(proxy_a["proxy_id"], proxy_b["proxy_id"])
        with self.assertRaisesRegex(server.RDAError, "does not belong"):
            self.app.dispatch_tool(
                "remote_proxy_status",
                {"session_id": session_a.id, "device_id": device_b.id, "proxy_id": proxy_a["proxy_id"]},
            )

        self.app.dispatch_tool("remote_disconnect", {"session_id": session_a.id})
        self.assertFalse(self.app.proxies.status(session_a.id)["active"])
        self.assertTrue(self.app.proxies.status(session_b.id, proxy_b["proxy_id"])["active"])

    def test_batch_selection_is_ordered_parallel_and_error_isolated(self):
        devices = [self._add(f"batch-{name}") for name in ("b", "a", "c", "offline")]
        sessions = {}
        active = 0
        max_active = 0
        active_lock = threading.Lock()

        for device in devices[:3]:
            session = server.SSHSession(f"{device.id}-session", device, self.app.credentials)
            session.connected = True

            def run(command, *_args, _device=device, **_kwargs):
                nonlocal active, max_active
                with active_lock:
                    active += 1
                    max_active = max(max_active, active)
                try:
                    # A short overlap makes the max_parallel contract observable without tying
                    # the test to a particular thread scheduling order.
                    time.sleep(0.08)
                    if _device.id == "batch-b":
                        raise server.RDAError("batch-b is unavailable")
                    return {"stdout": f"{_device.id}:{command}", "stderr": "", "exit_code": 0, "cwd": "~"}
                finally:
                    with active_lock:
                        active -= 1

            session.exec = run
            sessions[device.id] = session
        self.app.sessions.sessions.update({session.id: session for session in sessions.values()})

        selection = self.app.dispatch_tool(
            "remote_set_target_selection",
            {"device_ids": ["batch-b", "batch-a", "batch-c", "batch-offline"]},
        )
        self.assertEqual(selection["selection"]["device_ids"], ["batch-b", "batch-a", "batch-c", "batch-offline"])

        result = self.app.dispatch_tool(
            "remote_exec_batch",
            {"command": "uname -a", "max_parallel": 3},
        )
        self.assertEqual([row["device_id"] for row in result["results"]], ["batch-b", "batch-a", "batch-c", "batch-offline"])
        self.assertEqual([row["status"] for row in result["results"]], ["error", "ok", "ok", "not_connected"])
        self.assertGreaterEqual(max_active, 2)
        self.assertEqual(result["summary"]["requested"], 4)
        self.assertEqual(result["summary"]["error"], 1)
        self.assertEqual(result["summary"]["not_connected"], 1)
        self.assertEqual(result["summary"]["ok"], 2)

    def test_batch_high_risk_preflight_does_not_execute_any_target(self):
        device_a = self._add("risk-a")
        device_b = self._add("risk-b")
        calls = []
        for device in (device_a, device_b):
            session = server.SSHSession(f"{device.id}-session", device, self.app.credentials)
            session.connected = True
            session.exec = lambda command, *_args, _device=device, **_kwargs: (calls.append(_device.id) or {"stdout": "", "stderr": "", "exit_code": 0, "cwd": "~"})
            self.app.sessions.sessions[session.id] = session

        result = self.app.dispatch_tool(
            "remote_exec_batch",
            {"device_ids": [device_a.id, device_b.id], "command": "rm -rf /tmp/rda-test"},
        )
        self.assertTrue(result["needs_confirmation"])
        self.assertEqual([row["status"] for row in result["results"]], ["needs_confirmation", "needs_confirmation"])
        self.assertEqual(calls, [])

    def test_target_selection_replacement_is_atomic_and_device_delete_prunes_it(self):
        first = self._add("selection-first")
        second = self._add("selection-second")
        self.app.dispatch_tool("remote_set_target_selection", {"device_ids": [first.id]})
        with self.assertRaisesRegex(server.RDAError, "unknown device"):
            self.app.dispatch_tool("remote_set_target_selection", {"device_ids": [second.id, "does-not-exist"]})
        current = self.app.dispatch_tool("remote_get_target_selection", {})["selection"]
        self.assertEqual(current["device_ids"], [first.id])
        self.app.dispatch_tool("remote_remove_device", {"device_id": first.id, "approved": True, "delete_credentials": False})
        self.assertEqual(self.app.dispatch_tool("remote_get_target_selection", {})["selection"]["device_ids"], [])

    def test_jsonrpc_lists_selection_and_batch_tool_without_leaking_capabilities(self):
        device = self._add("rpc-target")
        session = server.SSHSession("rpc-target-session", device, self.app.credentials)
        session.connected = True
        session.exec = lambda *_args, **_kwargs: {"stdout": "rpc-ok", "stderr": "", "exit_code": 0, "cwd": "~"}
        self.app.sessions.sessions[session.id] = session
        self.app.dispatch_tool("remote_set_target_selection", {"device_ids": [device.id]})

        listed = self.app.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "remote_list_devices", "arguments": {}}})
        listed_data = listed["result"]["structuredContent"]
        self.assertEqual(listed_data["target_selection"]["device_ids"], [device.id])
        names = {item["name"] for item in self.app.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})["result"]["tools"]}
        self.assertIn("remote_set_target_selection", names)
        self.assertIn("remote_exec_batch", names)

        batch = self.app.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "remote_exec_batch", "arguments": {"command": "hostname"}}})
        batch_data = batch["result"]["structuredContent"]
        self.assertEqual(batch_data["results"][0]["result"]["stdout"], "rpc-ok")
        self.assertNotIn(session.panel_input_token, json.dumps(batch_data))


if __name__ == "__main__":
    unittest.main()
