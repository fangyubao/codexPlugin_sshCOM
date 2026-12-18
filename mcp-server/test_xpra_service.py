"""Deployment contract tests. No service or account is created on the test host."""
import ast
from io import StringIO
import json
import shlex
import sys
import unittest
from pathlib import PurePosixPath
from unittest.mock import MagicMock, Mock, patch

import xpra_service as svc


def action(command):
    # Decode exactly what the two shells and the system interpreter receive.
    shell = shlex.split(command)
    assert shell[:2] == ["/bin/sh", "-c"]
    body = shlex.split(shell[2])[-1]
    tree = ast.parse(body, feature_version=(3, 6))
    assert ast.literal_eval(tree.body[0].value) == svc._UNIT
    assert ast.literal_eval(tree.body[1].value) == svc._START
    return ast.literal_eval(tree.body[2].value)


class Session:
    kind = "ssh"
    connected = True
    elevated = False

    def __init__(self, **fields):
        self.calls = []
        self.info = dict(configured=False, active=False, enabled=False, adminRequired=False)
        self.info.update(fields)
        self.responses = {}

    def status(self):
        return {"admin_active": self.elevated}

    def admin_exec(self, command, cwd, timeout, *, use_lease_secret):
        assert self.elevated and use_lease_secret
        return self.exec(command, cwd, timeout, admin=True)

    def exec(self, command, cwd, timeout, admin=False):
        assert cwd == "/" and 0 < timeout <= 90
        op = action(command)
        self.calls.append((op, admin))
        if op in self.responses:
            return self.responses[op]
        if op in ("configure", "start", "enable"):
            self.info[dict(configure="configured", start="active", enable="enabled")[op]] = True
        value = {"value": "f" * 48} if op == "credential" else self.info
        return dict(exit_code=0, stdout=json.dumps(value))


class ServiceTests(unittest.TestCase):
    def deploy(self, session, configure=True, start=True, autostart=False):
        self.logs = []
        return svc.deploy_service(session, configure=configure, start=start,
                                  autostart=autostart, log=self.logs.append)

    def test_no_commands_without_live_ssh(self):
        session = Session()
        session.kind = "adb"
        self.assertFalse(svc.service_status(session)["supported"])
        session.kind, session.connected = "ssh", False
        with self.assertRaises(RuntimeError):
            self.deploy(session)
        self.assertFalse(session.calls)

    def test_root_deployment_default_does_not_enable(self):
        session = Session()
        data = self.deploy(session)
        self.assertTrue(data["configured"] and data["active"])
        self.assertEqual(data["port"], 14500)
        self.assertFalse(data["enabled"])
        self.assertEqual([name for name, _ in session.calls], ["status", "configure", "start", "status"])
        self.assertNotIn("f" * 48, repr(data) + repr(self.logs))

    def test_nonroot_requires_active_lease_for_actions_but_not_status(self):
        session = Session(adminRequired=True)
        with self.assertRaisesRegex(RuntimeError, "管理员"):
            self.deploy(session)
        self.assertEqual(session.calls, [("status", False)])
        session.elevated = True
        self.assertTrue(self.deploy(session, autostart=True)["enabled"])
        self.assertEqual(session.calls[2:], [("configure", True), ("start", True), ("enable", True), ("status", False)])

    def test_no_implicit_configuration_or_extra_operations(self):
        session = Session()
        with self.assertRaisesRegex(ValueError, "配置"):
            self.deploy(session, configure=False)
        with self.assertRaises(ValueError):
            self.deploy(session, configure="yes")
        with self.assertRaises(ValueError):
            svc._command("status ; id")
        self.assertEqual(session.calls, [("status", False)])
        session.info["configured"] = True
        data = self.deploy(session, configure=False, start=False, autostart=True)
        self.assertFalse(data["active"])
        self.assertEqual(session.calls[-2:], [("enable", False), ("status", False)])

    def test_failed_health_check_stops_before_enable(self):
        session = Session()
        session.responses["start"] = dict(exit_code=0, stdout='{"error":"health"}')
        with self.assertRaisesRegex(RuntimeError, "回环"):
            self.deploy(session, autostart=True)
        self.assertNotIn(("enable", False), session.calls)

    def test_invalid_remote_reply_and_diagnostic_are_never_echoed(self):
        session = Session()
        for data in (dict(exit_code=0, stdout='{"error":"token=secret"}'),
                     dict(exit_code=0, stdout="token=secret"), dict(exit_code=73, stderr="token=secret"),
                     dict(exit_code=0, stdout='{"active": "token=secret"}')):
            session.responses["status"] = data
            result = svc.service_status(session)
            self.assertFalse(result["supported"])
            self.assertNotIn("secret", repr(result))
        with patch.object(session, "exec", side_effect=OSError("token=secret")):
            self.assertNotIn("secret", repr(svc.service_status(session)))

    def test_password_only_for_active_managed_service(self):
        session = Session()
        with self.assertRaises(ValueError):
            svc.service_password(session)
        self.assertNotIn(("credential", False), session.calls)
        session.info.update(configured=True, active=True, adminRequired=True)
        with self.assertRaises(RuntimeError):
            svc.service_password(session)
        session.elevated = True
        self.assertEqual(svc.service_password(session), "f" * 48)
        self.assertEqual(session.calls[-1], ("credential", True))
        session.responses["credential"] = dict(exit_code=0, stdout='{"value":"invalid"}')
        with self.assertRaisesRegex(RuntimeError, "凭据"):
            svc.service_password(session)

    def test_service_isolated_and_authenticated(self):
        for directive in ("DynamicUser=yes", "User=rda-xpra", "PrivateTmp=yes", "RuntimeDirectoryMode=0700",
                          "NoNewPrivileges=yes", "ProtectSystem=strict", "UMask=0077"):
            self.assertIn(directive, svc._UNIT)
        for flag in ("--ws-auth=", "--tcp-auth=", "auth=file(filename=", "XAUTHORITY=/run/rda-xpra/",
                     "-nolisten tcp", "umask 077", "--bind-ws=127.0.0.1:14500", "--mdns=no"):
            self.assertIn(flag, svc._START)
        self.assertNotIn("0.0.0.0", svc._START)
        self.assertNotIn("--bind-tcp=", svc._START)
        self.assertNotIn("sudo", svc._START)


