"""Protocol-level tests run without connecting to devices or creating profiles."""

from io import BytesIO, StringIO
import json
import unittest
from unittest.mock import Mock, patch

import mcp_transport
import server


class TransportTests(unittest.TestCase):
    def setUp(self):
        # Use real App wrappers without instantiating session or credential stores.
        self.app = server.App.__new__(server.App)
        self.app.audit = Mock()
        self.app.dispatch_tool = Mock()

    def send(self, method, **params):
        return self.app.handle({"jsonrpc": "2.0", "id": "test", "method": method, "params": params})

    def test_framing_utf8_and_invalid_inputs(self):
        request = {"method": "ping", "id": "终端"}
        frame = server.json_text(request).encode()
        stream = BytesIO(
            b"broken\n\xff\n[]\nContent-Length: bad\n"
            + f"content-length: {len(frame)}\r\nContent-Type: application/json\r\n\r\n".encode()
            + frame + frame + b"\n"
        )
        self.assertEqual(list(mcp_transport.iter_requests(stream)), [request, request])

    def test_initialize_notifications_and_errors(self):
        self.assertIsNone(self.send("notifications/initialized"))
        self.assertIsNone(self.send("notifications/cancelled"))
        response = self.send("initialize", protocolVersion="custom")["result"]
        self.assertEqual(response["protocolVersion"], "custom")
        self.assertEqual(response["serverInfo"]["version"], server.SERVER_VERSION)
        self.assertEqual(self.send("ping")["result"], {})
        self.assertEqual(self.send("prompts/list")["result"], {"prompts": []})
        self.assertEqual(self.send("unknown")["error"]["code"], -32601)
        self.assertEqual(self.send("resources/read", uri="file:///not-panel")["error"]["code"], -32000)
        with self.assertRaises(server.RDAError):
            self.app.resource_read("other")
        with patch.object(server, "tools", return_value=["fixture"]):
            self.assertEqual(self.send("tools/list")["result"], {"tools": ["fixture"]})

    def test_app_only_fields_and_error_envelopes(self):
        for tool, key, group in (
            ("remote_proxy_start", "token", "remote_proxy"),
            ("remote_open_shell", "panel_token", "remote_shell"),
            ("remote_clipboard_read", "text", "remote_clipboard"),
        ):
            with self.subTest(tool=tool):
                self.app.dispatch_tool.return_value = {key: "sensitive", "ok": True}
                result = self.send("tools/call", name=tool)["result"]
                self.assertEqual(result["_meta"][group][key], "sensitive")
                self.assertEqual(result["structuredContent"], {"ok": True})
                self.assertEqual(json.loads(result["content"][0]["text"]), {"ok": True})
        self.app.dispatch_tool.side_effect = server.RDAError("failure")
        result = self.send("tools/call", name="remote_exec")["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"], "failure")
        self.app.audit.record.assert_called_once_with("remote_exec", None, {"error": "failure"}, ok=False)

    def test_stdio_uses_legacy_hooks_and_closes_after_handler_failure(self):
        app = Mock()
        requests = [{"id": 1}, {"id": 2}, {"id": 3}]
        app.handle.side_effect = [RuntimeError("bad"), None, {"id": 3, "result": "串口"}]
        output = StringIO()
        with patch.object(server, "App", return_value=app), \
             patch.object(server, "iter_requests", return_value=requests), \
             patch.object(server.sys, "stdout", output), patch.object(server.sys, "stderr", StringIO()):
            self.assertEqual(server.main(), 0)
        failure, success = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(failure["error"]["code"], -32603)
        self.assertEqual(failure["id"], 1)
        self.assertEqual(success, {"id": 3, "result": "串口"})
        app.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
