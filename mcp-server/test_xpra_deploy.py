"""Exercise real panel envelopes and workers without touching a user's device."""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

import server
import xpra_assets
import xpra_deploy as deploy
import xpra_service
import xpra_support
import xpra_tunnel

BASE = "os=Linux arch=x86_64 uid=0\nxauth terminal idle distro=rocky release=8.10 dnf epel "
CACHE = "pkg=fluxbox=1.3 pkg=python3-pillow=5.1 pkg=xorg-x11-server-Xvfb=1.20 pkg=xpra=4.4.6"
READY = BASE + "xpra desktop html Xvfb fluxbox version=4.4.6"
SERVICE = dict(supported=True, configured=False, active=False, enabled=False, reason="", adminRequired=False, port=14500)
FULL = dict(install=True, configure=True, start=True, autostart=False)


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, RDA_CONFIG_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.app = server.App()
        self.addCleanup(self.app.close)
        self.session = s = server.SSHSession("session", server.Device(id="target", name="Test", kind="ssh"), self.app.credentials)
        self.app.sessions.sessions[s.id] = s
        s.connected = True
        s.sftp = MagicMock()
        s.exec = Mock()
        self.cap = dict(session_id=s.id, device_id=s.device.id, panel_token=s.panel_input_token)
        self.report = BASE + CACHE
        self.status = SERVICE.copy()
        for module, name, impl in (
            (xpra_support, "_probe", lambda s: self.report),
            (xpra_service, "service_status", lambda s: dict(self.status)),
        ):
            ctx = patch.object(module, name, impl)
            ctx.start()
            self.addCleanup(ctx.stop)

    def call(self, name, **args):
        return self.app.dispatch_tool("remote_xpra_" + name, {**self.cap, **args})

    def plan(self):
        return self.call("check")["deploy"]

    def start(self, identity, options=None, **kw):
        return self.call("deploy", plan_id=identity, approved=True, options=options or FULL, **kw)["job"]

    def done(self, job):
        self.assertTrue(self.session.xpra_install_lock.acquire(timeout=4))
        self.session.xpra_install_lock.release()
        return self.call("progress", job_id=job["id"])["job"]

    def test_each_deployment_call_is_panel_only_and_checks_session(self):
        for name in ("deploy", "progress", "tunnel", "stop"):
            tool = next(t for t in server.tools() if t["name"] == "remote_xpra_" + name)
            self.assertEqual(["app"], tool["_meta"]["ui"]["visibility"])
            for args in ({"panel_token": "stale"}, {"device_id": "other"}, {"session_id": "stale"}):
                with self.assertRaises(server.RDAError):
                    self.call(name, **args)
        with self.assertRaises(ValueError):
            self.call("progress", job_id=None)
        self.session.exec.assert_not_called()

    def test_stop_requires_live_managed_service_and_confirmation(self):
        with patch.object(xpra_service, "_call", return_value={"stopped":True}) as run:
            with self.assertRaises(ValueError):
                self.call("stop", approved=1)
            with self.assertRaises(ValueError):
                self.call("stop", approved=True)
            self.status.update(configured=True, active=True, enabled=True, adminRequired=True)
            with self.assertRaises(RuntimeError):
                self.call("stop", approved=True)
            with self.session.xpra_install_lock, self.assertRaises(ValueError):
                self.call("stop", approved=True)
            run.assert_not_called()
            self.status["adminRequired"] = False
            self.session.xpra_tunnel = tunnel = Mock()
            self.assertEqual(self.call("stop", approved=True), {"stopped":True, "enabled":True})
            run.assert_called_once_with(self.session, "stop", admin=False)
            tunnel.close.assert_called_once()
            self.assertTrue(self.session.connected)

    def test_confirmation_options_and_admin(self):
        identity = self.plan()["id"]
        for approved, options in [(1, FULL), (False, FULL), (True, {"source": 1}),
                                  (True, dict(FULL, command="echo untrusted")), (True, dict(FULL, install="no")),
                                  (True, dict.fromkeys(FULL, False))]:
            with self.assertRaises(ValueError):
                self.call("deploy", approved=approved, plan_id=identity, options=options)
        self.assertEqual("failed", self.done(self.start(identity))["status"])
        self.report = self.report.replace("uid=0", "uid=1000")
        self.session.admin_exec = Mock()
        self.assertIn("管理员", self.done(self.start(self.plan()["id"], asset_approved=True))["error"])
        self.session.admin_exec.assert_not_called()
        self.session.exec.assert_not_called()

    def test_new_package_candidates_invalidate_confirmation(self):
        identity = self.plan()["id"]
        self.report = self.report.replace("4.4.6", "4.4.7")
        with patch.object(xpra_assets, "download") as download:
            end = self.done(self.start(identity, asset_approved=True))
            self.assertIn("变化", end["error"])
            download.assert_not_called()
        self.session.exec.assert_not_called()

    def test_rocky_asset_job_log_and_postconditions(self):
        plan = self.plan()
        self.assertIn("xpra.org", plan["asset"])
        self.assertFalse(plan["blocked"])
        gate = threading.Event()
        self.addCleanup(gate.set)

        def run(command, cwd, timeout, _on_line):
            _on_line("Downloading xpra 1/3 from https://token:secret@host.invalid")
            gate.wait(3)
            _on_line("Installing fluxbox: password=exposed")
            return {"exit_code": 0}

        def provision(s, **options):
            self.assertTrue(options["configure"] and options["start"])
            self.assertFalse(options["autostart"])
            self.status.update(configured=True, active=True)

        self.session.exec.side_effect = run
        with patch.object(xpra_assets, "download", return_value=b"fake") as dl, \
                patch.object(xpra_assets, "install", side_effect=lambda *a: setattr(self, "report", READY)) as upload, \
                patch.object(xpra_service, "deploy_service", side_effect=provision):
            job = self.start(plan["id"], asset_approved=True)
            self.assertEqual("running", job["status"])
            self.assertEqual(job["id"], self.plan()["job"]["id"])
            with self.assertRaises(ValueError):
                self.start(plan["id"], asset_approved=True)
            with self.assertRaises(ValueError):
                self.call("progress", job_id="stale")
            gate.set()
            end = self.done(job)
            dl.assert_called_once_with("19")
            upload.assert_called_once_with(self.session, "19", b"fake", False)
        self.assertEqual("succeeded", end["status"], end)
        self.assertEqual(100, end["progress"])
        self.assertTrue(end["report"]["deploy"]["service"]["active"])
        self.assertNotIn("job", end["report"]["deploy"])
        self.assertIn("1/3", str(end["logs"]))
        self.assertNotIn("secret", str(end))
        self.assertNotIn("exposed", str(end))

    def test_explicit_repo_operation_never_starts_deployment(self):
        self.report = BASE.replace(" epel ", " ")
        plan = self.plan()
        self.assertTrue(plan["blocked"])
        self.assertIn("epel-release", plan["source"]["command"])
        self.assertEqual("failed", self.done(self.start(plan["id"], {"source": True}))["status"])
        self.session.exec.assert_not_called()
        self.session.exec.return_value = {"exit_code": 0}
        job = self.done(self.start(plan["source"]["id"], {"source": True}))
        self.assertEqual("succeeded", job["status"])
        self.assertEqual(1, self.session.exec.call_count)
        self.assertNotIn("install xpra", self.session.exec.call_args.args[0])
        self.report = BASE
        self.assertNotIn("epel-release", self.plan()["source"]["command"])

    def test_missing_sftp_or_unknown_system(self):
        self.session.sftp = None
        self.assertIn("SFTP", self.plan()["blocked"])
        self.report = "os=Darwin arch=arm64 uid=0\n"
        self.assertNotIn("deploy", self.call("check"))

    def test_start_without_config_and_busy_ports(self):
        self.report = READY
        with patch.object(xpra_service, "deploy_service") as service:
            opt = dict(FULL, install=False, configure=False)
            self.assertEqual("failed", self.done(self.start(self.plan()["id"], opt))["status"])
            self.status.update(supported=False, reason="占用")
            self.assertEqual("failed", self.done(self.start(self.plan()["id"], dict(opt, configure=True)))["status"])
            service.assert_not_called()

    def test_errors_do_not_expose_package_output(self):
        self.report += " pkg=xpra-html5=19"
        self.session.exec.return_value = {"exit_code": 1, "stderr": "could not connect password=mysecret"}
        with patch.object(xpra_service, "deploy_service") as service:
            job = self.done(self.start(self.plan()["id"]))
            self.assertEqual("failed", job["status"])
            self.assertNotIn("mysecret", str(job))
            self.assertIn("网络", job["error"])
            service.assert_not_called()

    def test_tunnel_credential_only_in_metadata(self):
        self.session.client = Mock()
        with patch.object(xpra_service, "service_password", return_value="mock-credential"), \
                patch.object(xpra_tunnel, "DesktopTunnel") as proxy:
            proxy.return_value.url = "http://127.0.0.1:12345/"
            proxy.return_value.transport = self.session.client.get_transport()
            for _ in range(2):
                reply = self.app.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "remote_xpra_tunnel", "arguments": self.cap}})["result"]
                self.assertEqual(reply.pop("_meta")["remote_desktop"]["desktop_password"], "mock-credential")
                self.assertNotIn("mock-credential", json.dumps(reply))
                self.assertNotIn("12345", json.dumps(reply))
            proxy.assert_called_once()
            self.session.close()
            proxy.return_value.close.assert_called_once()