class RemoteHelperTests(unittest.TestCase):
    """Run the *actual* remote control flow, replacing only its OS boundaries."""

    def setUp(self):
        code = svc._HELPER.partition("\ntry:\n    print(json.dumps(run()))")[0]
        self.code = {"UNIT": svc._UNIT, "START": svc._START, "ACTION": "status"}
        with patch.dict(sys.modules, {"pwd": Mock()}):
            exec(code, self.code)
        c = self.code
        self.real_ctl = c["systemctl"]
        self.systemctl = Mock()
        self.os = Mock()
        self.os.geteuid.return_value = 0
        self.os.path.isdir.return_value = self.os.path.isfile.return_value = True
        c["pwd"].getpwnam.side_effect = KeyError("not found")
        c.update(systemctl=self.systemctl, os=self.os, exists=Mock(return_value=False),
                 verify_install=Mock(), ready=Mock(return_value=True))

    def test_missing_systemd_unit_needs_explicit_not_found(self):
        with patch("subprocess.run") as request, patch("builtins.print") as output:
            request.return_value.returncode = 4
            request.return_value.stdout = b"LoadState=not-found\nActiveState=inactive\n"
            self.assertIn("not-found", self.real_ctl("show", "rda-xpra.service"))
            for rc, stdout in [(1, b""), (4, b""), (4, b"LoadState=error\nActiveState=inactive")]:
                request.return_value.returncode = rc
                request.return_value.stdout = stdout
                with self.assertRaises(SystemExit):
                    self.real_ctl("show", "rda-xpra.service")
                self.assertEqual(json.loads(output.call_args.args[0]), {"error": "systemd"})

    def test_inspect_empty_system_and_port_collision(self):
        self.systemctl.return_value = "LoadState=not-found\nActiveState=inactive\nFragmentPath=\n"
        self.os.path.exists.return_value = False
        with patch("builtins.open", return_value=StringIO("  sl  local_address rem_address st\n")):
            info, owner = self.code["inspect"]()
        self.assertEqual(owner, -1)
        self.assertFalse(info["active"] or info["configured"])
        data = "0: 0100007F:38A4 00000000:0000 0A 0:0 0:0 0 65534 0 12\n"
        with patch("builtins.open", return_value=StringIO(data)), patch("builtins.print") as output:
            with self.assertRaises(SystemExit):
                self.code["inspect"]()
            self.assertEqual(json.loads(output.call_args.args[0]), {"error": "collision"})

    def test_existing_account_or_custom_unit_rejected(self):
        for env in ("LoadState=loaded\nFragmentPath=/usr/lib/systemd/system/rda-xpra.service",
                    "LoadState=not-found\nDropInPaths=/etc/injected.conf",
                    "LoadState=not-found\nActiveState=inactive"):
            self.systemctl.return_value = env
            self.code["pwd"].getpwnam.side_effect = None
            with patch("builtins.print") as output, self.assertRaises(SystemExit):
                self.code["inspect"]()
            self.assertEqual(json.loads(output.call_args.args[0]), {"error": "conflict"})

    def test_running_requires_exact_loopback_socket_and_dynamic_owner(self):
        c = self.code
        c["unit"] = PurePosixPath("/etc/systemd/system/rda-xpra.service")
        c["exists"] = lambda path: path == c["unit"]
        c["Path"] = Mock()
        c["Path"].return_value.stat.return_value.st_uid = 61000
        c["managed_file"] = c["secure"] = Mock(return_value=True)
        self.os.path.exists.return_value = False
        self.systemctl.return_value = (
            "LoadState=loaded\nActiveState=active\nFragmentPath=/etc/systemd/system/rda-xpra.service\n"
            "MainPID=437\nUnitFileState=enabled\n"
        )
        line = "0: 0100007F:38A4 00000000:0000 0A 0:0 0:0 0 61000 0 12\n"
        with patch("builtins.open", return_value=StringIO(line)):
            status, owner = c["inspect"]()
        self.assertTrue(status["active"] and status["enabled"])
        self.assertEqual(owner, 61000)
        for invalid in (line.replace("0100007F", "00000000"), line.replace("61000", "62000"), line + line):
            with patch("builtins.open", return_value=StringIO(invalid)), patch("builtins.print") as out:
                with self.assertRaises(SystemExit):
                    c["inspect"]()
                self.assertEqual(json.loads(out.call_args.args[0]), {"error": "collision"})

    def test_password_requires_private_regular_file_owned_by_service(self):
        self.code["ACTION"] = "credential"
        self.systemctl.return_value = "systemd 239"
        self.code["inspect"] = Mock(return_value=({"active": True}, 61000))
        self.os.O_RDONLY, self.os.O_NOFOLLOW, self.os.O_NONBLOCK = 0, 1, 2
        file = self.os.fstat.return_value
        file.st_mode, file.st_nlink, file.st_uid, file.st_size = 0o100600, 1, 61000, 48
        stream = self.os.fdopen.return_value = MagicMock()
        stream.__enter__.return_value.read.return_value = b"b" * 48
        self.assertEqual(self.code["run"](), {"value": "b" * 48})
        self.assertEqual(self.os.open.call_args.args[1], 3)
        for attr, wrong in (("st_mode", 0o100644), ("st_mode", 0o120600),
                            ("st_uid", 0), ("st_nlink", 2), ("st_size", 49)):
            with patch.object(file, attr, wrong), patch("builtins.print") as output:
                with self.assertRaises(SystemExit):
                    self.code["run"]()
                self.assertEqual(json.loads(output.call_args.args[0]), {"error": "auth"})

    def test_active_service_reused_without_restart_or_overwrite(self):
        self.systemctl.return_value = "systemd 239"
        self.code["inspect"] = Mock(return_value=({"configured": True, "active": True, "enabled": True}, 61001))
        self.code["install_once"] = Mock()
        for operation in ("configure", "start", "enable"):
            self.code["ACTION"] = operation
            self.assertEqual(self.code["run"](), {})
        self.code["install_once"].assert_not_called()
        self.code["ready"].assert_called_once_with()
        self.assertEqual([call.args for call in self.systemctl.call_args_list], [("--version",)] * 3)

    def test_start_waits_for_listener_and_http(self):
        self.systemctl.return_value = "systemd 239"
        self.code["ACTION"] = "start"
        pending = (dict(configured=True, active=False), -1)
        up = (dict(configured=True, active=True), 62001)
        self.code["inspect"] = Mock(side_effect=[pending, pending, up, up])
        self.code["ready"].side_effect = [False, True]
        with patch("time.sleep") as delay:
            self.assertEqual(self.code["run"](), {})
        self.assertEqual(delay.call_count, 2)
        self.systemctl.assert_called_with("start", "rda-xpra.service")


if __name__ == "__main__":
    unittest.main()
