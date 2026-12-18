"""Cache-only DNF preflight and scoped, opt-in Xpra repository remedies.

The solver receives a locally generated install command, never a command from
a model. No repository URL, raw package output or host identifier is returned.
"""
from __future__ import annotations

import re
import shlex

import xpra_packages


_PACKAGES = frozenset(xpra_packages._allowed("dnf"))
_DIAGNOSTICS = _PACKAGES | {"web-assets-filesystem", "js-jquery", "web-assets-devel"}
_REPOS = {"powertools": "PowerTools", "crb": "CRB"}
_NO_CACHE = "软件源本地索引不完整，请检查缓存和软件源。"
# A known repo ID is insufficient. Require the distribution's *local* package
# signing key and effective enabled/gpgcheck values as resolved by DNF itself.
_KEYS = {
    ("rocky", "8"): ("powertools", "RPM-GPG-KEY-rockyofficial"),
    ("rocky", "9"): ("crb", "RPM-GPG-KEY-Rocky-9"),
    ("almalinux", "8"): ("powertools", "RPM-GPG-KEY-AlmaLinux"),
    ("almalinux", "9"): ("crb", "RPM-GPG-KEY-AlmaLinux-9"),
}
_REPO_INSPECT = """
import dnf, os, stat, sys
repo_id, path = sys.argv[1:]
with dnf.Base() as base:
    base.conf.read()
    base.read_all_repos()
    repo = base.repos[repo_id]
    keys = repo.gpgkey
    if isinstance(keys, str):
        keys = [keys]
    s = os.stat(path)
    if (not repo.enabled and repo.gpgcheck and list(keys) == ["file://" + path] and
            stat.S_ISREG(s.st_mode) and s.st_uid == 0 and not s.st_mode & 0o022 and s.st_size):
        print("disabled-signed")
"""


def _result(state="unknown", missing=(), hint="", repo=""):
    return dict(state=state, missing=list(missing), hint=hint, temporary_repo=repo)


def _text(result):
    if isinstance(result, dict):
        return "\n".join(str(result.get(key) or "")[-32768:] for key in ("stdout", "stderr"))
    return result[-65536:] if isinstance(result, str) else ""


def parse_failure(result):
    """Only fixed dependency identifiers can cross the diagnostic boundary."""
    raw = _text(result)
    if re.search(r"avc:[ \t]+denied|selinux is preventing", raw, re.I):
        return _result(hint="SELinux 拒绝了软件包操作，请检查安全审计记录和文件标签，保留当前安全策略。")
    if re.search(r"gpg check failed|bad gpg signature|signature verification failed|public key .*not installed", raw, re.I):
        return _result(hint="软件包签名验证失败，请检查发行版签名密钥和软件源。")
    missing = []
    for match in re.finditer(r"(?:nothing provides |no match for argument:\s*|unable to find a match:\s*)(\S+)", raw, re.I):
        name = match[1]
        if name in _DIAGNOSTICS and name not in missing:
            missing.append(name)
    if "web-assets-filesystem" in missing:
        hint = ("Xpra 依赖 js-jquery，当前软件源缺少 web-assets-filesystem。"
                if "js-jquery" in raw else "当前软件源缺少 web-assets-filesystem。")
        return _result("missing", missing, hint)
    if missing:
        return _result("missing", missing, "当前软件源缺少 " + "、".join(missing) + "。")
    if re.search(r"nothing provides |conflicting requests|cannot install both|none of the providers can be installed", raw, re.I):
        return _result("missing", hint="软件包依赖存在缺项或冲突，请核实发行版软件源和版本。")
    if re.search(r"cache[- ]only enabled but no cache|no cache for", raw, re.I):
        return _result(hint=_NO_CACHE)
    return _result()


