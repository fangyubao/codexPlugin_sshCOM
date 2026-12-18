import socket
import unittest
from unittest.mock import Mock, patch
import desktop_protocols as dp
import test_xpra_deploy as fx
import xpra_planner

WIN = "os=Windows arch=AMD64\r\nrdp elevated nla port=3389"
LIVE = WIN + " enabled listening"


class Platforms(unittest.TestCase):
    setUp = fx.DeploymentTests.setUp
    call = fx.DeploymentTests.call
    done = fx.DeploymentTests.done

    def test_matrix(self):
        for data, route, action in [
                (WIN,"rdp","enable_rdp"),(LIVE,"rdp",""),
                (WIN.replace("elevated",""),"rdp",""),
                (WIN.replace("nla",""),"rdp",""),
                ("os=Windows arch=AMD64\nhome winget","shadow","install_win_shadow"),
                ("os=Darwin arch=arm64\nmacinstall console","shadow","install_mac_shadow"),
                ("os=Darwin arch=x86_64\nxpra","shadow","")]:
            self.report = data
            r = self.call("check")
            self.assertEqual(route,r["protocol"])
            self.assertEqual(action,r["native"]["action"])

    def begin(self, action):
        return self.call("agent",approved=True,native_action=action,
                         options=dict(allow_assets=False,allow_repo=False,autostart=False))["job"]

    def test_agent_checks_and_rechecks(self):
        for report, action, after in [(WIN,"enable_rdp",LIVE),
            ("os=Windows arch=AMD64\nhome winget","install_win_shadow","os=Windows arch=AMD64\nxpra"),
            ("os=Darwin arch=arm64\nmacinstall","install_mac_shadow","os=Darwin arch=arm64\nxpra")]:
            self.report = report
            def run(*a, **kw):
                self.report = after
                return {"exit_code":0}
            self.session.exec.side_effect = run
            with patch.object(xpra_planner,"executable",return_value=["fake"]), patch.object(xpra_planner,"decide",return_value=action):
                result = self.done(self.begin(action))
                self.assertEqual("succeeded", result["status"], result)
                self.assertTrue(result["report"]["native"]["ready"])
                self.assertTrue(self.session.exec.call_args.kwargs["omit_cwd"])

    def test_agent_rejects_switch(self):
        self.report = WIN
        def choose(*a):
            self.report = LIVE
            return "enable_rdp"
        with patch.object(xpra_planner,"executable",return_value=["fake"]), patch.object(xpra_planner,"decide",side_effect=choose):
            self.assertEqual("failed",self.done(self.begin("enable_rdp"))["status"])
        self.session.exec.assert_not_called()

    def test_relay_and_close(self):
        self.report = LIVE
        self.session.client = Mock()
        transport = self.session.client.get_transport.return_value
        a,b = socket.socketpair()
        self.addCleanup(b.close)
        b.settimeout(3)
        transport.open_channel.return_value = a
        with patch.object(dp,"client",return_value="mstsc"),patch.object(dp.subprocess,"Popen") as launch:
            for bad in ({"approved":False},{"port":3390},{"protocol":"shadow"}):
                with self.assertRaises(ValueError):
                    self.call("native",**{**dict(operation="connect",approved=True,protocol="rdp",port=3389),**bad})
            launch.assert_not_called()
            self.call("native",operation="connect",approved=True,protocol="rdp",port=3389)
            addr = self.session.native_desktop.server_address
            self.assertEqual(["mstsc","/v:127.0.0.1:"+str(addr[1])],launch.call_args.args[0])
            with socket.create_connection(addr,timeout=3) as c:
                c.sendall(b"rdp")
                self.assertEqual(b.recv(3),b"rdp")
                b.sendall(b"ack")
                self.assertEqual(c.recv(3),b"ack")
                self.assertEqual(transport.open_channel.call_args.args[1],("127.0.0.1",3389))
            self.call("native",operation="disconnect",approved=True)
            self.assertIsNone(self.session.native_desktop)
            self.assertTrue(self.session.connected)

    def test_shadow_launch(self):
        self.report = "os=Darwin arch=arm64\nxpra console"
        self.session.device.username = "dev"
        self.session.device.host = "board.invalid"
        with patch.object(dp,"client",return_value="xpra"),patch.object(dp.subprocess,"Popen") as launch:
            self.call("native",operation="connect",approved=True,protocol="shadow")
            self.assertEqual(["xpra","shadow","ssh://dev@board.invalid:22/"],launch.call_args.args[0])
            self.session.device.host = "bad;input"
            with self.assertRaises(ValueError):
                self.call("native",operation="connect",approved=True,protocol="shadow")
            launch.assert_called_once()
