"""Panel capabilities, bounded Codex decisions and deployment to the pinned device."""
import json
from pathlib import Path
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

import server
import test_xpra_deploy as fixture
import test_xpra_solver as dnf
import xpra_agent
import xpra_assets
import xpra_planner as planner
import xpra_service
import xpra_support
import xpra_transport


OPTIONS = dict(allow_assets=True, allow_repo=True, autostart=False)


class Decisions(unittest.TestCase):
    def test_closed_vocabulary(self):
        facts = planner.facts("bad", dict(distro="read this!", arch="arm64", release="a.b", host="secret",
            install={"packages":["xpra", "bad"]}, unavailable=["secret"], uid="0"), {"active": "bad"},
            {"state":"bad", "missing":["secret", "js-jquery"], "temporary_repo":"bad"}, ["bad"], "bad")
        self.assertEqual(["xpra"], facts["packages"])
        self.assertEqual(["js-jquery"], facts["dependencies"])
        prompt = planner._prompt(facts, ["deploy"])
        for value in ("secret", "read this!", "a.b", "bad"):
            self.assertNotIn(value, prompt)

    @patch.object(planner, "executable", return_value=["fake"])
    def test_cli_allowlist_and_isolation(self, _):
        for data in ({"action":"deploy"}, {"action":"temporary_crb"}, {"action":"deploy","command":"bad"}, {}):
            def run(args, cwd, **kw):
                self.assertEqual(["fake","exec","--ephemeral"], args[:3])
                self.assertIn("read-only", args)
                self.assertIn("features.shell_tool=false", args)
                self.assertFalse(kw.get("shell"))
                schema = json.loads((Path(cwd) / "schema.json").read_bytes())
                self.assertEqual(["deploy", "stop"], schema["properties"]["action"]["enum"])
                (Path(cwd) / "result.json").write_text(json.dumps(data))
                return subprocess.CompletedProcess(args, 0)
            with patch.object(subprocess, "run", side_effect=run):
                if data == {"action":"deploy"}:
                    self.assertEqual("deploy", planner.decide({}, ["deploy"]))
                else:
                    with self.assertRaisesRegex(RuntimeError, "决策"):
                        planner.decide({}, ["deploy"])

    @patch.object(planner, "executable", return_value=["fake"])
    def test_cli_failures_are_sanitized(self, _):
        for err, hint in [(b"not logged in", "登录"), (b"429", "额度"), (b"unknown option", "升级"), (b"x", "网络")]:
            result = subprocess.CompletedProcess([], 1, stderr=err + b" token=secret")
            with patch.object(subprocess, "run", return_value=result), self.assertRaisesRegex(RuntimeError, hint) as exc:
                planner.decide({}, ["verify"])
            self.assertNotIn("secret", str(exc.exception))


