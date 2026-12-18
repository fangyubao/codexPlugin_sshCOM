"""Xpra prerequisites for the current console, independent of the HTTPS viewer.

Checks never start Xpra, change package indexes, or contact a network address.
Only a complete, session-bound plan made from the fixed package list can
be installed. Neither a command nor package names are accepted from the UI.
"""

from __future__ import annotations

import hmac
import re
import secrets
import shlex
import time

import xpra_packages
import desktop_protocols

_PACKAGES = xpra_packages.APT_PACKAGES
_DESKTOPS = ("startxfce4", "startlxqt", "startlxde", "mate-session", "fluxbox", "openbox", "icewm")
_WEBROOTS = ("/usr/share/xpra/www", "/usr/local/share/xpra/www", "/usr/local/share/rda-xpra/www")

# Keep the console version short and single-line for UART input buffers. Run
# inside sh so no variables, functions or directory changes affect the user.
_BASIC = """
echo os=$(uname -s) arch=$(uname -m) uid=$(id -u)
if [ -x /system/bin/getprop ] || [ -n "$ANDROID_ROOT" ]; then echo android; exit 0; fi
for x in xpra Xvfb xauth {desktops}; do command -v "$x" >/dev/null && echo "$x"; done
for p in {roots}; do [ -r "$p/index.html" ] && echo html root=$p; done
for p in /usr/lib/python*/dist-packages/xpra /usr/lib*/python*/site-packages/xpra /usr/local/lib/python*/*-packages/xpra; do
if [ -r "$p/server/__init__.py" ]; then
if [ -r "$p/x11/desktop/desktop_server.py" ]; then echo desktop; elif [ -r "$p/x11/desktop_server.py" ]; then echo desktop legacy; fi
fi
[ -r "$p/../PIL/Image.py" ] && echo pillow
done
""".format(desktops=" ".join(_DESKTOPS), roots=" ".join(_WEBROOTS))

_EXTRA = r"""
if [ -x /Applications/Xpra.app/Contents/MacOS/Xpra ]; then echo xpra; fi
for x in xterm x-terminal-emulator xfce4-terminal mate-terminal lxterminal konsole gnome-terminal; do
    if command -v "$x" >/dev/null; then echo terminal; break; fi
done
if command -v Xorg >/dev/null || [ -x /usr/lib/xorg/Xorg ]; then
    for p in /usr/lib*/xorg/modules/drivers/dummy_drv.so; do [ -r "$p" ] && echo dummy; done
fi
if [ -r /proc/net/tcp ] && command -v awk >/dev/null; then
    cat /proc/net/tcp /proc/net/tcp6 | awk '$2 ~ /:38A4$/ && $4 == "0A" {listen=1} END {print listen ? "listening" : "idle"}'
fi
""" + xpra_packages.PACKAGE_PROBE



def _serial_probe(session):
    # Split marker literals in the command, so even a wrapped/echoed command
    # cannot masquerade as a valid reply. Don't run package queries over UART.
    nonce = secrets.token_hex(6)
    start, end = "BEGIN" + nonce, "END" + nonce
    script = _BASIC.strip().replace("do\n", "do ").replace("then\n", "then ").replace("\n", "; ")
    command = f"echo BEGIN'{nonce}'; sh -c {shlex.quote(script)}; echo END'{nonce}'"
    with session.lock:
        session.write(command, append_newline=True)
        deadline = time.monotonic() + 8
        data = ""
        while time.monotonic() < deadline and len(data) < 65536:
            data += session.read(wait_ms=0, low_latency=True)
            if end in data:
                lines = data.splitlines()
                if start in lines and end in lines and lines.index(start) < lines.index(end):
                    return "\n".join(lines[lines.index(start) + 1:lines.index(end)])
                break
            time.sleep(0.03)
    return ""


