"""Native desktop clients and fixed, consent-bound SSH provisioners."""
import base64
import os
from pathlib import Path
import re
import select
import shutil
import socketserver
import subprocess
import sys
import threading

import xpra_planner


def ps(script):
    data = base64.b64encode(script.encode("utf-16le")).decode()
    return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + data


WINDOWS = ps(r"""
$ErrorActionPreference='Stop'
"os=Windows arch=$env:PROCESSOR_ARCHITECTURE"
$edition=(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').EditionID
if ($edition -match '^(Professional|Enterprise|Education|Server|IoTEnterprise)') {'rdp'}
elseif ($edition -match '^(Core|Starter)') {'home'}
if (Get-Command winget.exe -ErrorAction SilentlyContinue) {'winget'}
if ((Get-Command Xpra.exe -ErrorAction SilentlyContinue) -or (Test-Path "$env:ProgramFiles\Xpra\Xpra.exe")) {'xpra'}
if ([Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {'elevated'}
$r=Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
$w=Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp'
"port=$($w.PortNumber)"
if ($w.UserAuthentication -eq 1) {'nla'}
if ($r.fDenyTSConnections -eq 0) {'enabled'}
if ((Get-Service TermService).Status -eq 'Running' -and [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $w.PortNumber) {'listening'}
""")
ENABLE = ps(r"""
$ErrorActionPreference='Stop'
$k='HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
if ((Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').EditionID -notmatch '^(Professional|Enterprise|Education|Server|IoTEnterprise)') {exit 2}
if ((Get-ItemProperty "$k\WinStations\RDP-Tcp").UserAuthentication -ne 1) {exit 3}
if ((Get-ItemProperty 'HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services' -ErrorAction SilentlyContinue).fDenyTSConnections -eq 1) {exit 4}
Set-ItemProperty -Path $k -Name fDenyTSConnections -Value 0
Start-Service TermService
Start-Sleep -Seconds 2
""")
WIN_INSTALL = ps(r"""
$ErrorActionPreference='Stop'
winget.exe install --exact --id xpra-org.xpra --source winget --silent --disable-interactivity
exit $LASTEXITCODE
""")
MAC = """echo os=Darwin arch=$(uname -m)
if [ -x /Applications/Xpra.app/Contents/MacOS/Xpra ] || command -v xpra >/dev/null; then echo xpra; fi
if [ -w /Applications ] && [ "$(sw_vers -productVersion | cut -d. -f1)" -ge 12 ]; then echo macinstall; fi
if [ "$(stat -f%Su /dev/console)" = "$(id -un)" ]; then echo console; fi
exit 0"""
HASHES = {"arm64":"b1c76739dcb69a46a7ec25d022105f4b43ea9c7b3e2aa52072b44a9541417d84",
          "x86_64":"5bfaff0d6e7f6d107f8be676fdb5497f101446deed74d4a797db5fe8394af529"}
MAC_INSTALL = r"""
set -eu
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
test ! -e /Applications/Xpra.app
d=$(mktemp -d /tmp/rda-xpra.XXXXXXXX)
trap 'hdiutil detach "$d/mount" >/dev/null 2>&1 || true; rm -f "$d/app.dmg"; rmdir "$d" 2>/dev/null || true' EXIT
curl -q -fsS --proto '=https' --max-time 300 'https://xpra.org/dists/MacOS/ARCH/Xpra-ARCH-6.5.3-r0.dmg' -o "$d/app.dmg"
echo "HASH  $d/app.dmg" | shasum -a 256 -c -
hdiutil attach -readonly -nobrowse -mountpoint "$d/mount" "$d/app.dmg"
codesign --verify --deep --strict "$d/mount/Xpra.app"
spctl --assess --type execute "$d/mount/Xpra.app"
test ! -e /Applications/Xpra.app
ditto "$d/mount/Xpra.app" /Applications/Xpra.app
"""