class TunnelAndAssets(unittest.TestCase):
    def test_loopback_to_fixed_target(self):
        transport = Mock()
        def open_channel(kind, dest, src, timeout):
            self.assertEqual(("127.0.0.1", 14500), dest)
            self.assertEqual("direct-tcpip", kind)
            a, b = socket.socketpair()
            def respond():
                with b:
                    b.recv(2048)
                    b.sendall(b"HTTP/1.0 200 OK\r\n\r\n<title>Xpra</title>")
            threading.Thread(target=respond, daemon=True).start()
            return a
        transport.open_channel = open_channel
        tunnel = xpra_tunnel.DesktopTunnel(transport)
        try:
            self.assertTrue(tunnel.probe())
            self.assertEqual("127.0.0.1", tunnel.server_address[0])
        finally:
            tunnel.close()
        with self.assertRaises(OSError):
            socket.create_connection(tunnel.server_address, timeout=1)

    def test_client_selection_and_digest(self):
        self.assertEqual("19", xpra_assets.release("4.4"))
        self.assertEqual("22.1", xpra_assets.release("7.0"))
        with self.assertRaises(ValueError):
            xpra_assets.release("unknown")
        s = Mock()
        with self.assertRaises(RuntimeError):
            xpra_assets.install(s, "19", b"not trusted", False)
        s.client.open_sftp.assert_not_called()
        with patch("urllib.request.build_opener") as opener:
            stream = opener.return_value.open.return_value.__enter__.return_value
            stream.status = 200
            stream.geturl.return_value = xpra_assets.source("19")
            stream.read.side_effect = [b"bad", b""]
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                xpra_assets.download("19")
