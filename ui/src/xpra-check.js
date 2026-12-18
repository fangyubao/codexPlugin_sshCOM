import { $, state } from "./state.js";
import { call } from "./api/client.js";
import { askConfirm } from "./dialogs.js";
import { startPolling, stopPolling } from "./terminal/poll.js";
import { flushInteractiveWrites } from "./terminal/queue.js";
import { initDesktopLogin, refreshDesktopLogin } from "./xpra-credentials.js";
import { awaitDeployment, initDeployment, showDeployment, routeLabel } from "./xpra-deploy.js";

const labels = {
  idle: "待检测", checking: "检测中", authorizing: "待授权", installing: "安装中", ready: "依赖齐全",
  deploying: "部署中", tunneling:"连接中", stopping:"停止中",
  missing: "缺依赖", installed: "已安装", unknown: "待确认", unsupported: "不支持",
};
const checks = new WeakMap();
let dialog, shown, requestAdmin;

// A saved profile, a USB enumeration or a pending connection is not a shell.
// Cache by workspace and verify both the connection and its panel capability.
function current() {
  const { activeWorkspace: workspace, active, session, shellToken } = state;
  if (!workspace || !active || state.connecting || !shellToken || !session?.session_id ||
      session.connected !== true || session.device_id !== active.id || session.kind !== active.kind) return null;
  const check = checks.get(workspace);
  if (check && check.session_id === session.session_id && check.device_id === active.id &&
      check.kind === session.kind && check.panel_token === shellToken) return check;
  const next = { workspace, device_id: active.id, session_id: session.session_id,
    panel_token: shellToken, kind: session.kind, busy: "", result: null, feedback: "" };
  checks.set(workspace, next);
  return next;
}

function textNode(tag, value, className = "") {
  const el = document.createElement(tag);
  el.textContent = value;
  el.className = className;
  return el;
}

function renderDetails(check, phase, summary) {
  const { busy, result, kind, feedback } = check;
  const serial = kind === "serial";
  const plan = result?.install;
  $("xpra-check-title").textContent = "远程桌面 · " + ({rdp:"RDP",shadow:"Xpra Shadow"}[result?.protocol] || "Xpra");
  const distro = { rocky:"Rocky Linux", almalinux:"AlmaLinux", debian:"Debian", ubuntu:"Ubuntu",
    fedora:"Fedora", centos:"CentOS", arch:"Arch Linux", opensuse:"openSUSE" };
  const platform = [distro[result?.distro] || result?.distro, result?.release].filter(Boolean).join(" ") || result?.system;
  $("xpra-device").textContent = [state.active.name, routeLabel(kind), platform, result?.arch, result?.manager?.toUpperCase()].filter(Boolean).join(" · ");
  $("xpra-summary").textContent = summary;
  $("xpra-summary").dataset.state = phase;
  $("xpra-feedback").textContent = feedback;
  const body = $("xpra-details");
  body.replaceChildren();
  const managed = showDeployment(check);
  if (!busy && result) {
    const list = document.createElement("div");
    list.className = "xpra-checks";
    const status = { ok: "通过", missing: "缺失", unknown: "待确认", info: "提示" };
    for (const item of result.checks || []) {
      const row = textNode("div", "", "xpra-row");
      const badge = textNode("span", status[item.status] || "提示");
      badge.dataset.status = item.status;
      row.append(badge, textNode("strong", item.label), textNode("span", item.detail, "note"));
      list.append(row);
    }
    if (list.childElementCount) body.append(list);
    for (const line of result.details || []) body.append(textNode("p", line, "note"));
    if (plan && !result.deploy) {
      body.append(textNode("strong", plan.adminRequired ? "安装命令（需要管理员权限）" : "安装命令"),
        textNode("code", plan.command));
    }
    if (result.instructions?.length && !managed) {
      const manual = document.createElement("details");
      manual.open = !result.agent?.supported && (!result.deploy || !!result.deploy.blocked);
      manual.append(textNode("summary", result.deploy ? "手动部署说明" : "下一步"));
      for (const line of result.instructions.filter(line => line !== result.deploy?.blocked)) {
        const command = /^(xpra|apt-get|sudo)\s/.test(line);
        manual.append(command ? textNode("code", line) : textNode("p", line, "note"));
      }
      if (manual.childElementCount > 1) body.append(manual);
    }
  }
  $("xpra-check-close").disabled = serial && !!busy;
  $("xpra-recheck").textContent = check.resumeOnly ? "恢复进度" : serial && !result ? "检测串口设备" : "重新检测";
  $("xpra-recheck").disabled = !!busy;
  $("xpra-recheck").hidden = !["serial", "ssh", "adb"].includes(kind);
  $("xpra-install").hidden = kind !== "ssh" || !!busy || check.needsCheck || !!result?.deploy || !plan?.id || !plan.command;
  const advanced = $("xpra-local");
  advanced.hidden = ["xpra-install", "xpra-deploy", "xpra-source"].every(id => $(id).hidden);
  if (!advanced.hidden && advanced.dataset.session !== check.session_id) {
    advanced.dataset.session = check.session_id;
    advanced.open = !result?.agent;
  }
  // Custom installations can serve Xpra even when files aren't in standard paths.
  const manual = result?.system === "Linux" && ["missing", "unknown"].includes(phase);
  const viewer = $("xpra-open-viewer");
  viewer.hidden = result?.protocol === "rdp" || managed || !!busy || !manual && !["ready", "installed"].includes(phase);
  viewer.textContent = result?.protocol === "shadow" ? "已有 HTTPS 服务" : manual ? "手动连接" : "连接桌面";
  viewer.classList.toggle("primary", !manual && $("xpra-deploy").hidden && $("xpra-agent").hidden);
}

