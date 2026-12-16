"""Shell drop routing with mocked native windows, no user desktop access."""
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath
import threading
import unittest
from unittest.mock import Mock, patch

import shell_destination as dest


class DestinationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.names = {1: "SysListView32", 2: "SHELLDLL_DefView", 3: "WorkerW"}
        for name, impl in {
            "_window_at": lambda point: 1,
            "_ancestor": lambda hwnd, which: 3 if which == 2 else hwnd + 1,
            "_class": self.names.get, "_pid": lambda hwnd: 123,
            "_visible": lambda hwnd: True, "_shell_window": lambda: 3,
            "_drive": lambda path: 3,
        }.items():
            stack.enter_context(patch.object(dest, name, impl, create=True))
        self.point = dest.W.POINT(9, 17)

    def test_desktop_requires_native_list_and_shell_owner(self):
        self.assertEqual(dest._hit(self.point), (True, 2, 1))
        with patch.object(dest, "_pid", lambda hwnd: hwnd):
            self.assertIsNone(dest._hit(self.point))
        self.names[3] = "Shell_TrayWnd"
        self.assertIsNone(dest._hit(self.point))
        self.names[3] = "Progman"
        self.names[1] = "DirectUIHWND"
        self.assertIsNone(dest._hit(self.point))

    def test_explorer_requires_visible_file_view(self):
        self.names.update({1: "DirectUIHWND", 3: "CabinetWClass"})
        self.assertEqual(dest._hit(self.point), (False, 2, 1))
        with patch.object(dest, "_visible", lambda hwnd: hwnd != 2):
            self.assertIsNone(dest._hit(self.point))
        self.names[2] = "Address Band Root"
        self.assertIsNone(dest._hit(self.point))

    def test_unknown_icon_or_changed_view_is_rejected(self):
        hit = dest._hit(self.point)
        with patch.object(dest, "_desktop", return_value=Path("test")) as desktop, \
             patch.object(dest, "_background", return_value=False) as background, \
             patch.object(dest, "_local", return_value=True):
            self.assertIsNone(dest._resolve(self.point, hit))
            desktop.assert_not_called()
            background.return_value = True
            self.assertEqual(dest._resolve(self.point, hit), Path("test"))
            with patch.object(dest, "_hit", side_effect=[hit, None]):
                self.assertIsNone(dest._resolve(self.point, hit))

    def test_explorer_binds_to_exact_view_no_desktop_fallback(self):
        self.names[3] = "CabinetWClass"
        hit = dest._hit(self.point)
        with patch.object(dest, "_explorer", return_value=None) as explorer, \
             patch.object(dest, "_background", return_value=True), \
             patch.object(dest, "_desktop") as desktop:
            self.assertIsNone(dest._resolve(self.point, hit))
            explorer.assert_called_once_with(2)
            desktop.assert_not_called()

    def test_nonlocal_and_redirected_paths_rejected(self):
        self.assertFalse(dest._local(PureWindowsPath("relative")))
        self.assertFalse(dest._local(PureWindowsPath("//server/share/test")))
        with patch.object(dest, "_drive", return_value=4):
            self.assertFalse(dest._local(PureWindowsPath("Z:/mounted")))
        path = Mock(drive="C:", anchor="C:/")
        path.resolve.return_value = "somewhere else"
        self.assertFalse(dest._local(path))
        path.resolve.return_value = path
        path.is_dir.return_value = True
        self.assertTrue(dest._local(path))

    def test_timeout_and_concurrency_guard(self):
        unblock = threading.Event()
        gate = threading.Lock()
        with patch.object(dest.sys, "platform", "win32"), \
             patch.object(dest, "_TIMEOUT", 0.05), \
             patch.object(dest, "_busy", gate), \
             patch.object(dest, "_ole", None, create=True), \
             patch.object(dest, "_api", return_value=lambda *args: 0), \
             patch.object(dest, "_resolve", side_effect=lambda *args: unblock.wait(2)) as resolve:
            try:
                self.assertIsNone(dest.resolve_destination(1, 2))
                self.assertIsNone(dest.resolve_destination(1, 2))
                resolve.assert_called_once()
            finally:
                unblock.set()
                self.assertTrue(gate.acquire(timeout=2))
                gate.release()

    def test_desktop_worker_com_lifetime(self):
        init, finish = Mock(return_value=1), Mock()
        with patch.object(dest, "_ole", None, create=True), \
             patch.object(dest, "_api", side_effect=[init, finish, init]), \
             patch.object(dest, "_desktop", side_effect=OSError("unavailable")) as lookup:
            with self.assertRaisesRegex(OSError, "unavailable"):
                dest.desktop_directory()
            init.assert_called_once_with(None, 2)
            init.return_value = -1
            with self.assertRaises(OSError):
                dest.desktop_directory()
            lookup.assert_called_once()
            finish.assert_called_once()


if __name__ == "__main__":
    unittest.main()
