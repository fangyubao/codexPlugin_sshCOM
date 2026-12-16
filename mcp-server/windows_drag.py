"""Copy-only, delayed Windows OLE file drag for the local SSH panel.

Only expose a completed file/directory from an isolated temporary directory.
Neither a remote path, an authentication token nor a download URL crosses OLE.
The receiver chooses the destination, resolves conflicts and performs the copy.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import struct
import tempfile
import threading
import time
import uuid
from contextlib import closing

from ssh_transfer import TransferJob
from shell_destination import resolve_destination

# Loaded lazily on Windows only. Explicit signatures keep handles pointer-sized.
P = C.c_void_p
PP = C.POINTER(P)
D = W.DWORD
HRESULT = C.c_long
COPY = 1
CF_HDROP = 15
TYMED_HGLOBAL = 1
DV_ASPECT_CONTENT = 1
E_NOINTERFACE = -2147467262
E_NOTIMPL = -2147467263
E_FAIL = -2147467259
DV_E_FORMATETC = -2147221404
DRAGDROP_S_DROP = 0x40100
DRAGDROP_S_CANCEL = 0x40101
DRAGDROP_S_USEDEFAULTCURSORS = 0x40102


class Format(C.Structure):
    _fields_ = [("cfFormat", W.WORD), ("ptd", P), ("dwAspect", D),
                ("lindex", W.LONG), ("tymed", D)]


class Medium(C.Structure):
    _fields_ = [("tymed", D), ("handle", P), ("release", P)]


PF = C.POINTER(Format)
PM = C.POINTER(Medium)


def _bind(lib, name, result, *inputs):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, inputs
    return fn


if os.name == "nt":
    ole = C.WinDLL("ole32")
    kernel = C.WinDLL("kernel32")
    user = C.WinDLL("user32")
    ole_init = _bind(ole, "OleInitialize", HRESULT, P)
    ole_uninit = _bind(ole, "OleUninitialize", None)
    do_drag_drop = _bind(ole, "DoDragDrop", HRESULT, P, P, D, W.LPDWORD)
    enum_formats = _bind(C.WinDLL("shell32"), "SHCreateStdEnumFmtEtc", HRESULT, W.UINT, PF, PP)
    alloc = _bind(kernel, "GlobalAlloc", P, W.UINT, C.c_size_t)
    lock = _bind(kernel, "GlobalLock", P, P)
    unlock = _bind(kernel, "GlobalUnlock", W.BOOL, P)
    free = _bind(kernel, "GlobalFree", P, P)
    register = _bind(user, "RegisterClipboardFormatW", W.UINT, W.LPCWSTR)
    key_state = _bind(user, "GetAsyncKeyState", W.SHORT, C.c_int)
    physical_cursor = _bind(user, "GetPhysicalCursorPos", W.BOOL, C.POINTER(W.POINT))
    thread_id = _bind(kernel, "GetCurrentThreadId", D)
    wake_loop = _bind(user, "PostThreadMessageW", W.BOOL, D, W.UINT, W.WPARAM, W.LPARAM)
    PREFERRED = register("Preferred DropEffect")
    IN_LOOP = register("InShellDragLoop")


def _global_bytes(payload):
    handle = alloc(0x42, len(payload))  # GMEM_MOVEABLE | GMEM_ZEROINIT
    if not handle:
        raise MemoryError()
    address = lock(handle)
    if not address:
        free(handle)
        raise MemoryError()
    try:
        C.memmove(address, payload, len(payload))
    finally:
        unlock(handle)
    return handle  # Ownership passes to the recipient via ReleaseStgMedium.


def _iid(short):
    return uuid.UUID(f"{short:08x}-0000-0000-c000-000000000046").bytes_le


class _Interface:
    """A single-interface COM object owned for the duration of the STA drag."""

    def __init__(self, iid, methods):
        self.refs = 1
        self.error = None
        self._iids = {_iid(0), _iid(iid)}
        signatures = [
            (self._query, P, PP), (self._addref,), (self._release,), *methods
        ]
        self._callbacks = []
        for method, *signature in signatures:
            def invoke(this, *args, _method=method):
                # Never let Python exceptions escape a ctypes COM callback.
                try:
                    return _method(*args)
                except Exception as exc:
                    self.error = exc
                    return E_FAIL
            self._callbacks.append(C.WINFUNCTYPE(HRESULT, P, *signature)(invoke))
        self._table = (P * len(signatures))(*(C.cast(cb, P) for cb in self._callbacks))
        self._vptr = C.addressof(self._table)
        self._object = P(self._vptr)
        self.pointer = P(C.addressof(self._object))

    def _query(self, riid, result):
        result[0] = None
        if C.string_at(riid, 16) not in self._iids:
            return E_NOINTERFACE
        result[0] = self.pointer
        self._addref()
        return 0

    def _addref(self):
        self.refs += 1
        return self.refs

    def _release(self):
        self.refs -= 1
        return self.refs

    @staticmethod
    def _unsupported(*args):
        return E_NOTIMPL


class _DataObject(_Interface):
    def __init__(self, prepare):
        self.dropping = False
        self.prepare = prepare
        self.path = None
        self.formats = (CF_HDROP, PREFERRED, IN_LOOP)
        no = self._unsupported
        super().__init__(0x10e, [
            (self._get, PF, PM), (no, PF, PM), (self._can_get, PF),
            (no, PF, PF), (no, PF, PM, W.BOOL), (self._enumerate, D, PP),
            (no, PF, D, P, W.LPDWORD), (no, D), (no, PP),
        ])

    def _can_get(self, fmt):
        f = fmt.contents
        if (f.cfFormat not in self.formats or not f.tymed & TYMED_HGLOBAL
                or f.dwAspect != DV_ASPECT_CONTENT or f.lindex != -1):
            return DV_E_FORMATETC
        return 0

    def _get(self, fmt, out):
        if self._can_get(fmt):
            return DV_E_FORMATETC
        kind = fmt.contents.cfFormat
        if kind == CF_HDROP:
            if not self.dropping or self.error:
                return DV_E_FORMATETC
            if self.path is None:
                self.path = Path(self.prepare())
            # DROPFILES header, then a double-NUL-terminated list of UTF-16 names.
            data = struct.pack("<IiiII", 20, 0, 0, 0, 1)
            data += (str(self.path) + "\0\0").encode("utf-16-le")
        else:
            data = struct.pack("<I", COPY if kind == PREFERRED else int(not self.dropping))
        out[0] = Medium(TYMED_HGLOBAL, _global_bytes(data), None)
        return 0

    def _enumerate(self, direction, result):
        if direction != 1:  # DATADIR_GET
            return E_NOTIMPL
        entries = (Format * len(self.formats))(*(
            Format(kind, None, DV_ASPECT_CONTENT, -1, TYMED_HGLOBAL) for kind in self.formats
        ))
        return enum_formats(len(entries), entries, result)


def make_data_object(prepare):
    return _DataObject(prepare)


# A single physical pointer can only own one drag, including across workspaces.
_drag_lock = threading.Lock()


def _held():
    # GetAsyncKeyState reports physical buttons even for a left-handed mouse.
    return bool(key_state(2 if user.GetSystemMetrics(23) else 1) & 0x8000)


def _release_point():
    point = W.POINT()
    if physical_cursor(C.byref(point)):
        return point.x, point.y
    return None


class _DropSource(_Interface):
    def __init__(self, data, cancelled):
        self.data = data
        self.cancelled = cancelled
        self.entered = False
        self.released_at = None
        self.aborted = False
        self.expires = time.monotonic() + 60
        super().__init__(0x121, [
            (self._continue, W.BOOL, D),
            (lambda effect: DRAGDROP_S_USEDEFAULTCURSORS, D),
        ])

    def _continue(self, escape, keys):
        # The gesture originates in another process. Its input queue, not our
        # fresh STA's key cache, owns the original mouse-down.
        if (escape or key_state(0x1b) & 0x8000 or self.cancelled.is_set()
                or keys & 0x12 or time.monotonic() > self.expires):
            self.aborted = True
            return DRAGDROP_S_CANCEL
        # DoDragDrop checks the source once before entering the target. A
        # quick release while OLE is initializing still needs that first enter.
        if not self.entered:
            self.entered = True
            return 0
        if _held():
            return 0
        self.released_at = _release_point()
        self.data.dropping = True
        return DRAGDROP_S_DROP


def _follow_pointer(owner, stop, source):
    # Chromium owns the originating window. Windows may deliver mouse-up to
    # that window alone. Wake only our own OLE worker's private message queue
    # so it can re-evaluate the physical pointer state in QueryContinueDrag.
    # Never send window messages or mouse input to the host or another app.
    while not stop.wait(0.016) and not source.data.dropping:
        down = _held()
        point = W.POINT()
        if user.GetCursorPos(C.byref(point)):
            position = (point.x & 0xffff) | ((point.y & 0xffff) << 16)
            wake_loop(owner, 0x0200 if down else 0x0202, int(down), position)


def _drag(prepare, cancelled):
    if cancelled.is_set():
        return "cancelled", None
    if not _held():
        return "released", None
    if ole_init(None) < 0:
        raise RuntimeError("无法初始化 Windows 拖放服务")
    try:
        data = make_data_object(prepare)
        source = _DropSource(data, cancelled)
        effect = D()
        stop = threading.Event()
        monitor = threading.Thread(target=_follow_pointer, args=(thread_id(), stop, source),
                                   daemon=True, name="drag-pointer")
        monitor.start()
        try:
            code = do_drag_drop(data.pointer, source.pointer, COPY, C.byref(effect))
        finally:
            stop.set()
            monitor.join()
        if data.error or source.error:
            raise data.error or source.error
        if code < 0:
            raise OSError(f"Windows 拖放失败 (0x{code & 0xffffffff:08X})")
        if source.aborted or cancelled.is_set():
            return "cancelled", None
        if code == DRAGDROP_S_CANCEL:
            # The OS can end the loop without the user pressing Escape.
            # Offer a manual retry, but never infer a destination here.
            return "rejected", None
        if data.path is not None:
            # The receiver may already have copied data or dismissed a
            # conflict prompt. Never repeat the copy on that path.
            if code == DRAGDROP_S_DROP and effect.value & COPY:
                return "copied", None
            return "rejected", None
        if code == DRAGDROP_S_DROP and source.released_at and not effect.value:
            return "rejected", source.released_at
        return "rejected", None
    finally:
        ole_uninit()


class WindowsDragJob(TransferJob):
    """Let the shell request one staged SSH item only when the user drops it."""

    def __init__(self, client, kind, remote_path):
        super().__init__(client, "download", kind, remote_path)
        self.phase = "dragging"
        self.reason = None
        self.saved = False

    def snapshot(self):
        return {**super().snapshot(), "phase": self.phase, "reason": self.reason, "saved": self.saved}

    def _prepare(self, staging):
        self._check()
        self.status = "running"
        self.phase = "downloading"
        with closing(self.client.open_sftp()) as sftp:
            sftp.get_channel().settimeout(60)
            self._download(sftp, staging)
        self._check()
        self.phase = "copying"
        return staging / self.remote.rsplit("/", 1)[1]

    def run(self):
        if not _drag_lock.acquire(blocking=False):
            self.error, self.status = "已有 Windows 拖放操作正在进行", "failed"
            return
        try:
            self._check()
            with tempfile.TemporaryDirectory(prefix="rda-drag-", ignore_cleanup_errors=True) as directory:
                outcome, point = _drag(lambda: self._prepare(Path(directory)), self.cancelled)
            if outcome == "copied":
                self.status = "completed"
                return
            if outcome == "rejected" and point and not self.cancelled.is_set():
                self.phase = "locating"
                destination = resolve_destination(*point)
                self._check()
                if destination:
                    self._prepare(destination)
                    self.saved = True
                    self.status = "completed"
                    return
            self.reason, self.status = outcome, "cancelled"
        except Exception as exc:
            if self.cancelled.is_set():
                self.status = "cancelled"
            else:
                self.error = str(exc) or "拖放失败，请使用文件行右侧的下载按钮"
                self.status = "failed"
        finally:
            _drag_lock.release()


class DesktopDownload(TransferJob):
    """The explicit panel action can write only to the local known desktop."""

    def __init__(self, client, kind, remote_path):
        super().__init__(client, "download", kind, remote_path)

    def choose(self):
        from shell_destination import desktop_directory
        return desktop_directory()