def client(protocol):
    if protocol == "rdp":
        if sys.platform == "win32":
            exe = Path(os.environ["SystemRoot"]) / "System32/mstsc.exe"
            return str(exe) if exe.is_file() else None
        return shutil.which("xfreerdp3") or shutil.which("xfreerdp")
    path = (Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Xpra/Xpra.exe"
            if sys.platform == "win32" else Path("/Applications/Xpra.app/Contents/MacOS/Xpra"))
    if path.is_absolute() and path.is_file():
        return str(path)
    return shutil.which("xpra")


def describe(session, report, tokens):
    windows = report["system"] == "Windows"
    rdp = windows and "rdp" in tokens
    protocol = "rdp" if rdp else "shadow"
    installed = "xpra" in tokens
    port = next((int(x[5:]) for x in tokens if re.fullmatch(r"port=[0-9]{1,5}", x)), 0)
    if port > 65535:
        port = 0
    ready = bool(port and {"enabled","listening","nla"} <= tokens) if rdp else installed
    reason = ""
    action = ""
    if rdp and not ready:
        if not port or "nla" not in tokens:
            reason = "请在 Windows 核实 RDP 端口并启用网络级别身份验证（NLA）。"
        elif "elevated" not in tokens:
            reason = "请使用具有管理员权限的 Windows SSH 会话启用远程桌面。"
        else:
            action = "enable_rdp"
    elif not rdp and not installed:
        if windows and "winget" in tokens:
            action = "install_win_shadow"
        elif not windows and report["arch"] in HASHES and "macinstall" in tokens:
            action = "install_mac_shadow"
        else:
            reason = "需要可用的 WinGet，或手动安装 Xpra。" if windows else "需要 macOS 12+、支持的架构和 /Applications 写权限，或手动安装 Xpra。"
    if not windows and "console" not in tokens:
        report["details"].append("当前 SSH 用户未登录图形桌面，请先在 Mac 上登录并解锁。")
    if not rdp:
        report["details"].append("Shadow 共享现有桌面，要求图形会话已登录并解锁。原生 Xpra 会另行验证 SSH。")
        if windows:
            report["details"].append("Windows 家庭版不提供 RDP 主机。" if "home" in tokens else "未确认 Windows 版本支持 RDP，使用 Shadow。")
    else:
        report["details"].append("RDP 经当前 SSH 隧道转发。请在客户端核对证书并输入 Windows 凭据。")
    local = bool(client(protocol))
    if not local:
        report["details"].append("本机缺少 " + ("Microsoft 远程桌面或 FreeRDP" if rdp else "Xpra 原生客户端") + "，请先安装。")
    if reason:
        report["details"].append(reason)
    report["native"] = dict(protocol=protocol, ready=ready, action=action, port=port if rdp else 0,
                            local=local, opened=bool(getattr(session, "native_desktop", None)))
    report.update(state=("ready" if rdp else "installed") if ready else "missing" if action else "unsupported",
                  summary=("Windows RDP · " + ("已监听" if ready else "尚未就绪")) if rdp else
                  "Xpra Shadow · 共享已有桌面" + ("，已安装" if installed else "，缺少客户端"))
    report["checks"] = [dict(label="RDP" if rdp else "Shadow", status="ok" if ready else "missing",
                             detail=report["summary"])]
    report["instructions"] = [] if rdp else report["instructions"]
    return report


def inspect(session):
    import xpra_support
    from xpra_agent import annotate
    return annotate(session, xpra_support.check_xpra(session))


