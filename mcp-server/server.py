#!/usr/bin/env python3
"""Local MCP server for Remote Device Agent.

The implementation intentionally has no web service dependency.  Codex talks to this process over
stdio; the process owns local SSH and serial connections and exposes a small, structured tool API.
"""

from __future__ import annotations

import base64
import codecs
import concurrent.futures
import dataclasses
import hmac
import ipaddress
import json
import os
import posixpath
import re
import secrets
import shlex
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import mcp_transport
import usb_otg
from mcp_transport import (
    SERVER_ICON as SERVER_ICON,
    SERVER_NAME,
    SERVER_VERSION as SERVER_VERSION,
    iter_requests,
    json_text as json_text,
)
from ssh_transfer import TransferJob
from ssh_proxy import SSHProxy
from tool_catalog import (
    MAX_BATCH_TARGETS,
    MAX_BATCH_WORKERS,
    MAX_PROXY_CONNECTIONS,
    MAX_PROXY_IDLE_TIMEOUT,
    UI_ENTRYPOINT_META as UI_ENTRYPOINT_META,
    UI_URI,
    tool_definition as tool_definition,
    tools,
    transfer_tools as transfer_tools,
)

try:  # Optional at import time so the server can still explain missing dependencies.
    import paramiko  # type: ignore
except Exception:  # pragma: no cover - exercised on machines without the optional package
    paramiko = None

try:
    import serial  # type: ignore
    from serial.tools import list_ports  # type: ignore
except Exception:  # pragma: no cover
    serial = None
    list_ports = None

try:
    import keyring  # type: ignore
except Exception:  # pragma: no cover
    keyring = None


MAX_OUTPUT = 2 * 1024 * 1024
MAX_TRANSFER = 128 * 1024 * 1024
MAX_SHELL_INPUT = 1024 * 1024
DEFAULT_PROXY_IDLE_TIMEOUT = 300
DEFAULT_PROXY_CONNECTIONS = 8
MAX_PROXY_CONNECTION_BYTES = 64 * 1024 * 1024


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def config_dir() -> Path:
    override = os.environ.get("RDA_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        root = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    else:
        root = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(root) / SERVER_NAME


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


SECRET_PATTERNS = [
    re.compile(r"(?i)(password|passwd|passphrase|token|secret|authorization)(\s*[:=]\s*)[^\s,;]+"),
    re.compile(r"(?i)(-----BEGIN [^-]+-----).*?(-----END [^-]+-----)", re.S),
]

# Device profiles are JSON and are intentionally safe to persist.  Keep this check separate
# from ``redact``: redaction is useful for logs/results, while profile validation must reject a
# value before it reaches disk.  Reference/path fields are safe because they identify a secret in
# the credential store without containing the secret itself (for example ``password_ref`` or
# ``private_key_path``).
_SECRET_PROFILE_KEY_RE = re.compile(
    r"(?:^|_)(?:password|passwd|passphrase|token|secret|authorization|credential|"
    r"private_key|api_key|access_key|client_secret|bearer_token|refresh_token|signing_key)"
    r"(?:_|$)",
    re.I,
)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _profile_key_text(key: Any) -> str:
    """Normalize snake/kebab/camel-case profile keys for secret detection."""
    value = _CAMEL_BOUNDARY_RE.sub("_", str(key or ""))
    return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").lower()


def _is_secret_profile_key(key: Any) -> bool:
    normalized = _profile_key_text(key)
    if not normalized or not _SECRET_PROFILE_KEY_RE.search(normalized):
        return False
    # These suffixes describe an indirection/path, not a plaintext credential.  Restrict the
    # exemption to an actual component boundary so a key such as ``passwordid`` is not silently
    # treated as safe.
    if re.search(r"(?:^|_)(?:ref|path|id)$", normalized, re.I):
        return False
    return True


def _find_plaintext_profile_key(value: Any, path: str = "") -> Optional[str]:
    """Return the first nested secret-like key, without inspecting or exposing its value."""
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}" if path else key_text
            if _is_secret_profile_key(key):
                return child_path
            found = _find_plaintext_profile_key(child, child_path)
            if found:
                return found
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            found = _find_plaintext_profile_key(child, f"{path}[{index}]")
            if found:
                return found
    return None


def _validate_profile_secrets(value: Any) -> None:
    """Reject plaintext secret-like fields while keeping the offending value out of errors."""
    found = _find_plaintext_profile_key(value)
    if found:
        raise RDAError(
            "secrets must be stored with remote_store_credential, not in a device profile "
            f"(field: {found})"
        )


def redact(value: Any) -> Any:
    if isinstance(value, str):
        result = value
        for pattern in SECRET_PATTERNS:
            result = pattern.sub(lambda m: m.group(1) + "=<redacted>", result)
        return result
    if isinstance(value, dict):
        return {k: ("<redacted>" if any(x in k.lower() for x in ("password", "secret", "token", "passphrase")) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


class RDAError(Exception):
    """An expected, user-facing error."""


# Clipboard reads are initiated only by the local panel's explicit Paste action.  MCP Apps
# exposes a standardized clipboard-write permission, but intentionally does not expose a
# clipboard-read permission; the local stdio process is therefore the reliable fallback for a
# desktop host that denies navigator.clipboard.readText() inside its sandboxed iframe.
CLIPBOARD_FORMAT_UNICODETEXT = 13  # Win32 CF_UNICODETEXT
MAX_CLIPBOARD_BYTES = MAX_SHELL_INPUT


def _read_local_clipboard_text() -> str:
    """Read plain text from the computer running the MCP server.

    This function is never called in the background.  The app-only
    ``remote_clipboard_read`` tool invokes it after validating the current panel capability.
    Platform APIs are used where available so Unicode paths and multiline commands are preserved
    without a shell quoting/encoding round-trip.  A clear ``RDAError`` is raised when the server
    is running headlessly or another process temporarily owns the clipboard.
    """

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            user32.OpenClipboard.argtypes = [wintypes.HWND]
            user32.OpenClipboard.restype = wintypes.BOOL
            user32.GetClipboardData.argtypes = [wintypes.UINT]
            user32.GetClipboardData.restype = wintypes.HANDLE
            user32.CloseClipboard.argtypes = []
            user32.CloseClipboard.restype = wintypes.BOOL
            kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalLock.restype = ctypes.c_void_p
            kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalUnlock.restype = wintypes.BOOL

            opened = False
            # Windows applications can hold the clipboard for a few milliseconds while replacing
            # it.  A short bounded retry avoids turning a normal copy/paste race into a permission
            # error while never blocking the MCP dispatcher indefinitely.
            for _ in range(3):
                if user32.OpenClipboard(None):
                    opened = True
                    break
                time.sleep(0.02)
            if not opened:
                raise RDAError("无法打开本机剪贴板（可能被其他程序占用）")
            try:
                handle = user32.GetClipboardData(CLIPBOARD_FORMAT_UNICODETEXT)
                if not handle:
                    return ""
                pointer = kernel32.GlobalLock(handle)
                if not pointer:
                    raise RDAError("无法锁定本机剪贴板内容")
                try:
                    return ctypes.wstring_at(pointer)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        except RDAError:
            raise
        except Exception as exc:
            # Do not include raw clipboard contents or platform handles in the error message.
            raise RDAError(f"读取本机剪贴板失败：{exc.__class__.__name__}") from exc

    commands: List[List[str]] = []
    if sys.platform == "darwin":
        commands.append(["pbpaste"])
    commands.extend(
        [
            ["wl-paste", "--no-newline"],
            ["xclip", "-selection", "clipboard", "-o"],
            ["xsel", "--clipboard", "--output"],
        ]
    )
    commands = [command for command in commands if shutil.which(command[0])]
    if not commands:
        raise RDAError("当前 MCP 进程没有可用的本机剪贴板接口；请使用终端 Ctrl+V")
    for command in commands:
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=1.5,
                check=False,
            )
        except subprocess.TimeoutExpired:
            continue
        except OSError as exc:
            continue
        if completed.returncode == 0:
            return completed.stdout.decode("utf-8", errors="replace")
    raise RDAError("本机剪贴板当前不可用；请使用终端 Ctrl+V")


class CredentialStore:
    """OS keyring adapter with an explicit process-memory fallback.

    The fallback is intentionally not persisted.  This keeps a prototype usable on headless Linux
    installations while avoiding the unsafe behavior of writing passwords to a JSON file.
    """

    service = SERVER_NAME

    def __init__(self) -> None:
        self._memory: Dict[str, str] = {}
        self._lock = threading.RLock()

    @property
    def backend(self) -> str:
        return "os-keyring" if keyring is not None else "process-memory"

    def set(self, ref: str, secret: str) -> None:
        if not ref or not secret:
            raise RDAError("credential_ref and secret are required")
        with self._lock:
            if keyring is not None:
                try:
                    keyring.set_password(self.service, ref, secret)
                    self._memory.pop(ref, None)
                    return
                except Exception:
                    # Do not fail a local session merely because a desktop keyring is unavailable.
                    pass
            self._memory[ref] = secret

    def store_replacement(self, ref: str, secret: str) -> None:
        """Only publish a replacement reference after the OS has stored it."""
        with self._lock:
            try:
                if keyring is not None:
                    keyring.set_password(self.service, ref, secret)
                    if keyring.get_password(self.service, ref) == secret:
                        return
            except Exception:
                pass
            raise RDAError("无法保存到系统凭据库，原密码未变。请检查凭据库，或取消勾选“记住”以单次使用。")

    def get(self, ref: Optional[str]) -> Optional[str]:
        if not ref:
            return None
        with self._lock:
            if ref in self._memory:
                return self._memory[ref]
            if keyring is not None:
                try:
                    value = keyring.get_password(self.service, ref)
                    if value:
                        return value
                except Exception:
                    pass
        return None

    def delete(self, ref: str) -> None:
        with self._lock:
            self._memory.pop(ref, None)
            if keyring is not None:
                try:
                    keyring.delete_password(self.service, ref)
                except Exception:
                    pass


@dataclasses.dataclass
class Device:
    id: str
    name: str
    kind: str = "ssh"
    host: str = ""
    port: int = 22
    username: str = ""
    auth_method: str = "agent"
    password_ref: Optional[str] = None
    private_key_path: Optional[str] = None
    passphrase_ref: Optional[str] = None
    privilege_mode: str = "none"
    admin_username: Optional[str] = None
    admin_password_ref: Optional[str] = None
    sudo_timeout_sec: int = 900
    known_hosts: Optional[str] = None
    workspace: str = "~"
    serial_port: Optional[str] = None
    adb_serial: Optional[str] = None
    baud_rate: int = 115200
    data_bits: int = 8
    stop_bits: float = 1
    parity: str = "N"
    flow_control: str = "none"
    ssh_device_id: Optional[str] = None
    metadata: Dict[str, Any] = dataclasses.field(default_factory=dict)
    created_at: str = dataclasses.field(default_factory=iso_now)
    updated_at: str = dataclasses.field(default_factory=iso_now)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Device":
        allowed = {f.name for f in dataclasses.fields(cls)}
        values = {k: v for k, v in raw.items() if k in allowed}
        if not values.get("id"):
            values["id"] = str(uuid.uuid4())
        if not values.get("name"):
            values["name"] = values["id"]
        values["kind"] = str(values.get("kind", "ssh")).lower()
        if values["kind"] not in ("ssh", "serial", "adb"):
            raise RDAError("device kind must be ssh, serial or adb")
        if values["kind"] == "adb":
            serial_number = str(values.get("adb_serial") or "").strip()
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,159}", serial_number):
                raise RDAError("请选择有效的 USB ADB 序列号")
            values["adb_serial"] = serial_number
        return cls(**values)

    def to_dict(self) -> Dict[str, Any]:
        result = dataclasses.asdict(self)
        # Secret values are never valid Device fields; refs are safe metadata.
        return result


@contextmanager
def _profile_write_lock(path: Path):
    """Coordinate the standalone and embedded services sharing devices.json."""
    with path.with_suffix(".lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        # Closing releases the advisory lock on either platform.
        yield


class DeviceStore:
    def __init__(self) -> None:
        self.root = config_dir()
        ensure_dir(self.root)
        self.path = self.root / "devices.json"
        self._lock = threading.RLock()
        self.devices: Dict[str, Device] = {}
        self._snapshot: Optional[bytes] = None
        self._load()

    def _contents(self) -> Optional[bytes]:
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def _load(self) -> None:
        try:
            contents = self._contents()
            if contents == self._snapshot:
                return
            data = json.loads(contents) if contents is not None else {"devices": []}
            raw_devices = data.get("devices") if isinstance(data, dict) else None
            if not isinstance(raw_devices, list):
                return
            updated = {}
            for raw in raw_devices:
                # Refuse accidental plaintext credentials from an old/manual file, including
                # fields nested under metadata/lists.  Ignore only the offending profile so a
                # single bad entry cannot hide otherwise usable devices.
                if not isinstance(raw, dict) or _find_plaintext_profile_key(raw):
                    continue
                try:
                    device = Device.from_dict(raw)
                except Exception:
                    continue
                updated[device.id] = device
            self.devices, self._snapshot = updated, contents
        except (OSError, ValueError):
            # Keep the last good snapshot. A malformed file cannot be overwritten.
            return

    def refresh(self) -> None:
        with self._lock:
            self._load()

    def _save(self) -> None:
        ensure_dir(self.root)
        payload = {"version": 1, "devices": [d.to_dict() for d in self.devices.values()]}
        # Validate again at the persistence boundary.  Callers normally enter through upsert,
        # but a mutable ``metadata`` object could otherwise be changed after that check.
        for profile in payload["devices"]:
            _validate_profile_secrets(profile)
        temp = self.path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            temp.write_bytes(encoded)
            with _profile_write_lock(self.path):
                if self._contents() != self._snapshot:
                    raise RDAError("配置文件已变化。请关闭编辑窗口，断开本面板的连接并刷新设备列表，或在最新面板中编辑。")
                temp.replace(self.path)
                self._snapshot = encoded
        finally:
            temp.unlink(missing_ok=True)

    def upsert(self, raw: Dict[str, Any]) -> Device:
        _validate_profile_secrets(raw)
        if isinstance(raw.get("metadata"), dict) and "xpra" in raw["metadata"]:
            from profile_edit import validate_xpra_settings
            try:
                settings = validate_xpra_settings(raw["metadata"]["xpra"])
            except ValueError as exc:
                raise RDAError(str(exc)) from exc
            if str(raw.get("kind", "ssh")).lower() != "ssh":
                raise RDAError("桌面 SSH 联动只能绑定 SSH 设备。")
            raw = {**raw, "metadata": {**raw["metadata"], "xpra": settings}}
        with self._lock:
            incoming = Device.from_dict(raw)
            old = self.devices.get(incoming.id)
            if old:
                incoming.created_at = old.created_at
            incoming.updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            self.devices[incoming.id] = incoming
            try:
                self._save()
            except Exception:
                if old is None:
                    del self.devices[incoming.id]
                else:
                    self.devices[incoming.id] = old
                raise
            return incoming

    def get(self, device_id: str) -> Device:
        with self._lock:
            try:
                return self.devices[device_id]
            except KeyError as exc:
                raise RDAError(f"unknown device: {device_id}") from exc

    def all(self) -> List[Device]:
        """Return a stable insertion-ordered profile snapshot for panel/batch consumers."""
        with self._lock:
            return list(self.devices.values())

    def credential_refs(self, device_id: str) -> List[str]:
        """Return all persisted and deterministic credential references for a profile."""
        device = self.get(device_id)
        refs = {
            f"{device.id}:password",
            f"{device.id}:passphrase",
            f"{device.id}:admin-password",
        }
        for value in (device.password_ref, device.passphrase_ref, device.admin_password_ref):
            if value:
                refs.add(str(value))
        return sorted(refs)

    def referenced_credential_refs(self, exclude_device_id: Optional[str] = None) -> set[str]:
        with self._lock:
            refs: set[str] = set()
            for device in self.devices.values():
                if exclude_device_id and device.id == exclude_device_id:
                    continue
                refs.update(self.credential_refs(device.id))
            return refs

    def remove(self, device_id: str) -> Device:
        with self._lock:
            device = self.devices.get(device_id)
            if device is None:
                raise RDAError(f"unknown device: {device_id}")
            previous = self.devices.copy()
            del self.devices[device_id]
            try:
                self._save()
            except Exception:
                self.devices = previous
                raise
            return device


class AuditLog:
    def __init__(self) -> None:
        self.path = config_dir() / "audit.jsonl"
        self._lock = threading.RLock()

    def record(self, action: str, device_id: Optional[str], detail: Any, ok: bool = True) -> None:
        try:
            ensure_dir(self.path.parent)
            event = {"time": iso_now(), "action": action, "device_id": device_id, "ok": ok, "detail": redact(detail)}
            with self._lock:
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception:
            pass


DESTRUCTIVE = re.compile(
    r"(?ix)(\brm\s+-[^\n]*r|\bmkfs(?:\.|\s)|\bdd\s+if=|\bshutdown\b|\breboot\b|\bpoweroff\b|"
    r"\bsystemctl\s+(?:disable|mask|stop)\b|\biptables\b|\bnft\b|\buserdel\b|\bpasswd\b|"
    r"\bparted\b|\bchmod\s+777\b|\bchown\s+-R\s+root\b|\b:>\s*/)")

ACCELERATOR_STRESS = re.compile(
    r"(?ix)(\brknn_common_test\b|\brknn_server\b|\bstress(?:-ng)?\b|"
    r"\b(?:npu|gpu|accelerator)\b[^\n]*(?:burn|stress|load|benchmark))"
)


def risk_reason(command: str) -> Optional[str]:
    if DESTRUCTIVE.search(command):
        return "This command may alter, disable, delete, or reboot the target device."
    if ACCELERATOR_STRESS.search(command):
        return "This command may run a sustained accelerator workload and raise device temperature or power use."
    return None


# Browser keyboard events cannot safely be sent as their display names (for example
# ``ArrowUp`` or ``Ctrl+C``).  Keep the translation at the protocol boundary so both the
# bundled panel and other MCP clients can send a real terminal byte sequence.  Names are
# intentionally normalized liberally because different terminal widgets use different casing and
# separators.
SPECIAL_SHELL_KEYS: Dict[str, bytes] = {
    "enter": b"\r",
    "return": b"\r",
    "linefeed": b"\n",
    "lf": b"\n",
    "tab": b"\t",
    "backspace": b"\x7f",
    "bs": b"\x7f",
    "escape": b"\x1b",
    "esc": b"\x1b",
    "space": b" ",
    "up": b"\x1b[A",
    "arrowup": b"\x1b[A",
    "down": b"\x1b[B",
    "arrowdown": b"\x1b[B",
    "right": b"\x1b[C",
    "arrowright": b"\x1b[C",
    "left": b"\x1b[D",
    "arrowleft": b"\x1b[D",
    "home": b"\x1b[H",
    "end": b"\x1b[F",
    "insert": b"\x1b[2~",
    "delete": b"\x1b[3~",
    "pageup": b"\x1b[5~",
    "pagedown": b"\x1b[6~",
    "f1": b"\x1bOP",
    "f2": b"\x1bOQ",
    "f3": b"\x1bOR",
    "f4": b"\x1bOS",
    "f5": b"\x1b[15~",
    "f6": b"\x1b[17~",
    "f7": b"\x1b[18~",
    "f8": b"\x1b[19~",
    "f9": b"\x1b[20~",
    "f10": b"\x1b[21~",
    "f11": b"\x1b[23~",
    "f12": b"\x1b[24~",
}


def _normalize_key_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())


