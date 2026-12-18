import { $, state } from "./state.js";
import { call } from "./api/client.js";
import { askConfirm } from "./dialogs.js";
import { rememberDesktopLogin } from "./xpra-credentials.js";

const steps = {
  install: "安装缺失依赖",
  configure: "配置桌面服务",
  start: "启动桌面",
  autostart: "开机自启",
};
const keys = Object.keys(steps);
const input = key => $("xpra-option-" + key);
const credentials = check => ({
  session_id:check.session_id, device_id:check.device_id, panel_token:check.panel_token,
});
const valid = check => state.workspaces.get(check.device_id) === check.workspace &&
  check.workspace.session?.session_id === check.session_id && check.workspace.session.connected &&
  check.workspace.shellToken === check.panel_token;
const deploying = job => job?.status === "running";
export const routeLabel = kind => ({ssh:"SSH", adb:"USB ADB", serial:"UART"})[kind];
const permissionFields = {allow_assets:"assets", allow_repo:"repo", autostart:"autostart"};
const permissionInput = key => $("xpra-agent-" + permissionFields[key]);
const nativeSteps = {
  enable_rdp:"启用 Windows 远程桌面并启动 TermService，保留 NLA，不修改防火墙。此更改会持续生效，现有防火墙规则可能允许网络访问。",
  install_win_shadow:"使用 WinGet 安装 xpra-org.xpra。不会自动接受许可或更改系统访问权限。",
  install_mac_shadow:"下载 Xpra 6.5.3 官方磁盘镜像，验证 SHA-256、签名和系统安全评估后安装至 /Applications。录屏和辅助功能需在 Mac 上授权。",
};

function canUseAgent(check) {
  const {kind, busy, result, needsCheck} = check;
  if (busy || needsCheck || !routeLabel(kind)) return false;
  if (!result) return kind === "serial"; // No unsolicited probe on an unverified console.
  const service = result.deploy?.service || result.agent?.service;
  return result.agent?.supported === true && !(service?.active && service.configured);
}

function showAgent(check, managed) {
  const agent = check.result?.agent;
  const enabled = canUseAgent(check);
  $("xpra-agent").hidden = !enabled;
  $("xpra-agent-settings").hidden = !!check.busy || managed || !enabled && !agent?.reason;
  if ($("xpra-agent-settings").hidden) return;
  $("xpra-agent-title").textContent = enabled ? "Agent 部署 · " + routeLabel(check.kind) : "Agent 部署不可用";
  $("xpra-agent-description").textContent = enabled ?
    "由本机 Codex CLI 联网诊断依赖、安装并启动 Xpra。仅操作当前连接。" +
    (check.kind === "ssh" ? "" : "需要 Linux root 命令行。查看桌面仍需 SSH。") : agent.reason;
  $("xpra-agent-permissions").hidden = !enabled;
  if (!enabled) return;
  if (check.result?.native) {
    $("xpra-agent-permissions").hidden = true;
    $("xpra-agent-description").textContent = nativeSteps[check.result.native.action];
    return;
  }
  check.agentOptions ||= {allow_assets:true, allow_repo:true, autostart:false};
  for (const key in permissionFields) permissionInput(key).checked = check.agentOptions[key];
}

function agentSummary(check, options, admin) {
  if (check.result?.native) return "仅操作「" + state.active.name + "」的当前 SSH 会话。\n\n" +
    nativeSteps[check.result.native.action] + "\n\n本机 Codex CLI 将联网核对系统、协议和动作，不发送地址或密码。";
  const {name, host, serial_port, adb_serial} = state.active;
  const target = {ssh:host, serial:serial_port, adb:adb_serial}[check.kind];
  return [
    ["仅操作「" + (name || check.device_id) + "」", routeLabel(check.kind), target].filter(Boolean).join(" · "),
    check.kind === "serial" ? "确认当前是空闲的 Linux root 提示符。Agent 将独占 UART。若正在登录、引导或烧录，请取消。" :
      check.kind === "adb" ? "需要已授权的 Linux root ADB 命令行。Android 不支持独立桌面。" :
      admin ? "需要当前 SSH 会话的管理员权限。" : "",
    "本机 Codex CLI 需联网并使用已登录账号。仅向模型发送脱敏的系统和软件包诊断，不发送设备地址、密码或原始终端输出。",
    "允许安装依赖、配置并启动 rda-xpra.service。" +
      (options.allow_repo ? "允许刷新软件包索引，临时启用 Rocky / AlmaLinux 已配置的签名源 PowerTools 或 CRB。" : "") +
      "不永久修改软件源。" + (options.allow_assets ? "允许下载官方网页客户端并校验 SHA-256。" : ""),
    (options.autostart ? "启用开机自启。" : "不更改开机自启设置。") +
      "仅监听 127.0.0.1:14500，需通过 SSH 隧道访问。服务停止时会清空临时主目录 /run/rda-xpra。",
  ].filter(Boolean).join("\n\n");
}

