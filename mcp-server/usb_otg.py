"""USB device discovery and a serial-number-bound ADB transport. No flash operations."""
from __future__ import annotations

import codecs
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading


def find_adb():
    exe = "adb.exe" if os.name == "nt" else "adb"
    found = shutil.which(exe)
    if found:
        return found
    roots = [os.getenv("ANDROID_SDK_ROOT"), os.getenv("ANDROID_HOME")]
    if os.name == "nt" and os.getenv("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    for root in filter(None, roots):
        path = Path(root) / "platform-tools" / exe
        if path.is_file():
            return str(path)
    return None


def _options():
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _list_command(command):
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf-8", errors="replace", timeout=8, **_options())
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[:300] or "USB 查询失败")
    return result.stdout


def parse_devices(output):
    rows = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[1] not in ("device", "offline", "unauthorized", "recovery", "sideload", "no"):
            continue
        serial = parts[0]
        if ":" in serial or serial.startswith(("emulator-", "*")) or "._adb-tls-" in serial:
            continue
        details = dict(field.split(":", 1) for field in parts[2:] if ":" in field)
        transport = details.get("transport_id", "")
        rows.append({"serial": serial, "state": "no permissions" if parts[1] == "no" else parts[1],
                     "model": details.get("model", ""), "usb": details.get("usb", ""),
                     "transport_id": transport if transport.isdecimal() else ""})
    return rows


def discover():
    result = {"devices": [], "rockchip": [], "notes": []}
    adb = find_adb()
    if not adb:
        result["notes"].append("未找到 adb，请安装 Android SDK Platform-Tools 并加入 PATH。")
    else:
        try:
            result["devices"] = parse_devices(_list_command([adb, "devices", "-l"]))
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            result["notes"].append(f"ADB 检测失败：{exc}")
    rk = shutil.which("rkdeveloptool")
    if rk:
        try:
            output = _list_command([rk, "ld"])
            result["rockchip"] = [line.strip()[:180] for line in output.splitlines()
                                  if re.search(r"\b(?:Maskrom|Loader)\b", line, re.I)][:32]
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            result["notes"].append(f"Rockchip 检测失败：{exc}")
    else:
        result["notes"].append("未找到 rkdeveloptool，无法查询 Loader / Maskrom。")
    return result


class AdbTransport:
    def __init__(self, serial):
        self.serial = serial
        self.target = []
        self.process = None
        self.pending = bytearray()
        self.ready = threading.Condition()
        self.closed = False
        self.ended = False
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def connect(self):
        adb = find_adb()
        if not adb:
            raise RuntimeError("未找到 adb，请先安装 Android SDK Platform-Tools 并加入 PATH。")
        rows = parse_devices(_list_command([adb, "devices", "-l"]))
        matching = [row for row in rows if row["serial"] == self.serial]
        if len(matching) != 1:
            raise RuntimeError("找不到唯一匹配的 ADB 设备，请检查 USB 数据线、设备模式和序列号。")
        row = matching[0]
        if row["state"] != "device":
            raise RuntimeError(f"ADB 状态为 {row['state']}，请在开发板上允许 USB 调试并检查驱动。")
        # Pin the transport id when available so reconnecting a board cannot redirect exec.
        self.target = [adb, "-t", row["transport_id"]] if row["transport_id"] else [adb, "-s", self.serial]
        self.process = subprocess.Popen([*self.target, "shell", "-tt", "-e", "none"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, bufsize=0, **_options())
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            while True:
                chunk = self.process.stdout.read(32768)
                if not chunk:
                    break
                with self.ready:
                    self.ready.wait_for(lambda: self.closed or len(self.pending) < 1024 * 1024)
                    if self.closed:
                        return
                    self.pending.extend(chunk)
                    self.ready.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self.ready:
                self.ended = True
                self.ready.notify_all()

    def read(self, limit, wait_ms):
        with self.ready:
            if not self.pending and wait_ms > 0:
                self.ready.wait_for(lambda: self.pending or self.ended, min(wait_ms, 5000) / 1000)
            if self.ended and not self.pending:
                raise RuntimeError("ADB 终端已退出或 USB 设备已断开，请重新连接。")
            count = max(1, min(limit, 1024 * 1024))
            data = bytes(self.pending[:count])
            del self.pending[:count]
            self.ready.notify_all()
            return self.decoder.decode(data, final=self.ended and not self.pending)

    def write(self, data):
        offset = 0
        while offset < len(data):
            n = self.process.stdin.write(data[offset:])
            if not n:
                raise RuntimeError("ADB 终端已关闭")
            offset += n
        return offset

    def execute(self, command, timeout):
        if self.closed or self.ended:
            raise RuntimeError("ADB 终端已断开")
        return subprocess.run([*self.target, "shell", "-T", "-n", command],
                              stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=max(1, timeout), **_options())

    def close(self):
        with self.ready:
            self.closed = True
            self.ready.notify_all()
        if self.process:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process.stdin.close()
            self.process.stdout.close()
