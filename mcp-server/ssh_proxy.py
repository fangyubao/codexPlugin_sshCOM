"""Per-session HTTP proxy on a loopback SSH remote forward. No local listening port."""

from __future__ import annotations

import base64
import contextlib
import hmac
import ipaddress
import re
import select
import socket
import struct
import threading
import time
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit


LOOPBACK = "127.0.0.1"
HEADER_LIMIT = 64 * 1024


def _configured_proxies():
    settings = urllib.request.getproxies()
    # On Windows, even a lone NO_PROXY variable suppresses registry discovery.
    if hasattr(urllib.request, "getproxies_registry"):
        settings = {**urllib.request.getproxies_registry(), **settings}
    return settings


@dataclass(frozen=True)
class Route:
    kind: str
    address: str = ""
    port: int = 0

    @classmethod
    def choose(cls, vpn_ip):
        if vpn_ip:
            try:
                address = ipaddress.IPv4Address(vpn_ip)
                if address.is_unspecified or address.is_multicast:
                    raise ValueError()
            except ValueError as exc:
                raise ValueError("请填写本机 VPN 网卡的 IPv4 地址，或留空自动选择。") from exc
            if not address.is_loopback:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                        probe.bind((vpn_ip, 0))
                except OSError as exc:
                    raise ValueError("本机未绑定此 VPN 地址，请确认 VPN 已连接，或留空自动选择。") from exc
                return cls("vpn_ip", vpn_ip)

        settings = _configured_proxies()
        for key in ("https", "all", "http", "socks"):
            value = settings.get(key)
            if not value:
                continue
            try:
                url = urlsplit(value if "://" in value else "http://" + value)
                host = LOOPBACK if url.hostname == "localhost" else url.hostname
                if not host or not ipaddress.ip_address(host).is_loopback:
                    continue
                if vpn_ip and host != vpn_ip:
                    continue
                port = url.port
            except ValueError:
                continue
            if url.username is not None or url.password is not None:
                raise ValueError("本机代理需要单独认证，请改用 VPN 系统路由或填写本机 VPN 网卡地址。")
            if url.scheme == "http":
                return cls("http", host, port or 80)
            if url.scheme in ("socks", "socks5", "socks5h"):
                return cls("socks5", host, port or 1080)
            raise ValueError("本机代理协议不受支持，请使用 HTTP 或 SOCKS5，或填写 VPN 网卡地址。")
        if vpn_ip:
            raise ValueError("没有检测到该回环地址上的系统代理，请检查 VPN 的系统代理设置。")
        return cls("system")

    def connect(self, host, port, tunnel):
        if self.kind in ("system", "vpn_ip"):
            source = (self.address, 0) if self.address else None
            return socket.create_connection((host, port), timeout=10, source_address=source)
        upstream = socket.create_connection((self.address, self.port), timeout=10)
        try:
            if self.kind == "socks5":
                _socks_connect(upstream, host, port)
            elif tunnel:
                target = _authority(host, port)
                upstream.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"))
                # Read only through the end of the CONNECT response. The server may
                # have sent the first bytes of the tunneled protocol in the same packet.
                response, _ = _read_header(upstream, 1)
                if not re.match(rb"HTTP/1\.[01] 2\d\d(?: |$)", response.split(b"\r\n", 1)[0]):
                    raise OSError("HTTP proxy failed to open tunnel")
            return upstream
        except Exception:
            upstream.close()
            raise


def _read_exact(sock, length):
    data = bytearray()
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ConnectionError("incomplete proxy reply")
        data.extend(chunk)
    return bytes(data)


def _socks_connect(sock, host, port):
    sock.sendall(b"\x05\x01\x00")
    if _read_exact(sock, 2) != b"\x05\x00":
        raise OSError("unsupported SOCKS5 authentication")
    try:
        address = ipaddress.ip_address(host)
        destination = (b"\x01" if address.version == 4 else b"\x04") + address.packed
    except ValueError:
        name = host.encode("idna")
        destination = b"\x03" + bytes([len(name)]) + name
    sock.sendall(b"\x05\x01\x00" + destination + struct.pack("!H", port))
    reply = _read_exact(sock, 4)
    if reply[:3] != b"\x05\x00\x00":
        raise OSError("SOCKS5 connection failed")
    size = {1: 4, 4: 16}.get(reply[3])
    if reply[3] == 3:
        size = _read_exact(sock, 1)[0]
    if not size:
        raise OSError("invalid SOCKS5 response")
    _read_exact(sock, size + 2)


def _read_header(sock, chunk_size=8192):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        if len(data) >= HEADER_LIMIT:
            raise ValueError("proxy header too large")
        chunk = sock.recv(min(chunk_size, HEADER_LIMIT - len(data)))
        if not chunk:
            raise ConnectionError("incomplete proxy header")
        data.extend(chunk)
    return bytes(data).split(b"\r\n\r\n", 1)