def _probe(session):
    if session.kind == "serial":
        return _serial_probe(session)
    if session.kind == "ssh":
        os_result = session.exec("uname -s", "/", 6, omit_cwd=True)
        if os_result["exit_code"] != 0 or os_result["stdout"].strip().upper().startswith(("MINGW","CYGWIN","MSYS","WINDOWS")):
            win = session.exec(desktop_protocols.WINDOWS, "/", 15, omit_cwd=True)
            if win["exit_code"] == 0 and "os=Windows " in win["stdout"]:
                session.windows_shell = True
            return win["stdout"] if win["exit_code"] == 0 else ""
        if os_result["stdout"].strip() == "Darwin":
            return session.exec(desktop_protocols.MAC, "/", 10, omit_cwd=True)["stdout"]
    script = "export LC_ALL=C\n" + _BASIC + _EXTRA + "\necho complete"
    command = "sh -c " + shlex.quote(script) + " </dev/null 2>/dev/null"
    result = (session.exec(command, "/", 15, omit_cwd=True) if session.kind == "ssh"
              else session.exec(command, timeout=15))
    output = result["stdout"]
    if result["exit_code"] == 0 and {"android", "complete"}.intersection(output.split()):
        return output
    return ""


def _version(tokens):
    # An installed executable may be custom. Never infer its version from
    # a different package in the cache or run an unverified binary.
    prefix = "version=" if "xpra" in tokens else "pkg=xpra="
    versions = set()
    for token in tokens:
        match = re.fullmatch(prefix + r"(?:[0-9]+:)?([0-9]{1,3})\.([0-9]{1,3})[a-zA-Z0-9._:+~^-]*", token)
        if match:
            versions.add(tuple(map(int, match.groups())))
    if len(versions) == 1:
        return versions.pop()
    return None


def _linux(report, session, tokens, uid):
    checks = report["checks"]
    packages = []
    desktop = next((name for name in _DESKTOPS if name in tokens), None)
    version = _version(tokens)
    candidates = xpra_packages.detect(report, tokens)
    report.update(uid=uid, desktop=desktop or "", version=".".join(map(str, version)) if version else "",
                  xvfb="Xvfb" in tokens, htmlRoot=next((p for p in _WEBROOTS if "root=" + p in tokens), ""))
    # Ubuntu / Debian distro packages bundle the desktop server and HTML5
    # assets. Version 3.x lists its Pillow runtime as a recommendation.
    debian = "debian" in tokens or report["distro"] in ("ubuntu", "debian")
    bundled = (report["manager"] == "apt" and debian and version and version[0] in (3, 5) and "xpra" not in tokens and
               not {"xpra-server", "xpra-x11", "xpra-html5"}.intersection(candidates))

    def check(label, found, ok, missing, *needed):
        checks.append({"label": label, "status": "ok" if found else "missing",
                       "detail": ok if found else missing})
        if not found:
            packages.extend(needed)

    check("Xpra", "xpra" in tokens, "已找到命令", "未在 PATH 找到 xpra", "xpra")
    check("X11 桌面服务", "desktop" in tokens, "检测到服务端和桌面模块",
          "常用安装目录未找到服务端或桌面模块", *(("xpra-server", "xpra-x11") if not bundled else ()))
    check("HTML5 客户端", "html" in tokens, "检测到网页入口", "常用目录未找到 xpra-html5",
          *(("xpra-html5",) if not bundled else ()))
    if "legacy" in tokens or (version and version[0] == 3):
        check("图像编码", "pillow" in tokens, "已找到 Pillow", "旧版 Xpra 需要 Python Pillow", "python3-pil")
    manual = "dummy" in tokens and "Xvfb" not in tokens
    check("虚拟显示", report["xvfb"] or (manual and not report["manager"]),
          "Xvfb" if report["xvfb"] else "Xorg + dummy，可手动启动",
          "已检测到 Xorg + dummy，可手动启动。自动部署需要 Xvfb" if manual else "自动部署需要 Xvfb", "xvfb")
    check("显示授权", "xauth" in tokens, "已找到 xauth", "未找到 xauth", "xauth")
    check("桌面环境", desktop, desktop, "未识别到常用桌面或窗口管理器，可使用 Fluxbox", "fluxbox")
    if "listening" in tokens:
        port = "有进程监听，尚未验证 Xpra、TLS 或登录"
    elif "idle" in tokens:
        port = "未监听，请启动服务或使用实际配置的端口"
    else:
        port = "无法读取监听状态，请确认实际服务地址"
    checks.append({"label": "TCP 14500", "status": "info", "detail": port})
    report["listener"] = "listening" if "listening" in tokens else "idle" if "idle" in tokens else "unknown"
    if packages:
        report.update(state="missing", summary="待补齐或确认 " + "、".join(
            check["label"] for check in checks if check["status"] == "missing"))
        xpra_packages.plan_install(report, session, tokens, packages, candidates)
        report["details"].append("自定义路径、独立 Web 服务或其他桌面环境可能需要手动核实。")
    else:
        summary = {
            "idle": "依赖齐全，默认端口未监听。请启动服务或填写实际端口。",
            "listening": "依赖齐全，默认端口有服务。请连接以验证 Xpra 身份和登录权限。",
            "unknown": "已检测到独立桌面依赖，仍需验证服务和登录。",
        }
        report.update(state="ready", summary=summary[report["listener"]])
    report["details"].append("仅检查设备依赖与默认端口，不会启动服务或开放端口。")
    bind = "--bind-wss='LAN_IP:14500,auth=file(filename=/path/to/password)'"
    if "legacy" in tokens or (version and version < (6, 5)):
        bind = "--bind-wss=LAN_IP:14500 --wss-auth=file:filename=/path/to/password"
    elif not version:
        report["instructions"].append("示例适用于 Xpra 6.5 及以上。旧版本请按该版本说明配置 WSS 身份验证。")
    mode = "desktop" if version and version >= (7, 0) else "start-desktop"
    html = report["htmlRoot"] or "on"
    report["instructions"].extend([
        "已有服务可直接使用 HTTPS 地址。首次启动请以普通用户运行，替换显示号、局域网地址和证书路径。密码文件只允许本人读取，末尾不要换行。",
        f"xpra {mode} :100 --start-child={desktop or 'fluxbox'} --html={html} {bind} "
        "--ssl-cert=/path/to/cert.pem --ssl-key=/path/to/key.pem",
        "仅允许可信客户端访问。用证书匹配的 HTTPS 域名和实际端口登录。"
    ])
    if "legacy" in tokens or (version and version[0] == 3):
        report["instructions"].append(
            "Xpra 3.x 登录页超时时，请检查浏览器是否在等待客户端证书。仅在新建的密码认证服务不使用双向 TLS 时，"
            "可在上例中加 --ssl-client-verify-mode=none。也可使用支持 WebSocket 的 HTTPS 反向代理。")


