"""Exercise real Paramiko channels against an in-process peer. No devices or Internet required."""

import base64
import json
import os
import socket
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import server
import ssh_proxy


def basic(token):
    return base64.b64encode(("rda:" + token).encode("ascii"))


class NetworkRouteTests(unittest.TestCase):
    def test_vpn_ip_is_a_local_source_and_never_a_listening_address(self):
        with patch.object(socket, "socket") as bind, patch.object(socket, "create_connection") as dial:
            route = ssh_proxy.Route.choose("192.0.2.20")
            bind.return_value.__enter__.return_value.bind.assert_called_once_with(("192.0.2.20", 0))
            route.connect("example.org", 443, True)
            dial.assert_called_once_with(("example.org", 443), timeout=10, source_address=("192.0.2.20", 0))
            bind.return_value.__enter__.return_value.bind.side_effect = OSError("not local")
            with self.assertRaisesRegex(ValueError, "未绑定"):
                ssh_proxy.Route.choose("192.0.2.10")
        for malformed in ("0.0.0.0", "invalid", "224.0.0.1", "127.0.0.1:7890"):
            with self.assertRaises(ValueError):
                ssh_proxy.Route.choose(malformed)

    def test_only_loopback_proxies_are_chained(self):
        with patch.object(ssh_proxy, "_configured_proxies", return_value={"https": "http://example.org:8080"}):
            self.assertEqual(ssh_proxy.Route.choose("").kind, "system")
            with self.assertRaisesRegex(ValueError, "系统代理"):
                ssh_proxy.Route.choose("127.0.0.1")
        with patch.object(ssh_proxy, "_configured_proxies", return_value={"https": "http://user:pw@localhost:8080"}):
            with self.assertRaisesRegex(ValueError, "认证"):
                ssh_proxy.Route.choose("")
        with patch.object(ssh_proxy, "_configured_proxies", return_value={"all": "socks5h://localhost:1080"}):
            self.assertEqual(ssh_proxy.Route.choose("127.0.0.1"), ssh_proxy.Route("socks5", "127.0.0.1", 1080))

    def test_remote_dns_over_socks5(self):
        route = ssh_proxy.Route("socks5", "127.0.0.1", 1080)
        peer, upstream = socket.socketpair()
        with peer, upstream:
            peer.settimeout(2)
            upstream.settimeout(2)
            peer.sendall(b"\x05\x00\x05\x00\x00\x01" + bytes(6))
            with patch.object(socket, "create_connection", return_value=upstream) as dial:
                self.assertIs(route.connect("example.org", 443, True), upstream)
                dial.assert_called_once_with(("127.0.0.1", 1080), timeout=10)
            outgoing = b"\x05\x01\x00\x05\x01\x00\x03\x0bexample.org\x01\xbb"
            self.assertEqual(ssh_proxy._read_exact(peer, len(outgoing)), outgoing)


