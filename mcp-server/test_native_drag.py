"""Verify the SSH-to-Shell copy path without moving the user's mouse."""
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import server
import test_transfer_channel as ssh
import test_shell_target as shell
import windows_drag as win


class PanelDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.dict(os.environ, RDA_CONFIG_DIR=tmp.name):
            app = self.app = server.App()
        self.addCleanup(app.close)
        self.session = server.SSHSession("tab-A", server.Device(id="board", name="board", kind="ssh"), app.credentials)
        self.session.client, self.session.sftp = Mock(), Mock()
        self.session.connected = True
        app.sessions.sessions[self.session.id] = self.session
        self.auth = dict(session_id=self.session.id, panel_token=self.session.panel_input_token)

    def test_drop_requires_same_session_and_panel(self):
        for tool in ("remote_drop_upload", "remote_drag_out", "remote_save_desktop"):
            for bad in ({"session_id": "tab-B"}, {"panel_token": "another-tab"}):
                with self.assertRaises(server.RDAError):
                    self.app.dispatch_tool(tool, {**self.auth, **bad})
        self.assertIsNone(self.session.transfer)
        self.session.client.open_sftp.assert_not_called()
        self.assertIs(self.session.status()["native_file_drag"], os.name == "nt")

    @unittest.skipUnless(os.name == "nt", "Windows OLE")
    def test_drag_frozen_and_cancellable(self):
        args = dict(self.auth, kind="directory", remote_path="/home/sample")
        with patch.object(win.WindowsDragJob, "start"):
            result = self.app.dispatch_tool("remote_drag_out", args)
            self.assertEqual(result["phase"], "dragging")
            self.assertNotIn("panel_token", result)
            self.assertEqual(self.session.transfer.remote, "/home/sample")
            with self.assertRaises(server.RDAError):
                self.app.dispatch_tool("remote_drag_out", args)
            self.app.dispatch_tool("remote_transfer_cancel", dict(self.auth, job_id=result["job_id"]))
            self.session.transfer.run()
            self.assertEqual(self.session.transfer.status, "cancelled")
        self.session.client.open_sftp.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows OLE")
