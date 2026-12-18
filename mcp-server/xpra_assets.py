"""Optional offline-to-host delivery of a pinned Xpra HTML5 client over SFTP.

Only static files under html5/ are copied. No setup.py, repository, package
signing key or third-party script is installed or executed by this module.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import shlex
import time
import urllib.request

_RELEASES = {
    "19": "69df75a52a6e2beb36a26bfa836439797cbbf461ee94a42874f003b7578680f9",
    "22.1": "6e875f7e5d418e8ab7f16f520fbb65b97a16125e3de1021b20e07c1e8a3aa34d",
}
_LIMIT = 4 * 1024 * 1024


def release(version):
    if not re.fullmatch(r"\d{1,3}\.\d{1,3}", version or ""):
        raise ValueError("未确定 Xpra 版本，无法选择网页客户端。")
    major = int(version.split(".")[0])
    if major < 4:
        raise ValueError("此 Xpra 版本需使用发行版的网页客户端。")
    return "22.1" if major >= 7 else "19"


def source(tag):
    if tag not in _RELEASES:
        raise ValueError("未识别的网页客户端版本。")
    return f"https://xpra.org/src/xpra-html5-{tag}.tar.xz"


class _ExactURL(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("官方客户端地址发生重定向，已停止下载。")


def download(tag):
    url = source(tag)
    try:
        started = time.monotonic()
        chunks = bytearray()
        with urllib.request.build_opener(_ExactURL()).open(url, timeout=20) as response:
            if response.status != 200 or response.geturl() != url:
                raise ValueError()
            while len(chunks) <= _LIMIT:
                block = response.read(65536)
                if not block:
                    break
                if time.monotonic() - started > 90:
                    raise TimeoutError()
                chunks.extend(block)
    except Exception:
        raise RuntimeError("本机下载 Xpra 网页客户端失败。请检查 xpra.org 网络连接、代理和证书。") from None
    if len(chunks) > _LIMIT or hashlib.sha256(chunks).hexdigest() != _RELEASES[tag]:
        raise RuntimeError("官方客户端 SHA-256 校验失败，未上传。")
    return bytes(chunks)


# Runs with the host's isolated system interpreter, including platform-python on EL8.
# Read once and hash those same bytes before parsing, even when a non-root SSH
# user supplied the staging file. No archive path/permission metadata is trusted.
_UNPACK = r"""
import hashlib, io, os, shutil, stat, sys, tarfile, tempfile
src, tag, digest = sys.argv[1:4]
with os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode): sys.exit(6)
    data = f.read(4194305)
if len(data) > 4194304 or hashlib.sha256(data).hexdigest() != digest: sys.exit(7)
base = "/usr/local/share/rda-xpra"
for path in ("/usr", "/usr/local", "/usr/local/share", base):
    if not os.path.lexists(path):
        os.mkdir(path, 0o755)
        os.chmod(path, 0o755)
    s = os.lstat(path)
    if not stat.S_ISDIR(s.st_mode) or s.st_uid or s.st_mode & 0o022: sys.exit(8)
dest = os.path.join(base, "www")
if os.path.lexists(dest): sys.exit(9)
stage = tempfile.mkdtemp(dir=base)
try:
    prefix = "xpra-html5-" + tag + "/html5/"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as archive:
        for m in archive:
            if not m.name.startswith(prefix) or m.isdir(): continue
            leaf = m.name[len(prefix):]
            if not m.isfile() or m.islnk() or any(x in ("", ".", "..") for x in leaf.split("/")): sys.exit(10)
            target = os.path.join(stage, leaf)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.extractfile(m) as reader, open(target, "xb") as out:
                shutil.copyfileobj(reader, out)
            os.chmod(target, 0o644)
    for required in ("index.html", "connect.html", "js/Utilities.js", "js/lib/jquery.js"):
        if not os.path.isfile(os.path.join(stage, required)): sys.exit(11)
    for root, dirs, files in os.walk(stage):
        os.chmod(root, 0o755)
    os.rename(stage, dest)
finally:
    if os.path.isdir(stage): shutil.rmtree(stage)
"""


def install_on_device(session, tag):
    """USB and UART have no SFTP. Download only the pinned archive on the device."""
    url = source(tag)
    # Same parser and digest as SSH. The URL/paths are local constants only.
    script = (
        'set -eu; umask 077; export PATH=/usr/bin:/bin; '
        'p=/usr/bin/python3; if [ ! -x "$p" ]; then p=/usr/libexec/platform-python; fi; '
        'test -x "$p" || exit 75; command -v curl >/dev/null || exit 74; '
        'tmp=$(mktemp /tmp/rda-xpra.XXXXXXXXXX); trap \'rm -f -- "$tmp"\' EXIT; '
        'curl -q --proto =https --fail --silent --max-time 120 --max-filesize 4194304 '
        + shlex.quote(url) + ' -o "$tmp" || exit 74; '
        '"$p" -I -S -c ' + shlex.quote(_UNPACK) + ' "$tmp" ' + tag + " " + _RELEASES[tag]
    )
    result = session.exec("/bin/sh -c " + shlex.quote(script), "/", 170)
    code = result.get("exit_code")
    if code == 74:
        raise RuntimeError("设备无法下载官方网页客户端，请检查 curl、HTTPS 证书和设备联网。")
    if code == 75:
        raise RuntimeError("设备缺少系统 Python 3，无法校验和安装网页客户端。")
    _check_install(code)


def install(session, tag, data, admin_required):
    if tag not in _RELEASES or hashlib.sha256(data).hexdigest() != _RELEASES[tag]:
        raise RuntimeError("网页客户端校验失败。")
    tmp = "/tmp/.rda-html5-" + secrets.token_hex(20)
    sftp = None
    created = False
    try:
        sftp = session.client.open_sftp()
        sftp.get_channel().settimeout(45)
        with sftp.open(tmp, "wx") as dest:
            created = True
            dest.set_pipelined(True)
            dest.write(data)
        command = ("set -eu; p=/usr/bin/python3; if [ ! -x \"$p\" ]; then p=/usr/libexec/platform-python; fi; "
                   "exec \"$p\" -I -c " + shlex.quote(_UNPACK) +
                   " " + tmp + " " + tag + " " + _RELEASES[tag])
        if admin_required:
            result = session.admin_exec(command, "/", 90, use_lease_secret=True)
        else:
            result = session.exec(command, "/", 90)
    except Exception:
        raise RuntimeError("通过 SSH 传送网页客户端失败，请检查 SFTP、管理员授权与设备空间。") from None
    finally:
        if sftp:
            try:
                if created:
                    sftp.remove(tmp)
            except Exception:
                pass
            sftp.close()
    _check_install(result.get("exit_code"))


def _check_install(code):
    if code == 7:
        raise RuntimeError("网页客户端校验失败，未安装。")
    if code == 9:
        raise RuntimeError("已有专用网页目录，已保留原文件。请检查 /usr/local/share/rda-xpra/www。")
    if code != 0:
        raise RuntimeError("网页客户端未安装。请检查系统 Python 3、xz 模块、校验和目录权限。")
