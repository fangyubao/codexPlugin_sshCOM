"""Link-local multicast service discovery for the device picker."""
import ipaddress
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from queue import SimpleQueue

import psutil


def interfaces(local):
    stats = psutil.net_if_stats()
    options = []
    for name, addresses in psutil.net_if_addrs().items():
        if name not in stats or not stats[name].isup:
            continue
        for a in addresses:
            if a.family != socket.AF_INET or not a.netmask:
                continue
            interface = ipaddress.IPv4Interface(f"{a.address}/{a.netmask}")
            if any(interface.ip in block for block in local) and interface.network.prefixlen < 32:
                options.append({"name": name, "ip": a.address, "network": str(interface.network)})
    return options


def ssdp(address):
    found = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((address, 0))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        sock.sendto(b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\nMX: 1\r\nST: ssdp:all\r\n\r\n',
                    ("239.255.255.250", 1900))
        end = time.monotonic() + 1.6
        sock.settimeout(.2)
        while time.monotonic() < end:
            try:
                data, peer = sock.recvfrom(4096)
            except socket.timeout:
                continue
            if data.startswith(b"HTTP/1.1 200 ") and b"\r\nst:" in data.lower():
                found.add(peer[0])
    return dict.fromkeys(found, "")


def mdns(address):
    from zeroconf import Zeroconf, ServiceBrowser, IPVersion, ServiceStateChange
    pending = SimpleQueue()
    found = {}

    def changed(zeroconf, service_type, name, state_change):
        if state_change == ServiceStateChange.Added:
            pending.put((service_type, name))

    services = ["_ssh._tcp.local.", "_workstation._tcp.local.", "_sftp-ssh._tcp.local.",
                "_http._tcp.local.", "_device-info._tcp.local.", "_smb._tcp.local."]
    with Zeroconf(interfaces=[address], ip_version=IPVersion.V4Only) as zc:
        browser = ServiceBrowser(zc, services, handlers=[changed])
        try:
            end = time.monotonic() + 2.3
            while time.monotonic() < end:
                if pending.empty():
                    time.sleep(.04)
                    continue
                info = zc.get_service_info(*pending.get(), timeout=300)
                if info:
                    for ip in info.parsed_addresses(IPVersion.V4Only):
                        found[ip] = (info.server or "").rstrip(".")[:100]
        finally:
            browser.cancel()
    return found


def browse(address):
    results, errors = {}, []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for label, job in [("mDNS", pool.submit(mdns, address)), ("SSDP", pool.submit(ssdp, address))]:
            try:
                for ip, name in job.result().items():
                    item = results.setdefault(ip, {"ip": ip, "sources": [], "hostname": name})
                    item["sources"].append(label)
            except Exception as exc:
                errors.append(f"{label} 查询失败（{type(exc).__name__}）")
    return results, errors
