import io
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import server
from ssh_transfer import BLOCK, TransferJob


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.client = MagicMock()
        self.sftp = self.client.open_sftp.return_value
        self.sftp.lstat.return_value.st_mode = stat.S_IFDIR
        self.job = TransferJob(self.client, "download", "directory", "/tmp/project")

    def test_nested_round_trip_and_empty_files(self):
        source = self.root / "project"
        (source / "空 目录").mkdir(parents=True)
        (source / "a").touch()
        data = b"test" * (BLOCK * 3 + 5)
        (source / "中文.txt").write_bytes(data)
        archive = io.BytesIO()
        upload = TransferJob(None, "upload", "directory", "/tmp")
        upload.pack(source, archive)
        self.assertEqual(upload.files_transferred, 2)
        self.assertEqual(upload.bytes_transferred, len(data))
        archive.seek(0)
        location = self.root / "download"
        location.mkdir()
        self.job.unpack(archive, location, source.name)
        self.assertEqual(self.job.files_transferred, 2)
        self.assertEqual(self.job.bytes_transferred, len(data))
        self.assertTrue((location / source.name / "空 目录").is_dir())
        self.assertEqual((location / source.name / "中文.txt").read_bytes(), data)

    @unittest.skipUnless(shutil.which("tar"), "local tar not installed")
    def test_compatible_with_system_tar(self):
        source = self.root / "project"
        source.mkdir()
        (source / "-a b").write_bytes(b"payload")
        archive = subprocess.check_output(["tar", "-cf", "-", "./project"], cwd=self.root)
        destination = self.root / "download"
        destination.mkdir()
        self.job.unpack(io.BytesIO(archive), destination, source.name)
        self.assertEqual((destination / source.name / "-a b").read_bytes(), b"payload")
        archive = io.BytesIO()
        self.job.pack(source, archive)
        data = subprocess.check_output(["tar", "-xOf", "-", "project/-a b"], input=archive.getvalue())
        self.assertEqual(data, b"payload")

    def test_file_larger_than_legacy_base64_limit_writes_bounded_chunks(self):
        source = self.root / "image.bin"
        size = server.MAX_TRANSFER + BLOCK + 1
        with source.open("wb") as file:
            file.truncate(size)

        class Sink:
            total = 0
            largest = 0

            def write(self, data):
                self.total += len(data)
                self.largest = max(self.largest, len(data))
                return len(data)

        sink = Sink()
        upload = TransferJob(None, "upload", "file", "/tmp")
        upload.pack(source, sink)
        self.assertGreater(sink.total, size)
        self.assertLessEqual(sink.largest, BLOCK)
        self.assertEqual(upload.bytes_transferred, size)

    def test_destination_not_overwritten(self):
        (self.root / "project").mkdir()
        with patch.object(self.job, "choose", return_value=str(self.root)):
            self.job.run()
        self.assertEqual(self.job.status, "failed")
        self.assertIn("未覆盖", self.job.error)
        job = TransferJob(self.client, "upload", "directory", "/tmp")
        with patch.object(job, "choose", return_value=str(self.root / "project")):
            job.run()
        self.assertEqual(job.status, "failed")
        self.assertIn("未覆盖", job.error)
        self.sftp.mkdir.assert_not_called()
        self.client.get_transport.assert_not_called()

    @staticmethod
    def archive(name, kind=tarfile.REGTYPE):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as file:
            entry = tarfile.TarInfo("./project")
            entry.type = tarfile.DIRTYPE
            file.addfile(entry)
            entry = tarfile.TarInfo(name)
            entry.type = kind
            entry.linkname = "../../outside"
            file.addfile(entry)
        buffer.seek(0)
        return buffer

    def test_rejects_out_of_tree_or_invalid_archive_entries(self):
        for index, value in enumerate(("../x", "project/../x", "/project/x", "project/a\\b",
                                      "other", "project/x:stream", "project/dot.", "project/con")):
            with self.subTest(value=value):
                location = self.root / str(index)
                location.mkdir()
                with self.assertRaises(ValueError):
                    self.job.unpack(self.archive(value), location, "project")
        self.assertFalse((self.root / "x").exists())

    def test_links_and_devices_skipped(self):
        for index, kind in enumerate((tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE)):
            location = self.root / str(index)
            location.mkdir()
            self.job.unpack(self.archive("project/ref", kind), location, "project")
            self.assertFalse(os.path.lexists(location / "project" / "ref"))
        self.assertEqual(self.job.skipped_entries, 4)

    def test_failed_tar_does_not_publish_partial_download(self):
        channel = self.client.get_transport.return_value.open_session.return_value
        channel.makefile.return_value = self.archive("project/a")
        channel.recv.return_value = b""
        channel.recv_exit_status.return_value = 1
        with patch.object(self.job, "choose", return_value=str(self.root)):
            self.job.run()
        self.assertEqual(self.job.status, "failed")
        self.assertIn("tar", self.job.error)
        self.assertFalse(list(self.root.iterdir()))
        channel.close.assert_called_once()

    def test_upload_stages_and_publishes_after_tar_finishes(self):
        source = self.root / "sample"
        source.write_bytes(b"x" * (BLOCK + 20))
        job = TransferJob(self.client, "upload", "file", "/tmp/data with 'quotes'")
        self.sftp.lstat.side_effect = FileNotFoundError
        channel = self.client.get_transport.return_value.open_session.return_value
        channel.recv.return_value = b""
        channel.recv_exit_status.return_value = 0
        with patch.object(job, "choose", return_value=str(source)):
            job.run()
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(job.bytes_transferred, BLOCK + 20)
        self.assertIn("exec tar -xf -", channel.exec_command.call_args.args[0])
        staging = job.remote + "/.rda-" + job.job_id
        self.sftp.rename.assert_called_once_with(staging + "/sample", job.remote + "/sample")
        self.sftp.rmdir.assert_called_once_with(staging)

    def test_picker_cancel_no_operations(self):
        with patch.object(self.job, "choose", return_value=""):
            self.job.run()
        self.assertEqual(self.job.status, "cancelled")
        self.client.open_sftp.assert_not_called()

    def test_tools_are_panel_only_and_bound_to_session(self):
        env = patch.dict(os.environ, RDA_CONFIG_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        app = server.App()
        self.addCleanup(app.close)
        session = server.SSHSession("ssh", server.Device(id="test", name="test", kind="ssh"), app.credentials)
        session.connected = True
        session.client, session.sftp = self.client, self.sftp
        app.sessions.sessions[session.id] = session
        descriptors = {item["name"]: item for item in server.tools()}
        for name in ("remote_transfer_start", "remote_transfer_status", "remote_transfer_cancel",
                     "remote_drop_upload", "remote_drag_out"):
            self.assertEqual(descriptors[name]["_meta"]["ui"]["visibility"], ["app"])
            with self.assertRaises(server.RDAError):
                app.dispatch_tool(name, {"session_id": session.id})
        auth = {"session_id": session.id, "panel_token": session.panel_input_token}
        args = dict(auth, remote_path="/tmp", direction="upload", kind="file")
        with patch.object(TransferJob, "start"):
            result = app.dispatch_tool("remote_transfer_start", args)
            self.assertEqual(result["status"], "choosing")
            with self.assertRaises(server.RDAError):
                app.dispatch_tool("remote_transfer_start", args)
            with self.assertRaises(server.RDAError):
                app.dispatch_tool("remote_transfer_status", dict(auth, job_id="other"))
            job = session.transfer
            channel = job.channel = MagicMock()
            app.dispatch_tool("remote_transfer_cancel", dict(auth, job_id=result["job_id"]))
            channel.close.assert_called_once()
            job.run()
            result = app.dispatch_tool("remote_transfer_status", dict(auth, job_id=result["job_id"]))
            self.assertEqual(result["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
