"""No hardware or saved profiles required. Optional real POSIX pseudo-terminal smoke."""
import base64
import hashlib
import os
import re
import shlex
import sys
import threading
import unittest
from unittest.mock import patch

import server
import xpra_service
from xpra_transport import wrap_session, console_guard


class Wire:
    """Small controllable tty peer for the actual SerialSession read/write methods."""
    is_open = True
    write_timeout = None

    def __init__(self, fail=""):
        self.fail = fail
        self.pending = b""
        self.lines = []
        self.payload = b""

    @property
    def in_waiting(self):
        return len(self.pending)

    def read(self, length):
        chunk, self.pending = self.pending[:length], self.pending[length:]
        return chunk

    def write(self, data):
        line = data.rstrip(b"\n")
        self.lines.append(line)
        if line.startswith(b" sh -c "):
            self.nonce, self.checksum = line.split()[-3:-1]
            self.pending = data + b"\r\nlogin banner\r\n"
            if self.fail in ("uid", "os", "tools"):
                self.pending += self.nonce + b":E:" + self.fail.encode() + b"\r\n"
            elif self.fail != "silent":
                self.pending += self.nonce + b":R\r\n"
        elif line == b"#.":
            if hashlib.sha256(self.payload).hexdigest().encode() != self.checksum:
                self.pending = self.nonce + b":E:data\r\n"
            else:
                self.pending = self.nonce + b":B\r\ndnf output\r\n"
                if self.fail != "lost-end":
                    self.pending += b"result\r\n" + self.nonce + b":E:22\r\n# "
        elif line.startswith(b"#") and line != b"#-":
            self.payload += line[1:] + (b"x" if self.fail == "corrupt" else b"")
            if self.fail != "lost-ack":
                self.pending = self.nonce + b":A\r\n"
        return len(data)


def uart(fail=""):
    raw = server.SerialSession("uart-id", server.Device(id="test-board", name="Test", kind="serial"))
    raw.port = Wire(fail)
    raw.connected = True
    return raw


def usb():
    raw = server.AdbSession("adb-id", server.Device(id="test-board", name="Test", kind="adb"))
    raw.transport.target = ["adb", "-t", "51"]
    raw.connected = True
    return raw