def shell_key_bytes(key: Any, serial: bool = False) -> Optional[bytes]:
    """Return bytes for a named terminal key, including Ctrl combinations.

    ``None`` means that *key* was not supplied.  An unknown key is an explicit user error rather
    than silently sending its label to the target shell; that catches browser/UI integration bugs
    early and avoids surprising commands on a privileged terminal.
    """
    if key is None or str(key).strip() == "":
        return None
    raw = str(key).strip()
    normalized = _normalize_key_name(raw)
    if normalized in SPECIAL_SHELL_KEYS:
        # UART consoles commonly use BS (0x08), while an SSH PTY/readline usually expects DEL
        # (0x7f). Keep the generic helper's historical SSH behavior and select BS only at the
        # serial transport boundary.
        if serial and normalized in ("backspace", "bs"):
            return b"\x08"
        return SPECIAL_SHELL_KEYS[normalized]
    # Accept Ctrl+C, control-c, ^C, and ctrl-c alike.  Ctrl-@/Ctrl-Space is NUL; the remaining
    # printable ASCII letters map to the conventional 0x01..0x1a range.
    compact = re.sub(r"[\s_]+", "", raw.lower())
    if re.sub(r"[-_\s]+", "", raw.lower()) in ("ctrlspace", "controlspace", "ctrl0", "control0"):
        return b"\x00"
    match = re.fullmatch(r"(?:ctrl|control)[-+]?([@a-z\[\\\]^_ ])", compact)
    if not match and len(raw) == 2 and raw[0] == "^":
        match = re.fullmatch(r"\^([@a-z\[\\\]^_ ])", raw.lower())
    if match:
        char = match.group(1)
        if char in ("@", " "):
            return b"\x00"
        code = ord(char.upper())
        if 0x41 <= code <= 0x5A:
            return bytes((code - 0x40,))
        # Standard terminal control aliases: Ctrl-[ = ESC, Ctrl-\\ = FS, Ctrl-] = GS,
        # Ctrl-^ = RS, Ctrl-_ = US.
        aliases = {"[": 0x1B, "\\": 0x1C, "]": 0x1D, "^": 0x1E, "_": 0x1F}
        if char in aliases:
            return bytes((aliases[char],))
    raise RDAError(f"unknown terminal key: {raw}")


def encode_shell_input(
    data: Any = "",
    data_base64: Optional[str] = None,
    key: Any = None,
    append_newline: bool = False,
    encoding: str = "utf-8",
    newline: bytes = b"\n",
    serial: bool = False,
) -> bytes:
    """Encode one terminal write while preserving arbitrary control bytes.

    A named *key* is mutually exclusive with text/base64 payloads.  ``data_base64`` is strict so
    malformed UI payloads cannot be partially decoded.  The size cap protects the stdio MCP
    process and the remote PTY from accidental multi-megabyte pastes.
    """
    key_payload = shell_key_bytes(key, serial=serial)
    if key_payload is not None:
        if (data not in (None, "")) or data_base64 not in (None, ""):
            raise RDAError("key cannot be combined with data or data_base64")
        payload = key_payload
    elif data_base64 is not None and data_base64 != "":
        try:
            payload = base64.b64decode(str(data_base64), validate=True)
        except Exception as exc:
            raise RDAError(f"invalid data_base64: {exc}") from exc
    else:
        value = "" if data is None else str(data)
        try:
            payload = value.encode(encoding or "utf-8")
        except (LookupError, UnicodeEncodeError):
            payload = value.encode("utf-8", errors="replace")
    if append_newline and not payload.endswith((b"\r", b"\n")):
        payload += newline
    if len(payload) > MAX_SHELL_INPUT:
        raise RDAError(f"terminal input exceeds the {MAX_SHELL_INPUT}-byte limit")
    return payload


class BaseSession:
    def __init__(self, session_id: str, device: Device) -> None:
        self.id = session_id
        self.device = device
        self.kind = device.kind
        # A short-lived capability delivered only through MCP Apps _meta authorizes raw keyboard
        # writes from the local panel. Model/tool callers should use guarded remote_exec instead.
        self.panel_input_token = secrets.token_urlsafe(24)
        self.xpra_install_lock = threading.Lock()
        self.xpra_console_busy = False
        self.xpra_job = None
        self.xpra_tunnel = None
        self.native_desktop = None
        self.created_at = iso_now()
        self.cwd = device.workspace or "~"
        self.connected = False
        self.lock = threading.RLock()

    @property
    def xpra_agent_busy(self):
        job = self.xpra_job
        return bool(job and job.agent and job.snapshot()["status"] == "running")

    def status(self) -> Dict[str, Any]:
        return {
            "session_id": self.id,
            "device_id": self.device.id,
            "xpra_agent_busy": self.xpra_agent_busy,
            "kind": self.kind,
            "connected": self.connected,
            "cwd": self.cwd,
            "created_at": self.created_at,
        }

    def close(self) -> None:
        self.connected = False