// Device/session details, raw log lines and arbitrary host output must not be
// copied into chat, even when the operator asks for troubleshooting help.
function diagnosis(result, job) {
  const hints = [];
  if (["apt", "apt-get", "dnf", "yum", "zypper", "pacman"].includes(result.manager)) hints.push(result.manager);
  if (["x86_64", "aarch64", "arm64", "amd64", "armv7l", "i686"].includes(result.arch)) hints.push(result.arch);
  const labels = ["Xpra", "X11 桌面服务", "HTML5 客户端", "虚拟显示", "显示授权", "桌面环境", "TCP 14500"];
  for (const item of result.checks || []) {
    if (item.status === "missing" && labels.includes(item.label)) hints.push("缺少 " + item.label);
  }
  if (job?.status === "failed") hints.push("部署失败");
  if (result.deploy?.blocked) hints.push("软件包安装受限");
  if (result.deploy?.service?.supported === false) hints.push("无法自动配置桌面服务");
  return "请帮我排查 Xpra 远程桌面问题。" + (hints.length ? "检测结果为 " + hints.join("、") + "。" : "") +
    "请先确认是哪台设备，再用只读检查定位原因，修改软件源、安装或改动服务前给我看方案。";
}

function setupOptions(check, plan) {
  const service = plan.service || {};
  const install = !!(plan.command || plan.asset || plan.packages?.length);
  if (!check.choices) check.choices = {
    install:install && !plan.blocked, configure:!service.configured, start:!service.active,
    autostart:false, asset:false,
  };
  const choices = check.choices;
  const canInstall = install && !plan.blocked;
  const canConfigure = !!service.supported && !service.configured && !plan.blocked &&
    (!install || choices.install);
  const canManage = !!service.supported && !plan.blocked && (!install || choices.install) &&
    (service.configured || canConfigure && choices.configure);
  const available = {
    install:canInstall, configure:canConfigure,
    start:canManage && !service.active, autostart:canManage && !service.enabled,
  };
  const complete = {
    install:!install && !plan.blocked && check.result.state === "ready",
    configure:service.configured, start:service.active, autostart:service.enabled,
  };
  check.options = {};
  for (const key of keys) {
    const control = input(key);
    control.disabled = !available[key];
    control.checked = check.options[key] = !!(available[key] && choices[key]);
    control.parentElement.querySelector("small").textContent = complete[key] ? "已完成" : "";
  }
  const asset = !!plan.asset && check.options.install;
  $("xpra-asset").hidden = !asset;
  $("xpra-asset-text").textContent = asset ? "同意下载官方网页客户端，校验 SHA-256 后安装到 /usr/local/share/rda-xpra/www。\n" + plan.asset : "";
  input("asset").checked = asset && !!choices.asset;
  const submit = $("xpra-deploy");
  submit.hidden = !Object.values(available).some(Boolean);
  submit.disabled = !plan.id || !Object.values(check.options).some(Boolean) || asset && !choices.asset;
  $("xpra-plan").hidden = submit.hidden;
  $("xpra-plan-description").textContent = !service.supported ? "仅安装依赖，桌面服务需手动配置。" :
    service.configured ? "使用现有服务。未勾选的项目保持不变。" :
    "仅通过 SSH 隧道访问。临时主目录 /run/rda-xpra 中的文件会在服务停止时删除，请将工作文件保存到持久目录。";
  $("xpra-plan-command").hidden = !check.options.install || !plan.command;
  $("xpra-plan-command").textContent = plan.command || "";
}

function updateJob(job) {
  $("xpra-job").hidden = !job;
  if (!job) return;
  const progress = Math.max(0, Math.min(100, Math.round(Number(job.progress) || 0)));
  $("xpra-progress").value = progress;
  $("xpra-progress-text").textContent = (job.agent ? "Agent · " : "") +
    (deploying(job) ? "执行中" : job.status === "succeeded" ? "执行完成" : "执行失败") + " · " + progress + "%";
  const log = $("xpra-log");
  const bottom = log.hidden || log.scrollTop + log.clientHeight >= log.scrollHeight - 14;
  const lines = Array.isArray(job.logs) ? job.logs.slice(-250).join("\n") : "";
  log.hidden = !lines;
  if (log.textContent !== lines) {
    log.textContent = lines;
    if (bottom) log.scrollTop = log.scrollHeight;
  }
  $("xpra-job-error").textContent = job.error || "";
}

