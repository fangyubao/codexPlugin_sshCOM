"""User-side SSH settings. Only accessible with the live widget capability."""
import base64
import folder_watch
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import stat
import subprocess
import sys
import uuid

import ssh_transfer
from desktop_protocols import ps
from workbench import platform_name


def folders(s, a, root, lock):
    action = a["action"]
    if action == "pick":
        result = subprocess.run([sys.executable, "-I", ssh_transfer.__file__, "upload", "directory"],
                                capture_output=True, timeout=300, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        if result.returncode:
            raise ValueError("无法打开系统文件夹选择器，请手动输入本地目录")
        return {"local":json.loads(result.stdout)}
    file = folder_watch.config(root,s.device)
    with lock(file):
        items = json.loads(file.read_text(encoding="utf8")) if file.exists() else []
        item = next((row for row in items if row["id"]==a.get("id")),None)
        if action == "list":
            return {"items":items,"status":getattr(getattr(s,"folder_watch",None),"status",{}).copy()}
        if action != "save" or a.get("id"):
            if not item:
                raise ValueError("绑定已失效，请刷新")
        if action in ("save","remove","enable","disable"):
            if a.get("approved") is not True:
                raise ValueError("请确认修改绑定")
            if action in ("enable","disable"):
                if any(item[k]!=a.get(k) for k in ("local","remote")):
                    raise ValueError("路径已变更，请刷新")
                if action=="enable":
                    local=Path(item["local"])
                    if local.parent==local or item["remote"]=="/":
                        raise ValueError("请选择具体子目录")
                    for other in items:
                        if other is item or not other.get("auto"):
                            continue
                        p=Path(other["local"])
                        if (local==p or local in p.parents or p in local.parents or
                                posixpath.commonpath([item["remote"],other["remote"]]) in (item["remote"],other["remote"])):
                            raise ValueError("目录与已开启的同步任务重叠")
                item["auto"]=action=="enable"
            elif action=="remove":
                items.remove(item)
            else:
                path=Path(a["local"]).expanduser()
                if not path.is_absolute() or not path.is_dir():
                    raise ValueError("请选择存在的本机绝对目录")
                with s.client.open_sftp() as ftp:
                    raw=a["remote"].strip()
                    if not raw:
                        raise ValueError("请输入远端目录")
                    remote=ftp.normalize(s._sftp_path(raw))
                    if not stat.S_ISDIR(ftp.stat(remote).st_mode):
                        raise ValueError("远端目录无效")
                if not item:
                    item={"id":uuid.uuid4().hex}
                    items.append(item)
                if item.get("local")!=str(path.resolve()) or item.get("remote")!=remote:
                    item.update(id=uuid.uuid4().hex,auto=False)
                item.update(local=str(path.resolve()),remote=remote)
            tmp=file.with_suffix(".tmp")
            tmp.write_text(json.dumps(items,ensure_ascii=False),encoding="utf8")
            os.replace(tmp,file)
            folder_watch.refresh(s,file,lock)
            return {"items":items}
        if item.get("auto"):
            raise ValueError("请先关闭自动同步")
    if action not in ("preview","sync") or a.get("direction") not in ("push","pull"):
        raise ValueError("操作无效")
    if action=="sync" and (a.get("approved") is not True or any(a.get(k)!=item[k] for k in ("local","remote"))):
        raise ValueError("请重新确认两端路径")
    with s.client.open_sftp() as ftp:
        ftp.get_channel().settimeout(30)
        return sync(ftp, Path(item["local"]),item["remote"],a["direction"]=="push",action=="sync")


def sync(ftp, local, remote, push, apply):
    """Copy missing regular files only. Never overwrite, delete or follow tree links."""
    if local.resolve()!=local or not local.is_dir() or ftp.normalize(remote)!=remote:
        raise ValueError("绑定目录已变化，请重新绑定")
    counts={"files":0,"bytes":0,"skipped":0}
    def visit(base, dest, depth):
        if depth>64:
            raise ValueError("目录超过 64 层")
        if push:
            entries=((p.name,p.lstat()) for p in base.iterdir())
        else:
            entries=((f.filename,f) for f in ftp.listdir_attr(base))
        for name,attr in entries:
            try:
                ssh_transfer._component(name)
            except ValueError:
                counts["skipped"]+=1
                continue
            src=base/name if push else posixpath.join(base,name)
            target=posixpath.join(dest,name) if push else dest/name
            mode=attr.st_mode or 0
            if (push and getattr(attr,"st_file_attributes",0)&1024) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                counts["skipped"]+=1
                continue
            try:
                other=ftp.lstat(target) if push else target.lstat()
            except FileNotFoundError:
                other=None
            if other and (not stat.S_ISDIR(mode) or not stat.S_ISDIR(other.st_mode)
                          or getattr(other,"st_file_attributes",0)&1024):
                counts["skipped"]+=1
                continue
            if stat.S_ISDIR(mode):
                if not other and apply:
                    if push:
                        ftp.mkdir(target)
                    else:
                        target.mkdir()
                visit(src,target,depth+1)
                continue
            counts["files"]+=1
            counts["bytes"]+=attr.st_size or 0
            if not apply:
                continue
            with (src.open("rb") if push else ftp.open(src,"rb")) as reader:
                writer=ftp.open(target,"x+b") if push else target.open("xb")
                try:
                    with writer:
                        while True:
                            chunk=reader.read(262144)
                            if not chunk:
                                break
                            writer.write(chunk)
                except Exception:
                    if push:
                        ftp.remove(target)
                    else:
                        target.unlink()
                    raise
    visit(local if push else remote,remote if push else local,0)
    return counts


def run(s,cmd,secret=None):
    result=s.exec(cmd,"/",20,omit_cwd=True,_stdin_secret=secret)
    if result["exit_code"]!=0:
        raise ValueError("远端操作失败，请检查目录、登录 Shell 或用户写入权限")
    return result["stdout"].strip()


def environment(s,a):
    win=platform_name(s)=="Windows"
    if win:
        profile="Windows · 当前用户"
    else:
        shell=run(s,'printf "%s" "$SHELL"').split("/")[-1]
        profile={"bash":".bashrc","zsh":".zshrc","sh":".profile","dash":".profile","ash":".profile"}.get(shell)
        if not profile and a["action"]=="set":
            raise ValueError("暂不支持当前登录 Shell 的持久化配置")
    if a["action"]=="variables":
        if win:
            raw=run(s,ps("[Console]::OutputEncoding=[Text.Encoding]::UTF8; $e=[Environment]::GetEnvironmentVariables(); $u=[Environment]::GetEnvironmentVariables('User'); foreach($k in $u.Keys){$e[$k]=$u[$k]}; $e|ConvertTo-Json -Compress"))
            data=json.loads(raw)
        else:
            raw=run(s,"env -0 2>/dev/null || env")
            data=dict(line.split("=",1) for line in raw.split("\0" if "\0" in raw else "\n") if "=" in line)
            data.update(getattr(s,"_saved_vars",{}))
        return {"profile":profile or "当前 Shell 只读","windows":win,"variables":{k:v for k,v in data.items() if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*",k)}}
    key=a.get("key","")
    value=a.get("value","")
    if (a.get("approved") is not True or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*",key)
            or len(value)>8192 or any(c in value for c in "\r\n\0") or not value):
        raise ValueError("请确认变量名和值，值不能为空或包含换行")
    if win:
        cmd=ps("$ErrorActionPreference='Stop';$v=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine()));[Environment]::SetEnvironmentVariable('"+key+"',$v,'User')")
        run(s,cmd,base64.b64encode(value.encode()).decode())
    else:
        line="export "+key+"="+shlex.quote(value)
        cmd='umask 077; f="$HOME/'+profile+'"; [ ! -L "$f" ] && { [ ! -e "$f" ] || [ -f "$f" ]; } && IFS= read -r line && printf \'\\n%s\\n\' "$line" >> "$f"'
        run(s,cmd,line)
        s._saved_vars={**getattr(s,"_saved_vars",{}),key:value}
    return {"saved":True}


def complete(s,raw):
    win=platform_name(s)=="Windows"
    text=raw.replace("\\","/") if win else raw
    base,_,prefix=text.rpartition("/")
    if win and re.match("^[A-Za-z]:/",text):
        base="/"+base
    path=base+"/" if "/" in text else "."
    with s.client.open_sftp() as ftp:
        items=ftp.listdir_attr(s._sftp_path(path))
    names=sorted(x.filename for x in items if stat.S_ISDIR(x.st_mode or 0)
                 and x.filename.casefold().startswith(prefix.casefold()))
    return {"options":[raw[:len(raw)-len(prefix)]+n+("\\" if win else "/") for n in names[:40]]}


def dispatch(session,args,root,lock):
    if args["action"] in ("variables","set"):
        return environment(session,args)
    if args["action"]=="complete":
        return complete(session,args.get("value",""))
    return folders(session,args,root,lock)
