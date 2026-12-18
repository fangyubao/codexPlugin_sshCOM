"""Passive IPv4 inventory. Only read the local ARP table."""
import ipaddress
import re
import subprocess
import sys
from pathlib import Path

LOCAL = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")))
ENTRY = re.compile(r"^\s*(?:[?]\s+)?\(?([0-9.]+)\)?\s+(?:at\s+|0x\w+\s+0x\w+\s+)?((?:[a-f0-9]{1,2}[:-]){5}[a-f0-9]{1,2})(?:\s|$)", re.I)


def parse(table):
    rows = set()
    for line in table.splitlines():
        match = ENTRY.match(line)
        if not match:
            continue
        try:
            ip = ipaddress.IPv4Address(match[1])
        except ValueError:
            continue
        mac = bytes(int(x, 16) for x in re.split("[:-]", match[2]))
        if any(ip in net for net in LOCAL) and any(mac) and not mac[0] & 1:
            rows.add((ip, mac))
    return [{"ip": str(ip), "mac": mac.hex(":").upper()} for ip, mac in sorted(rows)]


def read_neighbors():
    try:
        if sys.platform.startswith("linux"):
            table = Path("/proc/net/arp").read_text(errors="replace")
        else:
            command = ["arp.exe", "-a"] if sys.platform == "win32" else ["/usr/sbin/arp", "-an"]
            table = subprocess.check_output(command, timeout=5, stderr=subprocess.DEVNULL).decode("ascii", "replace")
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("无法读取本机 ARP 缓存，请检查系统权限和网络工具。") from exc
    return {"neighbors": parse(table)}


def discover(address=None):
    try:
        import lan_services
        options = lan_services.interfaces(LOCAL)
    except (ImportError, OSError):
        return {**read_neighbors(), "warning": "无法枚举网卡，请检查本机 psutil 依赖。仅显示缓存。"}
    if not options:
        return {**read_neighbors(), "warning": "未找到可用的私有 IPv4 网卡，仅显示缓存。"}
    selected = next((item for item in options if item["ip"] == address), options[0])
    if address and selected["ip"] != address:
        raise ValueError("所选网卡已断开，请重新打开搜索窗口。")
    network = ipaddress.ip_network(selected["network"])
    own = {item["ip"] for item in options}
    rows, errors = lan_services.browse(selected["ip"])
    try:
        for cached in read_neighbors()["neighbors"]:
            rows.setdefault(cached["ip"], {"sources":[]}).update(cached)
    except RuntimeError as exc:
        errors.append(str(exc))
    visible = [row for ip, row in rows.items() if ip not in own and
               ipaddress.ip_address(ip) in network and any(ipaddress.ip_address(ip) in n for n in LOCAL)]
    visible.sort(key=lambda row: (not row["sources"], ipaddress.ip_address(row["ip"])))
    return {"neighbors": visible, "interfaces": options, "selected": selected["ip"],
            "warning": " · ".join(errors)}