export function awaitDeployment(check, job, draw) {
  // A deployment keeps running on its original workspace when the user changes
  // tabs. Only status reads may be retried; never resubmit the deployment.
  check.job = job;
  check.busy = "deploying";
  draw(check);
  return followJob(check, job, draw);
}

async function followJob(check, job, draw) {
  try {
    while (deploying(job)) {
      await new Promise(done => setTimeout(done, 800));
      if (!valid(check)) return;
      const result = await call("remote_xpra_progress", { ...credentials(check), job_id:job.id });
      if (!result?.job?.id || result.job.id !== job.id) throw new Error("未收到本次部署的进度。");
      check.job = job = result.job;
      if (deploying(job)) draw(check);
    }
    if (!["succeeded", "failed"].includes(job.status)) throw new Error("未收到最终部署结果。");
    if (job.report?.state) {
      check.result = job.report;
      check.choices = null;
    } else {
      check.needsCheck = true;
      check.feedback = "请点「重新检测」确认当前设备状态。";
    }
  } catch (error) {
    check.needsCheck = true;
    check.feedback = "部署可能仍在进行。请点「重新检测」查看进度。" + (error.message || error);
  } finally {
    check.busy = "";
    draw(check);
  }
}

export function showDeployment(check) {
  const { result, job, busy } = check;
  const plan = check.kind === "ssh" ? result?.deploy : null;
  const service = plan?.service || result?.agent?.service || {};
  const managed = !!(service.configured && service.active);
  const actionable = !!plan && !busy && !check.needsCheck;
  $("xpra-tunnel").hidden = !actionable || !managed;
  $("xpra-stop").hidden = !actionable || !managed;
  const native = result?.native;
  $("xpra-native").hidden = !native || !!busy || check.needsCheck || !(native.opened || native.ready && native.local);
  $("xpra-native").textContent = native?.opened ? "断开 RDP 隧道" : native?.protocol === "rdp" ? "打开 RDP" : "打开 Shadow";
  $("xpra-source").hidden = !actionable || !plan.blocked || !plan.source?.id || !plan.source.command;
  $("xpra-local-source").textContent = $("xpra-source").hidden ? "" : plan.source.description;
  $("xpra-deploy").hidden = $("xpra-plan").hidden = true;
  $("xpra-service").textContent = busy ? "" : [
    plan?.blocked, service.reason,
    service.configured ? (service.active ? (check.kind === "ssh" ? "服务已启动，可通过 SSH 连接桌面。" :
      "服务已启动。请再通过 SSH 连接此设备，建立隧道后查看桌面。") : "桌面服务已配置，尚未启动。") : "",
    service.configured ? "主目录 /run/rda-xpra 是临时目录。服务停止时会删除其中的文件。" : "",
  ].filter(Boolean).join("\n");
  if (actionable) setupOptions(check, plan);
  showAgent(check, managed);
  updateJob(job);
  const help = !busy && result && (check.feedback || job?.status === "failed" || plan?.blocked ||
    service.supported === false || ["missing","unknown","unsupported"].includes(result.state));
  $("xpra-help").hidden = !help;
  $("xpra-help-text").value = help ? diagnosis(result, job) : "";
  if (!help || $("xpra-help").dataset.device !== check.device_id) {
    $("xpra-help").dataset.device = check.device_id;
    $("xpra-help-box").hidden = true;
    $("xpra-help-toggle").setAttribute("aria-expanded", "false");
  }
  $("xpra-deploy").classList.toggle("primary", !managed && !result?.agent);
  return managed;
}

function deploymentSummary(name, plan, options, admin) {
  const message = ["仅部署到「" + name + "」", keys.filter(k => options[k]).map(k => steps[k]).join("、")];
  if (options.install) message.push(plan.command, plan.asset);
  if (options.configure) message.push("写入 rda-xpra.service 配置。服务由 systemd 分配临时用户 rda-xpra，每次启动生成新的随机桌面密码。");
  if (options.configure || options.start) message.push("仅监听主机的 127.0.0.1:" + (plan.service?.port || 14500) +
    "，通过 SSH 隧道访问。服务停止时会删除临时主目录 /run/rda-xpra 中的文件。");
  if (options.autostart) message.push("开机后将自动启动该服务。");
  if (admin) message.push("需要当前 SSH 会话的管理员权限。");
  return message.filter(Boolean).join("\n\n");
}

