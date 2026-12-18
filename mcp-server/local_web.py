"""Loopback HTTP entry point for the standalone Remote Device Agent UI.

This process intentionally uses only the Python standard library and the existing ``App``
implementation.  It is a local companion to the stdio MCP server: no Codex task, model turn,
or Internet connection is needed to open the UI or connect to a device.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from server import App


MAX_BODY_BYTES = 2 * 1024 * 1024


class LocalWebHandler(BaseHTTPRequestHandler):
    app: App
    token: str
    ui_root: Path

    server_version = "RemoteDeviceAgentLocal/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        # Device credentials and command output must never be written to a web-server log.
        return

    def _json(self, status: int, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        # The token is required even though the service binds to loopback.  This prevents an
        # unrelated local page from issuing commands through a browser's ambient localhost access.
        supplied = self.headers.get("X-RDA-Token", "")
        return bool(supplied) and secrets.compare_digest(supplied, self.token)

    def _html(self) -> None:
        path = self.ui_root / "index.html"
        if not path.exists():
            self._json(500, {"error": "UI resource is not installed"})
            return
        payload = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/health":
            self._json(200, {"ok": True, "mode": "standalone", "authenticated": bool(self.headers.get("X-RDA-Token"))})
            return
        if path in ("/", "/index.html"):
            self._html()
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/api/call", "/api/tools/call"):
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not self._authorized():
            # Closing a socket with unread POST data can reset the connection
            # on Windows before the client receives the 401. Drain small bodies
            # without parsing or dispatching them, with a short time limit.
            if 0 < length <= 65536:
                self.connection.settimeout(0.5)
                try:
                    self.rfile.read(length)
                except OSError:
                    pass
            self._json(401, {"error": "invalid or missing local token"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._json(413, {"error": "request body is empty or too large"})
            return
        try:
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
            name = str(request.get("name") or "").strip()
            arguments = request.get("arguments") or {}
            if not name or not isinstance(arguments, dict):
                raise ValueError("name and object arguments are required")
            result = self.app.handle({"jsonrpc": "2.0", "id": request.get("id", 1), "method": "tools/call", "params": {"name": name, "arguments": arguments}})
            self._json(200, result)
        except Exception as exc:
            self._json(400, {"error": str(exc)})


def create_server(app: Optional[App] = None, host: str = "127.0.0.1", port: int = 0, token: Optional[str] = None) -> tuple[ThreadingHTTPServer, str]:
    service = app or App()
    secret = token or secrets.token_urlsafe(24)
    ui_root = Path(__file__).resolve().parent.parent / "ui"

    class BoundHandler(LocalWebHandler):
        pass

    BoundHandler.app = service
    BoundHandler.token = secret
    BoundHandler.ui_root = ui_root
    httpd = ThreadingHTTPServer((host, port), BoundHandler)
    httpd.daemon_threads = True
    httpd.rda_app = service  # type: ignore[attr-defined]
    httpd.rda_token = secret  # type: ignore[attr-defined]
    return httpd, secret


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Start the standalone Remote Device Agent web UI")
    parser.add_argument("--host", default="127.0.0.1", help="loopback bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=0, help="HTTP port, or 0 for a free port")
    parser.add_argument("--open", action="store_true", help="open the local UI in the default browser")
    args = parser.parse_args(argv)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("standalone mode only binds to loopback")
    app = App()
    httpd, token = create_server(app, args.host, args.port)
    host, port = httpd.server_address[:2]
    url = f"http://127.0.0.1:{port}/?standalone=1&token={token}"
    print(json.dumps({"url": url, "host": host, "port": port, "token": token, "mode": "standalone"}, ensure_ascii=False), flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
