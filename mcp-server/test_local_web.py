import json
import os
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen

import local_web
import server


class LocalWebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        os.environ["RDA_CONFIG_DIR"] = self.temp.name
        self.app = server.App()
        self.httpd, self.token = local_web.create_server(self.app, port=0, token="test-local-token")
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.close()
        self.temp.cleanup()
        os.environ.pop("RDA_CONFIG_DIR", None)

    def test_health_and_static_ui_do_not_require_token(self):
        with urlopen(self.base + "/health") as response:
            payload = json.loads(response.read())
        self.assertEqual(payload["mode"], "standalone")
        with urlopen(self.base + "/") as response:
            html = response.read().decode("utf-8")
        self.assertIn("Remote Connections", html)
        self.assertIn("standalone", html)

    def test_tool_call_requires_loopback_token_and_matches_mcp_shape(self):
        body = json.dumps({"id": 1, "name": "remote_list_devices", "arguments": {}}).encode()
        unauthenticated = Request(self.base + "/api/call", data=body, headers={"Content-Type": "application/json"})
        with self.assertRaises(Exception) as caught:
            urlopen(unauthenticated)
        self.assertIn("HTTP Error 401", str(caught.exception))
        request = Request(self.base + "/api/tools/call", data=body, headers={"Content-Type": "application/json", "X-RDA-Token": self.token})
        with urlopen(request) as response:
            payload = json.loads(response.read())
        self.assertEqual(payload["jsonrpc"], "2.0")
        self.assertIn("result", payload)
        self.assertIn("devices", payload["result"]["structuredContent"])


if __name__ == "__main__":
    unittest.main()