def check_xpra(session, *, confirm_serial=False, admin_cache=False):
    if not session.connected:
        raise ValueError("设备连接已断开，请重新连接。")
    report = {"state": "unknown", "summary": "尚未确认远程桌面环境", "checks": [], "details": [],
              "system": "", "arch": "", "install": None, "instructions": [],
              "host": session.device.host if session.kind == "ssh" else ""}
    if session.kind == "serial" and confirm_serial is not True:
        report["summary"] = "请先确认串口已登录空闲的 Linux 命令行，再执行检测。"
        return report
    if session.kind not in ("serial", "ssh", "adb"):
        report.update(state="unsupported", summary="当前接口未提供可用的系统命令行。")
        return report
    try:
        output = _probe(session)
    except Exception as exc:
        timeout = any(word in str(exc).lower() for word in ("timed out", "timeout"))
        report["summary"] = "检测超时，请检查设备响应后重试。" if timeout else "读取设备信息失败，请检查连接与命令执行权限。"
        return report
    match = re.search(r"(?m)^os=([A-Za-z0-9_.-]{1,32}) arch=([A-Za-z0-9_.-]{1,48})(?: uid=([0-9]+))?\s*$", output)
    if not match:
        report["summary"] = "未收到完整的系统信息，请确认已登录系统且可执行命令。"
        return report
    system, arch, uid = match.groups("")
    tokens = set(output.split())
    report.update(system=system, arch=arch)
    if "android" in tokens:
        report.update(system="Android", state="unsupported",
                      summary="检测到 Android 系统，常规 ADB 环境不提供 Xpra 独立 X11 桌面。")
    elif system == "Linux":
        if (admin_cache and session.kind == "ssh" and uid.isdigit() and uid != "0"
                and {"dnf", "yum"}.intersection(tokens) and session.status().get("admin_active")):
            # An authorized DNF refresh populates the system cache. A regular
            # user's empty cache can otherwise hide the newly available plan.
            script = "export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C\n" + xpra_packages.PACKAGE_PROBE
            index = session.admin_exec("/bin/sh -c " + shlex.quote(script), "/", 45, use_lease_secret=True)
            entries = set(index.get("stdout", "").split())
            if index.get("exit_code") != 0 or not (entries & tokens & {"dnf", "yum"}):
                raise RuntimeError("无法读取管理员的软件包缓存，请检查授权与软件源。")
            tokens = {t for t in tokens if not t.startswith("pkg=")}
            tokens.update(t for t in entries if t.startswith("pkg="))
        _linux(report, session, tokens, uid)
    elif system in ("Darwin", "Windows"):
        found = "xpra" in tokens
        report.update(system="macOS" if system == "Darwin" else system,
                      state="installed" if found else "unsupported",
                      summary="已检测到 Xpra，仅可共享现有桌面。" if found else "未找到 Xpra，该系统仅支持共享现有桌面。")
        report["checks"].append({"label": "Xpra", "status": "ok" if found else "missing",
                                 "detail": "已检测到程序" if found else "常用安装位置未检测到程序"})
        report["instructions"].append("请使用官方安装包，在已登录的图形会话中开启 Shadow 并配置带身份验证的 HTTPS 服务。")
        if system == "Darwin":
            report["instructions"].append("请在 macOS 系统设置中授予屏幕录制与辅助功能权限。")
        if session.kind == "ssh":
            desktop_protocols.describe(session, report, tokens)
    else:
        report.update(state="unsupported", summary="此系统暂不支持自动检查独立桌面。请确认 X11 与 Xpra 服务。")
    if system == "Linux":
        report["protocol"] = "xpra"
    elif report.get("native"):
        report["protocol"] = report["native"]["protocol"]
    return report