function draw(check) {
  if (check !== current()) return;
  const phase = check.busy || check.result?.state || "idle";
  const service = check.result?.deploy?.service || check.result?.agent?.service;
  const summary = check.busy === "checking" ? "正在检查系统和 Xpra 依赖…" :
    check.busy === "stopping" ? "正在停止当前设备的桌面服务，SSH 将保持连接…" :
    !check.busy && check.stopped && !service?.active ? "桌面服务已停止，SSH 仍然连接。" :
    check.busy === "authorizing" ? "等待当前 SSH 会话的管理员授权…" :
    check.busy === "deploying" ? check.kind === "serial" ? "部署中。UART 由 Agent 独占，请保持串口连接。" :
      "部署中。请保持 " + routeLabel(check.kind) + " 在线，关闭此窗口不会停止部署。" :
    check.busy === "tunneling" ? "正在通过 SSH 建立桌面隧道…" :
    check.busy === "installing" ? "正在安装依赖并复查。请保持设备在线，关闭窗口不会停止安装。" :
    service?.active && service.configured ? "Xpra 桌面正在运行" :
    check.result?.summary || "串口已打开。请先登录 Linux，确认命令行空闲后再检测或部署。";
  const button = $("xpra-check");
  button.dataset.state = phase;
  const label = !check.busy && service?.active && service.configured ? "运行中" :
    !check.busy && check.stopped && !service?.active ? "已停止" :
    phase === "ready" && check.result?.listener === "idle" ? "未监听" : labels[phase];
  $("xpra-label").textContent = label;
  button.classList.toggle("xpra-idle", label === "未监听");
  button.title = "远程桌面 · " + summary;
  button.setAttribute("aria-label", "远程桌面 · " + label);
  if (shown === check && dialog.open) renderDetails(check, phase, summary);
}

async function withSerialConsole(check, operation, statusOnly = false) {
  const ws = check.workspace;
  if (!statusOnly && (!await flushInteractiveWrites(ws, { drain: true }) || await ws.shellWriteQueue === false || check !== current() ||
      state.rawLine || ws.lineEdited || state.imeComposing || state.imePendingCommit)) {
    throw new Error("串口可能仍有未提交的输入。请先返回空白命令提示符，再重试。");
  }
  ws.xpraSerialSession = check.session_id;
  stopPolling(ws);
  let finished = false;
  try {
    await operation();
    finished = true;
  } finally {
    if (ws.session?.session_id === check.session_id && ws.shellToken === check.panel_token) {
      // On a progress interruption, only read a cached job before resuming
      // terminal I/O. A second panel can attach while the UART is still in use.
      check.resumeOnly = !!((statusOnly && !finished) || (check.needsCheck && check.job?.status === "running"));
      if (check.resumeOnly) check.feedback = "UART 任务状态待确认，终端已暂停读写。请点「恢复进度」查看任务。";
      ws.session.xpra_agent_busy = check.resumeOnly;
      if (state.session?.session_id === check.session_id) state.session.xpra_agent_busy = check.resumeOnly;
      ws.xpraSerialSession = null;
      if (!check.resumeOnly) startPolling(ws);
    }
  }
}

