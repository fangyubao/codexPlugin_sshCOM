"""Resolve a drop on the background of a local Windows Shell folder.

Only used after a physical release when OLE did not take the data. The
destination is derived locally. Never accept a path from the web view.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from contextlib import ExitStack, contextmanager
from pathlib import Path
import sys
import threading
from uuid import UUID


P = C.c_void_p
PP = C.POINTER(P)
_busy = threading.Lock()
_TIMEOUT = 1.5


class _Variant(C.Structure):
    # VARIANT is 16 bytes on x86, 24 bytes on x64. Only VT_I4 is used.
    _fields_ = [("vt", W.WORD), ("reserved", W.WORD * 3), ("value", W.LONG),
                ("tail", C.c_byte * (2 * C.sizeof(P) - 4))]


def _guid(value):
    return (C.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


def _api(lib, name, result, *types):
    fn = lib[name]
    fn.argtypes, fn.restype = types, result
    return fn


def _ok(hr):
    if hr != 0:
        raise OSError("Shell lookup unavailable")


def _method(obj, index, *types):
    address = C.cast(obj, C.POINTER(PP)).contents[index]
    return C.WINFUNCTYPE(C.c_long, P, *types)(address)


def _owned(stack, obj):
    if not obj:
        raise OSError("Shell interface unavailable")
    stack.callback(_method(obj, 2), obj)  # IUnknown::Release
    return obj


def _interface(stack, obj, index, *args):
    result = P()
    fn = _method(obj, index, *[P for _ in args], PP)
    _ok(fn(obj, *args, C.byref(result)))
    return _owned(stack, result)


if sys.platform == "win32":
    _user = C.WinDLL("user32")
    _shell = C.WinDLL("shell32")
    _ole = C.WinDLL("ole32")
    _window_at = _api(_user, "WindowFromPhysicalPoint", W.HWND, W.POINT)
    _ancestor = _api(_user, "GetAncestor", W.HWND, W.HWND, W.UINT)
    _visible = _api(_user, "IsWindowVisible", W.BOOL, W.HWND)
    _get_class = _api(_user, "GetClassNameW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
    _shell_window = _api(_user, "GetShellWindow", W.HWND)
    _get_pid = _api(_user, "GetWindowThreadProcessId", W.DWORD, W.HWND, W.LPDWORD)
    _drive = _api(C.WinDLL("kernel32"), "GetDriveTypeW", W.UINT, W.LPCWSTR)
    _free = _api(_ole, "CoTaskMemFree", None, P)


def _class(hwnd):
    name = C.create_unicode_buffer(128)
    if not hwnd or not _get_class(hwnd, name, len(name)):
        raise OSError("Unknown view")
    return name.value


def _pid(hwnd):
    pid = W.DWORD()
    if not hwnd or not _get_pid(hwnd, C.byref(pid)) or not pid.value:
        raise OSError("Unknown Shell process")
    return pid.value


def _hit(point):
    """Identify the exact view behind the pointer, never by caption."""
    leaf = _window_at(point)
    if not leaf or _class(leaf) not in ("SysListView32", "DirectUIHWND") or not _visible(leaf):
        return None
    root = _ancestor(leaf, 2)  # GA_ROOT
    kind = _class(root)
    desktop = kind in ("Progman", "WorkerW")
    if desktop:
        if _class(leaf) != "SysListView32" or _pid(leaf) != _pid(_shell_window()):
            return None
    elif kind not in ("CabinetWClass", "ExploreWClass"):
        return None
    view = leaf
    for _ in range(12):
        view = _ancestor(view, 1)  # GA_PARENT
        if not view or view == root:
            return None
        if _class(view) == "SHELLDLL_DefView":
            if _visible(view) and _pid(leaf) == _pid(view) == _pid(root):
                return desktop, view, leaf
            return None
    return None


def _background(point):
    # A folder icon, shortcut, Recycle Bin or group header is not a drop on
    # blank space. Accept only a direct hit on the native list itself.
    acc = P()
    child, role = _Variant(), _Variant()
    hit = _api(C.WinDLL("oleacc"), "AccessibleObjectFromPoint", C.c_long,
               W.POINT, PP, C.POINTER(_Variant))
    clear = _api(C.WinDLL("oleaut32"), "VariantClear", C.c_long, C.POINTER(_Variant))
    with ExitStack() as stack:
        _ok(hit(point, C.byref(acc), C.byref(child)))
        _owned(stack, acc)
        stack.callback(clear, C.byref(child))
        if child.vt != 3 or child.value != 0:  # VT_I4, CHILDID_SELF
            return False
        get_role = _method(acc, 13, _Variant, C.POINTER(_Variant))
        _ok(get_role(acc, child, C.byref(role)))
        stack.callback(clear, C.byref(role))
        return role.vt == 3 and role.value == 0x21  # ROLE_SYSTEM_LIST


def _desktop():
    desktop = _guid("b4bfcc3a-db2c-424c-b029-7fe99a87c641")
    path = W.LPWSTR()
    known_folder = _api(_shell, "SHGetKnownFolderPath", C.c_long, P, W.DWORD, P, PP)
    try:
        _ok(known_folder(desktop, 0x4000, None, C.cast(C.byref(path), PP)))  # KF_FLAG_DONT_VERIFY
        return Path(path.value)
    finally:
        _free(path)


@contextmanager
def _shell_thread():
    # Both the explicit download and automatic detection run in worker threads.
    init = _api(_ole, "CoInitializeEx", C.c_long, P, W.DWORD)
    if init(None, 2) < 0:
        raise OSError("无法初始化 Windows 文件夹服务，请使用行尾下载按钮")
    try:
        yield
    finally:
        _api(_ole, "CoUninitialize", None)()


def desktop_directory():
    """Resolve the explicit desktop action without consulting the mouse."""
    with _shell_thread():
        path = _desktop()
    if not _local(path):
        raise OSError("无法确认本机桌面目录，请使用行尾下载按钮选择保存位置")
    return path


def _explorer_path(stack, dispatch, expected_view):
    # IServiceProvider -> SID_STopLevelBrowser -> IShellBrowser.
    provider = _interface(stack, dispatch, 0, _guid("6d5140c1-7436-11ce-8034-00aa006009fa"))
    browser = _interface(stack, provider, 3, _guid("4c96be40-915c-11cf-99d3-00aa004ae837"),
                         _guid("000214e2-0000-0000-c000-000000000046"))
    view = _interface(stack, browser, 15)  # QueryActiveShellView
    hwnd = P()
    _ok(_method(view, 3, PP)(view, C.byref(hwnd)))  # IOleWindow::GetWindow
    if hwnd.value != expected_view or not _visible(hwnd.value):
        return None
    folder_view = _interface(stack, view, 0, _guid("cde725b0-ccc9-4519-917e-325d72fab4ce"))
    folder = _interface(stack, folder_view, 5, _guid("1ac3d9f0-175c-11d1-95be-00609797ea4f"))
    pidl = P()
    _ok(_method(folder, 5, PP)(folder, C.byref(pidl)))  # IPersistFolder2::GetCurFolder
    if not pidl:
        return None
    stack.callback(_free, pidl)
    path = C.create_unicode_buffer(32768)
    get_path = _api(_shell, "SHGetPathFromIDListEx", W.BOOL, P, W.LPWSTR, W.DWORD, W.DWORD)
    return Path(path.value) if get_path(pidl, path, len(path), 0) else None


def _explorer(view):
    with ExitStack() as stack:
        windows = P()
        create = _api(_ole, "CoCreateInstance", C.c_long, P, P, W.DWORD, P, PP)
        _ok(create(_guid("9ba05972-f6a8-11cf-a442-00a0c90a8f39"), None, 4,
                   _guid("85cb6900-4d95-11cf-960c-0080c7f4ee85"), C.byref(windows)))
        _owned(stack, windows)
        count = W.LONG()
        _ok(_method(windows, 7, W.LPLONG)(windows, C.byref(count)))
        item = _method(windows, 8, _Variant, PP)
        for index in range(count.value):
            with ExitStack() as scope:
                dispatch = P()
                if item(windows, _Variant(vt=3, value=index), C.byref(dispatch)) or not dispatch:
                    continue
                _owned(scope, dispatch)
                try:
                    path = _explorer_path(scope, dispatch, view)
                    if path:
                        return path
                except OSError:
                    continue  # Closed tab or a non-folder view.
    return None


def _local(path):
    if not path or not path.is_absolute() or len(path.drive) != 2 or _drive(path.anchor) != 3:
        return False
    # Reject junctions and other forms of redirection, including network shares.
    return path.resolve(strict=True) == path and path.is_dir()


def _resolve(point, hit):
    if _hit(point) != hit or not _background(point):
        return None
    desktop, view, _ = hit
    path = _desktop() if desktop else _explorer(view)
    if _local(path) and _hit(point) == hit and _background(point):
        return path
    return None


def resolve_destination(x: int, y: int) -> Path | None:
    """Bound Shell lookup latency, including unresponsive Explorer extensions."""
    if sys.platform != "win32" or not _busy.acquire(blocking=False):
        return None
    point = W.POINT(x, y)
    result = []

    def worker():
        try:
            with _shell_thread():
                result.append(_resolve(point, hit))
        except (ValueError, TypeError, OSError, RuntimeError):
            pass
        finally:
            _busy.release()

    try:
        hit = _hit(point)
        if not hit:
            _busy.release()
            return None
        task = threading.Thread(target=worker, name="shell-drop-lookup", daemon=True)
        task.start()
    except (ValueError, OSError, RuntimeError):
        _busy.release()
        return None
    task.join(_TIMEOUT)
    return result[0] if not task.is_alive() and result else None