def _names(command):
    prefix = "/usr/bin/dnf -y install "
    if isinstance(command, str) and command.startswith(prefix):
        names = command[len(prefix):].split(" ")
        if len(names) == len(set(names)) and set(names) <= _PACKAGES:
            return " ".join(names)
    raise ValueError("只支持已核对的 DNF 桌面依赖安装命令。")


def _flags(repo):
    if not isinstance(repo, str) or repo not in _REPOS:
        raise ValueError("未识别的临时软件源。")
    return f"--enablerepo={repo} --setopt={repo}.gpgcheck=1"


def with_repo(command, repo):
    """Build only the exact approved transaction. Never persist repo changes."""
    return f"/usr/bin/dnf {_flags(repo)} -y install {_names(command)}"


def _resolve(run, names, repo=""):
    scope = _flags(repo) + " " if repo else ""
    result = run("LC_ALL=C /usr/bin/dnf -C --assumeno --setopt=assumeyes=0 " +
                 scope + "install " + names + " </dev/null 2>&1")
    diag = parse_failure(result)
    raw = _text(result)
    if (repo and diag["hint"] == _NO_CACHE and
            re.search(r"cache[- ]only enabled but no cache for ['\"]?" + re.escape(repo) + r"['\"]?\s*$",
                      raw, re.I | re.M)):
        diag["_uncached"] = True
    if diag["hint"]:
        return diag
    # DNF normally exits 1 on a successful dry run because of --assumeno.
    if (result.get("exit_code") == 0 or
            ("Dependencies resolved." in raw and "Transaction Summary" in raw and "Operation aborted." in raw)):
        return _result("ok")
    return _result()


def _signed_disabled(run, repo, key):
    # Enterprise Linux 8 may supply its DNF Python bindings via platform-python only.
    code = ("p=/usr/libexec/platform-python; [ -x \"$p\" ] || p=/usr/bin/python3; "
            "exec \"$p\" -I -B -c " + shlex.quote(_REPO_INSPECT) + " " +
            repo + " /etc/pki/rpm-gpg/" + key + " 2>/dev/null")
    result = run("/bin/sh -c " + shlex.quote(code))
    return result.get("exit_code") == 0 and result.get("stdout", "").strip() == "disabled-signed"


def preflight(session, report, command):
    """Test the signed plan using installed metadata only. Never elevate implicitly."""
    if report.get("manager") != "dnf" or not command:
        return _result()
    names = _names(command)

    def run(script):
        if report.get("uid") != "0" and session.kind == "ssh" and session.status().get("admin_active"):
            return session.admin_exec(script, "/", 45, use_lease_secret=True)
        return session.exec(script, "/", 45)

    try:
        diag = _resolve(run, names)
    except Exception:
        return _result(hint="无法完成 DNF 缓存预检，请检查连接和权限。")
    if diag["state"] != "missing" or not diag["missing"]:
        return diag
    candidate = _KEYS.get((report.get("distro"), str(report.get("release", "")).split(".")[0]))
    if not candidate:
        return diag
    repo, key = candidate
    if repo == "crb" and "web-assets-filesystem" in diag["missing"]:
        diag["hint"] += "请检查 AppStream 软件源和本地缓存。"
        return diag
    try:
        if not _signed_disabled(run, repo, key):
            return diag
        retry = _resolve(run, names, repo)
    except Exception:
        return diag
    # Enterprise Linux 8 provides web-assets-filesystem in PowerTools. A
    # disabled repo often has no metadata yet. Never call it a verified fix.
    known = (repo == "powertools" and diag["missing"] == ["web-assets-filesystem"]
             and retry["state"] == "unknown" and retry.get("_uncached"))
    if retry["state"] == "ok" or known:
        diag["temporary_repo"] = repo
        label = _REPOS[repo]
        detail = "缓存预检通过" if not known else "尚无本地索引，需在线验证"
        diag["hint"] += f"{label} 已禁用，{detail}。可仅为本次安装临时启用 {label}，保留签名校验。"
    return diag
