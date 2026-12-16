"""Panel-initiated, bounded-memory tar streams over a dedicated SSH channel."""

from __future__ import annotations

import json
import ntpath
import os
import posixpath
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from contextlib import closing, suppress
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace


BLOCK = 128 * 1024


def transfer_tools(uri):
    # Compatibility for callers importing the schema here. The isolated Tk
    # picker runs via python -I and must never depend on sibling imports.
    from tool_catalog import transfer_tools as descriptors
    yield from descriptors(uri)


def _pick(direction, kind):
    # Keep Tk and its event loop on the main thread of a short-lived child.
    import tkinter
    from tkinter import filedialog
    window = tkinter.Tk()
    window.withdraw()
    try:
        window.attributes("-topmost", True)
        if direction == "download":
            return filedialog.askdirectory(parent=window, title="选择下载位置", mustexist=True)
        if kind == "directory":
            return filedialog.askdirectory(parent=window, title="选择要上传的文件夹", mustexist=True)
        return filedialog.askopenfilename(parent=window, title="选择要上传的文件")
    finally:
        window.destroy()


def _component(name):
    # Validate as a single path element on both systems, including NTFS streams,
    # device names and paths reinterpreted after trimming a trailing dot/space.
    if (not name or name in (".", "..") or any(c in name for c in "/\\:\0")
            or name.endswith((".", " ")) or any(ord(c) < 32 for c in name)
            or (ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else PureWindowsPath(name).is_reserved())):
        raise ValueError("路径包含不安全或不支持的文件名")
    return name


class _Header(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, buf, encoding, errors):
        try:
            info = super().frombuf(buf, encoding, errors)
        except tarfile.EOFHeaderError:
            raise
        except tarfile.HeaderError as exc:
            # TarFile normally treats a malformed header after the first file as EOF.
            raise tarfile.ReadError("远端 tar 数据损坏或传输中断") from exc
        if info.size < 0 or (info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) and info.size > 1024 * 1024):
            raise tarfile.ReadError("不支持的 tar 元数据大小")
        return info


def _remove_staging(sftp, directory):
    """Only for the private, exclusively created upload directory. Never follow links."""
    if not stat.S_ISDIR(sftp.lstat(directory).st_mode):
        return
    for entry in sftp.listdir_attr(directory):
        path = posixpath.join(directory, _component(entry.filename))
        if stat.S_ISDIR(entry.st_mode):
            _remove_staging(sftp, path)
        else:
            sftp.remove(path)
    sftp.rmdir(directory)