class TransportTests(unittest.TestCase):
    def test_no_writes_to_unconfirmed_or_offline_consoles(self):
        raw = uart()
        for confirm in (False, "true", 1, None):
            with self.assertRaises(ValueError):
                wrap_session(raw, confirm_serial=confirm)
        raw.connected = False
        with self.assertRaises(RuntimeError):
            wrap_session(raw, confirm_serial=True)
        self.assertFalse(raw.port.lines)

    def test_existing_ssh_session_is_used_unchanged(self):
        ssh = server.SSHSession("ssh", server.Device(id="test", name="SSH"), None)
        ssh.connected = True
        self.assertIs(ssh, wrap_session(ssh))
        ssh.kind = "loader"
        with self.assertRaises(ValueError):
            wrap_session(ssh)

    def test_serial_framing_long_real_script_and_exit_status(self):
        raw = uart()
        session = wrap_session(raw, confirm_serial=True)
        command = xpra_service._command("status")
        lines = []
        result = session.exec(command, "/", 12, _on_line=lines.append)
        self.assertEqual("serial", result["transport"])
        self.assertEqual(22, result["exit_code"])
        self.assertEqual("dnf output\nresult", result["stdout"])
        self.assertEqual(lines, ["dnf output", "result"])
        self.assertEqual(command.encode(), base64.b64decode(raw.port.payload))
        self.assertNotIn(b"systemctl", raw.port.lines[0])
        self.assertLess(max(map(len, raw.port.lines)), 1024)
        self.assertTrue(all(s.startswith(b"#") for s in raw.port.lines[1:]))
        self.assertFalse(raw.xpra_console_busy)
        self.assertIsNone(raw.port.write_timeout)

    def test_concurrent_input_and_poll_blocked_during_job(self):
        raw = uart()
        session = wrap_session(raw, confirm_serial=True)
        with console_guard(session):
            def external():
                self.external = raw.read(wait_ms=0)
                try:
                    raw.write("test\n")
                except server.RDAError:
                    self.external_error = True
            thread = threading.Thread(target=external)
            thread.start()
            thread.join(1)
            self.assertTrue(self.external_error)
            self.assertEqual("", self.external)
            self.assertFalse(raw.port.lines)
            with console_guard(raw):
                self.assertEqual(22, session.exec("echo ok")["exit_code"])
            self.assertTrue(raw.xpra_console_busy)
        self.assertEqual(5, raw.write("test\n"))

    def test_no_payload_for_android_missing_tools_or_nonroot(self):
        for code in ("os", "tools", "uid"):
            raw = uart(code)
            with self.assertRaises(RuntimeError):
                wrap_session(raw, confirm_serial=True).exec("echo no")
            self.assertEqual(1, len(raw.port.lines))
            self.assertFalse(raw.xpra_console_busy)

    def test_no_execution_after_failed_checksum(self):
        raw = uart("corrupt")
        with self.assertRaisesRegex(RuntimeError, "校验"):
            wrap_session(raw, confirm_serial=True).exec("echo test")
        self.assertFalse(raw.xpra_console_busy)

    def test_serial_timeout_and_uncertain_execution(self):
        for fault in ("lost-ack", "lost-end", "silent"):
            raw = uart(fault)
            session = wrap_session(raw, confirm_serial=True)
            with patch("xpra_transport.time.monotonic", side_effect=range(100)), \
                    patch("xpra_transport.time.sleep"), self.assertRaises(TimeoutError):
                session.exec("echo test", "/", 2)
            self.assertFalse(raw.xpra_console_busy)
            if fault == "lost-end":
                with self.assertRaisesRegex(RuntimeError, "重新连接"):
                    session.exec("echo test")
            elif fault == "lost-ack":
                self.assertEqual(b"#-", raw.port.lines[-1])
            else:
                self.assertEqual(1, len(raw.port.lines))

    def test_disconnected_serial_and_replaced_usb_handle(self):
        raw = uart()
        session = wrap_session(raw, confirm_serial=True)
        raw.port = Wire()
        with self.assertRaises(RuntimeError):
            session.preflight()
        self.assertFalse(raw.port.lines)
        raw = usb()
        session = wrap_session(raw)
        raw.transport.target[-1] = "52"
        with self.assertRaises(RuntimeError):
            session.preflight()

    def test_adb_pinned_subprocess_and_framed_exit_code(self):
        raw = usb()
        session = wrap_session(raw)
        def run(argv, **kwargs):
            self.assertEqual(["adb", "-t", "51", "shell", "-T", "-n"], argv[:-1])
            self.assertEqual(45, kwargs["timeout"])
            nonce = re.match(r"n=(RDA[a-f0-9]+);", argv[-1])[1]
            self.assertIn(shlex.quote("echo 'ready'"), argv[-1])
            return type("Reply", (), dict(returncode=0, stdout=f"{nonce}:B\nready\n\n{nonce}:E:6\n", stderr=""))
        lines = []
        with patch("usb_otg.subprocess.run", run):
            result = session.exec("echo 'ready'", "/", 45, _on_line=lines.append)
        self.assertEqual(6, result["exit_code"])
        self.assertEqual("ready\n", result["stdout"])
        self.assertIsNone(session.sftp)
        self.assertIn("ready", lines)

    def test_missing_frame_rejects_false_adb_success_and_elevation(self):
        raw = usb()
        adapter = wrap_session(raw)
        with patch.object(raw, "exec", return_value={"exit_code": 0, "stdout": "untrusted"}):
            with self.assertRaises(RuntimeError):
                adapter.preflight()
        with self.assertRaises(RuntimeError):
            adapter.admin_exec("test", "/", 10)

    @unittest.skipUnless(sys.platform == "linux" and os.getuid() == 0, "Linux root PTY only")
    def test_real_linux_pty_framing_and_echo_restoration(self):
        import pty
        import select
        import signal
        import termios
        pid, master = pty.fork()
        if not pid:
            os.execvpe("/bin/sh", ["/bin/sh", "-i"], dict(os.environ, ENV="", PS1="console# "))
        try:
            raw = uart()
            class PtyPort:
                corrupt = False
                @property
                def in_waiting(self):
                    return 128 if select.select([master], [], [], 0.001)[0] else 0

                def read(self, size):
                    return os.read(master, size)

                def write(self, data):
                    if self.corrupt and data.startswith(b"#") and len(data) > 3:
                        data = b"#x" + data[1:]
                    return os.write(master, data)

            raw.port = PtyPort()
            session = wrap_session(raw, confirm_serial=True)
            command = "# " + "a" * 15000 + "\nprintf 'ready'; exit 25"
            result = session.exec(command, "/", 8)
            self.assertEqual(("ready", 25), (result["stdout"], result["exit_code"]))
            self.assertTrue(termios.tcgetattr(master)[3] & termios.ECHO)
            raw.port.corrupt = True
            with self.assertRaisesRegex(RuntimeError, "校验"):
                session.exec("echo corrupted")
            self.assertTrue(termios.tcgetattr(master)[3] & termios.ECHO)
            raw.port.corrupt = False
            self.assertEqual("Linux\n", session.exec("uname -s")["stdout"])
        finally:
            os.close(master)
            try:
                os.kill(pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
