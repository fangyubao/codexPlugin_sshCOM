"""Device-side desktop checks, using stub SSH, UART and ADB transports."""

import re
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import xpra_support as xpra


OS = "os=Linux arch=aarch64 uid=1000\n"
ROOT = "os=Linux arch=x86_64 uid=0\n"
DEPS = "xpra desktop html Xvfb xauth startxfce4\n"
APT = "apt\n" + "\n".join(f"pkg={name}=7.0-1" for name in xpra._PACKAGES) + "\n"


class Session:
    def __init__(self, output=OS + DEPS, kind="ssh"):
        self.kind = kind
        self.output = output
        self.id = "s1"
        self.device = SimpleNamespace(host="board.invalid", id="d1")
        self.panel_input_token = "session-capability"
        self.lock = threading.RLock()
        self.connected = True
        self.privileged = False
        self.calls = []
        self.install_result = {"exit_code": 0, "stdout": "", "stderr": ""}
        self.post_install = OS + DEPS
        self.reply = []

    def exec(self, command, cwd=None, timeout=None, *, omit_cwd=False):
        self.calls.append((command, timeout, omit_cwd))
        if command == "uname -s":
            if "os=Windows" in self.output:
                return {"exit_code": 1, "stdout": ""}
            return {"exit_code": 0, "stdout": "Linux"}
        if "/usr/bin/apt-get -y" in command:
            self.output = self.post_install
            return self.install_result
        if command.startswith("powershell.exe"):
            return {"exit_code": 0, "stdout": self.output}
        return {"exit_code": 0, "stdout": self.output + "\ncomplete\n"}

    def status(self):
        return {"admin_active": self.privileged}

    def admin_exec(self, command, cwd, timeout, *, use_lease_secret):
        if not self.privileged or not use_lease_secret:
            raise AssertionError("inactive privilege lease")
        return self.exec("admin " + command, cwd, timeout)

    def write(self, command, append_newline=False):
        self.calls.append((command, append_newline))
        nonce = re.search("BEGIN'([0-9a-f]+)'", command)[1]
        self.reply = [command + "\r\n", "BEGIN" + nonce + "\r\n", self.output, "\r\nEND" + nonce + "\r\n"]

    def read(self, **kwargs):
        return self.reply.pop(0)