class TransferJob:
    def __init__(self, client, direction, kind, remote_path):
        if direction not in ("upload", "download") or kind not in ("file", "directory"):
            raise ValueError("请选择上传或下载以及文件类型")
        if (not isinstance(remote_path, str) or not remote_path.startswith("/")
                or ".." in remote_path.split("/") or "\0" in remote_path):
            raise ValueError("请提供远端绝对路径，不能包含 ..")
        self.remote = posixpath.normpath(remote_path)
        if direction == "download":
            _component(posixpath.basename(self.remote))
        self.client, self.direction, self.kind = client, direction, kind
        self.job_id = uuid.uuid4().hex
        self.status = "choosing"
        self.error = None
        self.bytes_transferred = self.files_transferred = self.skipped_entries = 0
        self.cancelled = threading.Event()
        self.channel = self.picker = None

    @property
    def active(self):
        return self.status in ("choosing", "running")

    def snapshot(self):
        return {
            "job_id": self.job_id, "status": self.status, "error": self.error,
            "bytes_transferred": self.bytes_transferred,
            "files_transferred": self.files_transferred, "skipped_entries": self.skipped_entries,
        }

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="ssh-file-transfer").start()

    def cancel(self):
        self.cancelled.set()
        channel, picker = self.channel, self.picker
        if picker is not None:
            with suppress(OSError):
                picker.terminate()
        if channel is not None:
            with suppress(OSError, EOFError):
                channel.close()

    def _check(self):
        if self.cancelled.is_set():
            raise InterruptedError("已取消传输")

    def choose(self):
        with subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).resolve()), self.direction, self.kind],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as picker:
            self.picker = picker
            try:
                if self.cancelled.is_set():
                    picker.terminate()
                output, _ = picker.communicate()
                if picker.returncode:
                    raise RuntimeError("无法打开本机文件选择器，请检查 Python Tk 和桌面环境")
                return json.loads(output)
            finally:
                self.picker = None

    def run(self):
        try:
            self._check()
            chosen = self.choose()
            if not chosen:
                self.status = "cancelled"
                return
            self._check()
            self.status = "running"
            # Paramiko SFTP objects are not safe for concurrent panel requests:
            # reserve an independent subsystem only for metadata and publication.
            with closing(self.client.open_sftp()) as sftp:
                sftp.get_channel().settimeout(60)
                if self.direction == "upload":
                    self._upload(sftp, Path(chosen))
                else:
                    self._download(sftp, Path(chosen))
            self.status = "completed"
        except Exception as exc:
            if self.cancelled.is_set():
                self.status = "cancelled"
            else:
                self.error = str(exc) or type(exc).__name__
                self.status = "failed"

    def _stream(self, command, operation):
        self._check()
        with closing(self.client.get_transport().open_session(timeout=30)) as channel:
            self.channel = channel
            try:
                self._check()
                channel.settimeout(90)
                # Keep stderr separate from binary data and avoid a blocked SSH
                # receive window when a board emits a warning for every file.
                channel.exec_command("command -v tar >/dev/null || exit 127; unset TAR_OPTIONS; "
                                     "exec 2>/dev/null; " + command)
                try:
                    operation(channel)
                except (OSError, EOFError, tarfile.ReadError):
                    if not channel.exit_status_ready() or channel.recv_exit_status() != 127:
                        raise
                    raise RuntimeError("远端未安装 tar，请先安装 tar 或 BusyBox tar") from None
                while channel.recv(BLOCK):
                    self._check()
                # Paramiko's recv_exit_status() has no timeout; a stalled SSH peer
                # can send EOF without ever delivering a final status.
                deadline = time.monotonic() + 90
                while not channel.exit_status_ready():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("等待远端 tar 退出超时")
                    self.cancelled.wait(0.05)
                    self._check()
                code = channel.recv_exit_status()
                if code != 0:
                    raise RuntimeError(f"远端 tar 失败（{code}），请检查 tar、路径、权限和可用空间")
            finally:
                self.channel = None

    def _upload(self, sftp, source):
        name = _component(source.name)
        target = posixpath.join(self.remote, name)
        try:
            sftp.lstat(target)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("远端已存在同名文件或目录，未覆盖")
        staging = posixpath.join(self.remote, ".rda-" + self.job_id)
        sftp.mkdir(staging, 0o700)
        try:
            def send(channel):
                with closing(channel.makefile_stdin("wb")) as stream:
                    self.pack(source, stream)
            self._stream(f"cd {shlex.quote(staging)} && exec tar -xf -", send)
            self._check()
            # SFTP's standard rename (unlike posix_rename) must fail if target exists.
            sftp.rename(posixpath.join(staging, name), target)
        except Exception:
            with suppress(Exception):
                _remove_staging(sftp, staging)
            raise
        with suppress(OSError):
            sftp.rmdir(staging)

    def pack(self, source, stream):
        with tarfile.open(fileobj=stream, mode="w|", bufsize=BLOCK, format=tarfile.GNU_FORMAT,
                          copybufsize=BLOCK, encoding="utf-8") as archive:
            self._pack_entry(archive, source, _component(source.name), root=True)

    def _pack_entry(self, archive, path, name, root=False):
        self._check()
        metadata = path.lstat()
        mode = metadata.st_mode
        reparse = getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        directory = stat.S_ISDIR(mode)
        if reparse or not (directory or stat.S_ISREG(mode)):
            if root:
                raise ValueError("只能上传普通文件或目录")
            self.skipped_entries += 1
            return
        if root and directory != (self.kind == "directory"):
            raise ValueError("所选文件类型不匹配")
        info = tarfile.TarInfo(name)
        info.mode, info.mtime = mode & 0o777, int(metadata.st_mtime)
        if directory:
            info.type = tarfile.DIRTYPE
            archive.addfile(info)
            archive.members.clear()
            with os.scandir(path) as children:
                for entry in children:
                    self._pack_entry(archive, Path(entry.path), name + "/" + _component(entry.name))
            return
        info.size = metadata.st_size
        with path.open("rb") as file:
            if not os.path.samestat(metadata, os.fstat(file.fileno())):
                raise OSError("传输时本机文件发生改变")

            def read(size):
                self._check()
                data = file.read(size)
                self.bytes_transferred += len(data)
                return data

            archive.addfile(info, SimpleNamespace(read=read))
            archive.members.clear()
            current = os.fstat(file.fileno())
            if (current.st_size, current.st_mtime_ns) != (metadata.st_size, metadata.st_mtime_ns):
                raise OSError("传输时本机文件发生改变，请重试")
        self.files_transferred += 1

    def _download(self, sftp, destination):
        parent, name = posixpath.split(self.remote)
        mode = sftp.lstat(self.remote).st_mode
        if not (stat.S_ISDIR(mode) if self.kind == "directory" else stat.S_ISREG(mode)):
            raise ValueError("请选择普通文件或文件夹，不能下载链接或设备文件")
        target = destination / name
        if os.path.lexists(target):
            raise FileExistsError("本机已存在同名文件或目录，未覆盖")
        with tempfile.TemporaryDirectory(prefix=".rda-", dir=destination) as directory:
            staging = Path(directory)

            def receive(channel):
                channel.shutdown_write()
                with closing(channel.makefile("rb")) as stream:
                    self.unpack(stream, staging, name)

            self._stream(f"cd {shlex.quote(parent)} && exec tar -cf - {shlex.quote('./' + name)}", receive)
            self._check()
            if os.path.lexists(target):
                raise FileExistsError("本机已存在同名文件或目录，未覆盖")
            if self.kind == "file" and os.name != "nt":
                os.link(staging / name, target)
            else:
                (staging / name).rename(target)

    def unpack(self, stream, staging, name):
        # No extractall: never trust archive names, ownership, permissions or link targets.
        seen_root = False
        with tarfile.open(fileobj=stream, mode="r|", bufsize=BLOCK, tarinfo=_Header,
                          encoding="utf-8", errors="strict") as archive:
            while (info := archive.next()) is not None:
                self._check()
                archive.members.clear()
                components = [_component(c) for c in info.name.removeprefix("./").split("/")]
                if components[0] != name or len(components) > 256:
                    raise ValueError("远端 tar 包含所选路径之外的内容")
                if not seen_root:
                    if len(components) != 1 or not (info.isdir() if self.kind == "directory" else info.isreg()):
                        raise ValueError("远端 tar 的文件类型或路径与选择不一致")
                    seen_root = True
                elif self.kind == "file" or len(components) == 1:
                    raise ValueError("远端 tar 包含重复的文件或目录")
                output = staging.joinpath(*components)
                if info.isdir():
                    output.mkdir(mode=0o700)
                elif info.isreg() and info.sparse is None:
                    with archive.extractfile(info) as file, output.open("xb") as writer:
                        while chunk := file.read(BLOCK):
                            self._check()
                            writer.write(chunk)
                            self.bytes_transferred += len(chunk)
                    if os.name != "nt":
                        output.chmod(0o600 | (info.mode & 0o100))
                    self.files_transferred += 1
                else:
                    self.skipped_entries += 1
        if not seen_root:
            raise ValueError("远端未返回文件")


if __name__ == "__main__":
    print(json.dumps(_pick(*sys.argv[1:]), ensure_ascii=True))