def deploy(session, args, job):
    from xpra_agent import _guard
    action = args["native_action"]
    job.log("正在复查系统、权限和协议。", 10)
    report = inspect(session)
    if report.get("native", {}).get("action") != action:
        raise RuntimeError("远程系统或部署方案已改变，请重新检测。")
    job.log("正在请求 Codex 核对已授权的部署动作。", 25)
    facts = {"system":report["system"], "protocol":report["native"]["protocol"], "action":action}
    if xpra_planner.decide(facts, [action]) != action:
        raise RuntimeError("部署已由 Agent 取消。")
    _guard(session, args)
    fresh = inspect(session)
    if fresh.get("native") != report["native"] or fresh.get("arch") != report["arch"]:
        raise RuntimeError("设备状态已改变，请重新检测。")
    if action == "enable_rdp":
        cmd = ENABLE
    elif action == "install_win_shadow":
        cmd = WIN_INSTALL
    elif action == "install_mac_shadow":
        arch = report["arch"]
        cmd = MAC_INSTALL.replace("ARCH", arch).replace("HASH", HASHES[arch])
    else:
        raise ValueError("不支持此部署动作。")
    job.log("使用原 SSH 会话执行已确认的操作。", 45)
    result = session.exec(cmd, "/", 600, omit_cwd=True)
    if result["exit_code"] != 0:
        raise RuntimeError({"enable_rdp":"启用失败，请检查管理员权限、组策略和 TermService。",
                            "install_win_shadow":"安装失败，请检查 WinGet 软件源、许可提示及管理员权限。",
                            "install_mac_shadow":"安装失败，请检查下载、签名、公证和应用目录权限。"}[action])
    job.log("复查服务或客户端安装状态。", 90)
    final = inspect(session)
    if not final.get("native", {}).get("ready"):
        raise RuntimeError("尚未检测到预期服务或应用，可能需要重新登录或检查系统策略。")
    return final


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        try:
            channel = server.transport.open_channel("direct-tcpip", ("127.0.0.1", server.port), self.client_address, timeout=8)
        except Exception:
            return
        try:
            while not server.done.is_set():
                for src in select.select([channel, self.request], [], [], .4)[0]:
                    data = src.recv(65536)
                    if not data:
                        return
                    (channel if src is self.request else self.request).sendall(data)
        except (OSError, EOFError):
            pass
        finally:
            channel.close()


class Forward(socketserver.ThreadingTCPServer):
    daemon_threads = True
    def __init__(self, transport, port):
        self.transport, self.port, self.done = transport, port, threading.Event()
        super().__init__(("127.0.0.1", 0), Relay)
        threading.Thread(target=self.serve_forever, args=(.2,), daemon=True).start()

    def close(self):
        self.done.set()
        self.shutdown()
        self.server_close()


def close(session):
    current = getattr(session, "native_desktop", None)
    if current:
        current.close()
        session.native_desktop = None


def control(session, args):
    if session.kind != "ssh" or not session.connected or args.get("approved") is not True:
        raise ValueError("请在已连接的 SSH 设备上确认操作。")
    with session.lock:
        if args.get("operation") == "disconnect":
            close(session)
            return {"opened":False}
        if args.get("operation") != "connect" or session.xpra_install_lock.locked():
            raise ValueError("当前不能连接，请等待部署完成。")
        native = inspect(session).get("native") or {}
        route = native.get("protocol")
        if not native.get("ready") or route != args.get("protocol") or not client(route):
            raise ValueError("请重新检测目标协议和本机客户端。")
        exe = client(route)
        if route == "rdp":
            if args.get("port") != native["port"]:
                raise ValueError("端口已变化，请重新检测。")
            if session.native_desktop:
                raise ValueError("本机隧道已打开，请先断开。")
            transport = session.client.get_transport()
            if not transport or not transport.is_active():
                raise ValueError("SSH 已断开，请重新连接。")
            relay = Forward(transport, native["port"])
            argv = [exe, "/v:127.0.0.1:" + str(relay.server_address[1])]
        else:
            d = session.device
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", d.username or "") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", d.host):
                raise ValueError("原生 Shadow 需要标准 SSH 用户名和主机名。")
            relay = None
            argv = [exe, "shadow", f"ssh://{d.username}@{d.host}:{int(d.port or 22)}/"]
        try:
            subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            if relay:
                relay.close()
            raise RuntimeError("本机原生桌面客户端无法启动。") from None
        session.native_desktop = relay
        return {"opened":True, "tunnel":bool(relay)}