class XpraTests(unittest.TestCase):
    def test_offline_and_unrecognized_interfaces_cannot_send(self):
        session = Session(kind="otg")
        self.assertEqual(xpra.check_xpra(session)["state"], "unsupported")
        session.kind, session.connected = "ssh", False
        with self.assertRaises(ValueError):
            xpra.check_xpra(session)
        with self.assertRaises(ValueError):
            xpra.install_xpra(session, plan_id="a" * 64)
        self.assertEqual(session.calls, [])

    def test_detected_prerequisites_do_not_claim_listener_or_login(self):
        session = Session(OS + DEPS + "idle\nversion=6.5-1")
        report = xpra.check_xpra(session)
        self.assertEqual(report["state"], "ready")
        self.assertIsNone(report["install"])
        self.assertEqual(report["arch"], "aarch64")
        self.assertEqual(report["host"], "board.invalid")
        self.assertIn("未监听", report["checks"][-1]["detail"])
        self.assertEqual("idle", report["listener"])
        self.assertIn("默认端口未监听", report["summary"])
        self.assertIn("auth=file(filename=", " ".join(report["instructions"]))
        self.assertIn("--start-child=startxfce4", " ".join(report["instructions"]))
        for cmd, _, omit_cwd in session.calls:
            self.assertTrue(omit_cwd)
            self.assertNotIn(" install ", cmd)
            self.assertNotIn("xpra start", cmd)
            self.assertNotIn("apt-get update", cmd)
        session.output = ROOT + DEPS.replace("Xvfb", "dummy") + "listening"
        report = xpra.check_xpra(session)
        self.assertEqual(report["state"], "ready")
        self.assertIn("尚未验证", report["checks"][-1]["detail"])

    def test_missing_packages_with_unsuitable_repository(self):
        report = xpra.check_xpra(Session(OS + APT.replace("pkg=xpra-html5", "pkg=other")))
        self.assertEqual(report["state"], "missing")
        self.assertIsNone(report["install"])
        self.assertIn("xpra-html5", report["instructions"][0])
        report = xpra.check_xpra(Session(OS + "xpra"))
        self.assertIsNone(report["install"])
        self.assertIn("APT", report["instructions"][0])

    def test_legacy_debian_monolith_and_required_pillow(self):
        session = Session(OS + "apt debian pkg=xpra=1:3.1-1build5 pkg=python3-pil=9.1-1 fluxbox Xvfb xauth")
        report = xpra.check_xpra(session)
        self.assertTrue(report["install"]["command"].endswith("install xpra python3-pil"))
        session.output = OS + DEPS + "legacy debian version=3.1-1build5 apt pkg=python3-pil=9.1-1"
        report = xpra.check_xpra(session)
        self.assertTrue(report["install"]["command"].endswith("install python3-pil"))
        self.assertIn("--wss-auth=file:filename=", " ".join(report["instructions"]))
        self.assertIn("双向 TLS", " ".join(report["instructions"]))
        session.output += " pillow"
        self.assertEqual(xpra.check_xpra(session)["state"], "ready")

    def test_session_bound_plan_and_recheck_changes(self):
        session = Session(OS + APT)
        plan_id = xpra.check_xpra(session)["install"]["id"]
        session.privileged = True
        session.id = "s2"
        with self.assertRaises(ValueError):
            xpra.install_xpra(session, plan_id=plan_id)
        session.id = "s1"
        session.output = OS + APT.replace("7.0-1", "7.1")
        with self.assertRaises(ValueError):
            xpra.install_xpra(session, plan_id=plan_id)
        session.output = ROOT + APT
        with self.assertRaises(ValueError):
            xpra.install_xpra(session, plan_id=plan_id)
        with self.assertRaises(ValueError):
            xpra.install_xpra(session, plan_id="not a valid plan")
        self.assertFalse(any(" install " in cmd for cmd, *_ in session.calls))

    def test_install_ssh_needs_lease_and_rechecks(self):
        session = Session(OS + APT)
        plan = xpra.check_xpra(session)["install"]
        self.assertTrue(plan["adminRequired"])
        with self.assertRaisesRegex(RuntimeError, "管理员"):
            xpra.install_xpra(session, plan_id=plan["id"])
        session.privileged = True
        report = xpra.install_xpra(session, plan_id=plan["id"])
        self.assertEqual(report["state"], "ready")
        commands = [cmd for cmd, *_ in session.calls if " install " in cmd]
        self.assertEqual(len(commands), 1)
        self.assertTrue(commands[0].startswith("admin "))
        self.assertIn(plan["command"], commands[0])
        self.assertIn("--no-remove", plan["command"])
        self.assertNotIn("apt-get update", commands[0])

    def test_root_no_sudo_preserves_incomplete_post_install_state(self):
        session = Session(ROOT + APT)
        plan = xpra.check_xpra(session)["install"]
        self.assertFalse(plan["adminRequired"])
        session.post_install = ROOT + "xpra"
        report = xpra.install_xpra(session, plan_id=plan["id"])
        self.assertEqual(report["state"], "missing")
        self.assertFalse(any(cmd.startswith("admin ") for cmd, *_ in session.calls))

    def test_apt_errors_are_actionable_and_contain_no_raw_output(self):
        session = Session(ROOT + APT)
        plan = xpra.check_xpra(session)["install"]
        session.install_result = {"exit_code": 100, "stdout": "Failed to fetch https://secret.invalid/URL"}
        with self.assertRaisesRegex(RuntimeError, "下载失败") as exc:
            xpra.install_xpra(session, plan_id=plan["id"])
        self.assertNotIn("secret", str(exc.exception))

    def test_serial_requires_explicit_confirmation_and_marked_reply(self):
        session = Session(OS + DEPS, kind="serial")
        for flag in (False, 1, "yes"):
            self.assertEqual(xpra.check_xpra(session, confirm_serial=flag)["state"], "unknown")
        self.assertEqual(session.calls, [])
        with patch.object(xpra.time, "sleep"):
            report = xpra.check_xpra(session, confirm_serial=True)
        self.assertEqual(report["state"], "ready")
        command, newline = session.calls[0]
        self.assertTrue(newline)
        self.assertLess(len(command), 1024)
        self.assertNotIn("\n", command)
        self.assertNotIn("apt-", command)
        self.assertIsNone(report["install"])
        session.output = ROOT + APT
        with patch.object(xpra.time, "sleep"):
            self.assertIsNone(xpra.check_xpra(session, confirm_serial=True)["install"])
        with self.assertRaises(ValueError):
            xpra.install_xpra(session, plan_id="0" * 64)

    def test_otg_android_and_linux(self):
        session = Session(OS + "android", kind="adb")
        report = xpra.check_xpra(session)
        self.assertEqual(report["state"], "unsupported")
        self.assertEqual(report["system"], "Android")
        self.assertEqual(report["host"], "")
        session.output = OS + APT
        self.assertIsNone(xpra.check_xpra(session)["install"])
        session.output = ROOT + APT
        plan = xpra.check_xpra(session)["install"]
        self.assertFalse(plan["adminRequired"])
        self.assertEqual(xpra.install_xpra(session, plan_id=plan["id"])["state"], "ready")

    def test_shadow_only_platforms(self):
        for source, label in (("Darwin", "macOS"), ("Windows", "Windows")):
            session = Session(f"os={source} arch=arm64\n")
            self.assertEqual(xpra.check_xpra(session)["state"], "unsupported")
            session.output += "xpra"
            report = xpra.check_xpra(session)
            self.assertEqual(report["state"], "installed")
            self.assertEqual(report["system"], label)
            self.assertIn("共享", report["summary"])
            self.assertIsNone(report["install"])

    def test_incomplete_unknown_and_failure(self):
        self.assertEqual(xpra.check_xpra(Session("Welcome"))["state"], "unknown")
        session = Session()
        with patch.object(session, "exec", side_effect=TimeoutError("timed out secret")):
            report = xpra.check_xpra(session)
        self.assertIn("超时", report["summary"])
        self.assertNotIn("secret", str(report))


if __name__ == "__main__":
    unittest.main()
