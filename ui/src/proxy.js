import { $, state, text } from "./state.js";
import { askConfirm, showError } from "./dialogs.js";
import { call } from "./api/client.js";
import { emptyProxyState, log, terminal } from "./workspace.js";
import { focusTerminalSurface } from "./terminal/clipboard.js";
import { writeTerminal } from "./terminal/queue.js";

function proxyStatusText(proxy) {
  if (!proxy) return "未启用";
  if (proxy.active || proxy.status === "running" || proxy.status === "active") {
    const portValue = proxy.port || proxy.local_port;
    const port = portValue ? `:${portValue}` : "";
    return `运行中${port}`;
  }
  if (proxy.cleanupRequired) return "未启用·待清理";
  if (proxy.error) return "不可用";
  if (proxy.status === "starting") return "启动中…";
  if (proxy.status === "stopping") return "停止中…";
  return "未启用";
}
function renderProxy() {
  const proxy = state.proxy || {};
  const status = $("proxy-status");
  const textValue = proxyStatusText(proxy);
  status.textContent = textValue;
  status.title = proxy.error ? text(proxy.error) : textValue;
  status.className = `status proxy-status ${proxy.error ? "warn" : proxy.active ? "good" : ""}`;
  const sshSession = Boolean(state.session && state.session.kind === "ssh");
  const busy = ["starting", "stopping"].includes(proxy.status);
  $("proxy-start").disabled = !sshSession || !state.shellToken || Boolean(proxy.active || proxy.cleanupRequired || busy);
  $("proxy-stop").disabled = !(proxy.active || proxy.cleanupRequired) || busy;
  $("proxy-stop").hidden = !(proxy.active || proxy.cleanupRequired);
  $("proxy-start").hidden = !$("proxy-stop").hidden;
  $("network-link").classList.toggle("sharing", Boolean(proxy.active));
  $("proxy-refresh").disabled = !sshSession || busy;
  $("vpn-ip").disabled = !sshSession || busy || proxy.active;
  $("vpn-ip").value = state.activeWorkspace?.vpnIp || "";
  const route = { system: "系统路由", http: "本机 HTTP 代理", socks5: "本机 SOCKS5 代理", vpn_ip: "指定 VPN 网卡" };
  $("proxy-route").textContent = proxy.active
    ? [route[proxy.route] || proxy.protocol, proxy.health?.ok ? "Google 检查通过" : "外网未验证"].filter(Boolean).join(" · ")
    : sshSession ? "空闲时启用，供支持代理的程序使用" : "连接 SSH 后可共享本机 VPN 或代理";
  $("proxy-details").hidden = !proxy.endpoint || !proxy.active;
  $("proxy-warning").textContent = proxy.warning || "";
  $("proxy-apply").disabled = !sshSession || !proxy.active || !proxy.export_command || busy;
}
function canSendProxyCommand() {
  const prompt = terminal?.current?.map(cell => cell?.char || "").join("").trimEnd() || "";
  if (state.activeWorkspace?.lineEdited || /(?:password|passphrase|密码|口令|verification code)[^:\n：]*[:：]$/i.test(prompt)) return false;
  return state.shellToken && !state.rawLine && !state.imeComposing && !terminal?.alternateScreen
    && !state.activeWorkspace?.interactiveInFlight && !state.activeWorkspace?.interactiveWriteQueue?.length;
}
function proxyArguments() {
  return {device_id: state.active.id, session_id: state.session.session_id, mode: "ssh",
    vpn_ip: $("vpn-ip").value.trim() || undefined};
}
async function refreshProxyStatus(options = {}) {
  const silent = options.silent !== false;
  const generation = Number.isInteger(options.generation) ? options.generation : state.generation;
  const active = state.active;
  const session = state.session;
  const deviceId = active?.id;
  const sessionId = session?.session_id;
  const isCurrent = () => state.generation === generation && state.active?.id === deviceId && state.session?.session_id === sessionId;
  if (!active || session?.kind !== "ssh") {
    if (state.generation !== generation) return;
    state.proxy = { active: false, status: "stopped", proxy_id: null, endpoint: null, export_command: null, environment: null, token: null, cleanupRequired: false, error: null };
    renderProxy();
    return;
  }
  const observed = state.proxy;
  try {
    if (["starting", "stopping"].includes(observed.status)) return;
    const result = await call("remote_proxy_status", { device_id: deviceId, session_id: sessionId });
    if (!isCurrent() || observed !== state.proxy) return;
    const running = Boolean(result.active || result.running || result.status === "running" || result.status === "active");
    state.proxy = { ...state.proxy, ...result, error: result.error || null, active: running, status: result.status || (running ? "running" : "stopped") };
    if (!running) { state.proxy.endpoint = null; state.proxy.export_command = null; state.proxy.environment = null; state.proxy.token = null; state.proxy.warning = null; state.proxy.cleanupRequired = false; }
  } catch (error) {
    if (!isCurrent() || observed !== state.proxy) return;
    // Keep the control visible when a host runs an older server without forwarding tools,
    // but do not claim an already-running listener stopped merely because a status request
    // failed. Keeping the active state leaves the Stop button available for a retry.
    const wasActive = Boolean(state.proxy?.active);
    state.proxy = { ...state.proxy, active: wasActive, status: wasActive ? "unknown" : "unavailable", error: error.message || String(error) };
    if (!silent) showError(`本机 VPN/代理转发状态不可用：${error.message || error}`, "读取转发状态失败");
  }
  renderProxy();
}
async function startProxy() {
  if (!state.active || !state.session || state.session.kind !== "ssh") {
    showError("请先选择并连接一台 SSH 设备。串口会话暂不支持本机代理转发。", "无法启用转发");
    return;
  }
  if (!canSendProxyCommand()) {
    showError("请先结束当前程序或清空尚未提交的输入，回到空闲的 shell 提示符。", "终端正忙");
    return;
  }
  const args = proxyArguments();
  const operationGeneration = state.generation;
  const operationSessionId = state.session.session_id;
  const operationDeviceId = state.active.id;
  const isCurrent = () => state.generation === operationGeneration && state.session?.session_id === operationSessionId && state.active?.id === operationDeviceId;
  const owner = state.activeWorkspace;
  let startedResult = null;
  let rollbackSucceeded = false;
  state.proxy = { ...state.proxy, status: "starting", error: null };
  owner.proxy = state.proxy;
  renderProxy();
  try {
    const result = await call("remote_proxy_start", args);
    startedResult = result;
    if (result?.needs_confirmation) throw new Error(result.reason || "本机代理监听需要确认");
    const running = Boolean(result?.running || result?.active || result?.status === "running" || result?.status === "active");
    const port = Number(result?.port || result?.local_port || 0);
    if (!result?.proxy_id || !running || !Number.isInteger(port) || port < 1 || port > 65535) throw new Error("远程服务未返回有效的代理监听状态");
    if (state.generation !== operationGeneration || state.session?.session_id !== operationSessionId || state.active?.id !== operationDeviceId) {
      await call("remote_proxy_stop", { proxy_id: result.proxy_id, device_id: operationDeviceId, session_id: operationSessionId }).catch(() => {});
      return;
    }
    if (result.mode !== "ssh" || !result.export_command) throw new Error("当前服务不支持 SSH 共享，请更新插件后重试。");
    const health = await call("remote_proxy_check", { proxy_id: result.proxy_id, device_id: operationDeviceId, session_id: operationSessionId, timeout: 15 });
    if (!isCurrent()) {
      await call("remote_proxy_stop", { proxy_id: result.proxy_id, device_id: operationDeviceId, session_id: operationSessionId }).catch(() => {});
      return;
    }
    if (!health.ok && health.status !== "unsupported") {
      throw new Error(health.error || "远程主机未能通过本机代理完成连通性检查。");
    }
    if (!canSendProxyCommand()) throw new Error("终端正在输入或运行程序，请回到 shell 提示符后重试。");
    const applied = await writeTerminal(`${result.export_command}\r`);
    if (!applied) throw new Error("无法向当前终端发送代理环境变量。");
    if (!isCurrent()) {
      if (owner.session?.session_id === operationSessionId) owner.proxy = { ...result, status:"running", active:true, health };
      return;
    }
    state.proxy = { ...result, status:"running", active:true, port, health, warning: health.ok ? null : health.error, applied: true };
    log(health.ok ? "SSH 网络共享已启用，远端通过代理访问 Google 成功。" : "已启用网络共享，设备没有 curl，外网访问尚未验证。", "info");
  } catch (error) {
    if (!isCurrent()) {
      if (startedResult?.proxy_id) await call("remote_proxy_stop", { proxy_id: startedResult.proxy_id, device_id: operationDeviceId, session_id: operationSessionId }).catch(() => {});
      return;
    }
    if (startedResult?.proxy_id && !rollbackSucceeded) {
      try {
        const rollback = await call("remote_proxy_stop", { proxy_id: startedResult.proxy_id, device_id: operationDeviceId, session_id: operationSessionId });
        if (rollback?.running === true && rollback?.stopped !== true) throw new Error("远程服务仍报告代理监听运行中");
        rollbackSucceeded = true;
      } catch {
        rollbackSucceeded = false;
      }
    }
    if (!isCurrent()) return;
    const cleanupRequired = Boolean(startedResult?.proxy_id && !rollbackSucceeded);
    const rollbackWarning = cleanupRequired ? "；监听可能仍在运行，请点击停止重试" : "";
    state.proxy = { ...emptyProxyState(), cleanupRequired, proxy_id: cleanupRequired ? startedResult.proxy_id : null,
      error: (error.message || String(error)) + rollbackWarning };
    showError(`本机 VPN/代理转发启动失败：${error.message || String(error)}${rollbackWarning}`, "启用转发失败");
    log(`启用本机转发失败：${error.message || String(error)}${rollbackWarning}`, "err");
  } finally {
    if (owner.session?.session_id === operationSessionId) {
      if (isCurrent()) owner.proxy = state.proxy;
      else if (owner.proxy.status === "starting") owner.proxy = emptyProxyState();
      if (owner === state.activeWorkspace) {
        state.proxy = owner.proxy;
        renderProxy();
      }
    }
  }
}
async function stopProxy() {
  if (!state.proxy?.active && !state.proxy?.cleanupRequired) return;
  const owner = state.activeWorkspace;
  const previous = { ...state.proxy };
  const operationGeneration = state.generation;
  const operationSessionId = state.session?.session_id;
  const operationDeviceId = state.active?.id;
  state.proxy = { ...state.proxy, status: "stopping", error: null };
  owner.proxy = state.proxy;
  renderProxy();
  try {
    const result = await call("remote_proxy_stop", { proxy_id: previous.proxy_id, device_id: operationDeviceId, session_id: operationSessionId });
    if (owner.session?.session_id === operationSessionId) owner.proxy = emptyProxyState();
    if (state.generation !== operationGeneration || state.session?.session_id !== operationSessionId || state.active?.id !== operationDeviceId) return;
    const cleared = previous.cleanupRequired || await clearProxyFromTerminal(operationSessionId, operationGeneration);
    if (state.generation !== operationGeneration || state.session?.session_id !== operationSessionId) return;
    state.proxy = { active: false, status: result.status || "stopped", proxy_id: null, endpoint: null, export_command: null, environment: null, token: null, health: null, cleanupRequired: false, error: null };
    log("本机 VPN/代理转发已停止", "info");
    if (!cleared) showError("代理监听已停止，但当前远程终端的代理环境变量未清理。请在终端执行 unset 后再运行网络命令。", "终端环境清理失败");
  } catch (error) {
    if (state.generation !== operationGeneration || state.session?.session_id !== operationSessionId || state.active?.id !== operationDeviceId) {
      await call("remote_proxy_stop", { proxy_id: previous.proxy_id, device_id: operationDeviceId, session_id: operationSessionId }).catch(() => {});
      return;
    }
    // A failed stop must not claim the listener is gone. Keep the previous active state so
    // the user can retry and the status badge remains truthful.
    state.proxy = { ...previous, active: Boolean(previous.active), cleanupRequired: Boolean(previous.cleanupRequired), status: previous.active ? "running" : "inactive", error: error.message || String(error) };
    showError(`本机 VPN/代理转发停止失败：${error.message || error}`, "停止转发失败");
    log(`停止本机转发失败：${error.message || error}`, "err");
  } finally {
    if (owner.session?.session_id === operationSessionId) {
      if (state.generation === operationGeneration) owner.proxy = state.proxy;
      else if (owner.proxy.status === "stopping") owner.proxy = previous;
      if (owner === state.activeWorkspace) {
        state.proxy = owner.proxy;
        renderProxy();
      }
    }
  }
}
async function copyProxyEndpoint() {
  const endpoint = state.proxy?.endpoint;
  if (!endpoint) return;
  try {
    if (!navigator.clipboard?.writeText) throw new Error("当前浏览器不支持复制到剪贴板。");
    await navigator.clipboard.writeText(endpoint);
    log("代理地址已复制到剪贴板（令牌不会写入终端日志）。", "info");
  } catch (error) { showError(`复制代理地址失败：${error.message || error}`, "复制失败"); }
}
async function applyProxyToTerminal() {
  if (!state.session || state.session.kind !== "ssh" || !state.proxy?.active || !state.proxy.export_command) return;
  const generation = state.generation;
  const sessionId = state.session.session_id;
  const exportCommand = state.proxy.export_command;
   const ok = await askConfirm("将代理环境变量（含一次性令牌）导出到当前远程终端，会影响该终端后续命令；远程 shell 可能回显这条命令。请确认设备可信后继续。", "应用代理到当前终端");
  if (!ok) return;
   if (state.generation !== generation || state.session?.session_id !== sessionId) return;
  if (!canSendProxyCommand()) return showError("请先回到空闲的 shell 提示符。", "终端正忙");
  const applied = await writeTerminal(`${exportCommand}\r`, { notify: true });
  if (!applied) return;
  log("代理环境变量已发送到当前远程终端。", "info");
  focusTerminalSurface();
}
async function clearProxyFromTerminal(sessionId, generation) {
  if (state.generation !== generation || state.session?.session_id !== sessionId) return true;
  if (!canSendProxyCommand()) return false;
  const cleared = await writeTerminal("unset ALL_PROXY all_proxy HTTP_PROXY HTTPS_PROXY http_proxy https_proxy NO_PROXY no_proxy\r", { notify: true });
  if (!cleared) log("代理监听已停止，但远程终端环境变量未能清理；可在终端手动执行 unset 后继续。", "err");
  return cleared;
}

export { applyProxyToTerminal, copyProxyEndpoint, refreshProxyStatus, renderProxy, startProxy, stopProxy };
