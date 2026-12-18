"""Codex-guided Xpra deployment on one already authenticated connection."""
from __future__ import annotations

import xpra_assets
import xpra_deploy
import xpra_planner
import xpra_service
import xpra_solver
import xpra_support

_ROUTES = {"ssh": "SSH", "adb": "USB ADB", "serial": "UART"}
_OPTIONS = {"allow_repo", "allow_assets", "autostart"}


def annotate(session, report, service=None):
    reason = ""
    if session.kind not in _ROUTES:
        reason = "此连接没有支持的 Linux 命令行。"
    elif report.get("native"):
        if report["native"]["action"] and not xpra_planner.executable():
            reason = "本机未找到 Codex CLI，请安装并登录后重试。"
        report["agent"] = {"supported": bool(report["native"]["action"]) and not reason, "reason":reason}
        return report
    elif report.get("system") not in (None, "", "Linux"):
        reason = "Agent 部署需要 Linux 命令行，普通 Android 和烧录模式不支持。"
    elif session.kind != "ssh" and report.get("uid") not in (None, "", "0"):
        reason = "请先在当前设备上进入有 root 权限的 Linux 命令行，或改用可授权的 SSH 会话。"
    elif getattr(session, "xpra_console_uncertain", False):
        reason = "上次串口操作未收到完整回执，请核实系统状态后重新连接。"
    elif not xpra_planner.executable():
        reason = "本机未找到 Codex CLI，请安装并登录后重试。"
    report["agent"] = {"supported": not reason, "reason": reason}
    if service:
        report["agent"]["service"] = service
    return report


def cached(session, confirm_serial):
    """A refresh during a deployment must not inject a second UART probe."""
    if not session.xpra_job or not session.xpra_job.agent:
        return None
    snapshot = session.xpra_job.snapshot()
    if snapshot["status"] != "running" and (session.kind != "serial" or confirm_serial):
        return None
    report = dict(snapshot.pop("report", None) or {"state": "unknown", "summary": "正在读取 Agent 部署进度。"})
    report["deploy"] = {**(report.get("deploy") or {}), "job": snapshot}
    return annotate(session, report, report.get("agent", {}).get("service"))


def start(session, args, audit):
    if not session.connected or session.kind not in _ROUTES or args.get("approved") is not True:
        raise ValueError("请在当前设备的已连接终端中确认 Agent 部署。")
    if session.kind == "serial" and args.get("confirm_serial") is not True:
        raise ValueError("请先确认串口已登录 Linux 并停在空闲的 root 提示符。")
    options = args.get("options")
    if not isinstance(options, dict) or set(options) != _OPTIONS or not all(type(x) is bool for x in options.values()):
        raise ValueError("请核实 Agent 部署范围。")
    info = annotate(session, {})["agent"]
    if not info["supported"]:
        raise ValueError(info["reason"])
    params = {"options": dict(options), "confirm_serial": args.get("confirm_serial") is True,
              "route": session.kind, "device_id": session.device.id, "session_id": session.id}
    if "native_action" in args:
        if session.kind != "ssh" or args["native_action"] not in ("enable_rdp","install_win_shadow","install_mac_shadow") or any(options.values()):
            raise ValueError("请重新确认原生桌面部署范围。")
        params["native_action"] = args["native_action"]
    return xpra_deploy.submit(session, params, audit, agent=True)


def _guard(session, args):
    if not (session.connected and session.kind == args["route"] and session.id == args["session_id"]
            and session.device.id == args["device_id"]):
        raise RuntimeError("原设备已断开或会话已更换。未切换到其他设备。")


def _inspect(session):
    report = xpra_support.check_xpra(session, admin_cache=True)
    if report.get("system") != "Linux" or report.get("state") not in ("ready", "missing"):
        raise RuntimeError("无法确认已登录 Linux。请检查终端、连接和设备操作系统。")
    if report.get("uid") != "0" and not session.status().get("admin_active"):
        raise RuntimeError("当前会话缺少管理员权限，请在面板授权后重试。")
    service = xpra_service.service_status(session)
    if not service["supported"]:
        raise RuntimeError(service["reason"] or "此主机不支持自动配置桌面服务。")
    return report, service