def _authority(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _request(header, token, http_upstream):
    """Validate one authenticated request, removing hop-by-hop and proxy credentials."""
    first, *lines = header.split(b"\r\n")
    method, target, version = first.decode("ascii").split(" ")
    if not re.fullmatch(r"[A-Z]+", method) or version not in ("HTTP/1.0", "HTTP/1.1"):
        raise ValueError("invalid request")
    headers = []
    credentials = b""
    length = None
    for line in lines:
        key, delim, value = line.partition(b":")
        if not delim or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9a-zA-Z-]+", key) or b"\r" in value or b"\n" in value:
            raise ValueError("invalid header")
        key = key.lower()
        if key == b"proxy-authorization":
            credentials = value.strip()
        elif key in (b"connection", b"proxy-connection", b"keep-alive", b"host"):
            continue
        elif key in (b"transfer-encoding", b"upgrade"):
            raise ValueError("unsupported HTTP framing")
        else:
            if key == b"content-length":
                if length is not None or not value.strip().isdigit():
                    raise ValueError("invalid length")
                length = int(value.strip())
            headers.append(line)
    expected = b"Basic " + base64.b64encode(("rda:" + token).encode("ascii"))
    if not hmac.compare_digest(credentials, expected):
        raise PermissionError("proxy authentication required")
    tunnel = method == "CONNECT"
    url = urlsplit("//" + target if tunnel else target)
    if (not tunnel and url.scheme != "http") or url.username is not None or url.fragment:
        raise ValueError("invalid destination")
    host = url.hostname or ""
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]+", host):
        raise ValueError("invalid host")
    port = url.port if url.port is not None else (443 if tunnel else 80)
    if not port:
        raise ValueError("invalid port")
    if tunnel:
        return host, port, None, None
    authority = _authority(host, port)
    path = url.path or "/"
    if url.query:
        path += "?" + url.query
    dest = ("http://" + authority if http_upstream else "") + path
    request = [f"{method} {dest} HTTP/1.1".encode("ascii"), f"Host: {authority}".encode("ascii"),
               *headers, b"Connection: close", b"", b""]
    return host, port, b"\r\n".join(request), length or 0


class SSHProxy:
    """Remote channel -> authenticated HTTP gateway -> system, HTTP or SOCKS5 route."""

    listen_host = advertise_host = LOOPBACK
    scheme = "http"
    mode = "ssh"

    def __init__(self, session, token, max_connections, idle_timeout, vpn_ip):
        self.token = token
        self.max_connections = max_connections
        self.idle_timeout = idle_timeout
        self.port = 0
        self.route = Route.choose(vpn_ip)
        self.transport = session.client.get_transport() if session.client else None
        self._lock = threading.Lock()
        self._channels = {}
        self._errors = 0
        self._stopped = threading.Event()

    @property
    def running(self):
        return bool(self.port and not self._stopped.is_set() and self.transport.is_active())

    def start(self):
        if not self.transport or not self.transport.is_active():
            raise ValueError("SSH 连接已断开，请重新连接设备。")
        try:
            self.port = self.transport.request_port_forward(LOOPBACK, 0, handler=self._accept)
        except Exception as exc:
            raise ValueError("设备未允许 SSH 反向转发，请检查 SSH 服务端的 AllowTcpForwarding 和账户权限。") from exc
        if not self.port or not (0 < self.port <= 65535):
            self.stop()
            raise ValueError("设备未能分配 SSH 转发端口。")

    def status(self):
        running = self.running
        with self._lock:
            return {
                "mode": "ssh", "protocol": "http", "route": self.route.kind,
                "active": running, "running": running, "status": "running" if running else "stopped",
                "port": self.port, "listen_host": LOOPBACK, "endpoint_host": LOOPBACK,
                "lan_exposure": False, "requires_user_confirmation": False,
                "max_connections": self.max_connections, "idle_timeout": self.idle_timeout,
                "active_connections": len(self._channels), "client_errors": self._errors,
            }

    def stop(self):
        with self._lock:
            if self._stopped.is_set():
                return
            self._stopped.set()
            channels = list(self._channels.items())
        for channel, upstream in channels:
            for connection in (channel, upstream):
                if connection is not None:
                    with contextlib.suppress(OSError, EOFError):
                        connection.close()
        if self.port and self.transport.is_active():
            self.transport.cancel_port_forward(LOOPBACK, self.port)

    def _accept(self, channel, origin, listener):
        # Called on Paramiko's transport thread. Do not block SSH while reading a request.
        with self._lock:
            if (self.running and len(self._channels) < self.max_connections and
                    origin[0] in (LOOPBACK, "::1") and listener == (LOOPBACK, self.port)):
                self._channels[channel] = None
                threading.Thread(target=self._serve, args=(channel,), daemon=True, name="rda-ssh-proxy").start()
                return
        channel.close()

    def _serve(self, channel):
        upstream = None
        try:
            channel.settimeout(15)
            header, buffered = _read_header(channel)
            try:
                host, port, plain, remaining = _request(header, self.token, self.route.kind == "http")
            except PermissionError:
                channel.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="RDA"\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                return
            except ValueError:
                channel.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                return
            try:
                upstream = self.route.connect(host, port, plain is None)
            except (OSError, ValueError):
                channel.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                raise
            with self._lock:
                if self._stopped.is_set():
                    return
                self._channels[channel] = upstream
            if plain is None:
                channel.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                upstream.sendall(plain)
                buffered = buffered[:remaining]
                remaining -= len(buffered)
            if buffered:
                upstream.sendall(buffered)
            self._relay(channel, upstream, remaining)
        except (OSError, ValueError, EOFError):
            with self._lock:
                self._errors += 1
        finally:
            with self._lock:
                self._channels.pop(channel, None)
            if upstream is not None:
                upstream.close()
            channel.close()

    def _relay(self, channel, upstream, remaining):
        # Paramiko Channel.fileno() is a readiness signal, not a writable socket.
        # Limit cleartext HTTP to one request so a second proxy token cannot reach the origin.
        last = time.monotonic()
        while not self._stopped.is_set():
            inputs = [upstream] if remaining == 0 else [upstream, channel]
            ready, _, _ = select.select(inputs, [], [], 0.5)
            if time.monotonic() - last > self.idle_timeout:
                return
            for source in ready:
                chunk = source.recv(65536)
                if not chunk:
                    return
                if source is channel:
                    if remaining is not None:
                        chunk = chunk[:remaining]
                        remaining -= len(chunk)
                    upstream.sendall(chunk)
                else:
                    channel.sendall(chunk)
                last = time.monotonic()