class SSHSession(BaseSession):
    def __init__(self, session_id: str, device: Device, credentials: CredentialStore, trust_on_first_use: bool = False) -> None:
        super().__init__(session_id, device)
        self.credentials = credentials
        self.trust_on_first_use = trust_on_first_use
        self.client: Any = None
        self.sftp: Any = None
        self.sftp_error: Optional[str] = None
        self.shell: Any = None
        # PTY output is a byte stream.  Keep the decoder alive between MCP polls so a
        # multibyte character split at a packet boundary is never turned into �.
        self.shell_encoding = "utf-8"
        self.shell_decoder: Any = None
        self.admin_active = False
        self.admin_expires_at: Optional[float] = None
        # Secrets supplied by an in-panel prompt without “remember” are retained only for this
        # live session.  They are never written to the OS keyring or the profile JSON.
        self.session_password: Optional[str] = None
        self.session_passphrase: Optional[str] = None
        self.session_admin_password: Optional[str] = None
        self.workspace_error: Optional[str] = None
        # SFTP does not perform shell expansion, so retain the canonical login
        # directory separately for UI paths such as `~` and `~/project`.
        self.login_cwd: Optional[str] = None
        self.windows_shell = False
        self.transfer: Optional[TransferJob] = None

    def status(self) -> Dict[str, Any]:
        result = super().status()
        if self.admin_active and self.admin_expires_at and time.time() >= self.admin_expires_at:
            self._revoke_remote_sudo()
            self.admin_active = False
            self.admin_expires_at = None
            self.session_admin_password = None
        result.update({
            "admin_active": self.admin_active,
            "admin_expires_at": self.admin_expires_at,
            "sftp_available": self.sftp is not None,
            "native_file_drag": os.name == "nt" and self.sftp is not None,
            "terminal_encoding": self.shell_encoding,
            "ansi_colors": True,
        })
        if self.sftp_error:
            result["sftp_error"] = redact(self.sftp_error)
        if self.workspace_error:
            result["workspace_error"] = redact(self.workspace_error)
        return result

    def connect(self, password: Optional[str] = None, passphrase: Optional[str] = None, save_credential: bool = False) -> Dict[str, Any]:
        if paramiko is None:
            raise RDAError("Paramiko is not installed. Run: python -m pip install -r mcp-server/requirements.txt")
        if not self.device.host:
            raise RDAError("SSH host is required")
        self.client = paramiko.SSHClient()
        known_hosts = Path(self.device.known_hosts).expanduser() if self.device.known_hosts else Path.home() / ".ssh" / "known_hosts"
        if known_hosts.exists():
            try:
                self.client.load_host_keys(str(known_hosts))
            except Exception:
                pass
        try:
            self.client.load_system_host_keys()
        except Exception:
            pass
        if self.trust_on_first_use:
            self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        else:
            self.client.set_missing_host_key_policy(paramiko.RejectPolicy())

        if password:
            password_ref = self.device.password_ref or f"{self.device.id}:password"
            if save_credential:
                self.credentials.set(password_ref, password)
            else:
                self.session_password = password
        if passphrase:
            passphrase_ref = self.device.passphrase_ref or f"{self.device.id}:passphrase"
            if save_credential:
                self.credentials.set(passphrase_ref, passphrase)
            else:
                self.session_passphrase = passphrase
        # The UI may save a prompted password under the deterministic default ref while an
        # existing profile still has ``password_ref`` unset.  Resolve that default for all
        # password-capable auth methods so the next connection can reuse it.
        password_ref = self.device.password_ref or f"{self.device.id}:password"
        should_read_password = bool(self.device.password_ref) or self.device.auth_method in ("agent", "auto", "password") or bool(password)
        password_value = self.credentials.get(password_ref) if should_read_password else None
        # A newly entered password must win over a stale remembered secret during a retry.
        if password is not None:
            password_value = password
        else:
            password_value = password_value or self.session_password
        passphrase_ref = self.device.passphrase_ref or f"{self.device.id}:passphrase"
        passphrase_value = passphrase if passphrase else self.credentials.get(passphrase_ref)
        passphrase_value = passphrase_value or self.session_passphrase
        kwargs: Dict[str, Any] = {
            "hostname": self.device.host,
            "port": int(self.device.port or 22),
            "username": self.device.username or None,
            "timeout": 12,
            "banner_timeout": 12,
            "auth_timeout": 12,
            "allow_agent": self.device.auth_method in ("agent", "auto"),
            "look_for_keys": self.device.auth_method in ("key", "agent", "auto"),
        }
        if self.device.auth_method == "password" or password_value:
            kwargs["password"] = password_value
            kwargs["allow_agent"] = False
            kwargs["look_for_keys"] = False
        if self.device.private_key_path:
            kwargs["key_filename"] = str(Path(self.device.private_key_path).expanduser())
            if passphrase_value:
                kwargs["passphrase"] = passphrase_value
        try:
            self.client.connect(**kwargs)
        except Exception as exc:
            self.client.close()
            self.client = None
            message = str(exc)
            auth_error = getattr(paramiko, "AuthenticationException", None)
            if isinstance(auth_error, type) and isinstance(exc, auth_error):
                if "not permitted" in message.lower() or "bad authentication type" in message.lower():
                    raise RDAError("SSH 服务器不支持当前登录方式，请检查服务器允许的认证方式。") from None
                if "timeout" in message.lower() or "timed out" in message.lower():
                    raise RDAError("SSH 登录验证超时，请检查网络和主机状态。") from None
                if password_value:
                    raise RDAError("SSH 服务器拒绝了登录，请检查账号或密码是否错误。") from None
            if self.device.password_ref and not password_value and "no authentication methods" in message.lower():
                raise RDAError("本机凭据库未能读取已保存的 SSH 密码。") from None
            if "not found in known_hosts" in message.lower() or "host key" in message.lower():
                message += "; inspect the fingerprint and reconnect with trust_on_first_use=true if it is expected"
            raise RDAError(f"SSH connection failed: {message}") from exc
        # Discover the remote locale once.  This matters for boards configured with GBK/Big5
        # locales, while UTF-8 remains the safe fallback when locale probing is unavailable.
        self.shell_encoding = self._detect_terminal_encoding()
        self.shell_decoder = None
        if self.trust_on_first_use:
            try:
                ensure_dir(known_hosts.parent)
                self.client.save_host_keys(str(known_hosts))
            except Exception:
                pass
        # SFTP is an optional capability.  Minimal ARM images (for example, a dropbear SSH
        # daemon without sftp-server) can still provide a fully usable terminal.  Keep the SSH
        # transport alive and expose a clear file-capability error instead of failing login.
        self.sftp = None
        self.sftp_error = None
        try:
            self.sftp = self.client.open_sftp()
            if self.sftp is None:
                self.sftp_error = "the SSH server did not provide an SFTP channel"
        except Exception as exc:
            self.sftp_error = str(exc) or "the SSH server did not provide an SFTP channel"
        self.connected = True
        self.workspace_error = None
        fallback_cwd = "."
        fallback_error: Optional[str] = None
        try:
            fallback_cwd = self._pwd()
            self.login_cwd = fallback_cwd
        except Exception as exc:
            fallback_error = str(exc) or "could not resolve the login directory"
        requested_workspace = self.device.workspace or "~"
        if requested_workspace in ("", "~"):
            self.cwd = fallback_cwd
            if fallback_error:
                self.workspace_error = fallback_error
        else:
            try:
                # change_directory validates the configured path remotely and stores its
                # canonical `pwd` result, keeping the terminal and file tree on one path.
                self.cwd = self.change_directory(requested_workspace)
            except Exception as exc:
                self.cwd = fallback_cwd
                self.workspace_error = f"configured workspace unavailable: {str(exc) or requested_workspace}"
                if fallback_error:
                    self.workspace_error += f"; login directory fallback failed: {fallback_error}"
        import folder_watch
        try:
            folder_watch.refresh(self,folder_watch.config(config_dir(),self.device),_profile_write_lock)
        except (OSError,ValueError):
            self.workspace_error += " 自动同步配置读取失败"
        return self.status()

    def _ensure(self) -> None:
        if not self.connected or self.client is None:
            raise RDAError("SSH session is not connected")

    def _ensure_sftp(self) -> None:
        self._ensure()
        if self.sftp is None:
            detail = self.sftp_error or "the SSH server did not provide an SFTP subsystem"
            raise RDAError(
                "SSH is connected, but file operations are unavailable because SFTP is not "
                f"available ({redact(detail)}). The terminal remains usable; install/enable "
                "an SFTP server on the device or use the terminal to transfer files."
            )

    @staticmethod
    def _normalize_terminal_encoding(value: Any) -> str:
        """Map common ``locale charmap`` spellings to a Python codec name."""
        raw = str(value or "").strip().strip("\x00")
        if not raw:
            return "utf-8"
        upper = re.sub(r"[^A-Z0-9]", "", raw.upper())
        # A surprising number of minimal Linux images report the C locale as
        # ``ANSI_X3.4-1968``/ASCII even though applications emit UTF-8 bytes.  UTF-8 is a safe
        # superset for the shell protocol and avoids turning non-ASCII paths into replacement
        # characters in that case.
        if upper in ("ASCII", "USASCII", "ANSIX341968", "C"):
            return "utf-8"
        if "UTF8" in upper or "UTF" in upper and "8" in upper:
            return "utf-8"
        if any(token in upper for token in ("GB18030", "GBK", "CP936", "936")):
            return "gb18030"
        if "BIG5" in upper or "950" in upper:
            return "big5"
        if any(token in upper for token in ("ISO88591", "LATIN1", "819", "CP1252")):
            return "latin-1" if "CP1252" not in upper else "cp1252"
        try:
            return codecs.lookup(raw).name
        except (LookupError, TypeError):
            return "utf-8"

    def _detect_terminal_encoding(self) -> str:
        configured = None
        if isinstance(self.device.metadata, dict):
            configured = self.device.metadata.get("terminal_encoding") or self.device.metadata.get("encoding")
        if configured:
            return self._normalize_terminal_encoding(configured)
        try:
            _stdin, stdout, _stderr = self.client.exec_command(
                "locale charmap 2>/dev/null || printf UTF-8", timeout=10
            )
            value = stdout.read(128)
            if isinstance(value, bytes):
                value = value.decode("ascii", errors="ignore")
            return self._normalize_terminal_encoding(str(value).splitlines()[-1] if str(value).splitlines() else value)
        except Exception:
            return "utf-8"

    def _decode_remote(self, data: Any) -> str:
        if isinstance(data, str):
            return data
        try:
            return bytes(data or b"").decode(self.shell_encoding or "utf-8", errors="replace")
        except (LookupError, TypeError):
            return bytes(data or b"").decode("utf-8", errors="replace")

    def _pwd(self) -> str:
        _stdin, stdout, _stderr = self.client.exec_command("pwd", timeout=10)
        value = self._decode_remote(stdout.read()).strip()
        return value or "."

    def _sftp_path(self, path: Optional[str]) -> str:
        """Resolve shell-style home paths before handing them to SFTP.

        Paramiko's SFTP client receives paths literally; unlike an interactive
        shell it will not expand ``~``.  The panel uses the same canonical cwd
        for both terminal and file views, so normalize these two common forms
        at the boundary and leave absolute/relative paths untouched.
        """
        raw = str(path or self.cwd or ".").strip() or "."
        if raw == "~" or raw.startswith("~/"):
            home = self.login_cwd or (self.cwd if self.cwd not in ("", "~") else ".")
            return home if raw == "~" else posix_join(home, raw[2:])
        return raw

    @staticmethod
    def _close_exec_resources(*streams: Any) -> None:
        """Best-effort abort for an exec channel and all of its file wrappers.

        Paramiko returns stdin/stdout/stderr wrappers backed by one SSH channel.  Closing just a
        wrapper can leave the remote process and channel alive after a read timeout.  Send EOF on
        stdin first, then close every wrapper and the underlying channel.  All operations are
        deliberately best-effort because this helper is used while handling another exception.
        """
        active = [stream for stream in streams if stream is not None]
        channels: List[Any] = []
        for stream in active:
            channel = getattr(stream, "channel", None)
            if channel is not None and not any(channel is existing for existing in channels):
                channels.append(channel)
        for channel in channels:
            try:
                shutdown_write = getattr(channel, "shutdown_write", None)
                if callable(shutdown_write):
                    shutdown_write()
            except Exception:
                pass
        for stream in active:
            try:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
        for channel in channels:
            try:
                close = getattr(channel, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass

    def exec(self, command: str, cwd: Optional[str], timeout: int, get_pty: bool = False, *,
             omit_cwd: bool = False, _stdin_secret: Optional[str] = None, _on_line=None) -> Dict[str, Any]:
        self._ensure()
        if _stdin_secret is not None and get_pty:
            raise RDAError("privileged input requires a non-echoing channel")
        workdir = cwd or self.cwd
        # A platform probe may be talking to Windows OpenSSH, with no POSIX cd.
        if self.windows_shell and not omit_cwd and cwd and cwd not in (self.login_cwd, ".", "~"):
            raise RDAError("Windows SSH 请在命令中明确指定目录，或使用登录目录。")
        wrapped = command if omit_cwd or self.windows_shell else f"cd -- {shlex.quote(workdir)} && {command}"
        try:
            timeout_sec = max(1, int(timeout))
        except Exception as exc:
            raise RDAError(f"remote command failed: {exc}") from exc

        # Paramiko's channel timeout bounds an individual socket read, not the total lifetime of
        # a command that continuously produces output.  A daemon timer closes the exec channel
        # at the requested wall-clock deadline as well, while leaving the parent SSH connection
        # available for subsequent commands.
        resources: List[Any] = [None, None, None]
        resources_lock = threading.RLock()
        timed_out = threading.Event()

        def abort_on_timeout() -> None:
            timed_out.set()
            with resources_lock:
                current = tuple(resources)
            self._close_exec_resources(*current)

        timeout_timer = threading.Timer(timeout_sec, abort_on_timeout)
        timeout_timer.daemon = True
        timeout_timer.start()
        try:
            stdin, stdout, stderr = self.client.exec_command(wrapped, get_pty=get_pty, timeout=timeout_sec)
            with resources_lock:
                resources[:] = [stdin, stdout, stderr]
            # The timer can fire while exec_command is negotiating the channel.  Do not start a
            # read on a channel that has already exceeded the deadline.
            if timed_out.is_set():
                self._close_exec_resources(stdin, stdout, stderr)
                raise TimeoutError(f"command exceeded {timeout_sec}s timeout")
            if _stdin_secret is not None:
                stdin.write(_stdin_secret + "\n")
                stdin.flush()
                stdin.channel.shutdown_write()
            if _on_line is None:
                out = self._decode_remote(stdout.read(MAX_OUTPUT))
            else:
                # Package jobs merge stderr into stdout. Drain through EOF and
                # retain a bounded tail for local diagnostics, never raw logs.
                tail = bytearray()
                while chunk := stdout.readline(4096):
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8", "replace")
                    tail.extend(chunk)
                    del tail[:-8192]
                    _on_line(self._decode_remote(chunk))
                out = self._decode_remote(tail)
            err = self._decode_remote(stderr.read(MAX_OUTPUT))
            code = stdout.channel.recv_exit_status()
        except Exception as exc:
            with resources_lock:
                current = tuple(resources)
            self._close_exec_resources(*current)
            is_timeout = timed_out.is_set() or isinstance(exc, (TimeoutError, socket.timeout))
            if is_timeout:
                raise RDAError(f"remote command failed: timed out after {timeout_sec} seconds") from exc
            raise RDAError(f"remote command failed: {exc}") from exc
        finally:
            timeout_timer.cancel()
        if timed_out.is_set():
            # A channel may return EOF rather than raising after close; still report the bounded
            # timeout instead of presenting a misleading successful/partial result.
            with resources_lock:
                current = tuple(resources)
            self._close_exec_resources(*current)
            raise RDAError(f"remote command failed: timed out after {timeout_sec} seconds")
        return {"stdout": out, "stderr": err, "exit_code": code, "cwd": workdir}

    def _exec_with_input(self, command: str, secret: str, cwd: Optional[str], timeout: int) -> Dict[str, Any]:
        """Run a command while sending a secret only to the remote stdin channel."""
        return self.exec(command, cwd, timeout, _stdin_secret=secret)

    def elevate(self, credential_store: CredentialStore, credential_ref: Optional[str] = None, password: Optional[str] = None, remember_seconds: int = 900, save_credential: bool = False) -> Dict[str, Any]:
        self._ensure()
        explicit_ref = credential_ref or self.device.admin_password_ref
        ref = explicit_ref or f"{self.device.id}:admin-password"
        # A freshly entered one-time password must take precedence over a stale saved value.
        secret = password if password else (credential_store.get(ref) or self.session_admin_password)
        if not secret:
            raise RDAError("administrator credential is not available; provide it through the local UI")
        target_user = self.device.admin_username
        target_flag = f" -u {shlex.quote(target_user)}" if target_user else ""
        result = self._exec_with_input(f"sudo -S -p ''{target_flag} -v", secret, "/", 20)
        if result.get("exit_code") != 0:
            raise RDAError("sudo authentication failed，请检查密码与 sudo 权限。")
        if password and save_credential:
            credential_store.set(ref, password)
        self.session_admin_password = secret
        self.admin_active = True
        self.admin_expires_at = time.time() + max(30, int(remember_seconds or self.device.sudo_timeout_sec or 900))
        return self.status()

    def lock_privilege(self) -> Dict[str, Any]:
        self._revoke_remote_sudo()
        self.admin_active = False
        self.admin_expires_at = None
        self.session_admin_password = None
        return self.status()

    def _revoke_remote_sudo(self) -> None:
        """Invalidate the remote sudo timestamp without depending on the active workspace."""
        if not self.connected or self.client is None:
            return
        try:
            _stdin, stdout, _stderr = self.client.exec_command("sudo -k", timeout=10)
            stdout.channel.recv_exit_status()
        except Exception:
            # Revocation is best effort during disconnect/expiry; never hide the original action.
            pass

    def admin_exec(self, command: str, cwd: Optional[str], timeout: int, get_pty: bool = False, *,
                   use_lease_secret: bool = False, _on_line=None) -> Dict[str, Any]:
        status = self.status()
        if not status.get("admin_active"):
            raise RDAError("administrator privilege is not active; call remote_elevate first")
        target_user = self.device.admin_username
        target_flag = f" -u {shlex.quote(target_user)}" if target_user else ""
        if use_lease_secret:
            # An installation runs on a new channel. A per-tty sudo timestamp
            # cannot be relied on here. Keep stdin private even for NOPASSWD.
            secret = self.session_admin_password
            if not secret:
                raise RDAError("请重新授权当前设备的管理员权限。")
            script = shlex.quote("exec </dev/null; " + command)
            wrapper = f"sudo -S -p ''{target_flag} sh -c {script}"
            if _on_line is None:
                result = self._exec_with_input(wrapper, secret, cwd, timeout)
            else:
                result = self.exec(wrapper, cwd, timeout, _stdin_secret=secret, _on_line=_on_line)
        else:
            result = self.exec(f"sudo -n{target_flag} sh -c {shlex.quote(command)}", cwd, timeout, get_pty=get_pty)
        if result.get("exit_code") != 0 and "password" in (result.get("stderr") or "").lower():
            self.admin_active = False
            self.admin_expires_at = None
            self.session_admin_password = None
        return result

    def change_directory(self, path: str, sync_shell: bool = True) -> str:
        """Validate and select a workspace path, optionally moving the live PTY too.

        SFTP and an interactive shell use different channels.  Keeping the shell in the
        same directory as the file outline is therefore an explicit operation rather than
        an accidental side effect of the SFTP ``chdir`` check.
        """
        self._ensure()
        raw_path = str(path or "~").strip() or "~"
        if raw_path not in ("~",) and not raw_path.startswith(("~/", "/")):
            base = self.cwd if self.cwd not in ("", "~") else (self.login_cwd or "")
            if base.startswith("/"):
                raw_path = posixpath.normpath(posixpath.join(base, raw_path))
        if raw_path == "~":
            target = '"$HOME"'
        elif raw_path.startswith("~/"):
            target = f'"$HOME"/{shlex.quote(raw_path[2:])}'
        else:
            target = shlex.quote(raw_path)
        _stdin, stdout, stderr = self.client.exec_command(f"cd -- {target} && pwd", timeout=15)
        out = self._decode_remote(stdout.read(MAX_OUTPUT))
        err = self._decode_remote(stderr.read(MAX_OUTPUT))
        code = stdout.channel.recv_exit_status()
        if code != 0:
            raise RDAError(err or f"directory does not exist: {raw_path}")
        self.cwd = out.strip().splitlines()[-1] if out.strip() else raw_path
        self.workspace_error = None
        if sync_shell and self.shell is not None and not getattr(self.shell, "closed", False):
            try:
                self.shell_write(f"cd -- {shlex.quote(self.cwd)}\n")
            except Exception as exc:
                # The SFTP directory change succeeded.  Do not turn a best-effort PTY
                # synchronisation failure into a false file-tree failure.
                self.workspace_error = f"interactive shell directory sync failed: {exc}"
        return self.cwd

    def open_shell(self, width: int = 120, height: int = 36) -> Dict[str, Any]:
        self._ensure()
        if self.shell is None or getattr(self.shell, "closed", False):
            self.shell = self.client.invoke_shell(term="xterm-256color", width=width, height=height)
            self.shell.settimeout(0.05)
            try:
                self.shell_decoder = codecs.getincrementaldecoder(self.shell_encoding or "utf-8")(errors="replace")
            except (LookupError, TypeError):
                self.shell_encoding = "utf-8"
                self.shell_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            if self.cwd != self.login_cwd and not self.windows_shell:
                try:
                    self.shell_write(f"cd -- {shlex.quote(self.cwd)}\n")
                except Exception:
                    pass
        return {"session_id": self.id, "shell_open": True, "cwd": self.cwd}

    def shell_write(
        self,
        data: str = "",
        data_base64: Optional[str] = None,
        append_newline: bool = False,
        key: Any = None,
    ) -> int:
        """Write text, raw bytes, or a named control key to the live PTY.

        Paramiko's ``Channel.send`` is allowed to perform a partial write.  Loop until the whole
        payload is accepted so pasted commands and escape sequences cannot be truncated.  The
        method deliberately does not echo or log the payload (it may contain a password prompt).
        """
        if self.shell is None or getattr(self.shell, "closed", False):
            self.open_shell()
        payload = encode_shell_input(
            data=data,
            data_base64=data_base64,
            key=key,
            append_newline=append_newline,
            encoding=self.shell_encoding or "utf-8",
            newline=b"\n",
        )
        total = 0
        while total < len(payload):
            try:
                sent = self.shell.send(payload[total:])
            except Exception as exc:
                raise RDAError(f"terminal input failed: {exc}") from exc
            if sent is None:
                # A few channel implementations expose sendall-like semantics and return None.
                total = len(payload)
                break
            try:
                sent = int(sent)
            except (TypeError, ValueError):
                raise RDAError("terminal input failed: channel returned an invalid byte count")
            if sent <= 0:
                raise RDAError("terminal input failed: channel closed before accepting all bytes")
            total += sent
        return total

    def shell_read(
        self,
        max_bytes: int = 65536,
        wait_ms: int = 120,
        low_latency: bool = False,
        poll_only: bool = False,
    ) -> str:
        """Read bytes from the interactive PTY.

        ``low_latency`` (or its ``poll_only`` compatibility alias) is used by the local terminal
        poller. In that mode the call is a non-blocking drain of bytes that Paramiko has already
        buffered, so an idle output poll cannot hold the stdio MCP dispatcher while the user is
        typing. The normal ``wait_ms`` behaviour remains available to model/tool callers that
        intentionally want a short long-poll after sending a command.
        """
        if self.shell is None:
            self.open_shell()
        if getattr(self.shell, "closed", False) is True and not self.shell.recv_ready():
            raise RDAError("SSH 终端已关闭。")
        if low_latency or poll_only:
            chunks: List[bytes] = []
            total = 0
            while total < max_bytes:
                try:
                    if not self.shell.recv_ready():
                        break
                    chunk = self.shell.recv(min(8192, max_bytes - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                except Exception:
                    break
            raw = b"".join(chunks)
            if not raw:
                return ""
            if self.shell_decoder is None:
                try:
                    self.shell_decoder = codecs.getincrementaldecoder(self.shell_encoding or "utf-8")(errors="replace")
                except (LookupError, TypeError):
                    self.shell_encoding = "utf-8"
                    self.shell_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            return self.shell_decoder.decode(raw, final=False)
        end = time.time() + max(0, wait_ms) / 1000
        chunks: List[bytes] = []
        total = 0
        while time.time() <= end and total < max_bytes:
            try:
                if self.shell.recv_ready():
                    chunk = self.shell.recv(min(8192, max_bytes - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    end = time.time() + 0.03
                else:
                    time.sleep(0.01)
            except Exception:
                break
        raw = b"".join(chunks)
        if not raw:
            return ""
        if self.shell_decoder is None:
            try:
                self.shell_decoder = codecs.getincrementaldecoder(self.shell_encoding or "utf-8")(errors="replace")
            except (LookupError, TypeError):
                self.shell_encoding = "utf-8"
                self.shell_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        return self.shell_decoder.decode(raw, final=False)

    def shell_resize(self, width: int, height: int) -> None:
        if self.shell is not None:
            self.shell.resize_pty(width=width, height=height)

    def list_files(self, path: Optional[str]) -> Dict[str, Any]:
        self._ensure_sftp()
        target = self._sftp_path(path)
        try:
            entries = []
            for item in self.sftp.listdir_attr(target):
                is_dir = bool(item.st_mode and (item.st_mode & 0o170000) == 0o040000)
                entries.append({
                    "name": item.filename,
                    "path": posix_join(target, item.filename),
                    "type": "directory" if is_dir else "file",
                    "size": int(item.st_size or 0),
                    "mode": oct(item.st_mode & 0o7777) if item.st_mode else None,
                    "modified": int(item.st_mtime or 0),
                })
            entries.sort(key=lambda x: (x["type"] != "directory", x["name"].lower()))
            return {"path": target, "entries": entries}
        except Exception as exc:
            raise RDAError(f"cannot list remote path {target}: {exc}") from exc

    def upload(self, local_path: Optional[str], remote_path: str, overwrite: bool = False, content_base64: Optional[str] = None, filename: Optional[str] = None) -> Dict[str, Any]:
        self._ensure_sftp()
        temp_source: Optional[Path] = None
        display_local: Optional[str] = None
        safe_name = transfer_basename(filename) if filename else None
        if content_base64 is not None:
            try:
                payload = base64.b64decode(content_base64, validate=True)
            except Exception as exc:
                raise RDAError(f"invalid content_base64: {exc}") from exc
            if len(payload) > MAX_TRANSFER:
                raise RDAError(f"file exceeds the prototype transfer limit ({MAX_TRANSFER} bytes)")
            transfer_root = (config_dir() / "transfers").resolve()
            ensure_dir(transfer_root)
            temp_source = transfer_root / f"{uuid.uuid4().hex}-{safe_name or 'upload.bin'}"
            # Defense in depth against future changes to filename handling or a hostile symlink
            # in the local transfer directory.
            resolved_source = temp_source.resolve()
            if transfer_root not in resolved_source.parents:
                raise RDAError("upload filename resolves outside the local transfer directory")
            temp_source.write_bytes(payload)
            source = temp_source
        else:
            if not local_path:
                raise RDAError("local_path or content_base64 is required")
            source = Path(local_path).expanduser().resolve()
            display_local = str(source)
            if not source.exists() or not source.is_file():
                raise RDAError(f"local file does not exist: {source}")
            if source.stat().st_size > MAX_TRANSFER:
                raise RDAError(f"file exceeds the prototype transfer limit ({MAX_TRANSFER} bytes)")
        target = self._sftp_path(remote_path)
        try:
            stat = self.sftp.stat(target)
            if stat and (stat.st_mode & 0o170000) == 0o040000:
                target = posix_join(target, safe_name or source.name)
                try:
                    self.sftp.stat(target)
                    if not overwrite:
                        raise RDAError(f"remote path already exists: {target}")
                except FileNotFoundError:
                    pass
            elif not overwrite:
                raise RDAError(f"remote path already exists: {target}")
        except FileNotFoundError:
            pass
        except RDAError:
            raise
        try:
            self.sftp.put(str(source), target)
            return {"local_path": display_local, "remote_path": target, "bytes": source.stat().st_size}
        finally:
            if temp_source is not None:
                try:
                    temp_source.unlink()
                except Exception:
                    pass

    def download(self, remote_path: str, local_path: Optional[str], overwrite: bool = False, as_base64: bool = False) -> Dict[str, Any]:
        self._ensure_sftp()
        remote_path = self._sftp_path(remote_path)
        stat = self.sftp.stat(remote_path)
        if stat.st_size > MAX_TRANSFER:
            raise RDAError(f"file exceeds the prototype transfer limit ({MAX_TRANSFER} bytes)")
        if as_base64:
            import io
            buffer = io.BytesIO()
            self.sftp.getfo(remote_path, buffer)
            return {"remote_path": remote_path, "local_path": None, "bytes": buffer.tell(), "content_base64": base64.b64encode(buffer.getvalue()).decode("ascii"), "filename": remote_path.rstrip("/").rsplit("/", 1)[-1]}
        if not local_path:
            raise RDAError("local_path is required unless as_base64=true")
        target = Path(local_path).expanduser().resolve()
        if target.exists() and not overwrite:
            raise RDAError(f"local path already exists: {target}")
        ensure_dir(target.parent)
        self.sftp.get(remote_path, str(target))
        return {"remote_path": remote_path, "local_path": str(target), "bytes": target.stat().st_size}

    def close(self) -> None:
        with self.lock:
            if getattr(self, "folder_watch", None):
                self.folder_watch.stop.set()
                self.folder_watch.wake.set()
                self.folder_watch = None
            try:
                if self.transfer:
                    self.transfer.cancel()
                if self.native_desktop:
                    import desktop_protocols
                    desktop_protocols.close(self)
                if self.xpra_tunnel:
                    self.xpra_tunnel.close()
                    self.xpra_tunnel = None
                if self.admin_active:
                    self.lock_privilege()
                # Close each layer independently.  A partially initialized or already-closed
                # channel must not prevent the underlying transport from being released.
                for resource in (self.shell, self.sftp, self.client):
                    if resource is not None:
                        try:
                            resource.close()
                        except Exception:
                            pass
            finally:
                self.shell = None
                self.shell_decoder = None
                self.sftp = None
                self.client = None
                self.session_password = None
                self.session_passphrase = None
                self.session_admin_password = None
                self.connected = False


class AdbSession(BaseSession):
    """ADB console and separate command channel, with no serial bootstrap or sudo lease."""

    def __init__(self, session_id: str, device: Device) -> None:
        super().__init__(session_id, device)
        self.transport = usb_otg.AdbTransport(device.adb_serial)

    def connect(self) -> Dict[str, Any]:
        self.transport.connect()
        self.connected = True
        return self.status()

    def read(self, max_bytes=65536, wait_ms=120, low_latency=False) -> str:
        try:
            return self.transport.read(max_bytes, 0 if low_latency else wait_ms)
        except RuntimeError:
            self.close()
            raise

    def write(self, data="", data_base64=None, append_newline=False, key=None) -> int:
        with self.lock:
            return self.transport.write(encode_shell_input(data, data_base64, key=key, append_newline=append_newline))

    def exec(self, command: str, timeout: int = 60) -> Dict[str, Any]:
        completed = self.transport.execute(command, timeout)
        return {"stdout": completed.stdout, "stderr": completed.stderr, "exit_code": completed.returncode,
                "transport": "adb", "cwd": self.cwd}

    def close(self) -> None:
        self.connected = False
        self.transport.close()


class SerialSession(BaseSession):
    def __init__(self, session_id: str, device: Device) -> None:
        super().__init__(session_id, device)
        self.port: Any = None
        configured = device.metadata.get("terminal_encoding") if isinstance(device.metadata, dict) else None
        self.terminal_encoding = SSHSession._normalize_terminal_encoding(configured or "utf-8")
        self.decoder: Any = None

    def status(self) -> Dict[str, Any]:
        result = super().status()
        result.update({"terminal_encoding": self.terminal_encoding, "ansi_colors": True})
        return result

    def connect(self) -> Dict[str, Any]:
        if serial is None:
            raise RDAError("pyserial is not installed. Run: python -m pip install -r mcp-server/requirements.txt")
        if not self.device.serial_port:
            raise RDAError("serial_port is required")
        parity = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN, "O": serial.PARITY_ODD, "M": serial.PARITY_MARK, "S": serial.PARITY_SPACE}.get(self.device.parity.upper(), serial.PARITY_NONE)
        stopbits = serial.STOPBITS_TWO if float(self.device.stop_bits) == 2 else serial.STOPBITS_ONE
        bytesize = {5: serial.FIVEBITS, 6: serial.SIXBITS, 7: serial.SEVENBITS, 8: serial.EIGHTBITS}.get(int(self.device.data_bits), serial.EIGHTBITS)
        self.port = serial.Serial(
            port=self.device.serial_port,
            baudrate=int(self.device.baud_rate),
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            timeout=0.05,
            xonxoff=self.device.flow_control == "xonxoff",
            rtscts=self.device.flow_control == "rtscts",
        )
        try:
            self.decoder = codecs.getincrementaldecoder(self.terminal_encoding)(errors="replace")
        except (LookupError, TypeError):
            self.terminal_encoding = "utf-8"
            self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.connected = True
        return self.status()

    def _ensure(self) -> None:
        if not self.connected or self.port is None:
            raise RDAError("serial session is not connected")

    def write(
        self,
        data: str = "",
        data_base64: Optional[str] = None,
        append_newline: bool = False,
        key: Any = None,
    ) -> int:
        # A confirmed serial probe must own the console until it consumes its
        # end marker. The ordinary terminal poller cannot consume those bytes.
        if self.xpra_console_busy or self.xpra_agent_busy or not self.lock.acquire(timeout=0.25):
            raise RDAError("串口正忙，请等当前设备操作结束后再输入。")
        try:
            if self.xpra_console_busy or self.xpra_agent_busy:
                raise RDAError("Agent 正在独占串口进行部署，请稍后输入。")
            return self._write_locked(data, data_base64, append_newline, key)
        finally:
            self.lock.release()

    def _write_locked(self, data: str, data_base64: Optional[str], append_newline: bool, key: Any) -> int:
        self._ensure()
        payload = encode_shell_input(
            data=data,
            data_base64=data_base64,
            key=key,
            append_newline=append_newline,
            encoding=self.terminal_encoding or "utf-8",
            newline=b"\r\n",
            serial=True,
        )
        total = 0
        while total < len(payload):
            try:
                sent = int(self.port.write(payload[total:]))
            except Exception as exc:
                raise RDAError(f"serial input failed: {exc}") from exc
            if sent <= 0:
                raise RDAError(f"serial input was truncated ({total}/{len(payload)} bytes)")
            total += sent
        return total

    def read(
        self,
        max_bytes: int = 65536,
        wait_ms: int = 120,
        low_latency: bool = False,
        poll_only: bool = False,
    ) -> str:
        if self.xpra_console_busy or self.xpra_agent_busy or not self.lock.acquire(timeout=0.05):
            return ""
        try:
            return self._read_locked(max_bytes, wait_ms, low_latency, poll_only)
        finally:
            self.lock.release()

    def _read_locked(self, max_bytes: int, wait_ms: int, low_latency: bool, poll_only: bool) -> str:
        self._ensure()
        if low_latency or poll_only:
            chunks: List[bytes] = []
            total = 0
            while total < max_bytes:
                try:
                    waiting = int(getattr(self.port, "in_waiting", 0))
                except Exception:
                    break
                if waiting <= 0:
                    break
                try:
                    chunk = self.port.read(min(waiting, max_bytes - total))
                except Exception:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
            if not raw:
                return ""
            if self.decoder is None:
                try:
                    self.decoder = codecs.getincrementaldecoder(self.terminal_encoding)(errors="replace")
                except (LookupError, TypeError):
                    self.terminal_encoding = "utf-8"
                    self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            return self.decoder.decode(raw, final=False)
        end = time.time() + max(0, wait_ms) / 1000
        chunks: List[bytes] = []
        total = 0
        while time.time() <= end and total < max_bytes:
            waiting = int(getattr(self.port, "in_waiting", 0))
            if waiting:
                chunk = self.port.read(min(waiting, max_bytes - total))
                chunks.append(chunk)
                total += len(chunk)
                end = time.time() + 0.04
            else:
                time.sleep(0.01)
        raw = b"".join(chunks)
        if not raw:
            return ""
        if self.decoder is None:
            try:
                self.decoder = codecs.getincrementaldecoder(self.terminal_encoding)(errors="replace")
            except (LookupError, TypeError):
                self.terminal_encoding = "utf-8"
                self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        return self.decoder.decode(raw, final=False)

    def exec(self, command: str, timeout: int = 8) -> Dict[str, Any]:
        self.write(command, append_newline=True)
        output = self.read(wait_ms=max(100, timeout * 1000))
        return {"stdout": output, "stderr": "", "exit_code": None, "cwd": self.cwd, "transport": "serial"}

    def close(self) -> None:
        try:
            if self.port is not None:
                try:
                    self.port.close()
                except Exception:
                    pass
        finally:
            self.port = None
            self.decoder = None
            self.connected = False


def posix_join(parent: str, child: str) -> str:
    if parent == "/":
        return "/" + child
    return parent.rstrip("/") + "/" + child


def transfer_basename(value: str) -> str:
    """Return a safe leaf name for a UI-provided upload filename.

    Browser file names are normally already basenames, but MCP tools can also be called directly.
    Normalize both separator styles and reject control characters so the temporary local source
    cannot escape its transfer directory and the remote destination cannot be accidentally nested.
    """
    normalized = str(value).replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1]
    if not name or name in (".", ".."):
        raise RDAError("upload filename must contain a file name")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise RDAError("upload filename contains a control character")
    return name


def discover_proxy_bind_host(remote_host: str) -> tuple[str, bool]:
    """Choose the local interface that can reach *remote_host* without sending payload data.

    A UDP ``connect`` only asks the OS routing table for the source address; it does not transmit a
    datagram.  This normally selects the LAN NIC shared with the board and keeps the proxy off the
    VPN/Internet-facing interfaces.  The boolean indicates that the safe route discovery failed
    and the caller had to fall back to a wildcard bind.
    """
    candidates: List[str] = []
    try:
        infos = socket.getaddrinfo(str(remote_host), 22, socket.AF_INET, socket.SOCK_DGRAM)
        for info in infos:
            target = info[4][0]
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.settimeout(1.0)
                probe.connect((target, 22))
                local = str(probe.getsockname()[0])
                if local:
                    candidates.append(local)
            except Exception:
                pass
            finally:
                probe.close()
    except Exception:
        pass
    for value in candidates:
        try:
            address = ipaddress.ip_address(value)
            if not address.is_loopback and not address.is_unspecified and not address.is_link_local:
                return value, False
        except ValueError:
            continue
    # Last-resort enumeration is useful when the remote host is a fake/test hostname.  Prefer a
    # private or otherwise non-loopback address; if none exists, binding to all interfaces is
    # explicit in the returned warning and still requires the random SOCKS credential.
    local_candidates: List[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            local_candidates.append(str(info[4][0]))
    except Exception:
        pass
    for value in local_candidates:
        try:
            address = ipaddress.ip_address(value)
            if not address.is_loopback and not address.is_unspecified and not address.is_link_local:
                return value, False
        except ValueError:
            continue
    return "0.0.0.0", True


class Socks5Proxy:
    """Small authenticated SOCKS5 TCP CONNECT proxy backed by the local OS routing table.

    This is deliberately a TCP proxy, not a transparent router.  A remote process must opt in by
    setting ``ALL_PROXY=socks5h://...`` (or passing the equivalent option to curl/apt tooling), so
    enabling it cannot silently alter the board's default routes.  The server requires a random
    per-instance token and supports only CONNECT; unauthenticated clients, BIND, and UDP ASSOCIATE
    are rejected.
    """

    mode = "socks5"
    scheme = "socks5h"

    def __init__(
        self,
        listen_host: str,
        listen_port: int,
        token: str,
        max_connections: int = DEFAULT_PROXY_CONNECTIONS,
        idle_timeout: int = DEFAULT_PROXY_IDLE_TIMEOUT,
        advertise_host: Optional[str] = None,
    ) -> None:
        self.listen_host = str(listen_host)
        self.advertise_host = str(advertise_host or listen_host)
        self.requested_port = int(listen_port)
        self.token = token
        self.max_connections = max(1, min(int(max_connections), MAX_PROXY_CONNECTIONS))
        self.idle_timeout = max(10, min(int(idle_timeout), MAX_PROXY_IDLE_TIMEOUT))
        self.max_connection_bytes = MAX_PROXY_CONNECTION_BYTES
        self.listener: Optional[socket.socket] = None
        self.port = 0
        self.started_at = iso_now()
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._clients: set[socket.socket] = set()
        self._workers: set[threading.Thread] = set()
        self._active = 0
        self._last_error: Optional[str] = None
        self._client_errors = 0

    @property
    def running(self) -> bool:
        with self._lock:
            return self.listener is not None and not self.stop_event.is_set()

    @property
    def active_connections(self) -> int:
        with self._lock:
            return self._active

    @property
    def last_error(self) -> Optional[str]:
        with self._lock:
            return self._last_error

    def start(self) -> Dict[str, Any]:
        with self._lock:
            if self.listener is not None:
                return self.status()
            listener: Optional[socket.socket] = None
            try:
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                # On Windows, SO_EXCLUSIVEADDRUSE avoids another process racing the selected port;
                # some POSIX implementations do not expose this constant, hence the guard.
                exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if exclusive is not None:
                    try:
                        listener.setsockopt(socket.SOL_SOCKET, exclusive, 1)
                    except OSError:
                        pass
                listener.bind((self.listen_host, self.requested_port))
                listener.listen(self.max_connections)
                listener.settimeout(0.5)
                self.listener = listener
                self.port = int(listener.getsockname()[1])
                self.stop_event.clear()
                self._last_error = None
                self._client_errors = 0
                self.thread = threading.Thread(target=self._serve, name="rda-socks5", daemon=True)
                self.thread.start()
            except Exception:
                try:
                    if listener is not None:
                        listener.close()
                except Exception:
                    pass
                self.listener = None
                raise
            return self.status()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            running = self.listener is not None and not self.stop_event.is_set()
            return {
                "running": running,
                "active": running,
                "status": "running" if running else "stopped",
                "listen_host": self.listen_host,
                "port": self.port,
                "local_host": self.listen_host,
                "local_port": self.port,
                "endpoint_host": self.advertise_host,
                "active_connections": self._active,
                "max_connections": self.max_connections,
                "idle_timeout": self.idle_timeout,
                "started_at": self.started_at,
                "error": redact(self._last_error) if self._last_error else None,
                "client_errors": self._client_errors,
            }

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self.stop_event.set()
            listener = self.listener
            self.listener = None
            clients = list(self._clients)
            self._clients.clear()
            workers = list(self._workers)
        if listener is not None:
            try:
                listener.close()
            except Exception:
                pass
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout=12.0)
        with self._lock:
            self.thread = None
            self.port = 0
            self._active = 0
            return {"running": False, "active": False, "status": "stopped", "stopped": True, "local_port": 0}

    def _serve(self) -> None:
        while not self.stop_event.is_set():
            listener = self.listener
            if listener is None:
                break
            try:
                client, _address = listener.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                if not self.stop_event.is_set():
                    with self._lock:
                        self._last_error = str(exc)
                        self.stop_event.set()
                        self.listener = None
                    try:
                        listener.close()
                    except Exception:
                        pass
                break
            with self._lock:
                if self.stop_event.is_set() or self._active >= self.max_connections:
                    try:
                        client.close()
                    except Exception:
                        pass
                    continue
                self._active += 1
                self._clients.add(client)
            worker = threading.Thread(target=self._handle_client, args=(client,), name="rda-socks5-client", daemon=True)
            with self._lock:
                self._workers.add(worker)
            worker.start()

    def _finish_client(self, client: socket.socket) -> None:
        with self._lock:
            self._clients.discard(client)
            self._active = max(0, self._active - 1)
        try:
            client.close()
        except Exception:
            pass

    @staticmethod
    def _read_exact(sock: socket.socket, length: int) -> bytes:
        result = bytearray()
        while len(result) < length:
            chunk = sock.recv(length - len(result))
            if not chunk:
                raise ConnectionError("proxy client closed the connection")
            result.extend(chunk)
        return bytes(result)

    @staticmethod
    def _socks_reply(code: int, address: str = "0.0.0.0", port: int = 0) -> bytes:
        try:
            packed = socket.inet_aton(address)
            return b"\x05" + bytes((code, 0, 1)) + packed + struct.pack("!H", int(port))
        except OSError:
            return b"\x05" + bytes((code, 0, 1)) + b"\x00\x00\x00\x00" + struct.pack("!H", int(port))

    def _authenticate(self, client: socket.socket) -> None:
        greeting = self._read_exact(client, 2)
        if greeting[0] != 5:
            raise RDAError("SOCKS version is not supported")
        methods = self._read_exact(client, greeting[1])
        if 2 not in methods:  # RFC 1929 username/password method
            client.sendall(b"\x05\xff")
            raise RDAError("SOCKS client did not offer username/password authentication")
        client.sendall(b"\x05\x02")
        auth_header = self._read_exact(client, 2)
        if auth_header[0] != 1:
            raise RDAError("SOCKS authentication version is not supported")
        username = self._read_exact(client, auth_header[1])
        password_length = self._read_exact(client, 1)[0]
        password = self._read_exact(client, password_length)
        token_bytes = self.token.encode("ascii")
        if not (hmac.compare_digest(username, b"rda") and hmac.compare_digest(password, token_bytes)):
            client.sendall(b"\x01\x01")
            raise RDAError("SOCKS authentication failed")
        client.sendall(b"\x01\x00")

    def _read_destination(self, client: socket.socket) -> tuple[str, int]:
        request = self._read_exact(client, 4)
        if request[0] != 5:
            raise RDAError("SOCKS request version is not supported")
        if request[1] != 1:
            client.sendall(self._socks_reply(7))  # command not supported
            raise RDAError("only SOCKS TCP CONNECT is supported")
        atyp = request[3]
        if atyp == 1:
            host = socket.inet_ntoa(self._read_exact(client, 4))
        elif atyp == 3:
            length = self._read_exact(client, 1)[0]
            if length == 0 or length > 253:
                client.sendall(self._socks_reply(8))
                raise RDAError("invalid SOCKS domain name")
            host = self._read_exact(client, length).decode("idna", errors="strict")
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, self._read_exact(client, 16))
        else:
            client.sendall(self._socks_reply(8))
            raise RDAError("SOCKS address type is not supported")
        port = struct.unpack("!H", self._read_exact(client, 2))[0]
        if not port:
            client.sendall(self._socks_reply(8))
            raise RDAError("SOCKS destination port must be non-zero")
        return host, port

    def _relay(self, client: socket.socket, upstream: socket.socket) -> None:
        def send_all(target: socket.socket, payload: bytes) -> bool:
            """Send a complete chunk on a non-blocking socket without truncating large writes."""
            view = memoryview(payload)
            while view and not self.stop_event.is_set():
                try:
                    sent = target.send(view)
                except BlockingIOError:
                    try:
                        _readable, writable, errors = select.select([], [target], [target], 0.5)
                    except (OSError, ValueError):
                        return False
                    if errors or not writable:
                        continue
                    continue
                except OSError:
                    return False
                if sent <= 0:
                    return False
                view = view[sent:]
            return not view

        sockets = [client, upstream]
        transferred = 0
        last_activity = time.monotonic()
        for sock in sockets:
            sock.setblocking(False)
        while not self.stop_event.is_set():
            if time.monotonic() - last_activity > self.idle_timeout:
                break
            try:
                readable, _writable, _errors = select.select(sockets, [], sockets, 0.5)
            except (OSError, ValueError):
                break
            if not readable and not _errors:
                continue
            if _errors:
                break
            for source in readable:
                try:
                    chunk = source.recv(65536)
                except (BlockingIOError, OSError):
                    chunk = b""
                if not chunk:
                    return
                target = upstream if source is client else client
                if not send_all(target, chunk):
                    return
                transferred += len(chunk)
                last_activity = time.monotonic()
                if transferred > self.max_connection_bytes:
                    return

    def _handle_client(self, client: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            client.settimeout(10.0)
            self._authenticate(client)
            host, port = self._read_destination(client)
            try:
                upstream = socket.create_connection((host, port), timeout=10.0)
            except Exception:
                try:
                    client.sendall(self._socks_reply(5))  # connection refused/failure
                except Exception:
                    pass
                return
            client.sendall(self._socks_reply(0))
            self._relay(client, upstream)
        except (ConnectionError, BrokenPipeError, socket.timeout):
            # A client closing a normal tunnel is not a proxy failure and should not make the
            # status badge turn red.
            pass
        except Exception as exc:
            # Authentication, malformed requests, and an unreachable destination are client
            # errors.  Count them separately so one mistyped token cannot make the listener look
            # broken in the panel; only the accept loop records ``error``.
            message = str(exc)
            if "closed the connection" not in message.lower():
                with self._lock:
                    self._client_errors += 1
        finally:
            if upstream is not None:
                try:
                    upstream.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    upstream.close()
                except Exception:
                    pass
            self._finish_client(client)
            with self._lock:
                self._workers.discard(threading.current_thread())


class ProxyManager:
    """Own authenticated local proxies and tie their lifetime to an SSH session."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._by_id: Dict[str, Socks5Proxy | SSHProxy] = {}
        self._by_session: Dict[str, str] = {}
        self._session_devices: Dict[str, str] = {}
        # Keep recently stopped credentials only long enough to redact a PTY echo that was queued
        # before stop. They are never returned to callers and expire from process memory.
        self._retired_tokens: Dict[str, tuple[str, float]] = {}
        # A token can be split across two PTY reads.  Keep only a possible secret prefix for a
        # short period so the model never receives two individually harmless chunks that compose a
        # usable credential.
        self._stream_tails: Dict[str, tuple[str, float, int]] = {}

    def _status(self, proxy_id: str, include_token: bool = False) -> Dict[str, Any]:
        proxy = self._by_id.get(proxy_id)
        if proxy is None:
            raise RDAError(f"unknown proxy: {proxy_id}")
        result = {"proxy_id": proxy_id, **proxy.status()}
        if include_token:
            result["token"] = proxy.token
        return result

    def start(self, session_id: str, session: BaseSession, args: Dict[str, Any]) -> Dict[str, Any]:
        if not session.connected:
            raise RDAError("session is disconnected")
        if session.kind != "ssh":
            raise RDAError("the local VPN proxy is available for SSH sessions only")
        requested_device_id = args.get("device_id")
        if requested_device_id and str(requested_device_id) != session.device.id:
            raise RDAError("proxy session does not belong to the selected device")
        mode = str(args.get("mode") or "socks5").strip().lower()
        if mode not in ("socks5", "socks5h", "socks", "ssh"):
            raise RDAError("mode must be ssh or socks5")
        tunneled = mode == "ssh"
        if tunneled and any(args.get(key) for key in ("listen_host", "listen_port", "local_port")):
            raise RDAError("SSH 转发自动使用设备回环端口，无需填写监听地址或端口。")
        with self._lock:
            existing_id = self._by_session.get(session_id)
            if existing_id:
                existing = self._by_id.get(existing_id)
                if existing and existing.running:
                    if (existing.mode == "ssh") != tunneled:
                        raise RDAError("该会话已启用另一种代理模式，请先停止当前代理。")
                    result = self._status(existing_id, include_token=True)
                    result["session_id"] = session_id
                    result["device_id"] = session.device.id
                    if tunneled:
                        return self._with_proxy_instructions(result)
                    result["protocol"] = "socks5"
                    result["mode"] = "socks5"
                    try:
                        existing_address = ipaddress.ip_address(existing.listen_host)
                        result["lan_exposure"] = not existing_address.is_loopback
                        if existing_address.is_loopback:
                            result["warning"] = "代理绑定在回环地址，远程主机无法直接访问。"
                        elif existing_address.is_unspecified:
                            result["warning"] = "代理绑定在 0.0.0.0，会监听本机所有 IPv4 网卡；请确认防火墙。"
                        else:
                            result["warning"] = f"代理正在监听局域网地址 {existing.listen_host}；请确认防火墙。"
                    except ValueError:
                        result["lan_exposure"] = True
                        result["warning"] = "代理监听地址无法解析，请确认本机防火墙。"
                    result["requires_user_confirmation"] = result["lan_exposure"]
                    return self._with_proxy_instructions(result)
                stale = self._by_id.pop(existing_id, None)
                self._by_session.pop(session_id, None)
                if stale is not None:
                    self._retired_tokens[stale.token] = (self._endpoint(stale), time.time() + 600)
                    stale.stop()
            requested_host = str(args.get("listen_host") or "").strip()
            warning: Optional[str] = None
            if tunneled:
                listen_host = "127.0.0.1"
            elif requested_host:
                listen_host = requested_host
            else:
                listen_host, wildcard = discover_proxy_bind_host(session.device.host)
                if wildcard:
                    warning = "无法确定与远程主机共享的局域网网卡，已绑定 0.0.0.0；请确认防火墙规则，并在使用后立即停止代理。"
            try:
                address = ipaddress.ip_address(listen_host)
            except ValueError as exc:
                raise RDAError("listen_host must be a literal IPv4 address") from exc
            if address.version != 4:
                raise RDAError("listen_host must be an IPv4 address")
            if not address.is_loopback and not bool(args.get("approved", False)):
                raise RDAError("explicit approval is required before binding the proxy to a LAN or wildcard interface")
            if tunneled:
                warning = None
            elif address.is_loopback:
                warning = "代理绑定在回环地址，远程主机无法直接访问；请填写本机与设备同网段的 IPv4 地址。"
            elif address.is_unspecified:
                warning = warning or "代理绑定在 0.0.0.0，会监听本机所有 IPv4 网卡；请确认局域网防火墙，并在使用后立即停止。"
            else:
                warning = warning or f"代理将监听局域网地址 {listen_host}；请确认本机防火墙仅允许可信设备访问，并在使用后立即停止。"
            lan_exposure = not address.is_loopback
            endpoint_host = listen_host
            if address.is_unspecified:
                discovered_host, _wildcard = discover_proxy_bind_host(session.device.host)
                if discovered_host != "0.0.0.0":
                    endpoint_host = discovered_host
            # ``local_port`` is the name used by the bundled panel; ``listen_port`` is the
            # explicit MCP spelling.  Accept both so older panel builds remain compatible.
            try:
                requested_port = int(args.get("listen_port") or args.get("local_port") or 0)
            except (TypeError, ValueError) as exc:
                raise RDAError("listen_port must be an integer") from exc
            if requested_port < 0 or requested_port > 65535:
                raise RDAError("listen_port must be between 0 and 65535 (0 chooses a free port)")
            try:
                max_connections = int(args.get("max_connections") or DEFAULT_PROXY_CONNECTIONS)
                idle_timeout = int(args.get("idle_timeout") or DEFAULT_PROXY_IDLE_TIMEOUT)
            except (TypeError, ValueError) as exc:
                raise RDAError("max_connections and idle_timeout must be integers") from exc
            if max_connections < 1 or max_connections > MAX_PROXY_CONNECTIONS:
                raise RDAError(f"max_connections must be between 1 and {MAX_PROXY_CONNECTIONS}")
            if idle_timeout < 10 or idle_timeout > MAX_PROXY_IDLE_TIMEOUT:
                raise RDAError(f"idle_timeout must be between 10 and {MAX_PROXY_IDLE_TIMEOUT} seconds")
            token = secrets.token_urlsafe(32)
            proxy_id = str(uuid.uuid4())
            try:
                if tunneled:
                    proxy = SSHProxy(session, token, max_connections, idle_timeout, str(args.get("vpn_ip") or "").strip())
                else:
                    proxy = Socks5Proxy(listen_host, requested_port, token, max_connections, idle_timeout, endpoint_host)
                proxy.start()
            except (OSError, ValueError) as exc:
                raise RDAError(f"无法启动本机代理：{exc}") from exc
            self._by_id[proxy_id] = proxy
            self._by_session[session_id] = proxy_id
            self._session_devices[session_id] = session.device.id
            result = self._status(proxy_id, include_token=True)
            result["session_id"] = session_id
            result["device_id"] = session.device.id
            result.setdefault("protocol", "socks5")
            result["mode"] = proxy.mode
            result["warning"] = warning
            result["lan_exposure"] = lan_exposure
            result["requires_user_confirmation"] = lan_exposure
            return self._with_proxy_instructions(result)

    @staticmethod
    def _endpoint(proxy: Socks5Proxy | SSHProxy) -> str:
        return f"{proxy.scheme}://rda:{proxy.token}@{proxy.advertise_host}:{proxy.port}"

    @staticmethod
    def _with_proxy_instructions(result: Dict[str, Any]) -> Dict[str, Any]:
        host = result.get("endpoint_host") or result.get("listen_host")
        port = result.get("port")
        token = result.get("token")
        # The token is intentionally returned only by the start call.  These strings are consumed
        # by the local UI; the UI may explicitly apply the export command to the active terminal
        # after warning the user, but the backend never injects it by itself.
        if token:
            scheme = "http" if result.get("mode") == "ssh" else "socks5h"
            endpoint = f"{scheme}://rda:{token}@{host}:{port}"
            result["endpoint"] = endpoint
            result["environment"] = {
                "ALL_PROXY": endpoint,
                "all_proxy": endpoint,
                "HTTP_PROXY": endpoint,
                "HTTPS_PROXY": endpoint,
                "http_proxy": endpoint,
                "https_proxy": endpoint,
            }
            result["export_command"] = (
                f" export ALL_PROXY={shlex.quote(endpoint)}; "
                'export all_proxy="$ALL_PROXY" HTTP_PROXY="$ALL_PROXY" HTTPS_PROXY="$ALL_PROXY" '
                'http_proxy="$ALL_PROXY" https_proxy="$ALL_PROXY" '
                "NO_PROXY= no_proxy="
            )
            result["curl_example"] = f"curl --proxy {shlex.quote(endpoint)} https://www.google.com/generate_204"
        return result

    def health_check(self, session_id: str, session: BaseSession, proxy_id: Optional[str] = None, timeout: int = 15) -> Dict[str, Any]:
        """Probe the listener from the remote SSH host without exposing its credential."""
        with self._lock:
            owned = self._by_session.get(session_id)
            if proxy_id and owned != proxy_id:
                raise RDAError("proxy does not belong to this session")
            if not owned:
                return {"session_id": session_id, "checked": False, "ok": False, "status": "stopped", "error": "no proxy is active for this session"}
            proxy = self._by_id.get(owned)
            if proxy is None or not proxy.running:
                return {"session_id": session_id, "proxy_id": owned, "checked": False, "ok": False, "status": "stopped", "error": "proxy listener is not running"}
            endpoint = self._endpoint(proxy)
        if not isinstance(session, SSHSession):
            return {"session_id": session_id, "proxy_id": owned, "checked": False, "ok": False, "status": "unsupported", "error": "remote proxy health checks require SSH"}
        quoted = shlex.quote(endpoint)
        command = (
            "export LC_ALL=C; unset NO_PROXY no_proxy; "
            "if ! command -v curl >/dev/null 2>&1; then "
            "printf '__RDA_PROXY_HEALTH__ unsupported\\n'; "
            "else code=$(curl --max-time 8 --silent --output /dev/null --write-out '%{http_code}' "
            f"--proxy {quoted} https://www.google.com/generate_204 2>/dev/null); rc=$?; "
            "printf '__RDA_PROXY_HEALTH__ rc=%s code=%s\\n' \"$rc\" \"$code\"; fi"
        )
        try:
            result = session.exec(command, session.cwd, max(5, min(int(timeout), 30)))
        except Exception as exc:
            return {"session_id": session_id, "proxy_id": owned, "checked": True, "ok": False, "status": "failed", "error": self.redact_stream(redact(str(exc)))}
        output = f"{result.get('stdout') or ''}\n{result.get('stderr') or ''}"
        if "__RDA_PROXY_HEALTH__ unsupported" in output:
            return {"session_id": session_id, "proxy_id": owned, "checked": True, "ok": False, "status": "unsupported", "error": "远程主机没有 curl，无法自动验证 Google 连通性"}
        match = re.search(r"__RDA_PROXY_HEALTH__ rc=(\d+) code=([^\s\r\n]*)", output)
        if not match:
            return {"session_id": session_id, "proxy_id": owned, "checked": True, "ok": False, "status": "failed", "error": "远程主机未返回代理连通性结果"}
        exit_code = int(match.group(1))
        http_code = match.group(2)
        ok = exit_code == 0 and http_code == "204"
        reason = {
            7: "无法连接到代理端口，请检查设备上的 SSH 转发权限和连接状态。",
            28: "访问 Google 超时，请检查本机 VPN 连接和分流规则。",
            56: "隧道建立失败，请检查本机系统代理是否可用、VPN 是否已连接。",
            60: "设备无法校验 Google 的 TLS 证书，请检查系统时间和 CA 证书。",
        }.get(exit_code, f"设备无法通过本机代理访问 Google（curl {exit_code}，HTTP {http_code}），请检查本机 VPN 和代理设置。")
        return {
            "session_id": session_id,
            "proxy_id": owned,
            "checked": True,
            "ok": ok,
            "status": "ok" if ok else "failed",
            "exit_code": exit_code,
            "http_code": http_code,
            "error": None if ok else reason,
        }

    def stop(self, session_id: str, proxy_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            self._stream_tails.pop(session_id, None)
            owned = self._by_session.get(session_id)
            if not owned:
                if proxy_id:
                    raise RDAError("no proxy is active for this session")
                return {"session_id": session_id, "running": False, "active": False, "status": "stopped", "stopped": True, "already_stopped": True, "reason": "no proxy for session"}
            if proxy_id and proxy_id != owned:
                raise RDAError("proxy does not belong to this session")
            proxy = self._by_id.pop(owned, None)
            self._by_session.pop(session_id, None)
            self._session_devices.pop(session_id, None)
            if proxy is not None:
                self._retired_tokens[proxy.token] = (self._endpoint(proxy), time.time() + 600)
        if proxy is not None:
            proxy.stop()
        return {"session_id": session_id, "proxy_id": owned, "running": False, "active": False, "status": "stopped", "stopped": True, "local_port": 0}

    def status(self, session_id: str, proxy_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            owned = self._by_session.get(session_id)
            if proxy_id and owned != proxy_id:
                raise RDAError("proxy does not belong to this session")
            if not owned:
                return {"session_id": session_id, "running": False, "active": False, "status": "stopped", "proxy_id": None, "local_port": 0}
            result = self._status(owned, include_token=False)
            result["session_id"] = session_id
            return result

    def stop_for_session(self, session_id: str) -> None:
        try:
            self.stop(session_id)
        except Exception:
            pass

    def stop_all(self) -> None:
        with self._lock:
            session_ids = list(self._by_session)
        for session_id in session_ids:
            self.stop_for_session(session_id)

    def redact_stream(self, value: str, stream_id: Optional[str] = None, final: bool = False) -> str:
        """Hide active proxy credentials if a shell echoes an export command or `env`."""
        incoming = str(value or "")
        with self._lock:
            proxies = list(self._by_id.values())
            now = time.time()
            self._retired_tokens = {token: item for token, item in self._retired_tokens.items() if item[1] > now}
            retired = list(self._retired_tokens.values())
            previous = self._stream_tails.pop(stream_id, None) if stream_id else None
        credentials = [(proxy.token, self._endpoint(proxy)) for proxy in proxies]
        credentials.extend((endpoint.rsplit("rda:", 1)[-1].split("@", 1)[0], endpoint) for endpoint, _expiry in retired)
        credentials.extend((base64.b64encode(f"rda:{token}".encode("ascii")).decode("ascii"), "")
                           for token, endpoint in list(credentials) if endpoint.startswith("http://"))
        tail, since, emitted = previous or ("", now, 0)
        combined = tail + incoming
        if not combined:
            return ""
        if stream_id and not final and not incoming and credentials:
            # Empty polls must not keep renewing the timeout on a typed 'h' or 's'.
            # Keep a copy for matching a later credential, even after echoing a few
            # harmless characters. Never flush a long partial credential on timeout.
            release = len(tail) if len(tail) <= 3 and now - since >= 0.05 else emitted
            with self._lock:
                self._stream_tails[stream_id] = (tail, since, release)
            return tail[emitted:release]

        # Only buffer actual secrets. Buffering a URL scheme would also delay ordinary
        # command lines ending in e.g. "http://". Drop already-echoed characters once.
        overlap = 0
        if stream_id and not final:
            for token, _ in credentials:
                for length in range(min(len(token) - 1, len(combined)), 0, -1):
                    if combined.endswith(token[:length]):
                        overlap = max(overlap, length)
                        break
        if overlap:
            start = len(combined) - overlap
            # Do not split a completed match just because its suffix happens to
            # coincide with the first character of a different credential.
            if any(combined.rfind(token) >= 0 and combined.rfind(token) + len(token) > start
                   for token, _ in credentials):
                overlap = 0
            else:
                with self._lock:
                    self._stream_tails[stream_id] = (combined[start:], now, max(0, emitted - start))
                combined = combined[:start]
        if emitted and not any(combined.startswith(token) for token, _ in credentials):
            combined = combined[emitted:]
        result = combined
        for token, endpoint in credentials:
            if token:
                if endpoint:
                    result = result.replace(endpoint, endpoint.split(":", 1)[0] + "://rda:<proxy-token-redacted>@<proxy-endpoint>")
                result = result.replace(token, "<proxy-token-redacted>")
        return result

    def clear_stream(self, stream_id: str) -> None:
        with self._lock:
            self._stream_tails.pop(stream_id, None)

    def command_prefix(self, session_id: str) -> str:
        """Return an internal shell prefix for model-driven commands on this session.

        The prefix is never returned to the caller.  It lets ``remote_exec`` use the same
        local VPN route as the panel's interactive PTY after the user enables forwarding.
        """
        with self._lock:
            owned = self._by_session.get(session_id)
            proxy = self._by_id.get(owned) if owned else None
            if proxy is None or not proxy.running:
                return ""
            endpoint = self._endpoint(proxy)
        quoted = shlex.quote(endpoint)
        return (
            f"export ALL_PROXY={quoted} all_proxy={quoted} HTTP_PROXY={quoted} HTTPS_PROXY={quoted} "
            f"http_proxy={quoted} https_proxy={quoted} NO_PROXY= no_proxy=; "
        )


class SessionManager:
    def __init__(
        self,
        devices: DeviceStore,
        credentials: CredentialStore,
        audit: AuditLog,
        proxies: Optional[ProxyManager] = None,
    ) -> None:
        self.devices = devices
        self.credentials = credentials
        self.audit = audit
        self.proxies = proxies
        self.sessions: Dict[str, BaseSession] = {}
        self.lock = threading.RLock()

    def connect(self, device_id: str, trust_on_first_use: bool = False, password: Optional[str] = None, passphrase: Optional[str] = None, save_credential: bool = False) -> Dict[str, Any]:
        with self.lock:
            device = self.devices.get(device_id)
            for current in list(self.sessions.values()):
                if isinstance(current, AdbSession) and current.device.id == device_id and (
                    not current.connected or current.transport.ended
                ):
                    self.disconnect(current.id)
                    continue
                if current.device.id == device_id and current.connected:
                    return {**current.status(), "reused": True}
            session_id = str(uuid.uuid4())
            session: BaseSession
            if device.kind == "ssh":
                session = SSHSession(session_id, device, self.credentials, trust_on_first_use)
                try:
                    result = session.connect(password=password, passphrase=passphrase, save_credential=save_credential)
                except Exception:
                    # A failed post-auth step (for example an SFTP subsystem error raised by a
                    # future transport implementation) must not leave a live Paramiko socket.
                    session.close()
                    raise
            else:
                session = AdbSession(session_id, device) if device.kind == "adb" else SerialSession(session_id, device)
                try:
                    result = session.connect()
                except Exception:
                    session.close()
                    raise
            self.sessions[session_id] = session
            self.audit.record("connect", device_id, {"kind": device.kind, "session_id": session_id})
            return result

    def get(self, session_id: str) -> BaseSession:
        with self.lock:
            try:
                session = self.sessions[session_id]
            except KeyError as exc:
                raise RDAError(f"unknown session: {session_id}") from exc
        if not session.connected:
            raise RDAError("session is disconnected")
        return session

    def get_for_device(self, device_id: str) -> Optional[BaseSession]:
        """Return the connected session owned by *device_id*, if one exists.

        A profile currently owns at most one live session.  Keeping this lookup in the session
        manager avoids callers rebuilding a device-to-session map from an unlocked dictionary and
        gives batch operations a stable, validated target resolution boundary.
        """
        with self.lock:
            for session in self.sessions.values():
                if session.device.id == device_id and session.connected:
                    return session
        return None

    def update_profile(self, args: Dict[str, Any]) -> Device:
        from profile_edit import edit_profile

        patch = args.get("device")
        if not isinstance(patch, dict) or not isinstance(patch.get("id"), str):
            raise RDAError("请选择已保存的设备")
        _validate_profile_secrets(patch)
        with self.lock, self.devices._lock:
            current = self.devices.get(patch["id"])
            if args.get("expected_updated_at") and args["expected_updated_at"] != current.updated_at:
                raise RDAError("此设备已在其他窗口更新，请取消编辑并刷新设备列表。")
            active = self.get_for_device(current.id)
            try:
                updated = edit_profile(self.devices, self.credentials, current, active, args)
            except ValueError as exc:
                raise RDAError(str(exc)) from exc
            if active:
                active.device = updated
                if isinstance(active, SSHSession):
                    if args.get("admin_password"):
                        # Persisting a just-verified sudo password must not
                        # invalidate the lease that authorized this operation.
                        if not (active.admin_active and active.session_admin_password == args["admin_password"]
                                and "admin_username" not in patch):
                            active.session_admin_password = None
                            active.admin_active = False
                            active.admin_expires_at = None
                    if args.get("password"):
                        active.session_password = None
            return updated

    def disconnect(self, session_id: str) -> Dict[str, Any]:
        with self.lock:
            session = self.sessions.pop(session_id, None)
            if session is None:
                raise RDAError(f"unknown session: {session_id}")
            if self.proxies is not None:
                self.proxies.stop_for_session(session_id)
            session.close()
            self.audit.record("disconnect", session.device.id, {"session_id": session_id})
            return {"session_id": session_id, "disconnected": True}

    def list_status(self) -> List[Dict[str, Any]]:
        # Copy under the manager lock, then let individual sessions compute status without keeping
        # the global mapping locked.  Status can revoke an expired sudo lease and may perform a
        # short best-effort remote call.
        with self.lock:
            sessions = list(self.sessions.values())
        return [session.status() for session in sessions]


class App:
    def __init__(self) -> None:
        self._task_panel = None
        self.devices = DeviceStore()
        self.credentials = CredentialStore()
        self.audit = AuditLog()
        self.proxies = ProxyManager()
        self.sessions = SessionManager(self.devices, self.credentials, self.audit, self.proxies)
        # The panel's multi-select state is deliberately ephemeral.  It belongs to this MCP
        # process/task, is never written into a device profile, and disappears when the task is
        # closed.  Keeping an ordered list makes batch result ordering match the user's sidebar.
        self._target_selection: List[str] = []
        self._target_selection_active_device_id: Optional[str] = None
        self._target_selection_updated_at: Optional[str] = None
        self._target_selection_lock = threading.RLock()

    def close(self) -> None:
        """Release listeners and remote sessions when the MCP process is stopping."""
        if self._task_panel is not None:
            self._task_panel.close()
        self.proxies.stop_all()
        for session_id in list(self.sessions.sessions):
            try:
                self.sessions.disconnect(session_id)
            except Exception:
                pass
        with self._target_selection_lock:
            self._target_selection.clear()
            self._target_selection_active_device_id = None
            self._target_selection_updated_at = None

    def _redact_proxy_data(self, value: Any) -> Any:
        """Recursively remove local proxy credentials from remote output.

        A proxy export is intentionally available to the local panel, but a remote command
        such as ``env`` must not be able to disclose that credential back to the model.  Apply
        the same redaction used by the interactive stream to every result shape, including the
        nested object returned by ``remote_probe``.
        """
        if isinstance(value, str):
            return self.proxies.redact_stream(value)
        if isinstance(value, dict):
            return {key: self._redact_proxy_data(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._redact_proxy_data(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self._redact_proxy_data(item) for item in value)
        return value

    @staticmethod
    def _target_id_list(value: Any, field: str) -> List[str]:
        """Validate and deduplicate a bounded array of target identifiers."""
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
            raise RDAError(f"{field} must be an array")
        if len(value) > MAX_BATCH_TARGETS:
            raise RDAError(f"{field} exceeds the {MAX_BATCH_TARGETS}-target limit")
        result: List[str] = []
        seen: set[str] = set()
        for raw in value:
            target_id = str(raw or "").strip()
            if not target_id:
                raise RDAError(f"{field} contains an empty identifier")
            if target_id not in seen:
                seen.add(target_id)
                result.append(target_id)
        return result

    @staticmethod
    def _target_summary(device: Device, status: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Return enough identity to confirm a target without returning credential references."""
        current = dict(status or {})
        result: Dict[str, Any] = {
            "device_id": device.id,
            "name": device.name,
            "kind": device.kind,
            "connected": bool(current.get("connected", False)),
            "session_id": current.get("session_id"),
        }
        if device.kind == "ssh":
            result.update({
                "host": device.host,
                "port": int(device.port or 22),
                "username": device.username,
            })
        elif device.kind == "adb":
            result["adb_serial"] = device.adb_serial
        else:
            result.update({
                "serial_port": device.serial_port,
                "baud_rate": int(device.baud_rate or 115200),
            })
        for key in (
            "cwd",
            "created_at",
            "admin_active",
            "xpra_agent_busy",
            "admin_expires_at",
            "sftp_available",
            "native_file_drag",
            "terminal_encoding",
        ):
            if key in current:
                result[key] = current[key]
        return result

    def _device_rows(self) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        statuses = self.sessions.list_status()
        # A live session must never silently adopt another process's target.
        if not statuses:
            self.devices.refresh()
        active = {status["device_id"]: status for status in statuses}
        with self._target_selection_lock:
            selected = set(self._target_selection)
        rows: List[Dict[str, Any]] = []
        for device in self.devices.all():
            row = device.to_dict()
            row["status"] = active.get(device.id, {"connected": False, "kind": device.kind})
            row["selected_for_agent"] = device.id in selected
            rows.append(row)
        return rows, statuses

    def _selection_payload(self) -> Dict[str, Any]:
        with self._target_selection_lock:
            selected_ids = list(self._target_selection)
            active_device_id = self._target_selection_active_device_id
            updated_at = self._target_selection_updated_at
        statuses = {status["device_id"]: status for status in self.sessions.list_status()}
        targets: List[Dict[str, Any]] = []
        stale_ids: List[str] = []
        for device_id in selected_ids:
            try:
                device = self.devices.get(device_id)
            except RDAError:
                stale_ids.append(device_id)
                continue
            targets.append(self._target_summary(device, statuses.get(device_id)))
        # Device deletion normally prunes the selection immediately.  This defensive cleanup also
        # handles a manually edited profile file without returning an unusable target to Codex.
        if stale_ids:
            with self._target_selection_lock:
                stale = set(stale_ids)
                self._target_selection = [item for item in self._target_selection if item not in stale]
                selected_ids = list(self._target_selection)
                if active_device_id in stale:
                    if self._target_selection_active_device_id == active_device_id:
                        self._target_selection_active_device_id = None
                    active_device_id = None
        active_target: Optional[Dict[str, Any]] = None
        if active_device_id:
            try:
                active_device = self.devices.get(active_device_id)
                active_target = self._target_summary(active_device, statuses.get(active_device_id))
            except RDAError:
                # A profile can be removed by another panel instance between the two snapshots.
                # Treat its active marker as stale while keeping the selected list usable.
                with self._target_selection_lock:
                    if self._target_selection_active_device_id == active_device_id:
                        self._target_selection_active_device_id = None
                active_device_id = None
        connected_session_ids = [str(item["session_id"]) for item in targets if item.get("connected") and item.get("session_id")]
        # Checked devices are authoritative even if all of them are offline.
        effective = targets if selected_ids else ([active_target] if active_target else [])
        return {
            "scope": "current-mcp-task",
            "agent_scope": "checked" if selected_ids else "focused" if active_target else "none",
            "agent_targets": effective,
            "agent_session_ids": [t["session_id"] for t in effective if t.get("connected") and t.get("session_id")],
            "persisted": False,
            "updated_at": updated_at,
            "device_ids": selected_ids,
            "selected_device_ids": selected_ids,
            "active_device_id": active_device_id,
            "active_target": active_target,
            "session_ids": connected_session_ids,
            "selected_count": len(targets),
            "connected_count": len(connected_session_ids),
            "targets": targets,
        }

    def _set_target_selection(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if "device_ids" not in args and "selected_device_ids" in args:
            args = {**args, "device_ids": args.get("selected_device_ids")}
        if "device_ids" not in args and "session_ids" not in args:
            raise RDAError("device_ids or session_ids is required; pass an empty array to clear the selection")
        device_ids = self._target_id_list(args.get("device_ids"), "device_ids")
        session_ids = self._target_id_list(args.get("session_ids"), "session_ids")
        ordered: List[str] = []
        seen: set[str] = set()
        # Validate the complete replacement before changing state.  A typo cannot leave the
        # panel with a partially updated target set.
        for device_id in device_ids:
            self.devices.get(device_id)
            if device_id not in seen:
                seen.add(device_id)
                ordered.append(device_id)
        for session_id in session_ids:
            session = self.sessions.get(session_id)
            device_id = session.device.id
            self.devices.get(device_id)
            if device_id not in seen:
                seen.add(device_id)
                ordered.append(device_id)
        if len(ordered) > MAX_BATCH_TARGETS:
            raise RDAError(f"target selection exceeds the {MAX_BATCH_TARGETS}-target limit")
        active_raw = args.get("active_device_id")
        active_device_id = str(active_raw).strip() if active_raw not in (None, "") else None
        if active_device_id:
            # The focused terminal tab and the batch-selection checkboxes are independent.  The
            # active tab may therefore be a configured device that is not currently selected for
            # broadcast commands, but it must still resolve to an existing profile.
            self.devices.get(active_device_id)
        # An explicit empty value closes the last focused tab. Omitting the key
        # leaves focus alone for callers that only update the checked set.
        if active_device_id is None and "active_device_id" not in args:
            with self._target_selection_lock:
                previous_active = self._target_selection_active_device_id
            if previous_active:
                try:
                    self.devices.get(previous_active)
                except RDAError:
                    previous_active = None
            active_device_id = previous_active or (ordered[0] if ordered else None)
        with self._target_selection_lock:
            self._target_selection = ordered
            self._target_selection_active_device_id = active_device_id
            self._target_selection_updated_at = iso_now()
        self.audit.record("set_target_selection", None, {"device_ids": ordered, "count": len(ordered)})
        selection = self._selection_payload()
        # Keep the canonical nested object while exposing small top-level aliases for older
        # panels that treated selection as a flat response.
        return {
            "selection": selection,
            "device_ids": list(selection["device_ids"]),
            "selected_device_ids": list(selection["device_ids"]),
            "active_device_id": selection.get("active_device_id"),
        }

    def _remove_target_device(self, device_id: str) -> None:
        with self._target_selection_lock:
            previous = list(self._target_selection)
            self._target_selection = [item for item in previous if item != device_id]
            removed_focus = self._target_selection_active_device_id == device_id
            if removed_focus:
                self._target_selection_active_device_id = None
            if removed_focus or self._target_selection != previous:
                self._target_selection_updated_at = iso_now()

    def _resolve_batch_targets(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        explicit_devices = self._target_id_list(args.get("device_ids"), "device_ids")
        explicit_sessions = self._target_id_list(args.get("session_ids"), "session_ids")
        has_explicit = bool(explicit_devices or explicit_sessions)
        use_selection = bool(args.get("use_selection", not has_explicit))

        device_ids: List[str] = []
        direct_sessions: Dict[str, BaseSession] = {}
        seen: set[str] = set()
        for device_id in explicit_devices:
            self.devices.get(device_id)
            if device_id not in seen:
                seen.add(device_id)
                device_ids.append(device_id)
        for session_id in explicit_sessions:
            session = self.sessions.get(session_id)
            device_id = session.device.id
            self.devices.get(device_id)
            if device_id not in seen:
                seen.add(device_id)
                device_ids.append(device_id)
            direct_sessions[device_id] = session
        if use_selection:
            with self._target_selection_lock:
                selected = list(self._target_selection)
            for device_id in selected:
                self.devices.get(device_id)
                if device_id not in seen:
                    seen.add(device_id)
                    device_ids.append(device_id)
        if not device_ids:
            if use_selection:
                raise RDAError("no devices are selected in the Remote Connections panel")
            raise RDAError("device_ids or session_ids is required for a batch command")
        if len(device_ids) > MAX_BATCH_TARGETS:
            raise RDAError(f"batch command exceeds the {MAX_BATCH_TARGETS}-target limit")

        targets: List[Dict[str, Any]] = []
        for device_id in device_ids:
            device = self.devices.get(device_id)
            session = direct_sessions.get(device_id) or self.sessions.get_for_device(device_id)
            targets.append({"device": device, "session": session})
        return targets

    def _execute_remote_command(self, session: BaseSession, args: Dict[str, Any]) -> Dict[str, Any]:
        """Shared implementation for single- and multi-target command execution."""
        command = str(args["command"])
        reason = risk_reason(command)
        if reason and not bool(args.get("approved", False)):
            return {
                "needs_confirmation": True,
                "reason": reason,
                "command": redact(command),
                "device_id": session.device.id,
                "session_id": session.id,
            }
        timeout = int(args.get("timeout", 60))
        effective_command = f"{self.proxies.command_prefix(session.id)}{command}"
        if isinstance(session, SSHSession):
            if bool(args.get("as_admin", False)):
                if not session.status().get("admin_active"):
                    return {
                        "needs_privilege": True,
                        "reason": "Administrator privilege has not been activated for this session.",
                        "device_id": session.device.id,
                        "session_id": session.id,
                    }
                result = session.admin_exec(
                    effective_command,
                    args.get("cwd"),
                    timeout,
                    bool(args.get("get_pty", False)),
                )
            else:
                result = session.exec(
                    effective_command,
                    args.get("cwd"),
                    timeout,
                    bool(args.get("get_pty", False)),
                )
        else:
            if isinstance(session, AdbSession) and args.get("as_admin"):
                raise RDAError("ADB 不支持 SSH 提权，请使用设备当前授权的身份")
            if isinstance(session, AdbSession) and args.get("cwd"):
                effective_command = f"cd {shlex.quote(str(args['cwd']))} && ({effective_command})"
            result = session.exec(effective_command, timeout)
        self.audit.record(
            "exec",
            session.device.id,
            {"command": command, "exit_code": result.get("exit_code"), "session_id": session.id},
        )
        return self._redact_proxy_data(result)

    def _execute_remote_batch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        command = str(args.get("command") or "")
        if not command.strip():
            raise RDAError("command is required")
        targets = self._resolve_batch_targets(args)
        target_rows = [
            self._target_summary(item["device"], item["session"].status() if item["session"] else None)
            for item in targets
        ]
        reason = risk_reason(command)
        if reason and not bool(args.get("approved", False)):
            results = [
                {
                    **row,
                    "status": "needs_confirmation",
                    "needs_confirmation": True,
                    "reason": reason,
                }
                for row in target_rows
            ]
            return {
                "needs_confirmation": True,
                "reason": reason,
                "command": redact(command),
                "targets": target_rows,
                "results": results,
                "summary": {"requested": len(results), "executed": 0, "needs_confirmation": len(results)},
            }

        def run_target(item: Dict[str, Any]) -> Dict[str, Any]:
            device: Device = item["device"]
            session: Optional[BaseSession] = item["session"]
            if session is None:
                return {
                    **self._target_summary(device),
                    "status": "not_connected",
                    "error": "device is selected but has no connected session",
                }
            identity = self._target_summary(device)
            try:
                # The session may be disconnected by another panel tab after target resolution;
                # take the status snapshot inside the per-target guard so that one stale tab
                # produces an isolated error instead of aborting the whole batch response.
                identity = self._target_summary(device, session.status())
                result = self._execute_remote_command(session, {**args, "command": command})
                if result.get("needs_privilege"):
                    return {**identity, "status": "needs_privilege", **result}
                if result.get("needs_confirmation"):
                    # The top-level preflight normally handles this.  Preserve a defensive
                    # per-target gate if risk classification changes between calls.
                    return {**identity, "status": "needs_confirmation", **result}
                exit_code = result.get("exit_code")
                status = "ok" if exit_code in (0, None) else "exit_nonzero"
                # Keep the canonical nested result for lossless transport, while also exposing
                # the common fields at row level.  This makes the batch contract convenient for
                # both the model and older panels that rendered ``stdout``/``exit_code`` directly.
                summary_fields = {key: result[key] for key in ("stdout", "stderr", "exit_code", "cwd") if key in result}
                return {**identity, **summary_fields, "status": status, "result": result}
            except Exception as exc:
                message = self._redact_proxy_data(redact(str(exc)))
                self.audit.record("exec_batch", device.id, {"session_id": session.id, "error": message}, ok=False)
                # ``identity`` can be unavailable when status() itself failed.  Device metadata
                # is still safe to return and lets the model identify the isolated failure.
                return {**identity, "status": "error", "error": message}

        connected = sum(1 for item in targets if item["session"] is not None)
        max_parallel = max(1, min(int(args.get("max_parallel") or MAX_BATCH_WORKERS), MAX_BATCH_WORKERS, max(1, connected)))
        if max_parallel == 1 or len(targets) == 1:
            results = [run_target(item) for item in targets]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_parallel, thread_name_prefix="rda-batch") as pool:
                # executor.map preserves target/sidebar order while still running commands in
                # parallel, so the response remains deterministic for the panel and the model.
                results = list(pool.map(run_target, targets))
        counts: Dict[str, int] = {}
        for item in results:
            status = str(item.get("status") or "unknown")
            counts[status] = counts.get(status, 0) + 1
        executed = sum(counts.get(key, 0) for key in ("ok", "exit_nonzero", "error"))
        summary: Dict[str, Any] = {"requested": len(results), "connected": connected, "executed": executed, **counts}
        self.audit.record(
            "exec_batch_summary",
            None,
            {"device_ids": [item["device"].id for item in targets], "command": command, "summary": summary},
        )
        return {
            "command": redact(command),
            "targets": target_rows,
            "results": results,
            "summary": summary,
        }

    def dispatch_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "remote_open_panel":
            rows, statuses = self._device_rows()
            selection = self._selection_payload()
            return {
                "ui": UI_URI,
                "devices": rows,
                "sessions": statuses,
                "target_selection": selection,
                "selected_device_ids": list(selection["device_ids"]),
                "active_device_id": selection.get("active_device_id"),
                "active_target": selection.get("active_target"),
            }
        if name == "remote_list_devices":
            rows, statuses = self._device_rows()
            selection = self._selection_payload()
            return {
                "devices": rows,
                "sessions": statuses,
                "target_selection": selection,
                "selected_device_ids": list(selection["device_ids"]),
                "active_device_id": selection.get("active_device_id"),
                "active_target": selection.get("active_target"),
                "credential_backend": self.credentials.backend,
            }
        if name == "remote_set_target_selection":
            return self._set_target_selection(args)
        if name == "remote_get_target_selection":
            selection = self._selection_payload()
            return {
                "selection": selection,
                "device_ids": list(selection["device_ids"]),
                "selected_device_ids": list(selection["device_ids"]),
                "active_device_id": selection.get("active_device_id"),
                "active_target": selection.get("active_target"),
            }
        if name == "remote_upsert_device":
            device = self.devices.upsert(args.get("device") or {})
            return {"device": device.to_dict()}
        if name == "remote_update_device":
            device = self.sessions.update_profile(args)
            return {"device": device.to_dict()}
        if name == "remote_remove_device":
            device_id = args["device_id"]
            if not bool(args.get("approved", False)):
                return {
                    "needs_confirmation": True,
                    "reason": "This removes the saved device profile, disconnects its session, and may delete credentials that no other profile uses.",
                    "device_id": device_id,
                }
            # Capture refs before removing the profile.  Shared refs used by another profile are
            # retained; deterministic per-device refs are removed when no profile references them.
            device = self.devices.get(device_id)
            candidate_refs = set(self.devices.credential_refs(device_id))
            for status in list(self.sessions.list_status()):
                if status["device_id"] == device_id:
                    self.sessions.disconnect(status["session_id"])
            self.devices.remove(device_id)
            self._remove_target_device(device_id)
            removed_refs: List[str] = []
            if bool(args.get("delete_credentials", True)):
                still_referenced = self.devices.referenced_credential_refs()
                for ref in sorted(candidate_refs - still_referenced):
                    self.credentials.delete(ref)
                    removed_refs.append(ref)
            self.audit.record("remove_device", device_id, {"credential_refs_removed": len(removed_refs)})
            return {"device_id": device_id, "removed": True, "credentials_removed": removed_refs}
        if name == "remote_lan_neighbors":
            from lan_neighbors import discover
            return discover(args.get("interface"))
        if name == "remote_list_usb_devices":
            return usb_otg.discover()
        if name == "remote_list_serial_ports":
            if list_ports is None:
                raise RDAError("pyserial is not installed")
            return {"ports": [{"device": p.device, "description": p.description, "hwid": p.hwid, "manufacturer": p.manufacturer} for p in list_ports.comports()]}
        if name == "remote_store_credential":
            # This tool is intentionally useful to the UI, but its description tells the model not
            # to source secrets from chat.  The value is never returned or audited.
            if args.get("require_persistent") is True:
                self.credentials.store_replacement(str(args["credential_ref"]), str(args["secret"]))
            else:
                self.credentials.set(str(args["credential_ref"]), str(args["secret"]))
            return {"credential_ref": str(args["credential_ref"]), "stored": True, "backend": self.credentials.backend}
        if name == "remote_connect":
            result = self.sessions.connect(args["device_id"], bool(args.get("trust_on_first_use", False)), args.get("password"), args.get("passphrase"), bool(args.get("save_credential", False)))
            return result
        if name == "remote_disconnect":
            return self.sessions.disconnect(args["session_id"])
        if name == "remote_session_status":
            session = self.sessions.get(args["session_id"])
            status = session.status()
            if isinstance(session, SSHSession) and session.client is not None:
                transport = session.client.get_transport()
                if transport is None or not transport.is_active() or getattr(session.shell, "closed", False) is True:
                    self.sessions.disconnect(session.id)
                    return {**status, "connected": False, "admin_active": False, "transport_lost": True}
            return status

        # Batch execution resolves its own explicit/selected targets and must run before the
        # single-session dispatch below (there is intentionally no ambiguous implicit session).
        if name == "remote_exec_batch":
            return self._execute_remote_batch(args)

        if name == "remote_clipboard_read":
            # Keep clipboard access bound to the live panel capability.  A session id alone is
            # not sufficient: model/tool callers may know ids from status responses, while the
            # opaque token is delivered only in the app metadata of remote_open_shell.
            session = self.sessions.get(args.get("session_id", ""))
            if not hmac.compare_digest(str(args.get("panel_token") or ""), session.panel_input_token):
                raise RDAError("本机剪贴板读取需要当前远程面板权限")
            text_value = _read_local_clipboard_text()
            encoded = text_value.encode("utf-8")
            if len(encoded) > MAX_CLIPBOARD_BYTES:
                raise RDAError(f"剪贴板内容超过终端 {MAX_CLIPBOARD_BYTES}-byte 限制")
            # The text itself is moved to the app-only _meta field in handle(); keeping it out of
            # structuredContent/content prevents accidental exposure in model transcripts.
            return {"text": text_value, "bytes": len(encoded), "truncated": False}

        session = self.sessions.get(args.get("session_id", ""))
        if name in {"remote_xpra_check", "remote_xpra_install", "remote_xpra_deploy", "remote_xpra_agent",
                    "remote_xpra_progress", "remote_xpra_tunnel", "remote_xpra_stop", "remote_xpra_native"}:
            from xpra_support import check_xpra, install_xpra
            import xpra_deploy
            import xpra_agent

            if args.get("device_id") != session.device.id or not hmac.compare_digest(
                str(args.get("panel_token") or "").encode(), session.panel_input_token.encode()
            ):
                raise RDAError("请在已连接的设备标签中重新打开远程桌面检测。")
            if name == "remote_xpra_check":
                cached = xpra_agent.cached(session, args.get("confirm_serial") is True)
                if cached:
                    return cached
                report = check_xpra(session, confirm_serial=args.get("confirm_serial") is True)
                return xpra_agent.annotate(session, xpra_deploy.describe(session, report))
            if name == "remote_xpra_native":
                import desktop_protocols
                return desktop_protocols.control(session, args)
            if name == "remote_xpra_agent":
                return xpra_agent.start(session, args, self.audit)
            if name == "remote_xpra_deploy":
                return xpra_deploy.start(session, args, self.audit)
            if name == "remote_xpra_progress":
                return xpra_deploy.progress(session, args.get("job_id"))
            if name == "remote_xpra_stop":
                from xpra_service import stop_service
                result = stop_service(session, args.get("approved"))
                self.audit.record(name, session.device.id, result)
                return result
            if name == "remote_xpra_tunnel":
                from xpra_tunnel import open_tunnel
                return open_tunnel(session)
            plan_id = args.get("plan_id")
            if args.get("confirmed") is not True or not isinstance(plan_id, str) or not plan_id:
                raise RDAError("请先检查依赖并确认此设备上的安装命令。")
            if not session.xpra_install_lock.acquire(blocking=False):
                raise RDAError("此设备正在安装桌面依赖，请等待安装结束。")
            try:
                result = install_xpra(session, plan_id=plan_id)
                self.audit.record(name, session.device.id, {"session_id": session.id, "state": result["state"]})
                return xpra_agent.annotate(session, result)
            finally:
                session.xpra_install_lock.release()
        if name == "remote_proxy_start":
            if args.get("device_id") and str(args.get("device_id")) != session.device.id:
                raise RDAError("proxy session does not belong to the selected device")
            # Older clients choose LAN SOCKS by supplying an explicit listener.
            if not args.get("mode") and not any(key in args for key in ("listen_host", "listen_port", "local_port")):
                args = {**args, "mode": "ssh"}
            requested_host = str(args.get("listen_host") or "").strip()
            # A wildcard/automatic/LAN bind is an external network exposure.  Keep the guard in
            # the server as well as the panel so a direct model/tool call cannot bypass the UI
            # confirmation.  Loopback is allowed for local-only diagnostics.
            if args.get("mode") != "ssh" and requested_host != "127.0.0.1" and not bool(args.get("approved", False)):
                return {
                    "needs_confirmation": True,
                    "reason": "Starting this proxy will listen on a non-loopback interface so the remote host can reach it; verify the local firewall and trusted LAN first.",
                    "device_id": session.device.id,
                    "session_id": session.id,
                }
            result = self.proxies.start(session.id, session, args)
            # Never include the token in audit output.  The token remains in this tool result only
            # so the local UI can show/copy it once to the developer.
            self.audit.record("proxy_start", session.device.id, {"session_id": session.id, "listen_host": result.get("listen_host"), "port": result.get("port"), "proxy_id": result.get("proxy_id")})
            return result
        if name == "remote_proxy_stop":
            if args.get("device_id") and str(args.get("device_id")) != session.device.id:
                raise RDAError("proxy session does not belong to the selected device")
            result = self.proxies.stop(session.id, args.get("proxy_id"))
            self.audit.record("proxy_stop", session.device.id, {"session_id": session.id, "proxy_id": result.get("proxy_id")})
            return result
        if name == "remote_proxy_status":
            if args.get("device_id") and str(args.get("device_id")) != session.device.id:
                raise RDAError("proxy session does not belong to the selected device")
            return self.proxies.status(session.id, args.get("proxy_id"))
        if name == "remote_proxy_check":
            if args.get("device_id") and str(args.get("device_id")) != session.device.id:
                raise RDAError("proxy session does not belong to the selected device")
            return self.proxies.health_check(session.id, session, args.get("proxy_id"), int(args.get("timeout") or 15))
        if name == "remote_elevate":
            if isinstance(session, AdbSession):
                raise RDAError("ADB 不支持 SSH 提权")
            if not isinstance(session, SSHSession):
                return {"session_id": session.id, "admin_active": True, "mode": "serial-console", "note": "Serial console privilege is controlled by the board login; no sudo lease is required."}
            result = session.elevate(self.credentials, args.get("credential_ref"), args.get("password"), int(args.get("remember_seconds") or session.device.sudo_timeout_sec or 900), bool(args.get("save_credential", False)))
            self.audit.record("elevate", session.device.id, {"session_id": session.id, "remember_seconds": args.get("remember_seconds")})
            return result
        if name == "remote_lock_privilege":
            if isinstance(session, SSHSession):
                result = session.lock_privilege()
                self.audit.record("lock_privilege", session.device.id, {"session_id": session.id})
                return result
            return {"session_id": session.id, "admin_active": False}
        if name == "remote_change_directory":
            if not isinstance(session, SSHSession):
                raise RDAError("only SSH sessions expose a synchronized file workspace")
            path = session.change_directory(args["path"], bool(args.get("sync_shell", True)))
            return {"session_id": session.id, "cwd": path}
        if name == "remote_workspace_settings":
            if not isinstance(session, SSHSession) or not hmac.compare_digest(
                    str(args.get("panel_token") or "").encode(), session.panel_input_token.encode()):
                raise RDAError("请在已连接的 SSH 面板中操作")
            from workspace_settings import dispatch
            return dispatch(session, args, config_dir(), _profile_write_lock)
        if name == "remote_workbench":
            import workbench
            return workbench.inspect(session, args["page"])
        if name == "remote_exec":
            return self._execute_remote_command(session, args)
        if name == "remote_open_shell":
            if isinstance(session, SSHSession):
                result = session.open_shell(int(args.get("width", 120)), int(args.get("height", 36)))
            else:
                result = {"session_id": session.id, "shell_open": True, "kind": session.kind}
            result["panel_token"] = session.panel_input_token
            return result
        if name == "remote_shell_write":
            shell_data = args.get("data", "")
            if shell_data is None:
                shell_data = ""
            interactive = bool(args.get("interactive", False))
            has_panel_capability = hmac.compare_digest(str(args.get("panel_token") or ""), session.panel_input_token)
            if interactive and not has_panel_capability:
                raise RDAError("interactive terminal input requires the current panel capability; use remote_exec for model commands")
            if not has_panel_capability and not bool(args.get("approved", False)):
                return {"needs_confirmation": True, "reason": "Raw terminal writes are reserved for the active panel; use guarded remote_exec or explicitly approve this write.", "session_id": session.id}
            # Interactive panel keystrokes are deliberately allowed to drive full-screen programs,
            # but a model/tool caller should use guarded remote_exec for command execution.  Do a
            # server-side check for complete command-like payloads unless the caller explicitly
            # identifies itself as the panel's raw PTY path.
            if not interactive and not bool(args.get("approved", False)):
                candidate = str(shell_data)
                if args.get("data_base64"):
                    try:
                        candidate += "\n" + base64.b64decode(str(args.get("data_base64")), validate=True).decode("utf-8", "ignore")
                    except Exception:
                        pass
                if args.get("key") in ("enter", "return"):
                    candidate += "\n"
                reason = risk_reason(candidate)
                if reason:
                    return {"needs_confirmation": True, "reason": reason, "command": redact(candidate), "session_id": session.id}
            if isinstance(session, SSHSession):
                sent = session.shell_write(
                    str(shell_data),
                    args.get("data_base64"),
                    bool(args.get("append_newline", False)),
                    args.get("key"),
                )
            else:
                sent = session.write(
                    str(shell_data),
                    args.get("data_base64"),
                    bool(args.get("append_newline", False)),
                    args.get("key"),
                )
            return {"bytes_written": sent}
        if name == "remote_shell_read":
            # The side-panel poller must never long-poll the stdio dispatcher while a user is
            # typing.  ``poll_only`` is accepted as a compatibility alias for older panels.
            low_latency = bool(args.get("low_latency", False) or args.get("poll_only", False))
            max_bytes = int(args.get("max_bytes", 65536))
            wait_ms = int(args.get("wait_ms", 120))
            if isinstance(session, SSHSession):
                if low_latency:
                    output = session.shell_read(max_bytes, wait_ms, low_latency=True)
                else:
                    output = session.shell_read(max_bytes, wait_ms)
            else:
                if low_latency:
                    output = session.read(max_bytes, wait_ms, low_latency=True)
                else:
                    output = session.read(max_bytes, wait_ms)
            output = self.proxies.redact_stream(output, session.id)
            return {"output": output}
        if name == "remote_shell_resize":
            if isinstance(session, SSHSession):
                session.shell_resize(int(args["width"]), int(args["height"]))
            return {"resized": True, "width": args["width"], "height": args["height"]}
        if name == "remote_shell_close":
            if isinstance(session, AdbSession):
                self.sessions.disconnect(session.id)
            if isinstance(session, SSHSession) and session.shell is not None:
                session.shell.close()
                session.shell = None
            return {"shell_open": False}
        if name == "remote_list_files":
            if not isinstance(session, SSHSession):
                raise RDAError("only SSH sessions provide an SFTP file tree")
            return session.list_files(args.get("path"))
        if name in ("remote_transfer_start", "remote_transfer_status", "remote_transfer_cancel",
                    "remote_drop_upload", "remote_drag_out", "remote_save_desktop"):
            if not isinstance(session, SSHSession):
                raise RDAError("大文件和目录传输需要 SSH 连接")
            if not hmac.compare_digest(str(args.get("panel_token") or ""), session.panel_input_token):
                raise RDAError("文件传输需要当前面板权限")
            if name == "remote_drop_upload":
                from drop_upload import dispatch
                return dispatch(session, args)
            with session.lock:
                job = session.transfer
                if name in ("remote_transfer_start", "remote_drag_out", "remote_save_desktop"):
                    session._ensure_sftp()
                    if job and job.active:
                        raise RDAError("当前设备正在传输，请等待完成或先取消")
                    if name in ("remote_drag_out", "remote_save_desktop"):
                        if os.name != "nt":
                            raise RDAError("当前平台不支持 Windows 桌面拖放")
                        from windows_drag import DesktopDownload, WindowsDragJob
                        job_type = WindowsDragJob if name == "remote_drag_out" else DesktopDownload
                        job = job_type(session.client, args.get("kind"), args.get("remote_path"))
                    else:
                        job = TransferJob(session.client, args.get("direction"), args.get("kind"),
                                          args.get("remote_path"))
                    session.transfer = job
                    job.start()
                elif not job or job.job_id != args.get("job_id"):
                    raise RDAError("找不到当前设备的传输任务")
                elif name == "remote_transfer_cancel":
                    job.cancel()
                return job.snapshot()
        if name == "remote_upload":
            if not isinstance(session, SSHSession):
                raise RDAError("file transfer is available in SSH/SFTP mode only")
            return session.upload(args.get("local_path"), args["remote_path"], bool(args.get("overwrite", False)), args.get("content_base64"), args.get("filename"))
        if name == "remote_download":
            if not isinstance(session, SSHSession):
                raise RDAError("file transfer is available in SSH/SFTP mode only")
            return session.download(args["remote_path"], args.get("local_path"), bool(args.get("overwrite", False)), bool(args.get("as_base64", False)))
        if name == "remote_probe":
            # Keep this probe read-only and locale-stable.  The hardware section is deliberately
            # descriptive: it never loads modules, resets accelerators, installs packages, or
            # starts a vendor benchmark.  A separate, explicitly confirmed command is required
            # for any sustained NPU/GPU workload.
            probe_command = (
                "export LC_ALL=C; "
                "printf '__RDA_SYSTEM__\\n'; uname -a 2>/dev/null; "
                "printf '\\n__RDA_OS__\\n'; cat /etc/os-release 2>/dev/null | head -n 8; "
                "printf '\\n__RDA_TOOLS__\\n'; command -v apt-get dnf yum apk opkg pacman python3 python node git gcc cmake timeout lspci lsusb free 2>/dev/null; "
                "printf '\\n__RDA_HARDWARE_DEVICES__\\n'; "
                "for p in /dev/npu* /dev/rknpu* /dev/accel* /dev/ethosu* /dev/mali* /dev/dri/renderD* /dev/rga /dev/mpp_service; do "
                "[ -e \"$p\" ] || continue; ls -ld \"$p\" 2>/dev/null; done; "
                "printf '\\n__RDA_HARDWARE_SYSFS__\\n'; "
                "find /sys/class/accel /sys/class/devfreq /sys/class/misc /sys/module -maxdepth 2 "
                "\\( -iname '*npu*' -o -iname '*rknpu*' -o -iname '*gpu*' -o -iname '*mali*' -o -iname '*ethosu*' \\) "
                "-print 2>/dev/null | head -n 120; "
                "printf '\\n__RDA_PCI__\\n'; lspci -nn 2>/dev/null | head -n 80; "
                "printf '\\n__RDA_USB__\\n'; lsusb 2>/dev/null | head -n 80; "
                "printf '\\n__RDA_THERMAL__\\n'; "
                "for z in /sys/class/thermal/thermal_zone*; do [ -r \"$z/type\" ] || continue; "
                "printf '%s ' \"$z\"; cat \"$z/type\"; cat \"$z/temp\" 2>/dev/null; done; "
                "printf '\\n__RDA_MEMORY_DISK__\\n'; free -m 2>/dev/null; df -h / 2>/dev/null | tail -n 1"
            )
            probe_command = f"{self.proxies.command_prefix(session.id)}{probe_command}"
            if isinstance(session, SSHSession):
                result = session.exec(probe_command, session.cwd, 30)
            else:
                result = session.exec(probe_command, 15)
            return {"probe": self._redact_proxy_data(result)}
        if name == "remote_bootstrap_ssh":
            if not isinstance(session, SerialSession):
                raise RDAError("SSH bootstrap must start from a serial session")
            return self.bootstrap_ssh(session, args)
        raise RDAError(f"unknown tool: {name}")

    def bootstrap_ssh(self, session: SerialSession, args: Dict[str, Any]) -> Dict[str, Any]:
        username = str(args.get("username") or session.device.username or "developer")
        public_key = str(args.get("public_key") or "")
        ssh_port = int(args.get("ssh_port") or 22)
        # Probe is deliberately best-effort: serial prompts differ widely.
        probe = session.exec("command -v apt-get dnf yum apk opkg pacman; uname -m; cat /etc/os-release 2>/dev/null | head -n 3", 5)["stdout"]
        manager = ""
        for candidate in ("apt-get", "dnf", "yum", "apk", "opkg", "pacman"):
            if candidate in probe:
                manager = candidate
                break
        install = {
            "apt-get": "export DEBIAN_FRONTEND=noninteractive; apt-get update && apt-get install -y openssh-server",
            "dnf": "dnf install -y openssh-server",
            "yum": "yum install -y openssh-server",
            "apk": "apk add openssh",
            "opkg": "opkg update && opkg install openssh-server",
            "pacman": "pacman -Sy --noconfirm openssh",
        }.get(manager, "# package manager not detected; install an SSH server package manually")
        commands = [install]
        if username:
            commands.append(f"id -u {shlex.quote(username)} >/dev/null 2>&1 || useradd -m -s /bin/sh {shlex.quote(username)}")
        if public_key:
            encoded = base64.b64encode(public_key.encode("utf-8")).decode("ascii")
            commands.append(f"install -d -m 700 -o {shlex.quote(username)} -g {shlex.quote(username)} /home/{shlex.quote(username)}/.ssh && echo {encoded} | base64 -d > /home/{shlex.quote(username)}/.ssh/authorized_keys && chmod 600 /home/{shlex.quote(username)}/.ssh/authorized_keys && chown -R {shlex.quote(username)}:{shlex.quote(username)} /home/{shlex.quote(username)}/.ssh")
        commands.extend([
            "(systemctl enable --now ssh || systemctl enable --now sshd || service ssh start || service sshd start || /etc/init.d/sshd start) 2>/dev/null || true",
            f"(sshd -t 2>/dev/null || true); (ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null || true) | grep ':{ssh_port} ' || true",
        ])
        plan = {"device_id": session.device.id, "transport": "serial", "package_manager": manager or None, "username": username, "ssh_port": ssh_port, "commands": commands, "warning": "Review the commands and confirm before execution. A bootloader or missing Linux userland requires a board-specific flashing workflow."}
        if not bool(args.get("approved", False)):
            return {"plan": plan, "needs_confirmation": True}
        results = []
        for command in commands:
            if command.startswith("#"):
                results.append({"command": command, "skipped": True})
                continue
            results.append({"command": redact(command), "result": session.exec(command, 120)})
        self.audit.record("bootstrap_ssh", session.device.id, {"username": username, "ssh_port": ssh_port, "commands": [redact(x) for x in commands]})
        return {"plan": plan, "executed": results}

    def resource_read(self, uri: str) -> Dict[str, Any]:
        try:
            return mcp_transport.read_panel(uri)
        except ValueError as exc:
            raise RDAError(str(exc)) from exc

    def handle(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return mcp_transport.handle(self, request, list_tools=tools)


def main() -> int:
    from task_panel import TaskPanel

    def create_task():
        app = App()
        app._task_panel = TaskPanel(app)
        return app

    return mcp_transport.run_stdio(create_task, iter_requests)


if __name__ == "__main__":
    raise SystemExit(main())