async function run(check, plan = null, statusOnly = false) {
  if (!check || check.busy || check !== current()) return;
  const { session_id, device_id, panel_token, kind } = check;
  const args = { session_id, device_id, panel_token };
  const title = state.active.name || device_id;
  check.feedback = "";
  if (plan) {
    if (kind !== "ssh" || !plan.id || !plan.command) return;
    const message = "仅在「" + title + "」上执行以下命令，可能下载并安装多个软件包。\n\n" + plan.command +
      (plan.adminRequired ? "\n\n将使用此 SSH 会话的管理员权限。" : "");
    if (!await askConfirm(message, "安装远程桌面依赖") || current() !== check || plan !== check.result?.install) return;
  } else if (kind === "serial" && !statusOnly) {
    if (!await askConfirm("请确认「" + title + "」已进入空闲的 Linux 命令行。检测将发送只读命令。若处于登录提示、引导或烧录模式，请取消。", "确认串口状态")) return;
  }
  if (current() !== check || check.busy) return;
  check.job = check.choices = null;
  check.needsCheck = false;
  check.busy = plan?.adminRequired ? "authorizing" : plan ? "installing" : "checking";
  draw(check);
  try {
    if (plan?.adminRequired) {
      if (kind !== "ssh") throw new Error("此连接无法申请管理员权限。");
      const expires = state.session.admin_expires_at;
      if (!state.session.admin_active || (expires && expires * 1000 <= Date.now())) await requestAdmin();
      if (current() !== check) return;
      if (!state.session.admin_active) {
        check.feedback = "未获得管理员权限，没有执行安装。可查看终端提示后重试。";
        return;
      }
      check.busy = "installing";
      draw(check);
    }
    async function inspect() {
      if (kind === "serial" && !statusOnly) args.confirm_serial = true;
      const result = plan ? await call("remote_xpra_install", { ...args, plan_id: plan.id, confirmed: true }) :
        await call("remote_xpra_check", args);
      if (!["ready", "installed", "missing", "unsupported", "unknown"].includes(result?.state) || !result.summary)
        throw new Error("未收到完整的远程桌面检测结果，请重新检测。");
      check.result = result;
      const job = result.deploy?.job;
      if (job?.id && job.status === "running") await awaitDeployment(check, job, draw);
      // Completed jobs are history, never a reason to overwrite a fresh check.
      else if (job?.id && ["failed", "succeeded"].includes(job.status)) check.job = job;
      if (plan && result.state !== "ready") check.feedback = "安装命令已完成，请根据复查结果继续配置。";
    }
    if (kind === "serial") await withSerialConsole(check, inspect, statusOnly);
    else await inspect();
  } catch (error) {
    check.result = { state: "unknown", summary: (plan ? "无法确认安装结果，请重新检测。" : "检测失败。") + (error.message || error) };
  } finally {
    check.busy = "";
    draw(check);
  }
}

export function renderXpraCheck() {
  if (!dialog) return;
  refreshDesktopLogin();
  updateShortcut();
  const check = current();
  $("xpra-check-slot").hidden = !check;
  if (shown !== check && dialog.open) dialog.close();
  if (!check) return;
  if (!check.busy && !check.resumeOnly && check.kind === "serial" && check.workspace.session?.xpra_agent_busy) {
    return void run(check, null, true);
  }
  if (!check.busy && !check.result && check.kind !== "serial") {
    if (["ssh", "adb"].includes(check.kind)) return void run(check);
    check.result = { state: "unsupported", summary: "此接口无法执行系统检测命令。请使用 SSH、已登录的 Linux 串口或 USB ADB。" };
  }
  draw(check);
}

// In the address picker, offer setup only for the selected device's live
// terminal. Opening setup over the picker preserves a custom URL on cancel.
function updateShortcut() {
  const shortcut = $("desktop-configure");
  const check = current();
  const chosen = $("desktop-device").value;
  shortcut.hidden = !$("desktop-address").open || check?.kind !== "ssh" ||
    (chosen ? chosen !== check.device_id : !!$("desktop-url").value) || $("desktop-view").open || !$("desktop-login-password").hidden;
  shortcut.textContent = !shortcut.hidden ? "检测与部署 · " + state.active.name : "";
}