export function initDeployment({ current, shown, draw, requestAdmin, openTunnel, withSerialConsole }) {
  const available = check => check && shown() === check && check === current() && valid(check);
  for (const key in permissionFields) {
    permissionInput(key).onchange = () => {
      const check = shown();
      if (available(check) && canUseAgent(check)) check.agentOptions[key] = permissionInput(key).checked;
    };
  }
  for (const key of [...keys, "asset"]) {
    input(key).onchange = () => {
      const check = shown();
      if (!available(check) || check.busy) return;
      check.choices[key] = input(key).checked;
      if (!check.choices.install) check.choices.asset = false;
      setupOptions(check, check.result.deploy);
    };
  }
  async function action(mode) {
    const source = mode === "source", tunnel = mode === "tunnel", agent = mode === "agent";
    const check = shown();
    if (!available(check) || check.busy || check.needsCheck) return;
    const report = check.result;
    const plan = report?.deploy;
    if (agent ? !canUseAgent(check) : !plan || check.kind !== "ssh") return;
    const { service = {}, id } = plan || {};
    const options = agent ? report?.native ? {allow_assets:false,allow_repo:false,autostart:false} :
      { ...check.agentOptions } : source ? { source:true } : check.options;
    const admin = agent ? check.kind === "ssh" && (service.adminRequired || report?.system === "Linux" && String(report?.uid) !== "0") :
      source ? plan.source?.adminRequired : !tunnel && options.install && plan.adminRequired ||
      (tunnel || options.configure || options.start || options.autostart) && service.adminRequired;
    const asset = !!(options?.install && plan?.asset);
    if (agent) {
      if (!await askConfirm(agentSummary(check, options, admin), "确认 Agent 一键部署")) return;
    } else if (source) {
      if (!plan.source?.id || !plan.source.command || !plan.blocked) return;
      const notice = ["仅修复「" + state.active.name + "」的软件源，完成后请确认检测结果再部署。", plan.source.description,
        plan.source.command, admin ? "需要当前 SSH 会话的管理员权限。" : ""].filter(Boolean).join("\n\n");
      if (!await askConfirm(notice, "确认修复软件源")) return;
    } else if (!tunnel) {
      if ($("xpra-deploy").disabled || $("xpra-deploy").hidden || !id || asset && !check.choices.asset) return;
      if (!await askConfirm(deploymentSummary(state.active.name, plan, options, admin), "确认部署远程桌面")) return;
    } else if (!service.configured || !service.active) return;
    if (!available(check) || check.busy || check.result !== report || check.needsCheck) return;
    check.feedback = "";
    let submitted = false;
    try {
      if (admin) {
        check.busy = "authorizing";
        draw(check);
        const expires = state.session.admin_expires_at;
        if (!state.session.admin_active || expires && expires * 1000 <= Date.now()) await requestAdmin();
        if (!available(check)) return;
        if (!state.session.admin_active) {
          check.feedback = "没有获得管理员权限，操作已取消。请检查当前账号的 sudo 权限后重试。";
          return;
        }
      }
      check.busy = tunnel ? "tunneling" : "deploying";
      check.job = null;
      draw(check);
      if (tunnel) {
        const result = await call("remote_xpra_tunnel", credentials(check));
        if (available(check)) openTunnel(check, rememberDesktopLogin(check, result));
      } else if (agent) {
        const serial = check.kind === "serial";
        const submit = async () => {
          if (!available(check)) return;
          submitted = true;
          const {job} = await call("remote_xpra_agent", {
            ...credentials(check), approved:true, options, ...(serial ? {confirm_serial:true} : {}),
            ...(report?.native ? {native_action:report.native.action} : {}),
          });
          if (!job?.id || !job.agent) throw new Error("未收到 Agent 部署任务编号。");
          await awaitDeployment(check, job, draw);
        };
        if (serial) await withSerialConsole(check, submit);
        else await submit();
      } else {
        const { job } = await call("remote_xpra_deploy", {
          ...credentials(check), plan_id:source ? plan.source.id : id, options, approved:true,
          ...(asset ? { asset_approved:true } : {}),
        });
        if (!job?.id) throw new Error("未收到部署任务编号。");
        await awaitDeployment(check, job, draw);
      }
    } catch (error) {
      check.needsCheck = !tunnel && (!agent || submitted);
      check.feedback = (tunnel ? "SSH 隧道连接失败。" : check.needsCheck ? "无法确认部署状态，请重新检测。" :
        "尚未提交部署。") + (error.message || error);
    } finally {
      check.busy = "";
      draw(check);
    }
  }
  $("xpra-native").onclick = async event => {
    const check = shown();
    const native = check?.result?.native;
    if (!event.isTrusted || !native || !available(check) || check.busy || check.needsCheck) return;
    const disconnect = !!native.opened;
    const message = disconnect ? "关闭本机 RDP 隧道，保留 SSH 和远端服务。" :
      native.protocol === "rdp" ? "通过当前 SSH 隧道打开本机 RDP 客户端。请核对远端证书，Windows 可能锁定本地桌面。" :
      "启动本机 Xpra，另行通过 SSH 验证并共享当前图形会话。关闭原生客户端即可结束共享。";
    if (!await askConfirm("「" + state.active.name + "」" + message, $("xpra-native").textContent)) return;
    if (!available(check) || check.busy || check.result?.native !== native) return;
    check.busy = "tunneling";
    draw(check);
    try {
      const result = await call("remote_xpra_native", {...credentials(check),approved:true,
        protocol:native.protocol,port:native.port,operation:disconnect ? "disconnect" : "connect"});
      if (result.opened !== !disconnect) throw new Error("未收到客户端启动或断开回执。");
      native.opened = !!result.tunnel;
      check.feedback = disconnect ? "RDP 隧道已断开，SSH 保持连接。" :
        "已请求启动本机客户端，请在客户端完成登录。Agent 跟随插件中的 SSH 标签，多选优先。";
    } catch (error) { check.feedback = error.message; }
    finally { check.busy = ""; draw(check); }
  };
  $("xpra-stop").onclick = async event => {
    const check = shown();
    const report = check?.result;
    const service = report?.deploy?.service;
    if (!event.isTrusted || !available(check) || check.busy || check.needsCheck || check.kind !== "ssh" ||
        !service?.configured || !service.active) return;
    if (!await askConfirm("停止「" + state.active.name + "」的桌面服务？所有连接到该桌面的用户都会断开，未保存的工作及临时目录 /run/rda-xpra 内的文件将丢失。请先保存文件。SSH 保持连接。" +
      (service.enabled ? "已开启自动启动，下次开机仍会启动。" : "不会改变开机自启设置。"), "确认停止桌面服务")) return;
    if (!available(check) || check.busy || check.result !== report) return;
    check.feedback = "";
    try {
      if (service.adminRequired && (!state.session.admin_active || state.session.admin_expires_at * 1000 <= Date.now())) {
        check.busy = "authorizing";
        draw(check);
        await requestAdmin();
        if (!available(check) || !state.session.admin_active) return;
      }
      check.busy = "stopping";
      draw(check);
      const result = await call("remote_xpra_stop", {...credentials(check), approved:true});
      if (!result?.stopped) throw new Error("未收到已停止的回执。");
      document.dispatchEvent(new CustomEvent("rda-desktop-stopped", {detail:check.device_id}));
      check.job = null;
      check.choices = null;
      check.stopped = true;
      check.result = null;
      check.feedback = "桌面服务已停止。SSH 连接和开机自启设置已保留。";
      if (valid(check)) check.result = await call("remote_xpra_check", credentials(check));
    } catch (error) {
      check.needsCheck = true;
      check.feedback = (check.result ? "未确认桌面已停止，请重新检测。" : "桌面已停止，重新检测失败。") + error.message;
    } finally {
      check.busy = "";
      draw(check);
    }
  };
  $("xpra-agent").onclick = event => { if (event.isTrusted) return action("agent"); };
  $("xpra-deploy").onclick = () => action("deploy");
  $("xpra-tunnel").onclick = () => action("tunnel");
  $("xpra-source").onclick = () => action("source");
  $("xpra-help-toggle").onclick = () => {
    const box = $("xpra-help-box");
    box.hidden = !box.hidden;
    $("xpra-help-toggle").setAttribute("aria-expanded", String(!box.hidden));
    $("xpra-copy-note").textContent = "";
    if (!box.hidden) box.scrollIntoView({ block:"nearest" });
  };
  $("xpra-copy").onclick = async () => {
    const text = $("xpra-help-text");
    try {
      await navigator.clipboard.writeText(text.value);
      $("xpra-copy-note").textContent = "已复制，请粘贴到 Codex 对话。";
    } catch {
      text.select();
      $("xpra-copy-note").textContent = "已选中文本，请手动复制到 Codex 对话。";
    }
  };
}
