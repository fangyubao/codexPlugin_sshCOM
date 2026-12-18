"""SSH session worker. Three-way content comparison with atomic publication."""
import hashlib
import json
import os
from pathlib import Path
import posixpath
import stat
import threading
import time
import uuid
from contextlib import suppress
from ssh_transfer import _component


def config(root, d):
    key = hashlib.sha256(json.dumps([d.id,d.host,d.port,d.username]).encode()).hexdigest()
    return root / ("folders-" + key + ".json")


def write(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj,ensure_ascii=False),encoding="utf8")
    os.replace(tmp,path)


def digest(stream):
    h = hashlib.sha256()
    with stream:
        for chunk in iter(lambda: stream.read(262144), b""):
            h.update(chunk)
    return h.hexdigest()


def regular(attr, kind):
    return kind(attr.st_mode or 0) and not getattr(attr,"st_file_attributes",0)&1024


class Pair:
    def __init__(self, ftp, item, path, cancelled, cache):
        self.cache = cache
        self.ftp, self.path, self.cancelled = ftp,path,cancelled
        self.local, self.remote = Path(item["local"]), item["remote"]
        self.base = json.loads(path.read_text("utf8")) if path.exists() else {}
        self.before = self.base.copy()
        self.conflicts, self.changed = [],0

    def check(self, local, remote):
        if self.cancelled():
            raise InterruptedError()
        if (local.resolve()!=local or self.ftp.normalize(remote)!=remote or
                not regular(local.lstat(),stat.S_ISDIR) or not regular(self.ftp.lstat(remote),stat.S_ISDIR)):
            raise ValueError("目录已改变或含链接")

    def publish(self, local, remote, push, source_hash, old_hash):
        ftp = self.ftp
        parent = posixpath.dirname(remote)
        temp = ".rda-tmp-"+uuid.uuid4().hex
        tmp = posixpath.join(parent,temp) if push else local.with_name(temp)
        self.check(local.parent,parent)
        writer = ftp.open(tmp,"x+b") if push else tmp.open("xb")
        try:
            h = hashlib.sha256()
            with writer, (local.open("rb") if push else ftp.open(remote,"rb")) as src:
                while True:
                    buf = src.read(262144)
                    if not buf:
                        break
                    if self.cancelled():
                        raise InterruptedError()
                    h.update(buf)
                    writer.write(buf)
            if h.hexdigest()!=source_hash:
                return False
            self.check(local.parent,parent)
            if old_hash is not None:
                attr = ftp.lstat(remote) if push else local.lstat()
                if not regular(attr,stat.S_ISREG):
                    return False
                if digest(ftp.open(remote,"rb") if push else local.open("rb"))!=old_hash:
                    return False
                if push:
                    ftp.chmod(tmp,attr.st_mode & 0o777)
                else:
                    tmp.chmod(attr.st_mode & 0o777)
            self.check(local.parent,parent)
            if push:
                if not old_hash:
                    ftp.chmod(tmp,0o600)
                (ftp.posix_rename if old_hash else ftp.rename)(tmp,remote)
            elif old_hash:
                os.replace(tmp,local)
            else:
                os.link(tmp,local)
            self.changed+=1
            return True
        finally:
            with suppress(OSError):
                if push:
                    ftp.remove(tmp)
                else:
                    tmp.unlink()

    def walk(self, local, remote, prefix=""):
        self.check(local,remote)
        left = {p.name:p.lstat() for p in local.iterdir()}
        right = {f.filename:f for f in self.ftp.listdir_attr(remote)}
        names = left.keys() | right.keys()
        folded = {}
        for name in names:
            folded.setdefault(name.casefold(),set()).add(name)
        for name in sorted(names):
            if name.startswith(".rda-tmp-"):
                continue
            key = prefix+name
            try:
                _component(name)
                if len(folded[name.casefold()])>1 or key.count("/")>64:
                    raise ValueError()
            except ValueError:
                self.conflicts.append(key)
                continue
            a,b = left.get(name), right.get(name)
            x,y = local/name,posixpath.join(remote,name)
            if self.cancelled():
                raise InterruptedError()
            if all(not f or regular(f,stat.S_ISDIR) for f in (a,b)):
                if not a:
                    x.mkdir()
                if not b:
                    self.ftp.mkdir(y)
                self.walk(x,y,key+"/")
                continue
            if not all(not f or regular(f,stat.S_ISREG) for f in (a,b)):
                self.conflicts.append(key)
                continue
            old = self.base.get(key)
            if old and (not a or not b):
                self.conflicts.append(key)
                continue
            def hashed(side,attr,reader):
                if not attr:
                    self.cache.pop((side,key),None)
                    return None
                stamp=(attr.st_size,getattr(attr,"st_mtime_ns",attr.st_mtime))
                cached=self.cache.get((side,key))
                if cached and cached[0]==stamp and time.monotonic()-cached[1]<45:
                    return cached[2]
                result=digest(reader())
                # SFTP v3 timestamps only have second precision. Recheck once
                # after a quiet interval before trusting unchanged metadata.
                stable=cached and cached[0]==stamp and cached[2]==result
                self.cache[side,key]=(stamp,time.monotonic() if stable else -100,result)
                return result
            lh = hashed("local",a,lambda:x.open("rb"))
            rh = hashed("remote",b,lambda:self.ftp.open(y,"rb"))
            if lh==rh:
                self.base[key]=lh
            elif old==rh or old==lh:
                push = old==rh
                new = lh if push else rh
                if self.publish(x,y,push,new,old):
                    self.cache.pop(("remote" if push else "local",key),None)
                    self.base[key]=new
                else:
                    self.conflicts.append(key)
            else:
                self.conflicts.append(key)

    def run(self):
        try:
            self.walk(self.local,self.remote)
        finally:
            if self.base!=self.before:
                write(self.path,self.base)
        return {"changed":self.changed,"conflicts":self.conflicts[:8],"count":len(self.conflicts),
                "time":time.strftime("%H:%M:%S")}


class Watch:
    def __init__(self, session, file, lock):
        self.file,self.lock,self.session=file,lock,session
        self.stop=threading.Event()
        self.wake=threading.Event()
        self.status={}
        self.caches={}
        self.thread=threading.Thread(target=self.loop,daemon=True)

    def loop(self):
        while self.session.connected and not self.stop.is_set():
            self.wake.clear()
            try:
                items=json.loads(self.file.read_text("utf8"))
                for row in items:
                    if not row.get("auto") or self.stop.is_set():
                        continue
                    uid=row["id"]
                    def cancelled():
                        return (self.stop.is_set() or self.wake.is_set() or not self.session.connected
                                or row not in json.loads(self.file.read_text("utf8")))
                    try:
                        db=self.file.with_name("sync-"+uid+".json")
                        with self.lock(db), self.session.client.open_sftp() as ftp:
                            ftp.get_channel().settimeout(15)
                            self.status[uid]=Pair(ftp,row,db,cancelled,self.caches.setdefault(uid,{})).run()
                    except InterruptedError:
                        continue
                    except Exception as exc:
                        self.status[uid]={"error":str(exc) or type(exc).__name__}
            except (OSError,ValueError):
                pass
            self.wake.wait(2)


def refresh(session,file,lock):
    with session.lock:
        if not session.connected or not file.exists():
            return
        watch=getattr(session,"folder_watch",None)
        if watch:
            watch.wake.set()
        elif any(row.get("auto") for row in json.loads(file.read_text("utf8"))):
            session.folder_watch=Watch(session,file,lock)
            session.folder_watch.thread.start()
