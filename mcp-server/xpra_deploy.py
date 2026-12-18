"""Session-bound desktop deployment. Only the panel can approve a freshly probed plan."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time

import xpra_assets
import xpra_service
import xpra_support

_STEPS = {"install", "configure", "start", "autostart"}
_REFRESH = {
    "apt": "/usr/bin/apt-get update",
    "dnf": "/usr/bin/dnf -y makecache --refresh",
    "yum": "/usr/bin/yum -y makecache",
    "zypper": "/usr/bin/zypper --non-interactive refresh",
}


def _sign(session, *items):
    payload = json.dumps([session.id, session.device.id, *items], sort_keys=True).encode()
    return hmac.new(session.panel_input_token.encode(), payload, hashlib.sha256).hexdigest()


def _source(report):
    # Explicitly scoped to OS-provided repositories. No third-party shell
    # installers, unsigned package URLs or standalone pacman -Sy.
    manager = report.get("manager")
    command = _REFRESH.get(manager)
    if not command or not report.get("unavailable"):
        return None
    description = "刷新已启用软件源的索引，不更换软件源。完成后仍需确认部署。"
    if (manager in ("dnf", "yum") and report.get("distro") in ("rocky", "almalinux") and
            not report.get("epel") and "xpra" in report["unavailable"]):
        description = "从设备现有软件源安装 epel-release，启用 EPEL 并刷新索引。这会新增软件源。"
        command = "/usr/bin/%s -y install epel-release && " % manager + command
    return {"command": command, "description": description, "adminRequired": report["uid"] != "0"}


def describe(session, report, *, show_job=True):
    if session.kind != "ssh" or report.get("system") != "Linux" or report.get("state") not in ("ready", "missing"):
        return report
    service = xpra_service.service_status(session)
    package = report.get("install") or report.get("assetInstall") or {}
    blocked = asset = ""
    if report.get("assetInstall"):
        tag = xpra_assets.release(report["version"])
        asset = "单独从本机下载 Xpra HTML5 " + tag + " · " + xpra_assets.source(tag)
        if session.sftp is None:
            blocked = "传送网页客户端需要 SFTP，请先启用 SFTP 或在设备上手动安装 xpra-html5。"
    elif report["state"] == "missing" and not package:
        blocked = (report.get("instructions") or ["请检查软件源、依赖与管理员权限。"])[0]
    elif report["state"] == "ready" and not report.get("xvfb", True):
        blocked = "自动部署需要 Xvfb，请手动安装后重新检测。"
    plan = {
        "packages": package.get("packages", []), "command": package.get("command", ""),
        "asset": asset, "blocked": blocked, "service": service,
        "adminRequired": package.get("adminRequired", report["uid"] != "0"),
    }
    basis = {key: report.get(key) for key in ("arch", "distro", "release", "manager", "uid",
             "state", "version", "desktop", "listener", "htmlRoot", "unavailable", "epel")}
    plan["id"] = _sign(session, "deploy", basis, package.get("id"), plan)
    if blocked and not package:
        source = _source(report)
        if source:
            source["id"] = _sign(session, "source", basis, source)
            plan["source"] = source
    report["deploy"] = plan
    if show_job and session.xpra_job:
        job = session.xpra_job.snapshot()
        job.pop("report", None)
        plan["job"] = job
    return report


def _probe(session, show_job=False):
    return describe(session, xpra_support.check_xpra(session), show_job=show_job)


class _Job:
    def __init__(self, *, agent=False):
        self.agent = agent
        self._lock = threading.Lock()
        self.id = secrets.token_hex(16)
        self._status = "running"
        self._progress = 0
        self._logs = []
        self._error = ""
        self._report = None

    def log(self, line, progress=None):
        with self._lock:
            if progress is not None:
                self._progress = max(self._progress, progress)
            line = str(line)[:220]
            if not self._logs or self._logs[-1][9:] != line:
                self._logs.append(time.strftime("%H:%M:%S ") + line)
                del self._logs[:-160]

    def finish(self, report, error):
        with self._lock:
            self._report = report
            self._error = error
            self._status = "failed" if error else "succeeded"
            if not error:
                self._progress = 100

    def snapshot(self):
        with self._lock:
            return dict(id=self.id, agent=self.agent, status=self._status, progress=self._progress,
                        logs=self._logs[:], error=self._error, report=self._report)


def _package_line(job, names, line):
    # Only emit recognized stages, counts and names from the approved list.
    # Repository logs can include userinfo, signed URLs and environment values.
    stages = (
        (r"download|retrieving|^get:|fetching", "正在下载", 29),
        (r"transaction check|checking keys|checking for file conflicts|verifying", "正在校验", 35),
        (r"unpacking|installing|upgrading|running transaction", "正在安装", 40),
        (r"setting up|running scriptlet|post-transaction", "正在配置", 46),
    )
    for pattern, label, value in stages:
        if re.search(pattern, line, re.I):
            package = next((p for p in sorted(names, key=len, reverse=True) if p in line), "")
            count = re.search(r"\b(\d{1,5})\s*/\s*(\d{1,5})\b", line)
            suffix = (" " + count[1] + "/" + count[2]) if count else ""
            job.log(label + " " + (package or "软件包") + suffix, value)
            return


class PackageError(RuntimeError):
    """Carry only a reduced diagnostic, never raw stderr or repository URLs."""
    def __init__(self, result):
        from xpra_solver import parse_failure
        self.diagnosis = parse_failure(result)
        super().__init__("软件包操作失败。" + (self.diagnosis["hint"] or xpra_support._failure(result)))


def _packages(session, job, plan):
    cmd = plan["command"]
    if not cmd:
        return
    job.log(cmd, 23)
    command = ("export LC_ALL=C DEBIAN_FRONTEND=noninteractive; "
               "{ " + cmd + "; } </dev/null 2>&1")
    def on_line(line):
        _package_line(job, plan.get("packages", []), line)
    if plan["adminRequired"]:
        result = session.admin_exec(command, "/", 900, use_lease_secret=True, _on_line=on_line)
    else:
        result = session.exec(command, "/", 900, _on_line=on_line)
    if result.get("exit_code") != 0:
        raise PackageError(result)
    job.log("软件包管理器执行成功。", 48)


def _validate(session, args, report):
    deploy = report.get("deploy") or {}
    opts = args["options"]
    source = opts.get("source", False)
    plan = deploy.get("source") if source else deploy
    if not plan or not session.connected or not hmac.compare_digest(plan["id"], args["plan_id"]):
        raise ValueError("设备、软件源或部署方案已变化，请重新检测并确认。")
    if source:
        requires_admin = plan["adminRequired"]
    else:
        service = plan["service"]
        if plan["blocked"]:
            raise ValueError("当前设备尚不能自动部署，请查看检测详情。")
        if report["state"] == "missing" and not opts["install"]:
            raise ValueError("请先安装缺少的依赖。")
        if opts["install"] and not (plan["command"] or plan["asset"]):
            raise ValueError("没有需要安装的依赖。")
        if opts["install"] and plan["asset"] and args.get("asset_approved") is not True:
            raise ValueError("请确认单独下载已校验的 Xpra 网页客户端。")
        service_change = any(opts[k] for k in ("configure", "start", "autostart"))
        if service_change and not service["supported"]:
            raise ValueError("此设备无法自动配置服务，请查看检测详情。")
        if (opts["start"] or opts["autostart"]) and not (opts["configure"] or service["configured"]):
            raise ValueError("请先配置桌面服务。")
        requires_admin = (opts["install"] and plan["adminRequired"]) or (service_change and service["adminRequired"])
    if requires_admin and not session.status().get("admin_active"):
        raise ValueError("需要当前设备的管理员授权。")
    return plan


def _execute(session, args, job):
    job.log("复查当前设备、软件源和服务状态。", 5)
    report = _probe(session)
    plan = _validate(session, args, report)
    opts = args["options"]
    if opts.get("source"):
        job.log(plan["description"], 12)
        _packages(session, job, plan)
        job.log("已执行软件源操作，重新查询可用软件包。", 93)
        return _probe(session)
    if opts["install"]:
        if plan["asset"]:
            tag = xpra_assets.release(report["version"])
            job.log("正在本机下载并校验官方网页客户端 " + tag, 14)
            archive = xpra_assets.download(tag)
            job.log("客户端校验通过。", 20)
        _packages(session, job, plan)
        if plan["asset"]:
            job.log("通过 SFTP 传送网页客户端并在设备上复核 SHA-256。", 52)
            xpra_assets.install(session, tag, archive, plan["adminRequired"])
        job.log("复查已安装的桌面依赖。", 59)
        fresh = xpra_support.check_xpra(session)
        if fresh["state"] != "ready":
            raise RuntimeError("部分依赖仍未就绪，已停止后续配置。请查看重新检测结果。")
        if plan["asset"] and xpra_assets.release(fresh["version"]) != tag:
            raise RuntimeError("Xpra 版本已变化，请重新核对网页客户端版本。")
    if opts["configure"] or opts["start"] or opts["autostart"]:
        job.log("检查独立桌面服务。", 66)
        xpra_service.deploy_service(session, configure=opts["configure"], start=opts["start"],
                                    autostart=opts["autostart"], log=job.log)
    job.log("复核桌面服务和依赖。", 94)
    final = _probe(session)
    status = final.get("deploy", {}).get("service", {})
    if final["state"] != "ready" or any(opts[k] and not status.get(field)
            for k, field in (("configure", "configured"), ("start", "active"), ("autostart", "enabled"))):
        raise RuntimeError("未验证到预期的服务状态。请查看检测详情，已完成的步骤会保留。")
    return final


def _run(session, args, job, audit):
    import xpra_agent
    error, report = "", None
    try:
        try:
            if job.agent:
                report = xpra_agent.execute(session, args, job)
            else:
                report = xpra_agent.annotate(session, _execute(session, args, job))
            job.log("复查完成。" if not args["options"].get("source") else "索引已刷新，请查看新的部署方案。")
        except Exception as exc:
            # Only curated messages leave this process. Never include arbitrary
            # SSH exceptions, URLs, credentials, stderr or server banners.
            hint = str(exc)
            if isinstance(exc, (RuntimeError, ValueError, TimeoutError)) and re.match(r"^[\u4e00-\u9fff]", hint) and not re.search(
                    r"://|[=\r\n@]|password|token|secret", hint, re.I):
                error = hint[:240]
            else:
                error = "部署中断或等待超时，请检查连接、管理员权限和软件源后重新检测。"
            job.log(error)
            if session.connected and (not job.agent or session.kind == "ssh"):
                try:
                    report = xpra_agent.annotate(session, _probe(session))
                except Exception:
                    pass
            elif job.agent:
                report = xpra_agent.annotate(session, {"state": "unknown", "summary": error})
        job.finish(report, error)
        audit.record("remote_xpra_agent" if job.agent else "remote_xpra_deploy", session.device.id,
                     {"options": args["options"], "job_id": job.id, "ok": not error}, ok=not error)
    finally:
        session.xpra_install_lock.release()


def start(session, args, audit):
    if session.kind != "ssh" or not session.connected or args.get("approved") is not True:
        raise ValueError("请通过已连接的 SSH 面板确认操作。")
    opts = args.get("options")
    if not isinstance(opts, dict) or not (set(opts) == _STEPS or set(opts) == {"source"}) or not all(
            type(v) is bool for v in opts.values()) or not any(opts.values()):
        raise ValueError("请确认有效的部署选项。")
    if not isinstance(args.get("plan_id"), str) or not re.fullmatch("[0-9a-f]{64}", args["plan_id"]):
        raise ValueError("请重新检测并确认部署方案。")
    params = {"options": dict(opts), "plan_id": args["plan_id"], "asset_approved": args.get("asset_approved")}
    return submit(session, params, audit)


def submit(session, params, audit, *, agent=False):
    if not session.xpra_install_lock.acquire(blocking=False):
        raise ValueError("此设备正在部署，请等待完成。")
    job = _Job(agent=agent)
    session.xpra_job = job
    try:
        threading.Thread(target=_run, args=(session, params, job, audit), daemon=True,
                         name="rda-xpra-deploy").start()
    except BaseException:
        session.xpra_job = None
        session.xpra_install_lock.release()
        raise
    return {"job": job.snapshot()}


def progress(session, job_id):
    job = session.xpra_job
    if not job or job.id != job_id or not session.connected:
        raise ValueError("未找到当前设备的部署任务，请重新检测。")
    return {"job": job.snapshot()}
