"""Short-lived local port forward for a single managed desktop on a live SSH transport."""
from __future__ import annotations

import select
import socket
import socketserver
import threading
import hashlib
import http.client

# Local helper served only by the SSH forward. The plugin posts the credential
# to this exact frame and origin after a real Xpra login form becomes visible.
_LOGIN = b"""<!doctype html><meta charset=utf-8><title>Xpra</title>
<style>body{margin:0}iframe{width:100vw;height:100vh;border:0;display:block}</style>
<iframe src="/" title="Xpra HTML5"></iframe>
<script>
const client=document.querySelector("iframe");
function form(){
  const doc=client.contentDocument;
  if(!doc || doc.location.href!==location.origin+"/") return;
  const field=doc.querySelector('#login-overlay input#password[type=password]');
  const submit=doc.querySelector('#login-overlay #login_connect');
  if(field && submit && field.getClientRects().length && submit.getClientRects().length)
    return {field,submit};
}
let requested=false;
const timer=setInterval(()=>{
  if (!form()) {requested=false;return}
  if (!requested) {requested=true;parent.postMessage("rda-xpra-login","*")}
},250);
addEventListener("message",e=>{
  if(e.source!==parent || !requested || !/^[a-f0-9]{48}$/.test(e.data?.rdaPassword))return;
  const pair=form();
  if(!pair || pair.field.value)return;
  clearInterval(timer);
  pair.field.value=e.data.rdaPassword;
  pair.submit.click();
  pair.field.value="";
  client.contentWindow.focus();
});
</script>"""


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        if not server.slots.acquire(blocking=False):
            return
        channel = None
        try:
            self.request.settimeout(20)
            head = b""
            while b"\r\n\r\n" not in head:
                data = self.request.recv(8192)
                if not data or len(head) > 65536:
                    return
                head += data
            if head.startswith(b"GET /_rda_login HTTP/"):
                self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                                     b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
                                     b"Connection: close\r\nContent-Length: " + str(len(_LOGIN)).encode()
                                     + b"\r\n\r\n" + _LOGIN)
                return
            channel = server.channel(self.client_address)
            channel.settimeout(20)
            if server.legacy and head.startswith(b"GET /js/Client.js HTTP/"):
                # HTML5 v19 groups encodings in a dictionary. Xpra 4 expects
                # a flat list and dotted capability names in both hellos.
                channel.sendall(b"GET /js/Client.js HTTP/1.0\r\nHost: 127.0.0.1:14500\r\nConnection: close\r\n\r\n")
                response = http.client.HTTPResponse(channel)
                response.begin()
                js = response.read(2097152)
                if response.status != 200 or len(js) >= 2097152:
                    return
                if hashlib.sha256(js).hexdigest() == "dd8eb2b3f756994dd0ae06413e67c6ca474b716c0eaed39254b25b19ccc90963":
                    start = js.index(b'"encodings": {\n        "": this.supported_encodings,')
                    end = js.index(b'"encoding": this._get_encoding_caps()', start)
                    js = js[:start] + b"""
      "encodings": this.supported_encodings,
      "encodings.core": this.supported_encodings,
      "encodings.rgb_formats": this.RGB_FORMATS,
      "encodings.window-icon": ["png"],
      "encodings.cursor": ["png"],
      "encodings.packet": true,
      """ + js[end:]
                self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/javascript\r\nCache-Control: no-store\r\nConnection: close\r\nContent-Length: " + str(len(js)).encode() + b"\r\n\r\n" + js)
                return
            channel.sendall(head)
            while not server.stopping.is_set():
                readable, _, _ = select.select([self.request, channel], [], [], 0.5)
                for src in readable:
                    chunk = src.recv(65536)
                    if not chunk:
                        return
                    (channel if src is self.request else self.request).sendall(chunk)
        except Exception:
            # Closing a tab or losing the SSH connection ends both directions.
            return
        finally:
            server.slots.release()
            if channel is not None:
                channel.close()


class DesktopTunnel(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, transport):
        self.transport = transport
        self.legacy = False
        self.slots = threading.BoundedSemaphore(32)
        self.stopping = threading.Event()
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = "http://127.0.0.1:%d/" % self.server_address[1]
        try:
            self._thread = threading.Thread(target=self.serve_forever, args=(0.15,), daemon=True)
            self._thread.start()
        except Exception:
            self.server_close()
            raise

    def channel(self, origin):
        return self.transport.open_channel("direct-tcpip", ("127.0.0.1", 14500), origin, timeout=8)

    def probe(self):
        # Check the forwarded endpoint before ever handing a password to the UI.
        with socket.create_connection(self.server_address, timeout=10) as conn:
            conn.sendall(b"GET /index.html HTTP/1.0\r\nHost: 127.0.0.1:14500\r\nConnection: close\r\n\r\n")
            data = b""
            while len(data) < 65536:
                buf = conn.recv(8192)
                if not buf:
                    break
                data += buf
                if b"\r\n\r\n" in data and b"xpra" in data.partition(b"\r\n\r\n")[2].lower():
                    return data.split(b" ", 2)[1:2] == [b"200"]
        return False

    def close(self):
        self.stopping.set()
        self.shutdown()
        self.server_close()


def open_tunnel(session):
    from xpra_service import service_password

    with session.lock:
        if not session.connected or session.kind != "ssh":
            raise ValueError("远程桌面需要已连接的 SSH 会话。")
        secret = service_password(session)
        if not secret:
            raise ValueError("未获取到桌面密码，请重新检查桌面服务。")
        tunnel = session.xpra_tunnel
        try:
            transport = session.client.get_transport()
            if tunnel is not None and tunnel.transport is not transport:
                tunnel.close()
                tunnel = None
            if tunnel is None:
                tunnel = DesktopTunnel(transport)
                version = session.exec("/usr/bin/rpm -q --qf '%{VERSION}' xpra 2>/dev/null || /usr/bin/dpkg-query -W -f='${Version}' xpra 2>/dev/null", "/", 8)
                tunnel.legacy = str(version.get("stdout", "")).lower().strip().split(":")[-1].startswith("4.")
            if not tunnel.probe():
                raise OSError()
        except Exception:
            if tunnel:
                tunnel.close()
            session.xpra_tunnel = None
            raise RuntimeError("无法通过 SSH 访问桌面。请检查 SSH 端口转发权限、桌面服务与网页客户端。") from None
        session.xpra_tunnel = tunnel
        return {"url": tunnel.url, "desktop_password": secret}