def _ready(service, options):
    return service["configured"] and service["active"] and (not options["autostart"] or service["enabled"])


def _actions(report, service, diagnosis, options, tried):
    choices = []
    can_refresh = options["allow_repo"] and "refresh" not in tried and report["manager"] in xpra_deploy._REFRESH
    if report["state"] == "ready":
        return ["verify" if _ready(service, options) else "deploy"]
    if report.get("assetInstall") and not options["allow_assets"]:
        raise RuntimeError("缺少网页客户端。请同意校验并安装官方 HTML5 客户端后重试。")
    if not (report.get("install") or report.get("assetInstall")):
        if can_refresh:
            choices.append("refresh")
        return choices
    repo = diagnosis.get("temporary_repo")
    if diagnosis.get("state") == "missing":
        if repo in ("powertools", "crb") and options["allow_repo"]:
            choices.append("temporary_" + repo)
        elif not repo and can_refresh:
            choices.append("refresh")
    elif not tried or tried[-1] == "refresh":
        choices.append("deploy")
    elif can_refresh:
        choices.append("refresh")
    return choices


def _reason(report, diagnosis, failure):
    if diagnosis.get("hint"):
        return "依赖预检未通过。" + diagnosis["hint"]
    if failure:
        return str(failure)
    if report.get("unavailable"):
        return "现有软件源无法提供 " + "、".join(report["unavailable"]) + "，请检查软件源、架构或索引更新授权。"
    return "没有满足当前授权范围的部署方案，请检查系统和管理员权限。"


def _deploy_packages(session, job, report, action):
    plan = dict(report.get("assetInstall") or report.get("install") or {})
    if not plan:
        raise RuntimeError("未找到经过核实的软件包方案。")
    if action.startswith("temporary_"):
        repo = action[len("temporary_"):]
        plan["command"] = xpra_solver.with_repo(plan["command"], repo)
        job.log("Agent 选择仅本次临时使用 " + repo + "，保持软件包签名校验。", 21)
    tag, archive = None, None
    if report.get("assetInstall"):
        tag = xpra_assets.release(report["version"])
        if session.sftp is not None:
            job.log("在本机下载并校验官方 HTML5 客户端。", 22)
            archive = xpra_assets.download(tag)
        elif getattr(session, "transport_kind", "ssh") == "ssh":
            raise RuntimeError("SSH 未提供 SFTP，无法传送网页客户端。请检查 SFTP 配置。")
    xpra_deploy._packages(session, job, plan)
    if tag:
        fresh = xpra_support.check_xpra(session)
        if not fresh.get("version") or xpra_assets.release(fresh["version"]) != tag:
            raise RuntimeError("无法确认已安装 Xpra 的客户端兼容版本，请重新检测。")
        if not fresh.get("htmlRoot"):
            if archive is not None:
                job.log("通过当前 SFTP 会话传送 HTML5 并再次校验。", 56)
                xpra_assets.install(session, tag, archive, plan["adminRequired"])
            else:
                job.log("通过原连接让设备下载并校验官方 HTML5 客户端。", 56)
                xpra_assets.install_on_device(session, tag)


def _final(original, session, options):
    report, service = _inspect(session)
    if report["state"] != "ready" or not _ready(service, options):
        raise RuntimeError("未通过服务和依赖复检，请检查启动日志。")
    if original.kind == "ssh":
        return annotate(original, xpra_deploy.describe(original, report, show_job=False), service)
    # No SSH tunnel or SSH-only plan is offered for a USB/UART handle.
    report.pop("install", None)
    report.pop("assetInstall", None)
    report["summary"] = "桌面服务已启动。请通过该设备的 SSH 隧道查看桌面。"
    return annotate(original, report, service)


