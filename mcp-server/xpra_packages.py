"""Read cached Linux package indexes and build session-bound Xpra installation plans.

The probe only returns package names and versions. All executable paths, options
and package arguments used for installation come from the local allowlists.
"""

from __future__ import annotations

import hashlib
import hmac
import re


APT_PACKAGES = ("xpra", "xpra-server", "xpra-x11", "xpra-html5", "xvfb", "xauth", "fluxbox", "python3-pil")
_RPM = {"xvfb": "xorg-x11-server-Xvfb", "xauth": "xorg-x11-xauth", "python3-pil": "python3-pillow"}
_NAMES = {
    "apt": {},
    "dnf": _RPM,
    "yum": _RPM,
    "pacman": {"xvfb": "xorg-server-xvfb", "xauth": "xorg-xauth", "python3-pil": "python-pillow"},
    "zypper": {**_RPM, "xauth": "xauth", "python3-pil": "python3-Pillow"},
}
_INSTALL = {
    "apt": "/usr/bin/apt-get -y --no-remove install",
    "dnf": "/usr/bin/dnf -y install",
    "yum": "/usr/bin/yum -y install",
    "pacman": "/usr/bin/pacman -S --needed --noconfirm",
    "zypper": "/usr/bin/zypper --non-interactive --no-refresh install",
}
_SOURCES = {
    "apt": "检查 APT 软件源和设备架构。请管理员确认软件源后更新索引，再重新检测。",
    "dnf": "请检查 DNF 软件源与缓存。在 Rocky Linux、RHEL 或 CentOS 上可请管理员核实对应版本的 EPEL 源。",
    "yum": "请检查 YUM 软件源与缓存，在支持的系统上可请管理员核实对应版本的 EPEL 源。",
    "pacman": "请管理员核实 Arch 软件源、设备架构和系统更新状态，避免单独刷新数据库导致部分升级。",
    "zypper": "请管理员核实 openSUSE 发行版、软件源及本地缓存，再重新检测。",
}


def _allowed(manager):
    aliases = _NAMES[manager]
    return tuple(aliases.get(name, name) for name in APT_PACKAGES) + ("openbox", "icewm", "xterm")


# No source command is run on /etc/os-release. Do not refresh repositories or
# populate new indexes during the automatic check on every SSH connection.
PACKAGE_PROBE = r"""
if command -v awk >/dev/null; then
    awk -F= '$1=="ID" || $1=="VERSION_ID" {
        gsub(/"/,"",$2); print ($1=="ID" ? "distro=" : "release=") $2
    }' /etc/os-release
    if [ -x /usr/bin/apt-get ] && [ -x /usr/bin/apt-cache ]; then
        echo apt
        /usr/bin/dpkg-query -W -f='version=${Version}\n' xpra
        /usr/bin/apt-cache -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= policy @apt@ |
            awk '/^[^ ]+:$/ {name=$1; sub(/:$/, "", name)} $1=="Candidate:" && $2!="(none)" {print "pkg=" name "=" $2}'
    elif [ -x /usr/bin/zypper ]; then
        echo zypper
        /usr/bin/rpm -q --qf 'version=%{VERSION}\n' xpra | awk '/^version=/ {print}'
        /usr/bin/zypper --non-interactive --no-refresh search -s -x -t package @zypper@ |
            awk -F'|' '{gsub(/[[:space:]]/,""); if ($3=="package" && $1 !~ /^i/) print "pkg=" $2 "=" $4}'
    elif [ -x /usr/bin/dnf ] || [ -x /usr/bin/yum ]; then
        /usr/bin/rpm -q --qf 'version=%{VERSION}\n' xpra | awk '/^version=/ {print}'
        /usr/bin/rpm -q --quiet epel-release && echo epel
        if [ -x /usr/bin/dnf ]; then
            echo dnf
            /usr/bin/dnf -C -q --assumeno list --available @dnf@
        else
            echo yum
            /usr/bin/yum -C -q list available @yum@
        fi | awk '
            /^(dnf|yum)$/ {print; next}
            /^[^[:space:]]+\.[^[:space:]]+/ {
                name=$1; sub(/\.[^.]+$/, "", name)
                if (NF>1) {print "pkg=" name "=" $2; name=""}
                next
            }
            name && NF {print "pkg=" name "=" $1; name=""}'
    elif [ -x /usr/bin/pacman ]; then
        echo pacman
        /usr/bin/pacman -Q xpra | awk '$1=="xpra" {print "version=" $2}'
        /usr/bin/pacman -Si @pacman@ |
            awk '$1=="Name" {name=$3} $1=="Version" && name {print "pkg=" name "=" $3; name=""}'
    fi
fi
"""
for _manager in _INSTALL:
    PACKAGE_PROBE = PACKAGE_PROBE.replace(f"@{_manager}@", " ".join(_allowed(_manager)))