@unittest.skipIf(server.paramiko is None, "Paramiko is optional at import time")
class SSHProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = server.paramiko.RSAKey.generate(2048)

    def setUp(self):
        paramiko = server.paramiko
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        env = patch.dict(os.environ, {"RDA_CONFIG_DIR": config.name})
        env.start()
        self.addCleanup(env.stop)
        self.app = server.App()
        device = server.Device(id="test", name="test", kind="ssh", host="127.0.0.1")
        self.session = server.SSHSession("test-session", device, self.app.credentials)
        self.session.connected = True
        self.app.sessions.sessions[self.session.id] = self.session
        client, peer = socket.socketpair()
        self.peer = paramiko.Transport(peer)
        self.client = paramiko.Transport(client)
        self.addCleanup(self.peer.close)
        self.addCleanup(self.client.close)
        self.addCleanup(self.app.close)
        self.peer.add_server_key(self.key)
        self.sshd = paramiko.ServerInterface()
        self.sshd.check_auth_none = Mock(return_value=paramiko.AUTH_SUCCESSFUL)
        self.sshd.check_port_forward_request = Mock(return_value=22000)
        self.sshd.cancel_port_forward_request = Mock()
        self.peer.start_server(event=threading.Event(), server=self.sshd)
        self.client.start_client(timeout=3)
        self.client.auth_none("test")
        self.session.client = Mock()
        self.session.client.get_transport.return_value = self.client
        self.args = {"mode": "ssh", "device_id": "test", "session_id": self.session.id}
        self.settings = {}
        settings = patch.object(ssh_proxy, "_configured_proxies", return_value=self.settings)
        settings.start()
        self.addCleanup(settings.stop)

    def start(self):
        result = self.app.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": "remote_proxy_start", "arguments": self.args}})["result"]
        self.assertFalse(result.get("isError"), result)
        meta = result["_meta"]["remote_proxy"]
        self.assertNotIn(meta["token"], json.dumps(result["structuredContent"]))
        self.assertNotIn(meta["token"], json.dumps(result["content"]))
        self.sshd.check_port_forward_request.assert_called_once_with("127.0.0.1", 0)
        self.assertEqual(result["structuredContent"]["port"], 22000)
        self.assertFalse(result["structuredContent"]["lan_exposure"])
        return {**meta, **result["structuredContent"]}

    def channel(self, source="127.0.0.1"):
        channel = self.peer.open_forwarded_tcpip_channel((source, 1234), ("127.0.0.1", 22000))
        self.addCleanup(channel.close)
        channel.settimeout(3)
        return channel

    def listener(self):
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.settimeout(3)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        return listener, listener.getsockname()[1]

    def test_default_uses_ssh_without_a_lan_listener(self):
        del self.args["mode"]
        self.assertEqual(self.start()["mode"], "ssh")

    def test_loopback_http_upstream_tunnel_with_real_ssh_round_trip(self):
        listener, port = self.listener()
        self.settings["https"] = f"http://127.0.0.1:{port}"
        started = self.start()
        self.assertEqual(started["route"], "http")
        self.assertTrue(started["endpoint"].startswith("http://rda:"))
        self.assertIn(started["endpoint"], started["export_command"])
        self.assertIn(started["endpoint"], self.app.proxies.command_prefix(self.session.id))
        channel = self.channel()
        channel.sendall(b"CONNECT example.org:443 HTTP/1.1\r\nProxy-Authorization: Basic " +
                        basic(started["token"]) + b"\r\n\r\n")
        with listener.accept()[0] as upstream:
            upstream.settimeout(3)
            header, buffered = ssh_proxy._read_header(upstream)
            self.assertEqual(header, b"CONNECT example.org:443 HTTP/1.1\r\nHost: example.org:443")
            self.assertEqual(buffered, b"")
            upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            self.assertIn(b"200 Connection Established", ssh_proxy._read_header(channel)[0])
            channel.sendall(b"hello")
            self.assertEqual(ssh_proxy._read_exact(upstream, 5), b"hello")
            upstream.sendall(b"world")
            self.assertEqual(ssh_proxy._read_exact(channel, 5), b"world")
            self.app.sessions.disconnect(self.session.id)
            self.sshd.cancel_port_forward_request.assert_called_once_with("127.0.0.1", 22000)
            self.assertEqual(channel.recv(1), b"")
        self.assertEqual(self.app.proxies.command_prefix(self.session.id), "")
        self.assertNotIn(started["token"], self.app.proxies.redact_stream(started["endpoint"]))
        auth = basic(started["token"]).decode("ascii")
        self.assertNotIn(auth, self.app.proxies.redact_stream("Proxy-Authorization: Basic " + auth))

    def test_http_request_rewritten_without_proxy_credentials_or_pipelining(self):
        listener, port = self.listener()
        started = self.start()
        channel = self.channel()
        channel.sendall(f"GET http://127.0.0.1:{port}/path?q=1 HTTP/1.1\r\n".encode() +
                        b"Proxy-Authorization: Basic " + basic(started["token"]) + b"\r\n\r\n" +
                        b"GET http://elsewhere/ HTTP/1.1\r\nProxy-Authorization: secret\r\n\r\n")
        with listener.accept()[0] as upstream:
            upstream.settimeout(3)
            header, buffered = ssh_proxy._read_header(upstream)
            self.assertTrue(header.startswith(b"GET /path?q=1 HTTP/1.1"))
            self.assertNotIn(b"Proxy-Authorization", header)
            self.assertEqual(buffered, b"")
            upstream.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
            self.assertIn(b"204", ssh_proxy._read_header(channel)[0])

    def test_ssh_rejects_lan_origin_bad_auth_and_incompatible_mode(self):
        result = self.start()
        self.assertEqual(self.start()["proxy_id"], result["proxy_id"])
        # Paramiko can observe rejection before open_channel returns, or return
        # the channel first and surface EOF on the very next read.
        try:
            external = self.channel("192.0.2.1")
        except server.paramiko.SSHException:
            self.assertTrue(self.peer.is_active())
        else:
            self.assertEqual(external.recv(1), b"")
        channel = self.channel()
        channel.sendall(b"CONNECT example.org:443 HTTP/1.1\r\nProxy-Authorization: Basic wrong\r\n\r\n")
        self.assertIn(b"407", ssh_proxy._read_header(channel)[0])
        with self.assertRaises(server.RDAError):
            self.app.dispatch_tool("remote_proxy_start", {**self.args, "listen_host": "0.0.0.0"})
        with self.assertRaises(server.RDAError):
            self.app.dispatch_tool("remote_proxy_start", {**self.args, "mode": "socks5", "listen_host": "127.0.0.1"})
        self.session.exec = Mock(return_value={"stdout": "__RDA_PROXY_HEALTH__ rc=0 code=204"})
        self.assertTrue(self.app.proxies.health_check(self.session.id, self.session)["ok"])
        self.assertIn(result["endpoint"], self.session.exec.call_args.args[0])
        self.session.exec = Mock(side_effect=RuntimeError(result["endpoint"]))
        self.assertNotIn(result["token"], self.app.proxies.health_check(self.session.id, self.session)["error"])

    def test_no_lan_fallback_when_ssh_forward_refused(self):
        self.sshd.check_port_forward_request.return_value = False
        with self.assertRaisesRegex(server.RDAError, "AllowTcpForwarding"):
            self.app.dispatch_tool("remote_proxy_start", self.args)
        self.assertFalse(self.app.proxies.status(self.session.id)["active"])

    def test_idle_polls_release_short_echoes_and_redact_repeated_split_credentials(self):
        started = self.start()
        redact = self.app.proxies.redact_stream
        token = started["token"]
        auth = basic(token).decode("ascii")
        with patch.object(server.time, "time", side_effect=[1, 1.02, 1.06, 1.08, 1.10]):
            self.assertEqual(redact(auth[0], "keys"), "")
            self.assertEqual(redact("", "keys"), "")
            self.assertEqual(redact("", "keys"), auth[0])
            self.assertEqual(redact("", "keys"), "")
            self.assertEqual(redact("!", "keys"), "!")
        for secret in (token, auth):
            for split in (1, 3, 12, len(secret) - 1):
                output = redact(f"{secret} {secret[:split]}", "keys")
                output += redact(secret[split:] + "\n", "keys")
                self.assertNotIn(secret, output)
                self.assertEqual(output.count("<proxy-token-redacted>"), 2)


if __name__ == "__main__":
    unittest.main()