def _failure(result):
    # Do not expose untrusted command output, proxy credentials or repository URLs.
    message = (result.get("stderr", "") + result.get("stdout", "")).lower()
    for words, hint in (
        (("sudo", "permission denied", "operation not permitted"), "当前管理员授权不可用，请重新授权或由管理员在终端安装。"),
        (("could not get lock", "unable to acquire", "unable to lock", "another app", "locked by"),
         "设备软件管理器正忙，请等待其他安装结束。"),
        (("no space left", "enough free space"), "设备可用存储空间不足。"),
        (("failed to fetch", "resolving", "could not connect", "failed to download", "failed retrieving"),
         "下载失败，请检查设备网络、DNS 和软件源。"),
        (("gpg check", "signature", "public key", "not signed"), "签名验证失败。请联系管理员核实软件源及其签名密钥。"),
        (("unmet dependencies", "held broken", "unable to locate", "no match", "target not found", "nothing provides"),
         "请检查设备的软件包索引与依赖。"),
    ):
        if any(word in message for word in words):
            return hint
    return "请在设备终端检查软件源、安装日志和系统权限，再重新检测。"


def install_xpra(session, *, plan_id):
    """Called with the session installation lock held after panel confirmation."""
    if session.kind not in ("ssh", "adb") or not isinstance(plan_id, str) or not re.fullmatch("[0-9a-f]{64}", plan_id):
        raise ValueError("当前连接没有可用的安装方案。")
    plan = check_xpra(session)["install"]
    if not plan or not hmac.compare_digest(plan["id"], plan_id) or not session.connected:
        raise ValueError("设备状态或安装方案已变化，请重新检测并确认。")
    # Avoid a second prompt on the shared console and bounded-channel
    # deadlocks when a package manager prints more than an SSH window of output.
    command = ("export LC_ALL=C DEBIAN_FRONTEND=noninteractive; "
               f"log=$({plan['command']} </dev/null 2>&1); rc=$?; "
               'printf "%s" "$log" | tail -c 4096; exit "$rc"')
    if plan["adminRequired"]:
        if not session.status().get("admin_active"):
            raise RuntimeError("需要当前 SSH 会话的管理员授权。")
        result = session.admin_exec(command, "/", 600, use_lease_secret=True)
    elif session.kind == "ssh":
        result = session.exec(command, "/", 600)
    else:
        result = session.exec("sh -c " + shlex.quote(command), timeout=600)
    if result.get("exit_code") != 0:
        from xpra_solver import parse_failure
        raise RuntimeError("安装失败。" + (parse_failure(result)["hint"] or _failure(result)))
    return check_xpra(session)
