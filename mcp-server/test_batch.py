"""Regression tests for task-local target selection and multi-device execution."""

import os
import tempfile
import time
import unittest

import server


class _BatchSession(server.BaseSession):
    def __init__(self, session_id, device, calls, fail=False, delay=0.0):
        super().__init__(session_id, device)
        self.connected = True
        self.calls = calls
        self.fail = fail
        self.delay = delay

    def exec(self, command, timeout=60):
        if self.delay:
            time.sleep(self.delay)
        self.calls.append((self.device.id, command))
        if self.fail:
            raise server.RDAError(f"simulated failure for {self.device.id}")
        return {"stdout": f"ok:{self.device.id}", "stderr": "", "exit_code": 0, "cwd": self.cwd}


class BatchTargetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        os.environ["RDA_CONFIG_DIR"] = self.temp.name
        self.app = server.App()

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()
        os.environ.pop("RDA_CONFIG_DIR", None)

    def _device(self, device_id):
        return self.app.devices.upsert(
            {"id": device_id, "name": device_id, "kind": "ssh", "host": f"{device_id}.invalid"}
        )

    def test_selection_is_task_local_and_reflected_in_device_list(self):
        self._device("one")
        self._device("two")
        selected = self.app.dispatch_tool(
            "remote_set_target_selection",
            {"device_ids": ["two", "one"], "active_device_id": "one"},
        )
        self.assertEqual(selected["selection"]["device_ids"], ["two", "one"])
        self.assertEqual(selected["selection"]["active_device_id"], "one")
        self.assertEqual(selected["selection"]["active_target"]["device_id"], "one")
        self.assertFalse(selected["selection"]["persisted"])
        listed = self.app.dispatch_tool("remote_list_devices", {})
        rows = {row["id"]: row for row in listed["devices"]}
        self.assertTrue(rows["one"]["selected_for_agent"])
        self.assertTrue(rows["two"]["selected_for_agent"])
        self.assertEqual(listed["target_selection"]["device_ids"], ["two", "one"])
        self.assertEqual(listed["active_device_id"], "one")
        self.assertEqual(listed["active_target"]["device_id"], "one")
        # Focused tab and broadcast selection are independent; an existing but unselected profile
        # remains a valid active target for single-session commands.
        focused = self.app.dispatch_tool(
            "remote_set_target_selection", {"device_ids": ["two"], "active_device_id": "one"}
        )
        self.assertEqual(focused["selection"]["active_target"]["device_id"], "one")
        cleared = self.app.dispatch_tool("remote_set_target_selection", {"device_ids": []})
        self.assertEqual(cleared["selection"]["selected_count"], 0)
        self.assertEqual(cleared["selection"]["active_device_id"], "one")

    def test_closing_last_focused_tab_does_not_promote_checked_device(self):
        self._device("focused")
        self._device("checked")
        self.app.dispatch_tool("remote_set_target_selection", {
            "device_ids": ["checked"], "active_device_id": "focused",
        })
        self.app.dispatch_tool("remote_set_target_selection", {
            "device_ids": ["checked"], "active_device_id": "",
        })
        listed = self.app.dispatch_tool("remote_list_devices", {})
        self.assertIsNone(listed["active_target"])
        self.assertIsNone(listed["active_device_id"])
        self.assertEqual(listed["selected_device_ids"], ["checked"])

    def test_removing_active_device_clears_focus_without_retargeting(self):
        self._device("a")
        self._device("b")
        self.app.dispatch_tool("remote_set_target_selection", {
            "device_ids": ["a", "b"], "active_device_id": "a",
        })
        self.app.dispatch_tool("remote_remove_device", {"device_id": "a", "approved": True})
        listed = self.app.dispatch_tool("remote_list_devices", {})
        self.assertIsNone(listed["active_target"])
        self.assertEqual(listed["selected_device_ids"], ["b"])

    def test_batch_runs_selected_sessions_in_order_and_isolates_failure(self):
        devices = [self._device(name) for name in ("a", "b", "c")]
        calls = []
        sessions = [
            _BatchSession("session-a", devices[0], calls),
            _BatchSession("session-b", devices[1], calls, fail=True),
            _BatchSession("session-c", devices[2], calls, delay=0.03),
        ]
        self.app.sessions.sessions.update({session.id: session for session in sessions})
        self.app.dispatch_tool("remote_set_target_selection", {"device_ids": ["a", "b", "c"]})
        result = self.app.dispatch_tool("remote_exec_batch", {"command": "hostname"})
        self.assertEqual([row["device_id"] for row in result["results"]], ["a", "b", "c"])
        self.assertEqual([row["status"] for row in result["results"]], ["ok", "error", "ok"])
        self.assertEqual(result["results"][0]["stdout"], "ok:a")
        self.assertEqual(result["results"][0]["result"]["stdout"], "ok:a")
        self.assertEqual(result["summary"]["requested"], 3)
        self.assertEqual(result["summary"]["executed"], 3)
        self.assertEqual(len(calls), 3)

    def test_batch_requires_confirmation_for_all_risky_targets_without_running(self):
        devices = [self._device(name) for name in ("a", "b")]
        calls = []
        for index, device in enumerate(devices):
            session = _BatchSession(f"session-{index}", device, calls)
            self.app.sessions.sessions[session.id] = session
        self.app.dispatch_tool("remote_set_target_selection", {"device_ids": ["a", "b"]})
        result = self.app.dispatch_tool("remote_exec_batch", {"command": "rm -rf /tmp/cache"})
        self.assertTrue(result["needs_confirmation"])
        self.assertEqual([row["status"] for row in result["results"]], ["needs_confirmation", "needs_confirmation"])
        self.assertFalse(calls)

    def test_batch_reports_disconnected_selected_device_without_touching_siblings(self):
        device_a = self._device("a")
        device_b = self._device("b")
        calls = []
        session = _BatchSession("session-a", device_a, calls)
        self.app.sessions.sessions[session.id] = session
        self.app.dispatch_tool("remote_set_target_selection", {"device_ids": ["a", "b"]})
        result = self.app.dispatch_tool("remote_exec_batch", {"command": "uname -a"})
        by_id = {row["device_id"]: row for row in result["results"]}
        self.assertEqual(by_id["a"]["status"], "ok")
        self.assertEqual(by_id["b"]["status"], "not_connected")
        self.assertEqual(calls, [("a", "uname -a")])

    def test_batch_explicit_session_ids_override_empty_selection(self):
        device = self._device("a")
        calls = []
        session = _BatchSession("session-a", device, calls)
        self.app.sessions.sessions[session.id] = session
        result = self.app.dispatch_tool(
            "remote_exec_batch",
            {"session_ids": [session.id], "use_selection": False, "command": "id"},
        )
        self.assertEqual(result["results"][0]["session_id"], session.id)
        self.assertEqual(result["results"][0]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