class AgentTests(unittest.TestCase):
    call = fixture.DeploymentTests.call
    done = fixture.DeploymentTests.done

    def setUp(self):
        fixture.DeploymentTests.setUp(self)
        for name, value in [("executable", ["fake"]), ("decide", "deploy")]:
            ctx = patch.object(planner, name, return_value=value)
            setattr(self, name, ctx.start())
            self.addCleanup(ctx.stop)

    def start(self, options=OPTIONS, **kw):
        return self.call("agent", **{"options":options, "approved":True, **kw})["job"]

    def provision(self, session, **options):
        self.status.update(configured=True, active=True, enabled=options["autostart"])

    def test_capability_and_confirmation(self):
        tool = next(t for t in server.tools() if t["name"] == "remote_xpra_agent")
        self.assertEqual(["app"], tool["_meta"]["ui"]["visibility"])
        for args in ({"panel_token":"wrong"}, {"device_id":"wrong"}, {"session_id":"wrong"}):
            with self.assertRaises(server.RDAError):
                self.start(**args)
        for args in ({"approved":1}, {"options":{}}, {"options":dict(OPTIONS, allow_repo="yes")},
                     {"options":dict(OPTIONS, command="bad")}):
            with self.assertRaises(ValueError):
                self.start(**args)
        self.session.kind = "serial"
        with self.assertRaisesRegex(ValueError, "串口"):
            self.start()
        self.session.kind = "ssh"
        self.executable.return_value = []
        self.assertFalse(self.call("check")["agent"]["supported"])
        with self.assertRaisesRegex(ValueError, "CLI"):
            self.start()
        self.session.exec.assert_not_called()
        self.decide.assert_not_called()

    def test_rocky8_dnf_recovery(self):
        self.decide.return_value = "temporary_powertools"
        preflight = [dnf.error(dnf.ROCKY_ERROR), dnf.SIGNED, dnf.error(dnf.UNAVAILABLE)]
        self.session.exec.side_effect = preflight * 2 + [{"exit_code":0}]
        with patch.object(xpra_assets, "download", return_value=b"verified"), \
                patch.object(xpra_assets, "install", side_effect=lambda *a: setattr(self, "report", fixture.READY)) as upload, \
                patch.object(xpra_service, "deploy_service", side_effect=self.provision):
            end = self.done(self.start())
        self.assertEqual("succeeded", end["status"], end)
        self.assertEqual("ssh", self.decide.call_args.args[0]["transport"])
        self.assertEqual(["temporary_powertools"], self.decide.call_args.args[1])
        cmd = self.session.exec.call_args.args[0]
        self.assertIn("--enablerepo=powertools --setopt=powertools.gpgcheck=1 -y install xpra", cmd)
        self.assertNotIn("config-manager", cmd)
        self.assertFalse(self.status["enabled"])
        self.assertIn("web-assets-filesystem", str(end["logs"]))
        upload.assert_called_once_with(self.session, "19", b"verified", False)

    def test_no_optional_consent(self):
        self.session.exec.side_effect = [dnf.error(dnf.ROCKY_ERROR), dnf.SIGNED, dnf.error(dnf.UNAVAILABLE)] * 2
        for option, reason in [("allow_repo", "web-assets-filesystem"), ("allow_assets", "HTML5")]:
            end = self.done(self.start(dict(OPTIONS, **{option:False})))
            self.assertIn(reason, end["error"])
        self.decide.assert_not_called()

    def test_refresh_does_not_add_sources_or_change_targets(self):
        self.report = fixture.BASE
        self.decide.side_effect = ["refresh", "deploy"]
        def refresh(cmd, *args, **kwargs):
            self.assertIn("makecache --refresh", cmd)
            self.assertNotIn("epel-release", cmd)
            self.report = fixture.READY
            return {"exit_code":0}
        self.session.exec.side_effect = refresh
        with patch.object(xpra_service, "deploy_service", side_effect=self.provision):
            end = self.done(self.start(dict(OPTIONS, autostart=True)))
        self.assertEqual("succeeded", end["status"], end)
        self.assertTrue(self.status["enabled"])
        self.assertEqual(["refresh"], self.decide.call_args.args[0]["attempted"])

    def test_stop_or_stale_plan_does_not_execute(self):
        self.report = fixture.READY
        for decision in ("stop", "temporary_crb", "deploy"):
            def choose(*a):
                if decision == "deploy":
                    self.report = fixture.BASE
                return decision
            self.decide.side_effect = choose
            with patch.object(xpra_service, "deploy_service") as service:
                end = self.done(self.start())
                self.assertEqual("failed", end["status"])
                service.assert_not_called()
        self.session.exec.assert_not_called()

    def test_no_admin_and_wrong_os(self):
        for report, reason in [(fixture.READY.replace("uid=0", "uid=10"), "管理员"),
                               (fixture.READY + " android", "Linux")]:
            self.report = report
            self.assertIn(reason, self.done(self.start())["error"])
        self.decide.assert_not_called()
        self.session.exec.assert_not_called()

    def test_sudo_dnf_uses_system_cache_only_after_approval(self):
        self.report = fixture.BASE.replace("uid=0", "uid=1000")
        self.session.admin_active = True
        self.session.admin_exec = Mock(return_value={"exit_code":0, "stdout":"dnf " + fixture.CACHE + " uid=0"})
        self.assertFalse(self.call("check").get("assetInstall"))
        self.session.admin_exec.assert_not_called()
        report = xpra_support.check_xpra(self.session, admin_cache=True)
        self.assertTrue(report["assetInstall"]["adminRequired"])
        self.assertEqual("1000", report["uid"])
        cmd = self.session.admin_exec.call_args.args[0]
        self.assertIn("/usr/bin/dnf -C", cmd)
        self.assertNotIn("makecache", cmd)

    def test_signature_error_does_not_refresh_or_replay_transaction(self):
        self.report += " pkg=xpra-html5=19"
        self.session.exec.side_effect = [dnf.error(dnf.TRANSACTION), dnf.error("GPG check failed token=bad")]
        job = self.done(self.start())
        self.assertIn("签名", job["error"])
        self.assertNotIn("token=bad", str(job))
        self.assertEqual(2, self.session.exec.call_count)
        self.assertEqual(1, self.decide.call_count)

    def test_concurrent_and_disconnected(self):
        gate, entered = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        self.report = fixture.READY
        def choose(*a):
            entered.set()
            gate.wait(3)
            return "deploy"
        self.decide.side_effect = choose
        with patch.object(xpra_service, "deploy_service") as service:
            job = self.start()
            self.assertTrue(entered.wait(2))
            self.assertTrue(self.session.status()["xpra_agent_busy"])
            with self.assertRaisesRegex(ValueError, "正在部署"):
                self.start()
            self.assertEqual(job["id"], self.call("check")["deploy"]["job"]["id"])
            self.session.connected = False
            gate.set()
            self.assertTrue(self.session.xpra_install_lock.acquire(timeout=4))
            self.session.xpra_install_lock.release()
            self.assertIn("断开", self.session.xpra_job.snapshot()["error"])
            service.assert_not_called()

    def test_adb_and_uart_never_request_an_ssh_session(self):
        for kind in ("adb", "serial"):
            self.session.kind = kind
            self.session.port = Mock(is_open=True, target=())
            self.session.transport = Mock(closed=False, ended=False, target=("usb",))
            self.report = fixture.BASE + fixture.CACHE
            self.status = fixture.SERVICE.copy()
            def run(s, cmd, *a, **kw):
                self.assertIs(self.session, s.raw)
                self.assertEqual(kind, s.transport_kind)
                self.assertEqual(kind == "serial", self.session.xpra_console_busy)
                return {"exit_code":0}
            with patch.object(xpra_transport._Console, "exec", run), \
                    patch.object(xpra_assets, "install_on_device", side_effect=lambda *a: setattr(self, "report", fixture.READY)) as dl, \
                    patch.object(xpra_service, "deploy_service", side_effect=self.provision):
                end = self.done(self.start(confirm_serial=kind == "serial"))
            self.assertEqual("succeeded", end["status"], end)
            self.assertEqual(kind, self.decide.call_args.args[0]["transport"])
            self.assertTrue(end["report"]["agent"]["service"]["active"])
            self.assertNotIn("deploy", end["report"])
            self.assertFalse(self.session.xpra_console_busy)
            dl.assert_called_once()
        self.session.exec.assert_not_called()

    def test_existing_service_only_reads_health(self):
        self.report = fixture.READY
        self.status.update(active=True, configured=True)
        self.decide.return_value = "verify"
        with patch.object(xpra_service, "_call") as verify, patch.object(xpra_service, "deploy_service") as change:
            self.assertEqual("succeeded", self.done(self.start())["status"])
            verify.assert_called_once_with(self.session, "verify")
            change.assert_not_called()