class NativeBridgeTests(unittest.TestCase):
    def test_escape_and_cancel_before_release(self):
        obj = win.make_data_object(Mock())
        cancel = threading.Event()
        source = win._DropSource(obj, cancel)
        with patch.object(win, "key_state", return_value=0), patch.object(win, "_held", return_value=True):
            self.assertEqual(source._continue(False, 1), 0)
            self.assertEqual(source._continue(True, 1), win.DRAGDROP_S_CANCEL)
            cancel.set()
            self.assertEqual(source._continue(False, 0), win.DRAGDROP_S_CANCEL)
        self.assertFalse(obj.dropping)
        obj.prepare.assert_not_called()

    def test_late_request_never_fakes_a_mouse_press(self):
        job = win.WindowsDragJob(Mock(), "file", "/work/test")
        with patch.object(win, "_held", return_value=False):
            job.run()
        self.assertEqual(job.status, "cancelled")
        self.assertEqual(job.snapshot()["reason"], "released")
        job.client.open_sftp.assert_not_called()

    def test_system_cancel_offers_retry_without_guessing_destination(self):
        with patch.object(win, "_held", return_value=True), \
             patch.object(win, "do_drag_drop", return_value=win.DRAGDROP_S_CANCEL):
            self.assertEqual(win._drag(self.fail, threading.Event()), ("rejected", None))

    def test_shell_rejects_drop_over_known_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            job = win.WindowsDragJob(Mock(), "directory", "/work/test")
            with patch.object(win, "_drag", return_value=("rejected", (-555, 88))), \
                 patch.object(win, "resolve_destination", return_value=Path(folder)) as resolve, \
                 patch.object(job, "_download") as download:
                job.run()
            resolve.assert_called_once_with(-555, 88)
            download.assert_called_once_with(job.client.open_sftp.return_value, Path(folder))
            self.assertEqual(job.status, "completed")
            self.assertTrue(job.snapshot()["saved"])

    def test_uncertain_or_cancelled_drop_never_chooses_desktop(self):
        for result in (("cancelled", None), ("released", None), ("rejected", None), ("rejected", (3, 4))):
            job = win.WindowsDragJob(Mock(), "file", "/work/test")
            with patch.object(win, "_drag", return_value=result), \
                 patch.object(win, "resolve_destination", return_value=None) as resolve:
                job.run()
            self.assertEqual(resolve.call_count, int(result[1] is not None))
            job.client.open_sftp.assert_not_called()
            self.assertEqual(job.status, "cancelled")

    def test_desktop_action_keeps_existing_files(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "sample.txt"
            target.write_bytes(b"before")
            job = win.DesktopDownload(Mock(), "file", "/work/sample.txt")
            job.client.open_sftp.return_value.lstat.return_value.st_mode = 0o100644
            with patch("shell_destination.desktop_directory", return_value=Path(folder)):
                job.run()
            self.assertEqual(job.status, "failed")
            self.assertIn("未覆盖", job.error)
            self.assertEqual(target.read_bytes(), b"before")

    def test_quick_release_allows_target_to_enter_before_drop(self):
        data = win.make_data_object(Mock())
        source = win._DropSource(data, threading.Event())
        with patch.object(win, "key_state", return_value=0), patch.object(win, "_held", return_value=False):
            self.assertEqual(source._continue(False, 0), 0)
            self.assertFalse(data.dropping)
            self.assertEqual(source._continue(False, 0), win.DRAGDROP_S_DROP)
            self.assertTrue(data.dropping)
        data.prepare.assert_not_called()

    @unittest.skipUnless(shutil.which("tar"), "Requires local tar")
    def test_rejected_shell_drop_streams_once_to_verified_folder(self):
        peer = ssh.EncryptedChannelTest()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        path = "/work/files/test project"
        source = peer.path(path)
        (source / "中文" / "空目录").mkdir(parents=True)
        (source / "中文" / "测试.bin").write_bytes(bytes(range(256)) * 4096)
        (source / "zero").touch()
        target = peer.local / "out"
        target.mkdir()
        job = win.WindowsDragJob(peer.ssh, "directory", path)
        def reject(data, src, allowed, effect):
            query = shell.method(src, 3, W.BOOL, W.DWORD)
            self.assertEqual(query(src, False, 1), 0)
            with patch.object(win, "_held", return_value=False):
                self.assertEqual(query(src, False, 0), win.DRAGDROP_S_DROP)
            return win.DRAGDROP_S_DROP

        with patch.object(win, "do_drag_drop", reject), \
             patch.object(win, "key_state", return_value=0), \
             patch.object(win, "_held", return_value=True), \
             patch.object(win, "_release_point", return_value=(-123, 200)), \
             patch.object(win, "resolve_destination", return_value=target) as resolve:
            peer.stream(job, target)
        resolve.assert_called_once_with(-123, 200)
        self.assertEqual(job.status, "completed", job.error)
        self.assertTrue(job.snapshot()["saved"])
        self.assertEqual(shell.inventory(target / source.name), shell.inventory(source))
        self.assertEqual(job.files_transferred, 2)

    @unittest.skipUnless(shutil.which("tar"), "Requires local tar")
    def test_ssh_folder_into_real_windows_drop_target(self):
        peer = ssh.EncryptedChannelTest()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        source = peer.path("/work/files/test project")
        (source / "中文" / "empty").mkdir(parents=True)
        (source / "中文" / "payload.bin").write_bytes(bytes(range(256)) * 8192)
        (source / "zero").touch()
        target = peer.local / "out"
        target.mkdir()
        seen = []

        def route_drop(data, source, allowed, effect):
            # Substitute the physical pointer loop only. Exercise both COM
            # interfaces, the encrypted channel and a real Shell folder target.
            dest = shell.shell_drop_target(target)
            try:
                enter = shell.method(dest, 3, win.P, W.DWORD, W.POINT, W.LPDWORD)
                drop = shell.method(dest, 6, win.P, W.DWORD, W.POINT, W.LPDWORD)
                query = shell.method(source, 3, W.BOOL, W.DWORD)
                self.assertEqual(allowed, win.COPY)
                self.assertEqual(query(source, False, 1), 0)
                C.cast(effect, W.LPDWORD)[0] = allowed
                self.assertEqual(enter(dest, data, 1, W.POINT(), effect), 0)
                self.assertEqual(job.phase, "dragging")
                with patch.object(win, "_held", return_value=False):
                    self.assertEqual(query(source, False, 0), win.DRAGDROP_S_DROP)
                self.assertEqual(drop(dest, data, 0, W.POINT(), effect), 0)
                self.assertEqual(job.phase, "copying")
                return win.DRAGDROP_S_DROP
            finally:
                shell.release(dest)

        job = win.WindowsDragJob(peer.ssh, "directory", "/work/files/test project")
        prepare = job._prepare

        def track(path):
            seen.append(path)
            return prepare(path)

        with patch.object(job, "_prepare", track), patch.object(win, "_held", return_value=True), \
             patch.object(win, "key_state", return_value=0), patch.object(win, "do_drag_drop", route_drop):
            peer.stream(job, target)
        self.assertEqual(len(seen), 1)
        self.assertFalse(Path(seen[0]).exists())
        self.assertEqual(shell.inventory(target / source.name), shell.inventory(source))
        self.assertEqual(job.files_transferred, 2)


if __name__ == "__main__":
    unittest.main()
