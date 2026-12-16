"""Upload a dropped file or tree in small panel requests on a private SFTP channel.

Each root is staged beside its destination, then published with SFTP RENAME.
The browser provides bytes, never a local path. A closed panel cannot leave an
unlimited number of abandoned jobs on a connected device.
"""

from __future__ import annotations

import base64
import binascii
import posixpath
import stat
import threading
import time
from contextlib import suppress

from ssh_transfer import TransferJob, _component, _remove_staging


MAX_CHUNK = 512 * 1024
IDLE_SECONDS = 120


def _name(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) > 255:
        raise ValueError("拖入的文件名无效或过长")
    return _component(value)


def _chunk(args):
    encoded, offset, final = (args.get(key) for key in ("content_base64", "offset", "final"))
    if type(offset) is not int or offset < 0 or not isinstance(final, bool):
        raise ValueError("文件分块偏移量或结束标记无效")
    if not isinstance(encoded, str) or len(encoded) > ((MAX_CHUNK + 2) // 3) * 4:
        raise ValueError("拖入的单个分块不能超过 512 KiB")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("文件分块编码无效") from None
    if len(data) > MAX_CHUNK or (not data and not final):
        raise ValueError("文件分块大小无效")
    return data, offset, final


class DropUpload(TransferJob):
    def __init__(self, client, remote, name, kind):
        super().__init__(client, "upload", kind, remote)
        if remote.startswith("//") or "\\" in remote:
            raise ValueError("请提供远端绝对目录")
        self.name = _name(name)
        self.target = posixpath.join(self.remote, self.name)
        self.stage = posixpath.join(self.remote, ".rda-" + self.job_id)
        self.root = posixpath.join(self.stage, self.name)
        self.sftp = self.writer = self.timer = None
        self.staged = False
        self.lock = threading.Lock()

    def _begin(self):
        self.sftp = self.client.open_sftp()
        self.sftp.get_channel().settimeout(30)
        if not stat.S_ISDIR(self.sftp.lstat(self.remote).st_mode):
            raise ValueError("拖入的目标必须是远端目录")
        try:
            self.sftp.lstat(self.target)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("远端已存在同名文件或目录，未覆盖")
        self.sftp.mkdir(self.stage, 0o700)
        self.staged = True
        if self.kind == "directory":
            self.sftp.mkdir(self.root, 0o755)
        self.status = "running"
        self._schedule_expiry(IDLE_SECONDS)

    def _entry(self, path):
        if self.kind == "file":
            if path != "" or self.files_transferred:
                raise ValueError("单文件上传的路径无效或重复")
            return self.root
        if not isinstance(path, str) or not path or path.count("/") >= 255:
            raise ValueError("请提供文件夹内的相对路径")
        return posixpath.join(self.root, *(_name(part) for part in path.split("/")))

    def _write(self, args):
        path = self._entry(args.get("path"))
        data, offset, final = _chunk(args)
        if not self.writer:
            if offset:
                raise ValueError("文件首个分块必须从 0 开始")
            # Paramiko needs '+' to grant write access alongside exclusive creation.
            self.writer = self.sftp.open(path, "x+", bufsize=0)
            self.current, self.offset = path, 0
        if path != self.current or offset != self.offset:
            raise ValueError("文件分块路径或偏移量不连续")
        if data:
            # Pipeline the SFTP packets of this chunk only. The last write is
            # synchronous so Paramiko checks outstanding replies (including
            # early disk-full errors) before we acknowledge the browser chunk.
            split = 0
            if hasattr(self.writer, "set_pipelined") and len(data) > 32768:
                split = len(data) - 32768
                self.writer.set_pipelined(True)
                try:
                    self.writer.write(data[:split])
                finally:
                    self.writer.set_pipelined(False)
            self.writer.write(data[split:])
            self.offset += len(data)
            self.bytes_transferred += len(data)
        if final:
            self.writer.close()
            self.writer = None
            entry = self.sftp.lstat(path)
            if not stat.S_ISREG(entry.st_mode) or entry.st_size != self.offset:
                raise OSError("远端写入的文件大小不匹配")
            self.files_transferred += 1

    def _finish(self):
        if self.writer or (self.kind == "file" and not self.files_transferred):
            raise ValueError("文件尚未完整上传")
        self._check()
        # Standard SFTP rename also rejects a destination created after begin.
        self.sftp.rename(self.root, self.target)
        self.staged = False
        with suppress(Exception):
            self.sftp.rmdir(self.stage)
        self._close("completed")

    def _close(self, status, error=None):
        if self.timer:
            self.timer.cancel()
        if self.writer:
            with suppress(Exception):
                self.writer.close()
            self.writer = None
        if self.staged:
            with suppress(Exception):
                _remove_staging(self.sftp, self.stage)
            self.staged = False
        if self.sftp:
            with suppress(Exception):
                self.sftp.close()
            self.sftp = None
        self.error = error
        self.status = status

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            if self.active:
                self._close("cancelled")

    def _schedule_expiry(self, delay):
        # Recheck the deadline periodically instead of starting a timer per chunk.
        self.timer = threading.Timer(delay, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self):
        with self.lock:
            if self.active:
                remaining = self.deadline - time.monotonic()
                if remaining > 0:
                    self._schedule_expiry(remaining)
                else:
                    self._close("failed", "拖拽上传超时，请重新拖入")

    def apply(self, args):
        with self.lock:
            if not self.active:
                raise ValueError(self.error or "上传已结束")
            try:
                self._check()
                action = args.get("action")
                if action == "begin":
                    self._begin()
                elif action == "directory":
                    if self.kind != "directory" or self.writer:
                        raise ValueError("不能在当前文件上传期间创建目录")
                    self.sftp.mkdir(self._entry(args.get("path")), 0o755)
                elif action == "chunk":
                    self._write(args)
                elif action == "finish":
                    self._finish()
                else:
                    raise ValueError("不支持的拖拽上传操作")
                self.deadline = time.monotonic() + IDLE_SECONDS
                return self.snapshot()
            except Exception as exc:
                if self.cancelled.is_set():
                    self._close("cancelled")
                else:
                    self._close("failed", str(exc) or "拖拽上传失败")
                raise


def dispatch(session, args):
    """Called only after the SSH session and panel capability have been verified."""
    with session.lock:
        job = session.transfer
        if args.get("action") == "begin":
            session._ensure_sftp()
            if job and job.active:
                raise ValueError("当前设备正在传输，请等待完成或先取消")
            job = DropUpload(session.client, args.get("remote_path"), args.get("name"), args.get("kind"))
            session.transfer = job
        elif not isinstance(job, DropUpload) or job.job_id != args.get("job_id"):
            raise ValueError("找不到当前设备的拖拽上传任务")
    return job.apply(args)
