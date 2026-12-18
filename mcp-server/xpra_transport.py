"""Run the plugin's fixed Xpra steps on the already selected Linux console.

SSH uses its own command channels. ADB uses the existing pinned shell transport.
UART shares a tty with the user's terminal. Never enter it without an explicit
idle-prompt confirmation, and never send a script before a Linux root handshake.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import re
import secrets
import shlex
import threading
import time

_ERRORS = {
    "os": "当前设备没有可用的 Linux 命令行。Android、引导和烧录模式不支持独立桌面部署。",
    "uid": "USB ADB 和 UART 部署需要已登录的 Linux root 命令行，请在设备端授权后重试。",
    "tools": "串口部署需要 sh、stty、timeout、base64 和 sha256sum，请检查设备上的工具。",
    "data": "串口数据不完整或校验失败，未执行此命令。请检查波特率与连接。",
}
_LOST = "部署使用的设备已断开或连接已更换，请重新选择设备。"
_BUSY = "串口正忙，请等待当前操作结束后重试。"
_UNCERTAIN = "无法确认上次串口命令的结果。请确认已回到空闲的 Linux 提示符并重新连接。"

# Keep the nonce out of literal frame lines, even on terminals with local echo.
_GATE = r'''
end(){ printf "\n%s:E:%s\n" "$n" "$1"; exit 0; };
[ "$(uname -s)" = Linux ] && [ ! -x /system/bin/getprop ] && [ -z "$ANDROID_ROOT" ] || end os;
[ "$(id -u)" = 0 ] || end uid;
cd / || end os;
'''

# Only this short, fixed receiver reaches the interactive shell. Each payload
# line is a shell comment if the receiver exits unexpectedly. The watchdog
# restores terminal echo on an abandoned transfer. No remote temp files.
_RECEIVE = r'''
printf "\n%s:R\n" "$1" >&2;
while IFS= read -r line; do
  case "$line" in
    "#.") exit 0;;
    "#-") exit 1;;
    "#"*) printf "%s" "${line#?}"; printf "%s:A\n" "$1" >&2;;
    *) exit 1;;
  esac;
done;
exit 1
'''

_UART = _GATE + r'''
for x in base64 sha256sum timeout; do command -v "$x" >/dev/null || end tools; done;
m=$(stty -g) || end tools;
trap "stty $m" 0;
trap "exit 1" HUP INT TERM;
stty -echo || end tools;
f=; timeout --help 2>&1 | grep -q foreground && f=--foreground;
p=$(timeout $f "$3" sh -c @reader@ sh "$n") || end data;
stty "$m" || end tools;
trap - 0;
h=$(printf "%s" "$p" | sha256sum);
[ "${h%% *}" = "$2" ] || end data;
q=$(printf "%s" "$p" | base64 -d) || end data;
printf "%s:B\n" "$n";
sh -c "$q" </dev/null 2>&1;
end "$?"
'''
_UART = " ".join(_UART.split()).replace("@reader@", shlex.quote(" ".join(_RECEIVE.split())))


@contextmanager
def console_guard(session):
    """Reserve UART across an entire job in its worker thread, or one command."""
    raw = session.raw if isinstance(session, _Console) else session
    if raw.kind != "serial":
        yield
        return
    owner = threading.get_ident()
    if getattr(raw, "xpra_console_owner", None) == owner:
        yield
        return
    if getattr(raw, "xpra_console_busy", False) or not raw.lock.acquire(timeout=2):
        raise RuntimeError(_BUSY)
    try:
        raw.xpra_console_busy = True
        raw.xpra_console_owner = owner
        yield
    finally:
        raw.xpra_console_owner = None
        raw.xpra_console_busy = False
        raw.lock.release()


def _code(value):
    if value in _ERRORS:
        raise RuntimeError(_ERRORS[value])
    if not re.fullmatch(r"\d{1,3}", value) or int(value) > 255:
        raise RuntimeError("设备没有返回可验证的执行状态。")
    return int(value)


class _Console:
    # Only the existing fixed Xpra probe and provisioner consume this facade.
    # It must never be registered as another SSH connection or have a tunnel.
    kind = "ssh"
    sftp = None

    def __init__(self, raw):
        self.raw = raw
        self.id = raw.id
        self.device = raw.device
        self._device_id = raw.device.id
        self.panel_input_token = raw.panel_input_token
        self.xpra_install_lock = raw.xpra_install_lock
        self.transport_kind = raw.kind
        self._channel = raw.port if raw.kind == "serial" else raw.transport
        self._target = tuple(getattr(self._channel, "target", ()))
        self._ensure()

    @property
    def xpra_job(self):
        return self.raw.xpra_job

    @xpra_job.setter
    def xpra_job(self, value):
        self.raw.xpra_job = value

    @property
    def connected(self):
        s = self.raw
        if (not s.connected or s.id != self.id or s.kind != self.transport_kind or
                s.device.id != self._device_id or s.panel_input_token != self.panel_input_token):
            return False
        if s.kind == "serial":
            return s.port is self._channel and s.port is not None and getattr(s.port, "is_open", True)
        t = s.transport
        return (t is self._channel and not t.closed and not t.ended and
                tuple(t.target) == self._target and bool(self._target))

    def _ensure(self):
        if not self.connected:
            raise RuntimeError(_LOST)
        if getattr(self.raw, "xpra_console_uncertain", False):
            raise RuntimeError(_UNCERTAIN)

    def status(self):
        return {**self.raw.status(), "connected": self.connected, "admin_active": False}

    def admin_exec(self, *args, **kwargs):
        raise RuntimeError(_ERRORS["uid"])

    def preflight(self):
        if self.exec(":", "/", 8)["exit_code"]:
            raise RuntimeError("请确认设备能够执行 Linux shell 命令。")

    def exec(self, command, cwd="/", timeout=60, *, omit_cwd=False, _on_line=None):
        self._ensure()
        if not command or "\0" in command or len(command.encode()) > 32768 or cwd not in (None, "/"):
            raise ValueError("桌面部署命令格式或长度不受支持。")
        nonce = "RDA" + secrets.token_hex(12)
        with console_guard(self):
            self._ensure()
            if self.transport_kind == "serial":
                output, code = self._uart(nonce, command, timeout, _on_line)
            else:
                output, code = self._adb(nonce, command, timeout, _on_line)
            self._ensure()
        return {"stdout": output, "stderr": "", "exit_code": code, "cwd": "/", "transport": self.transport_kind}

    def _adb(self, nonce, command, timeout, on_line):
        wrapper = ('n=' + nonce + '; ' + _GATE + r'''
printf "%s:B\n" "$n";
sh -c ''' + shlex.quote(command) + r''' </dev/null 2>&1;
end "$?"
''')
        if len(wrapper.encode()) > 30000:
            raise ValueError("USB ADB 部署命令过长。")
        result = self.raw.exec(wrapper, timeout=timeout)
        data = result["stdout"].replace("\r\n", "\n")
        end = re.search(r"(?m)^" + nonce + r":E:([a-z0-9]+)\n?\Z", data)
        if result["exit_code"] != 0 or not end:
            raise RuntimeError("USB ADB 未返回完整的命令结果，请确认设备已登录 Linux。")
        code = _code(end[1])
        _, marker, output = data[:end.start()].partition(nonce + ":B\n")
        if not marker:
            raise RuntimeError("USB ADB 未返回命令开始标记。")
        if on_line:
            for line in output.splitlines():
                on_line(line)
        return output.removesuffix("\n")[-131072:], code

    def _uart(self, nonce, command, timeout, on_line):
        # The encoded script is never interpreted by the interactive shell.
        # ACK pacing bounds the outstanding data even on small tty buffers.
        data = base64.b64encode(command.encode()).decode()
        digest = hashlib.sha256(data.encode()).hexdigest()
        wire = self.raw
        baud = max(1200, int(getattr(self.device, "baud_rate", 115200)))
        watchdog = 12 + len(data) * 15 // baud
        bootstrap = " sh -c " + shlex.quote("n=$1; " + _UART) + f" sh {nonce} {digest} {watchdog}"
        deadline = time.monotonic() + 5 + len(bootstrap) * 12 / baud
        pending = ""
        output = ""
        expected = "R"
        pos = 0

        def send(line):
            self._ensure()
            # One LF. CRLF can mean two lines on a tty with ICRNL.
            wire._write_locked(line + "\n", None, False, None)

        # Changing a pyserial timeout reconfigures the port. Do it once for
        # the entire transfer, and restore the user's settings on all exits.
        channel = self._channel
        original = getattr(channel, "write_timeout", None)
        try:
            if hasattr(channel, "write_timeout"):
                channel.write_timeout = 3 + len(bootstrap) * 12 / baud
            send(bootstrap)
            while time.monotonic() < deadline:
                self._ensure()
                block = wire._read_locked(max_bytes=65536, wait_ms=0, low_latency=True, poll_only=False)
                if not block:
                    time.sleep(0.012)
                    continue
                pending += block.replace("\r", "")
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    if line.startswith(nonce + ":E:"):
                        code = _code(line[len(nonce) + 3:])
                        if expected != "E":
                            raise RuntimeError(_ERRORS["data"])
                        return output.removesuffix("\n"), code
                    if expected != "E" and line == nonce + ":" + expected:
                        if expected == "B":
                            expected = "E"
                            deadline = time.monotonic() + timeout
                        elif pos < len(data):
                            chunk = data[pos:pos + 768]
                            pos += len(chunk)
                            expected = "A"
                            send("#" + chunk)
                            deadline = time.monotonic() + 4 + len(chunk) * 12 / baud
                        else:
                            expected = "B"
                            send("#.")
                            deadline = time.monotonic() + 5
                    elif expected == "E":
                        if on_line:
                            on_line(line)
                        output = (output + line + "\n")[-131072:]
                pending = pending[-8192:]
            if expected in ("R", "A"):
                # An explicit abort is safe only after a receiver handshake.
                if expected == "A" and self.connected:
                    send("#-")
                raise TimeoutError("串口未应答，请确认终端处于空闲 Linux root 提示符，检查波特率后重试。")
            wire.xpra_console_uncertain = True
            raise TimeoutError(_UNCERTAIN)
        except TimeoutError:
            raise
        except (OSError, ValueError):
            raise RuntimeError(_LOST) from None
        finally:
            if hasattr(channel, "write_timeout") and self.connected:
                channel.write_timeout = original


def wrap_session(session, *, confirm_serial=False):
    """Select exactly the caller's live transport. Wrapping does not send input."""
    if not session.connected:
        raise RuntimeError(_LOST)
    if session.kind == "ssh":
        return session
    if session.kind not in ("serial", "adb"):
        raise ValueError("请选择已连接的 SSH、USB ADB 或 UART 终端。")
    if session.kind == "serial" and confirm_serial is not True:
        raise ValueError("请先确认串口已登录 Linux root 并回到空闲提示符。")
    return _Console(session)
