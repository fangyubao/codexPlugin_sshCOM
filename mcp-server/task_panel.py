"""One optional loopback view of a running stdio task's App.

The URL is a capability. Only the host's private panel metadata should receive it.
Never discover another panel by port, process, profile path or last-used device.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING
from urllib.parse import urlencode

if TYPE_CHECKING:
    from http.server import ThreadingHTTPServer
    from server import App


class TaskPanel:
    def __init__(self, app: App) -> None:
        self._app: App | None = app
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._url: str | None = None

    def url(self) -> str:
        """Open the listener at first use and reuse it for the lifetime of this task."""
        with self._lock:
            if self._app is None:
                raise RuntimeError("Remote Connections task has closed")
            if self._url is None:
                from local_web import create_server

                httpd, token = create_server(self._app, host="127.0.0.1", port=0)
                try:
                    query = urlencode({"standalone": "1", "task": "1", "token": token})
                    url = f"http://127.0.0.1:{httpd.server_port}/?{query}"
                    thread = threading.Thread(
                        target=httpd.serve_forever, args=(0.1,), daemon=True, name="rda-task-panel"
                    )
                    thread.start()
                except BaseException:
                    httpd.server_close()
                    raise
                self._thread, self._server, self._url = thread, httpd, url
            return self._url

    def close(self) -> None:
        """Stop accepting browser calls. Only the owning task closes the shared App."""
        with self._lock:
            self._app = None
            self._url = None
            server, thread = self._server, self._thread
            self._server = self._thread = None
            if server is not None:
                try:
                    server.shutdown()
                finally:
                    server.server_close()
                if thread is not None:
                    thread.join()
