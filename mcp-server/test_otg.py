"""USB/ADB integration tests. All discovery and transport processes are simulated."""

import io
import os
import queue
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import server
import usb_otg


LIST = """List of devices attached
board_A device usb:1-3 product:demo model:Dev_Board transport_id:41
board_B device usb:1-2 model:Other
"""


class ShortWriter(io.BytesIO):
    def write(self, data):
        # Unbuffered ADB pipes may report short writes.
        return super().write(data[:2])


class FakeShell:
    def __init__(self):
        self.stdin = ShortWriter()
        self.stdout = self
        self.chunks = queue.Queue()
        self.exited = False
        self.closed = False

    def read(self, size):
        return self.chunks.get(timeout=5)

    def poll(self):
        return 0 if self.exited else None

    def terminate(self):
        self.exited = True
        self.chunks.put(b"")

    def wait(self, timeout=None):
        return 0

    def close(self):
        self.closed = True


class UsbOtgTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for guard in (
            patch.dict(os.environ, RDA_CONFIG_DIR=temp.name),
            patch.object(usb_otg, "find_adb", return_value="adb"),
            patch.object(usb_otg.shutil, "which", return_value="rkdeveloptool"),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        run = patch.object(usb_otg.subprocess, "run", side_effect=self.run_command)
        self.run_mock = run.start()
        self.addCleanup(run.stop)
        shell = patch.object(usb_otg.subprocess, "Popen", side_effect=self.launch_shell)
        self.popen = shell.start()
        self.addCleanup(shell.stop)
        self.shells = []
        self.listing = LIST
        self.app = server.App()
        self.addCleanup(self.app.close)
        self.call = self.app.dispatch_tool

    def run_command(self, argv, **options):
        if argv == ["adb", "devices", "-l"]:
            return subprocess.CompletedProcess(argv, 0, self.listing, "")
        if argv == ["rkdeveloptool", "ld"]:
            return subprocess.CompletedProcess(argv, 0, "DevNo=1 Loader\nDevNo=2 Maskrom\nignored", "")
        self.assertEqual(argv[3:6], ["shell", "-T", "-n"])
        return subprocess.CompletedProcess(argv, 0, argv[2], "")

    def launch_shell(self, argv, **options):
        shell = FakeShell()
        self.shells.append(shell)
        return shell

    def connect(self, serial="board_A"):
        device = {"id": serial, "kind": "adb", "adb_serial": serial}
        self.call("remote_upsert_device", {"device": device})
        return self.call("remote_connect", {"device_id": serial})["session_id"]

    def test_discovery_only_lists_usb_and_boot_modes_without_opening_shells(self):
        self.listing += """emulator-5554 device transport_id:5
host.example:5555 device transport_id:6
board._adb-tls-connect._tcp device transport_id:7
board_C unauthorized usb:1-1
board_D offline
board_E no permissions (check udev rules)
"""
        result = self.call("remote_list_usb_devices", {})
        self.assertEqual([(d["serial"], d["state"]) for d in result["devices"]], [
            ("board_A", "device"), ("board_B", "device"), ("board_C", "unauthorized"),
            ("board_D", "offline"), ("board_E", "no permissions"),
        ])
        self.assertEqual(result["devices"][0]["model"], "Dev_Board")
        self.assertEqual(result["rockchip"], ["DevNo=1 Loader", "DevNo=2 Maskrom"])
        self.assertEqual([c.args[0] for c in self.run_mock.call_args_list],
                         [["adb", "devices", "-l"], ["rkdeveloptool", "ld"]])
        self.popen.assert_not_called()
        self.assertFalse(self.app.devices.all())

    def test_detection_reports_missing_tools_and_timeouts(self):
        with patch.object(usb_otg, "find_adb", return_value=None), patch.object(usb_otg.shutil, "which", return_value=None):
            result = self.call("remote_list_usb_devices", {})
        self.assertEqual(result["devices"], [])
        self.assertEqual(len(result["notes"]), 2)
        self.run_mock.assert_not_called()
        self.run_mock.side_effect = subprocess.TimeoutExpired("query", 8)
        self.assertEqual(len(self.call("remote_list_usb_devices", {})["notes"]), 2)

    def test_invalid_serial_rejected_before_discovery(self):
        for serial in ("", "board A", "-d", "board:5555", "A" * 161):
            with self.subTest(serial=serial), self.assertRaises(server.RDAError):
                self.connect(serial)
        self.run_mock.assert_not_called()

    def test_missing_ambiguous_or_unauthorized_device_never_opens_shell(self):
        for status in ("unauthorized", "offline", "no permissions", "recovery", "sideload"):
            self.listing = "board_A " + status
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, status):
                self.connect()
        for listing in ("board_B device", LIST + "board_A device transport_id:88"):
            self.listing = listing
            with self.assertRaises(RuntimeError):
                self.connect()
        self.popen.assert_not_called()
        self.assertEqual(self.app.sessions.list_status(), [])

    def test_selected_batch_keeps_order_and_binds_commands_to_each_board(self):
        first = self.connect()
        second = self.connect("board_B")
        self.assertNotEqual(first, second)
        self.assertEqual(self.call("remote_connect", {"device_id": "board_A"})["session_id"], first)
        self.assertEqual([c.args[0] for c in self.popen.call_args_list], [
            ["adb", "-t", "41", "shell", "-tt", "-e", "none"],
            ["adb", "-s", "board_B", "shell", "-tt", "-e", "none"],
        ])
        self.call("remote_set_target_selection", {"device_ids": ["board_B", "board_A"]})
        result = self.call("remote_exec_batch", {"command": "pwd", "use_selection": True})
        self.assertEqual([(r["adb_serial"], r["stdout"]) for r in result["results"]],
                         [("board_B", "board_B"), ("board_A", "41")])
        self.call("remote_disconnect", {"session_id": second})
        self.assertTrue(self.shells[1].stdin.closed and self.shells[1].closed)
        self.assertFalse(self.shells[0].exited)
        self.assertEqual(self.call("remote_exec", {"session_id": first, "command": "pwd"})["transport"], "adb")

    def test_stream_decodes_split_unicode_and_writes_keys_only_with_panel_token(self):
        sid = self.connect()
        shell = self.shells[0]
        token = self.call("remote_open_shell", {"session_id": sid})["panel_token"]
        with self.assertRaises(server.RDAError):
            self.call("remote_shell_write", {"session_id": sid, "interactive": True, "data": "X"})
        context = {"session_id": sid, "interactive": True, "panel_token": token}
        self.call("remote_shell_write", {**context, "data": "目录", "append_newline": True})
        self.call("remote_shell_write", {**context, "key": "left"})
        self.assertEqual(shell.stdin.getvalue(), "目录\n\x1b[D".encode())
        shell.chunks.put("好!".encode())
        args = {"session_id": sid, "max_bytes": 2, "wait_ms": 1000}
        self.assertEqual(self.call("remote_shell_read", args)["output"], "")
        self.assertEqual(self.call("remote_shell_read", args)["output"], "好!")
        self.assertEqual(self.call("remote_shell_read", {**args, "low_latency": True})["output"], "")

    def test_eof_drains_output_and_rejects_commands_after_disconnect(self):
        sid = self.connect()
        self.shells[0].chunks.put(b"last")
        self.shells[0].terminate()
        self.assertEqual(self.call("remote_shell_read", {"session_id": sid, "wait_ms": 1000})["output"], "last")
        with self.assertRaises((server.RDAError, RuntimeError)):
            self.call("remote_shell_read", {"session_id": sid, "wait_ms": 1000})
        with self.assertRaises((server.RDAError, RuntimeError)):
            self.call("remote_exec", {"session_id": sid, "command": "pwd"})
        self.assertNotEqual(self.call("remote_connect", {"device_id": "board_A"})["session_id"], sid)

    def test_adb_cannot_use_ssh_privilege_or_serial_bootstrap(self):
        sid = self.connect()
        self.run_mock.reset_mock()
        for name, args in (
            ("remote_elevate", {}),
            ("remote_exec", {"command": "pwd", "as_admin": True}),
            ("remote_bootstrap_ssh", {}),
            ("remote_list_files", {}),
        ):
            with self.subTest(name=name), self.assertRaises(server.RDAError):
                self.call(name, {"session_id": sid, **args})
        self.run_mock.assert_not_called()
        self.call("remote_shell_close", {"session_id": sid})
        self.assertTrue(self.shells[0].exited)
        self.assertFalse(self.app.sessions.list_status())


if __name__ == "__main__":
    unittest.main()