export function initXpraCheck(openViewer, elevate) {
  requestAdmin = elevate;
  $("xpra-check-slot").innerHTML = `
    <button id="xpra-check" type="button" aria-haspopup="dialog" aria-controls="xpra-check-dialog">
      <i class="dot"></i>桌面<span id="xpra-label"></span>
    </button>`;
  dialog = document.createElement("dialog");
  dialog.id = "xpra-check-dialog";
  dialog.setAttribute("aria-labelledby", "xpra-check-title");
  dialog.innerHTML = `
    <div class="dialog-title">
      <div><h3 id="xpra-check-title">远程桌面 · Xpra</h3><p id="xpra-device" class="note"></p></div>
      <button id="xpra-check-close" class="icon-button" aria-label="关闭远程桌面检测">×</button>
    </div>
    <p id="xpra-summary" role="status"></p>
    <p id="xpra-feedback" role="alert"></p>
    <div id="xpra-job" hidden>
      <strong id="xpra-progress-text" role="status"></strong>
      <progress id="xpra-progress" max="100" aria-label="桌面部署进度"></progress>
      <pre id="xpra-log" tabindex="0" aria-label="桌面部署日志"></pre>
      <p id="xpra-job-error" role="alert"></p>
    </div>
    <p id="xpra-service" class="note"></p>
    <section id="xpra-agent-settings" aria-label="Agent 部署" hidden>
      <strong id="xpra-agent-title"></strong>
      <p id="xpra-agent-description" class="note"></p>
      <details id="xpra-agent-permissions">
        <summary>部署权限</summary>
        <label class="inline"><input type="checkbox" id="xpra-agent-assets">按需下载官方网页客户端并校验 SHA-256</label>
        <label class="inline"><input type="checkbox" id="xpra-agent-repo">按需刷新索引、临时启用 PowerTools / CRB</label>
        <label class="inline"><input type="checkbox" id="xpra-agent-autostart">开机自启</label>
      </details>
    </section>
    <details id="xpra-local" hidden>
      <summary>高级 · 本地部署选项</summary>
      <section id="xpra-plan" aria-label="部署选项" hidden>
        <strong>部署选项</strong>
        <div class="xpra-options">
          <label class="inline"><input type="checkbox" id="xpra-option-install">安装缺失依赖<small></small></label>
          <label class="inline"><input type="checkbox" id="xpra-option-configure">配置桌面服务<small></small></label>
          <label class="inline"><input type="checkbox" id="xpra-option-start">启动桌面<small></small></label>
          <label class="inline"><input type="checkbox" id="xpra-option-autostart">开机自启<small></small></label>
        </div>
        <label class="inline" id="xpra-asset" hidden>
          <input type="checkbox" id="xpra-option-asset">
          <span id="xpra-asset-text"></span>
        </label>
        <p id="xpra-plan-description" class="note"></p>
        <code id="xpra-plan-command" hidden></code>
      </section>
      <p id="xpra-local-source" class="note"></p>
      <div class="xpra-local-actions">
        <button id="xpra-install">安装依赖</button>
        <button id="xpra-source" hidden>修复软件源</button>
        <button id="xpra-deploy" hidden>本地部署</button>
      </div>
    </details>
    <div id="xpra-details"></div>
    <section id="xpra-help" hidden>
      <button id="xpra-help-toggle" aria-controls="xpra-help-box" aria-expanded="false">复制诊断给 Codex</button>
      <div id="xpra-help-box" hidden>
        <p class="note">将以下诊断复制到 Codex 对话。内容不含设备名、地址、密码或原始日志。</p>
        <textarea id="xpra-help-text" readonly aria-label="诊断文本"></textarea>
        <button id="xpra-copy">复制诊断</button>
        <p id="xpra-copy-note" role="status"></p>
      </div>
    </section>
    <div class="form-actions">
      <button id="xpra-recheck">重新检测</button>
      <button id="xpra-open-viewer" class="primary">连接桌面</button>
      <button id="xpra-agent" class="primary" hidden>Agent 一键部署</button>
      <button id="xpra-native" type="button" class="primary" hidden></button>
      <button id="xpra-stop" type="button" hidden>停止桌面服务</button>
      <button id="xpra-tunnel" class="primary" hidden>通过 SSH 连接桌面</button>
    </div>`;
  document.body.append(dialog);
  initDesktopLogin();
  initDeployment({
    current, shown:() => dialog.open && shown, draw, requestAdmin, withSerialConsole,
    openTunnel(check, url) {
      dialog.close();
      openViewer(state.active.host, check.device_id, url);
      refreshDesktopLogin();
      updateShortcut();
    },
  });
  $("xpra-check").onclick = () => {
    shown = current();
    if (!shown) return;
    dialog.showModal();
    draw(shown);
    dialog.scrollTop = 0;
  };
  dialog.oncancel = event => {
    if (shown?.kind === "serial" && shown.busy) event.preventDefault();
  };
  dialog.onclose = () => { if (!dialog.open) shown = null; };
  $("xpra-check-close").onclick = () => dialog.close();
  new MutationObserver(updateShortcut).observe($("desktop-address"), { attributes:true, attributeFilter:["open"] });
  $("desktop-form").addEventListener("input", updateShortcut);
  $("desktop-form").addEventListener("change", updateShortcut);
  $("desktop-configure").onclick = () => {
    updateShortcut();
    if (!$("desktop-configure").hidden) $("xpra-check").click();
  };
  $("xpra-recheck").onclick = () => run(shown, null, !!shown?.resumeOnly);
  $("xpra-install").onclick = () => {
    if (shown?.result?.install) return run(shown, shown.result.install);
  };
  $("xpra-open-viewer").onclick = () => {
    if (!shown?.result || shown !== current()) return;
    const host = state.active.host || shown.result.host || "";
    dialog.close();
    if (!$("desktop-address").open) openViewer(host, state.active.kind === "ssh" ? state.active.id : state.active.ssh_device_id);
  };
  renderXpraCheck();
}