def execute(original, args, job):
    from xpra_transport import wrap_session, console_guard

    _guard(original, args)
    if args.get("native_action"):
        import desktop_protocols
        return desktop_protocols.deploy(original, args, job)
    job.log("已锁定当前设备和 " + _ROUTES[original.kind] + " 连接，检测 Linux 和管理员权限。", 4)
    session = wrap_session(original, confirm_serial=args["confirm_serial"])
    with console_guard(session):
        if original.kind != "ssh":
            session.preflight()
        return _loop(original, session, args, job)


def _loop(original, session, args, job):
    options = args["options"]
    tried, failure = [], None
    while len(tried) < 4:
        _guard(original, args)
        report, service = _inspect(session)
        package = report.get("install") or report.get("assetInstall") or {}
        job.log("检查软件包索引和依赖链。", 9)
        diag = xpra_solver.preflight(session, report, package.get("command", ""))
        if failure and failure.diagnosis.get("state") == "missing" and diag.get("state") != "missing":
            diag = failure.diagnosis
        if diag.get("hint"):
            job.log(diag["hint"])
        actions = _actions(report, service, diag, options, tried)
        # Never replay an unsuccessful transaction. One reviewed refresh can
        # produce a new plan. Commands and repositories are never model output.
        actions = [a for a in actions if a not in tried or (tried[-1:] == ["refresh"] and tried.count(a) == 1)]
        if not actions:
            raise RuntimeError(_reason(report, diag, failure))
        facts = xpra_planner.facts(original.kind, report, service, diag, tried,
                                    "dependency" if failure else "none")
        job.log("本机 Codex 正在分析脱敏诊断并选择部署步骤。", 14)
        action = xpra_planner.decide(facts, actions)
        _guard(original, args)
        if action == "stop" or action not in actions:
            raise RuntimeError("Agent 已停止。" + _reason(report, diag, failure))
        # The user may have changed the machine while Codex was deciding.
        new_report, new_service = _inspect(session)
        new_package = new_report.get("install") or new_report.get("assetInstall") or {}
        if (new_service != service or package.get("id") != new_package.get("id") or
                any(report.get(k) != new_report.get(k) for k in
                    ("arch", "uid", "distro", "manager", "release", "state", "version", "unavailable"))):
            raise RuntimeError("决策期间设备状态已变化，请重新检测并确认。")
        tried.append(action)
        if action == "refresh":
            job.log("Agent 选择刷新已启用的软件源索引，不新增或永久启用软件源。", 18)
            xpra_deploy._packages(session, job, {"command": xpra_deploy._REFRESH[report["manager"]],
                                                "adminRequired": report["uid"] != "0"})
            failure = None
            continue
        if action != "verify" and report["state"] == "missing":
            if action.startswith("temporary_"):
                confirmed = xpra_solver.preflight(session, new_report, new_package["command"])
                if "temporary_" + confirmed.get("temporary_repo", "") != action:
                    raise RuntimeError("临时软件源校验结果已变化，已停止。")
            try:
                _deploy_packages(session, job, report, action)
            except xpra_deploy.PackageError as exc:
                job.log(str(exc))
                if (action.startswith("temporary_") or not options["allow_repo"] or "refresh" in tried
                        or exc.diagnosis.get("state") != "missing"):
                    raise
                failure = exc
                continue
            report = xpra_support.check_xpra(session)
            if report["state"] != "ready":
                raise RuntimeError("安装后仍有组件缺失，未启动桌面，请重新检测。")
        _guard(original, args)
        if action != "verify" and not _ready(service, options):
            job.log("Agent 正在配置和验证仅本机回环可访问的桌面服务。", 70)
            xpra_service.deploy_service(session, configure=not service["configured"], start=True,
                                        autostart=options["autostart"] and not service["enabled"], log=job.log)
        else:
            xpra_service._call(session, "verify")
        job.log("复核桌面依赖和服务状态。", 94)
        return _final(original, session, options)
    raise RuntimeError("Agent 达到本次部署的重试上限，请复查软件源。")
