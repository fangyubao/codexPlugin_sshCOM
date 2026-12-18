"""Codex chooses the next action, never the shell syntax, target or secrets."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import xpra_packages

_ACTIONS = {"deploy", "temporary_powertools", "temporary_crb", "refresh", "verify", "stop",
            "enable_rdp", "install_win_shadow", "install_mac_shadow"}
_KNOWN = set().union(*(xpra_packages._allowed(m) for m in ("apt", "dnf", "yum", "zypper", "pacman")))
_KNOWN.update(("web-assets-filesystem", "js-jquery", "web-assets-devel"))


def executable():
    """Prefer native executables. Never interpolate a cmd/PowerShell wrapper."""
    if os.name == "nt":
        native = shutil.which("codex.exe")
        if native:
            return [native]
        launcher, node = shutil.which("codex.cmd"), shutil.which("node.exe")
        if launcher and node:
            script = Path(launcher).parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            if script.is_file():
                return [node, str(script)]
    else:
        native = shutil.which("codex")
        if native:
            return [native]
    return []


def _choice(value, allowed):
    return value if isinstance(value, str) and value in allowed else "unknown"


def facts(route, report, service, diag, tried, failure):
    """Use closed vocabularies. Even OS-release and dnf output are untrusted."""
    package = report.get("install") or report.get("assetInstall") or {}
    version = str(report.get("release", ""))
    return {
        "transport": _choice(route, ("ssh", "adb", "serial")),
        "distribution": _choice(report.get("distro"), ("rocky", "almalinux", "centos", "fedora",
                                "rhel", "ubuntu", "debian", "arch", "opensuse", "opensuse-leap", "opensuse-tumbleweed")),
        "release": version if re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){0,2}", version) else "unknown",
        "arch": _choice(report.get("arch"), ("x86_64", "amd64", "aarch64", "arm64", "armv7l", "riscv64", "i686")),
        "manager": _choice(report.get("manager"), ("dnf", "yum", "apt", "pacman", "zypper")),
        "packages": [x for x in package.get("packages", []) if x in _KNOWN],
        "missing_from_index": [x for x in report.get("unavailable", []) if x in _KNOWN],
        "html5_fallback": bool(report.get("assetInstall")),
        "ready": report.get("state") == "ready",
        "service": {k: service.get(k) is True for k in ("supported", "configured", "active", "enabled")},
        "solver": _choice(diag.get("state"), ("missing", "ok", "unknown")),
        "dependencies": [item for item in diag.get("missing", []) if item in _KNOWN],
        "temporary_repo": _choice(diag.get("temporary_repo"), ("powertools", "crb")),
        "attempted": [a for a in tried if a in _ACTIONS],
        "failure": _choice(failure, ("none", "index", "dependency", "network", "package", "verification")),
    }


def _prompt(snapshot, choices):
    if snapshot.get("protocol") in ("rdp", "shadow"):
        return ("Review a prechecked and user-approved SSH desktop operation. No tools or commands. "
                "Choose enable_rdp for Windows RDP with NLA, install_win_shadow for Windows Shadow, "
                "install_mac_shadow for macOS Shadow. Stop if mismatched. " + json.dumps(snapshot))
    return (
        "Act as the deployment agent for one connected Linux device. The plugin alone holds the real session. "
        "Choose the next action using the diagnostic facts. Only listed actions are authorized. "
        "Do not call any tools, read files, run a shell, generate commands, or output extra fields. "
        "Goal: deploy an authenticated headless Xpra desktop bound to loopback using this connection. "
        "deploy installs the selected packages if needed, configures, starts and verifies the service. "
        "temporary_powertools and temporary_crb do the same but use ONLY a prechecked signed distribution "
        "repository temporarily for this transaction; favor the matching one when solving a missing dependency. "
        "A separately verified html5_fallback resolves a missing xpra-html5 and is compatible with deploy. "
        "refresh refreshes current package indexes without enabling any additional repository, then rechecks. "
        "verify checks an already deployed service. Prefer a valid deployment or verification over a refresh. "
        "If no useful authorized action exists, choose stop. A stop must never be used to claim success.\n"
        + json.dumps({"facts": snapshot, "allowed_actions": choices}, ensure_ascii=True, sort_keys=True)
    )


def decide(snapshot, choices):
    choices = sorted(set(choices) | {"stop"})
    if not set(choices) <= _ACTIONS:
        raise ValueError("未知的部署动作。")
    command = executable()
    if not command:
        raise RuntimeError("未找到本机 Codex CLI。请安装并登录 Codex 后重试，或改用本地部署。")
    schema = {"type": "object", "additionalProperties": False,
              "properties": {"action": {"type": "string", "enum": choices}}, "required": ["action"]}
    try:
        with tempfile.TemporaryDirectory(prefix="rda-decision-") as folder:
            root = Path(folder)
            (root / "schema.json").write_text(json.dumps(schema), encoding="ascii")
            argv = [*command, "exec", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
                    "--skip-git-repo-check", "--output-schema", "schema.json", "-o", "result.json", "--color", "never"]
            for key in ("shell_tool", "unified_exec", "apps", "plugins", "hooks", "multi_agent"):
                argv += ["-c", "features." + key + "=false"]
            argv += ["-c", 'web_search="disabled"', "-"]
            completed = subprocess.run(argv, cwd=folder, input=_prompt(snapshot, choices).encode("utf-8"),
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if completed.returncode:
                error = completed.stderr.lower()
                if any(word in error for word in (b"401", b"not logged", b"login required", b"not authenticated")):
                    raise RuntimeError("本机 Codex 尚未登录或授权已过期，请登录后重试。")
                if b"unexpected argument" in error or b"unknown option" in error:
                    raise RuntimeError("当前 Codex CLI 不支持受限部署，请升级后重试。")
                if b"429" in error or b"usage limit" in error:
                    raise RuntimeError("本机 Codex 调用额度不足或过于频繁，请稍后再试。")
                raise RuntimeError("本机 Codex 调用失败。请检查 CLI 登录、模型访问与网络连接，或使用本地部署。")
            output = root / "result.json"
            if not output.is_file() or output.is_symlink() or output.stat().st_size > 512:
                raise ValueError()
            result = json.loads(output.read_text(encoding="utf-8"))
            if type(result) is not dict or set(result) != {"action"} or result["action"] not in choices:
                raise ValueError()
            return result["action"]
    except subprocess.TimeoutExpired:
        raise RuntimeError("等待 Codex 决策超时，请检查本机网络。没有提交新的设备操作。") from None
    except (UnicodeError, ValueError):
        raise RuntimeError("未收到有效的 Codex 部署决策，已停止。") from None
    except OSError:
        raise RuntimeError("无法启动本机 Codex 或读取部署结果。请检查 CLI 和临时目录。") from None
