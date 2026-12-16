"""Exercise the real Windows filesystem drop target in an isolated temporary folder."""

import ctypes as C
from ctypes import wintypes as W
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import UUID


def guid(value):
    return (C.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


IID_IShellItem = guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")
BHID_SFUIObject = guid("3981e225-f559-11d3-8e3a-00c04f6837d5")
IID_IDropTarget = guid("00000122-0000-0000-c000-000000000046")
DROPEFFECT_COPY = 1
MK_LBUTTON = 1
PTR = C.c_void_p


def method(obj, slot, *args):
    address = C.cast(obj, C.POINTER(C.POINTER(PTR))).contents[slot]
    return C.WINFUNCTYPE(C.c_long, PTR, *args)(address)


def release(obj):
    method(obj, 2)(obj)  # IUnknown::Release


def shell_drop_target(folder):
    create = C.oledll.shell32.SHCreateItemFromParsingName
    create.argtypes = [W.LPCWSTR, PTR, PTR, C.POINTER(PTR)]
    item, result = PTR(), PTR()
    create(str(folder), None, IID_IShellItem, C.byref(item))
    try:
        bind = method(item, 3, PTR, PTR, PTR, C.POINTER(PTR))  # IShellItem::BindToHandler
        code = bind(item, None, BHID_SFUIObject, IID_IDropTarget, C.byref(result))
        if code < 0:
            raise OSError(f"BindToHandler failed: 0x{code & 0xffffffff:08X}")
        return result
    finally:
        release(item)


def inventory(root):
    return {p.relative_to(root): None if p.is_dir() else p.read_bytes() for p in root.rglob("*")}


@unittest.skipUnless(sys.platform == "win32", "Requires the Windows Shell")
class ShellDropTests(unittest.TestCase):
    def setUp(self):
        C.oledll.ole32.OleInitialize(None)
        uninitialize = C.windll.ole32.OleUninitialize
        uninitialize.restype = None
        self.addCleanup(uninitialize)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name, "src")
        self.source.mkdir()
        self.target = Path(tmp.name, "dst")
        self.target.mkdir()

    def verify_copy(self, path, *, cancel=False):
        from windows_drag import make_data_object

        expected = inventory(self.source)
        prepared = []

        def prepare():
            prepared.append(path)
            return path

        data = make_data_object(prepare)
        target = shell_drop_target(self.target)
        try:
            # IDropTarget::DragEnter / DragOver / Drop. No desktop windows or mouse input.
            enter = method(target, 3, PTR, W.DWORD, W.POINT, W.LPDWORD)
            over = method(target, 4, W.DWORD, W.POINT, W.LPDWORD)
            drop = method(target, 6, PTR, W.DWORD, W.POINT, W.LPDWORD)
            effect = W.DWORD(DROPEFFECT_COPY)
            self.assertEqual(enter(target, data.pointer, MK_LBUTTON, W.POINT(), C.byref(effect)), 0)
            try:
                self.assertEqual(effect.value, DROPEFFECT_COPY)
                self.assertEqual(over(target, MK_LBUTTON, W.POINT(), C.byref(effect)), 0)
                self.assertEqual(effect.value, DROPEFFECT_COPY)
                self.assertEqual(prepared, [])
            except Exception:
                method(target, 5)(target)  # DragLeave
                raise
            if cancel:
                self.assertEqual(method(target, 5)(target), 0)
            else:
                data.dropping = True
                code = drop(target, data.pointer, 0, W.POINT(), C.byref(effect))
                self.assertIsNone(data.error)
                self.assertEqual(code, 0)
                self.assertEqual(effect.value, DROPEFFECT_COPY)
        finally:
            release(target)
        self.assertEqual(prepared, [] if cancel else [path])
        self.assertEqual(inventory(self.source), expected)
        self.assertEqual(inventory(self.target), {} if cancel else expected)

    def test_drag_leave_does_not_request_content(self):
        self.verify_copy(self.source / "not-downloaded.bin", cancel=True)

    def test_file(self):
        path = self.source / "示例 下载.bin"
        path.write_bytes(bytes(range(256)) + b"end")
        self.verify_copy(path)

    def test_folder(self):
        path = self.source / "项目 源码"
        (path / "嵌套" / "空目录").mkdir(parents=True)
        (path / "嵌套" / "开发板.c").write_bytes(b"// sample\n")
        (path / "empty file").touch()
        self.verify_copy(path)


if __name__ == "__main__":
    unittest.main()