def _field(tokens, name):
    return next((token.split("=", 1)[1] for token in tokens
                 if re.fullmatch(name + r"=[A-Za-z0-9_.-]{1,48}", token)), "")


def detect(report, tokens):
    """Record bounded release metadata and collect available versions for each known package."""
    managers = set(_INSTALL).intersection(tokens)
    manager = managers.pop() if len(managers) == 1 else ""
    report.update(manager=manager, distro=_field(tokens, "distro"), release=_field(tokens, "release"),
                  epel="epel" in tokens, unavailable=[], assetInstall=None)
    candidates = {}
    if manager:
        allowed = _allowed(manager)
        for token in sorted(tokens):
            match = re.fullmatch(r"pkg=([A-Za-z0-9-]+)=([a-zA-Z0-9._:+~^-]{1,128})", token)
            if match and match[1] in allowed:
                candidates.setdefault(match[1], []).append(match[2])
    return candidates


def _plan(report, session, candidates, names, asset):
    manager = report["manager"]
    if any(name not in _allowed(manager) for name in names):
        raise ValueError("未知的桌面依赖。请重新检测。")
    command = " ".join((_INSTALL[manager], *names)) if names else ""
    identity = (session.id, session.device.id, session.kind, report["arch"], report["uid"], report["distro"],
                report["release"], report["version"], manager, asset, command, [candidates[p] for p in names])
    plan_id = hmac.new(session.panel_input_token.encode(), repr(identity).encode(), hashlib.sha256).hexdigest()
    return {"id": plan_id, "command": command, "manager": manager, "packages": names,
            "adminRequired": report["uid"] != "0"}


def plan_install(report, session, tokens, packages, candidates):
    """Resolve logical dependencies into a fixed install command, or provide concrete next steps."""
    instructions = report["instructions"]
    if session.kind == "serial":
        instructions.append("串口共用登录终端。如需 Agent 部署，请先登录 Linux 并停在空闲的 root 提示符。也可改用 SSH。")
        return
    manager = report["manager"]
    if not manager:
        instructions.append("未识别到可用的 APT、DNF、YUM、Pacman 或 Zypper。请检查包管理器和 awk，或手动安装。")
        return
    names = []
    for package in packages:
        # Fedora/EPEL, Arch and openSUSE may bundle X11 and server modules in
        # xpra itself. Never assume those files exist after installation.
        if (manager != "apt" and package in ("xpra-server", "xpra-x11") and
                package not in candidates and "xpra" in packages):
            continue
        if package == "fluxbox":
            package = next((p for p in ("fluxbox", "openbox", "icewm") if p in candidates), package)
        names.append(_NAMES[manager].get(package, package))
    if "fluxbox" in names and "terminal" not in tokens and "xterm" in candidates:
        names.append("xterm")
    if (manager in ("dnf", "yum") and report["version"].startswith("4.") and "pillow" not in tokens
            and "python3-pillow" in candidates and "python3-pillow" not in names):
        names.append("python3-pillow")
    unavailable = [p for p in names if p not in candidates]
    report["unavailable"] = unavailable
    if unavailable:
        hint = _SOURCES[manager]
        if manager in ("dnf", "yum") and report["epel"]:
            hint = "已安装 EPEL 源配置包。请检查软件源的启用状态、设备架构和缓存。"
        instructions.append(f"当前 {manager.upper()} 索引缺少 " + "、".join(unavailable) + "。" + hint)
    if not report["uid"].isdigit() or (report["uid"] != "0" and session.kind != "ssh"):
        instructions.append("当前连接缺少可用的管理员权限。请切换到有安装权限的 SSH 账号或由设备管理员手动安装。")
        return
    if not unavailable:
        report["install"] = _plan(report, session, candidates, names, False)
    elif unavailable == ["xpra-html5"] and report["version"] and int(report["version"].split(".")[0]) >= 4:
        # Only the explicit deployment flow can approve the separately pinned
        # HTML5 asset. The legacy package-only button must never choose it.
        names.remove("xpra-html5")
        report["assetInstall"] = _plan(report, session, candidates, names, True)
