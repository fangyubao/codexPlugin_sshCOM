import { renderBench } from "./workbench.js";
import { $, state } from "./state.js";
import { askConfirm, askSecret, authFailure, clearPendingCredential, hostKeyFailure, pendingCredentialsFor, showError } from "./dialogs.js";
import { call } from "./api/client.js";
import { clearTerminalNativeSelection } from "./terminal/selection.js";
import { discardInteractiveWrites, flushInteractiveWrites } from "./terminal/queue.js";
import { emptyProxyState, ensureWorkspace, loadWorkspace, log, resetTerminal, saveActiveWorkspace, syncActiveWorkspace, terminal, workspaceForId } from "./workspace.js";
import { focusTerminalSurface, hideTerminalContextMenu } from "./terminal/clipboard.js";
import { loadFiles, renderFiles } from "./files.js";
import { refreshProxyStatus, renderProxy } from "./proxy.js";
import { renderDevices, renderSessionTabs, scheduleSelectionSync } from "./devices.js";
import { renderTransfer } from "./transfers.js";
import { renderLayout } from "./layout.js";
import { resizeRemoteShell, startPolling, stopPolling } from "./terminal/poll.js";

async function rememberVerifiedPassword(id, field, secret) {
  // A failed retry must not replace the previous saved password. Never send a
  // stale copy of the entire profile back from an authentication prompt.
  try {
    const result = await call("remote_update_device", { device:{ id }, [field]:secret });
    if (result?.device?.id !== id) throw new Error("未确认保存");
    const saved = result.device;
    state.devices = state.devices.map(item => item.id === id ? { ...item, ...saved } : item);
    const workspace = workspaceForId(id);
    if (workspace) workspace.device = { ...workspace.device, ...saved };
    if (state.active?.id === id) state.active = { ...state.active, ...saved };
    renderDevices();
  } catch {
    showError("认证已通过，但无法更新本机凭据库。请在设备列表中编辑并重试。", "未保存密码");
  }
}
function updateConnectionControls() {
  syncActiveWorkspace();
  renderTransfer();
  const connected = Boolean(state.session);
  renderLayout();
  if (terminal) terminal.cursorVisible = connected;
  const ssh = connected && state.session.kind === "ssh";
  $("connect").disabled = connected || !state.active || state.connecting;
  $("disconnect").disabled = !connected;
  $("privilege").disabled = !ssh;
  $("privilege").textContent = state.session && state.session.admin_active ? "锁定管理员" : "管理员";
  const ime = $("terminal-ime");
  if (ime && !connected) ime.blur();
  const transportName = { serial: "串口", adb: "USB ADB", ssh: "SSH" };
  $("session-status").textContent = connected ? `${transportName[state.session.kind]} 已连接` : "未连接";
  $("view-tabs").querySelector('[data-view="files"]').disabled = Boolean(state.active && state.active.kind !== "ssh");
  $("session-status").className = `status ${connected ? "good" : ""}`;
  const sftp = state.session && state.session.kind === "ssh" ? state.session.sftp_available : null;
  $("sftp-status").textContent = sftp === false ? "SFTP 不可用（仅终端）" : "";
  $("sftp-status").className = `status ${sftp === false ? "warn" : ""}`;
  const encoding = state.session && state.session.kind === "ssh" ? (state.session.terminal_encoding || state.session.encoding || "UTF-8") : "";
  $("terminal-encoding").textContent = encoding ? `${String(encoding).toUpperCase()} · ANSI` : "";
  $("terminal-encoding").className = `status ${encoding ? "good" : ""}`;
  renderProxy();
  renderBench();
}
function clearSessionState(options = {}) {
  const clearActive = Boolean(options.clearActive);
  hideTerminalContextMenu({ clearSnapshot: true });
  state.terminalSelectionActive = false;
  state.terminalSelectionRenderPending = false;
  clearTerminalNativeSelection();
  discardInteractiveWrites(state.activeWorkspace);
  stopPolling();
  state.session = null;
  state.connecting = false;
  state.shellToken = null;
  state.rawLine = "";
  state.imeComposing = false;
  state.imeCommit = null;
  state.imeLastCommit = null;
  state.shellWriteQueue = Promise.resolve();
  state.cwdRequest += 1;
  if (state.activeWorkspace) state.activeWorkspace.cwdSyncPending = false;
  state.files = [];
  state.cwd = "~";
  state.proxy = emptyProxyState();
  if (clearActive) state.active = null;
  const serial = Boolean(state.active && state.active.kind !== "ssh");
  $("target").textContent = state.active?.name || "未选择设备";
  $("cwd").textContent = "未连接";
  $("tree").innerHTML = '<div class="empty">SSH 连接后显示文件目录</div>';
  $("explorer").classList.toggle("hidden", serial);
  $("sftp-status").textContent = "";
  terminal.resetScreen();
  terminal.cursorVisible = false;
  syncActiveWorkspace();
  updateConnectionControls();
  renderProxy();
  renderSessionTabs();
}
function markActiveDisconnected() {
  if (!state.active) return;
  state.active = { ...state.active, status: { ...(state.active.status || {}), connected: false, device_id: state.active.id, kind: state.active.kind } };
  if (state.activeWorkspace) state.activeWorkspace.device = state.active;
  state.devices = state.devices.map(item => item.id === state.active.id ? { ...item, status: state.active.status } : item);
  renderDevices();
}
async function selectDevice(device, options = {}) {
  if (!device || !device.id) return false;
  hideTerminalContextMenu({ clearSnapshot: true });
  state.terminalSelectionActive = false;
  state.terminalSelectionRenderPending = false;
  const previous = state.activeWorkspace;
  if (previous && previous.device?.id !== device.id) {
    // Drain any coalesced keystrokes while the previous workspace is still active; this
    // prevents a delayed timer from routing them into the newly selected device.
    // A tab switch is a write-order boundary: finish bytes already typed before the
    // active session changes, otherwise a delayed control key could land in the old PTY
    // after the user has started typing in the new tab.
    await flushInteractiveWrites(previous, { drain: true });
    if (state.activeWorkspace !== previous || (options.isCurrent && !options.isCurrent())) return false;
    saveActiveWorkspace({ hideRenderer: true });
    if (terminal) terminal.setElement(null);
  }
  const generation = ++state.generation;
  const workspace = ensureWorkspace(device);
  loadWorkspace(workspace, device);
  state.connecting = Boolean(workspace.connecting);
  if (!options.skipSelectionSync) scheduleSelectionSync();
  renderDevices();
  renderSessionTabs();
  $("target").textContent = device.name || device.id;
  updateConnectionControls();
  const serial = device.kind !== "ssh";
  $("explorer").classList.toggle("hidden", serial);
  $("cwd").textContent = state.session ? state.cwd : "未连接";
  renderFiles();
  if (serial || $("app").classList.contains("focused")) setView("terminal"); else setView(state.view || "terminal");
  if (state.session) {
    state.cwd = state.session.cwd || state.cwd || device.workspace || "~";
    const expectedSessionId = state.session.session_id;
    try {
      if (!state.shellToken) {
        const shellResult = await call("remote_open_shell", { session_id: expectedSessionId });
        if (state.generation !== generation || state.active?.id !== device.id || state.session?.session_id !== expectedSessionId) return false;
        state.shellToken = shellResult?.panel_token || null;
      }
      if (!serial && (!state.files.length || state.cwd !== (workspace.cwd || "~"))) await loadFiles(state.cwd);
      if (state.generation !== generation || state.session?.session_id !== expectedSessionId) return false;
      updateConnectionControls();
      startPolling(workspace);
      resizeRemoteShell();
      focusTerminalSurface();
      syncActiveWorkspace();
    } catch (error) {
      if (state.generation === generation && state.active?.id === device.id && state.session?.session_id === expectedSessionId) {
        await call("remote_disconnect", { session_id: expectedSessionId }).catch(() => {});
        markActiveDisconnected();
        clearSessionState();
        showError(`已连接设备，但无法打开交互终端：${error.message || error}`, "打开终端失败");
      }
      return false;
    }
  }
  refreshProxyStatus({ silent: true, generation });
  renderSessionTabs();
  return true;
}
export async function requestConnection(target, isCurrent, interactive = true) {
  const targetId = target.id;
  let result;
  let trustOnFirstUse = false;
  let lastError;
  // A password entered while creating a profile is retained only in this panel's memory
  // until the first connection attempt. It lets “保存” flow directly into “连接” without
  // persisting a secret or asking for the same password a second time.
  let pendingPassword = pendingCredentialsFor(targetId)?.password || null;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    if (!isCurrent()) return false;
    try {
      const connectArgs = { device_id: targetId, trust_on_first_use: trustOnFirstUse };
      if (pendingPassword) connectArgs.password = pendingPassword;
      result = await call("remote_connect", connectArgs);
      if (pendingPassword) {
        clearPendingCredential(targetId, "password");
        pendingPassword = null;
      }
      break;
    } catch (error) {
      lastError = error;
      if (!interactive || !isCurrent()) throw error;
      if (target.kind === "ssh" && hostKeyFailure(error) && !trustOnFirstUse) {
        if (await askConfirm(`未信任 ${target.name} 的 SSH 主机指纹。请确认这是你的设备后继续。`, "信任 SSH 主机指纹")) {
          if (!isCurrent()) return false;
          trustOnFirstUse = true;
          continue;
        }
      }
      // A host-key retry may legitimately reuse the pending password. Once the server has
      // rejected authentication (or another connection attempt fails), discard it before
      // showing a fresh prompt so a stale value cannot be retried indefinitely.
      const usedOnce = Boolean(pendingPassword);
      if (pendingPassword) {
        clearPendingCredential(targetId, "password");
        pendingPassword = null;
      }
      if (target.kind === "ssh" && authFailure(error)) {
        const remembered = Boolean(target.password_ref);
        const missing = /未能读取|no authentication methods/i.test(error.message);
        const rejected = !missing && (remembered || usedOnce);
        const title = missing && remembered ? "无法读取已保存的 SSH 密码" :
          rejected ? "SSH 登录失败，账号或密码可能有误" : "输入 SSH 密码";
        const note = rejected ? (usedOnce ? "本次输入的密码" : "已自动尝试保存的密码") + "未通过服务器验证。请核对登录账号和密码，或联系管理员检查登录权限。" :
          remembered ? "本机凭据库不可用或记录已丢失。请重新输入登录密码。" : "请输入 SSH 登录密码。";
        const credentials = await askSecret(title + " · " + target.name,
          (target.username || "") + "@" + target.host + "。" + note + "勾选记住后，验证成功才会保存。", true, remembered);
        if (credentials?.secret) {
          if (!isCurrent()) return false;
          try {
            result = await call("remote_connect", { device_id: targetId, trust_on_first_use: trustOnFirstUse, password: credentials.secret, save_credential:false });
          } catch (retryError) {
            if (isCurrent() && authFailure(retryError)) showError("服务器拒绝了本次登录。请核对 SSH 用户名、密码和账号权限。已保存的密码没有更改。", "SSH 登录失败，账号或密码可能有误");
            throw retryError;
          }
          if (credentials.remember && result?.connected && !result.reused) await rememberVerifiedPassword(targetId, "password", credentials.secret);
          break;
        }
      }
      throw error;
    }
  }
  if (!result) throw lastError || new Error("连接失败");
  return result;
}

async function connect() {
  if (!state.active) return false;
  const target = { ...state.active };
  const targetId = target.id;
  const connectWorkspace = state.activeWorkspace;
  const generation = ++state.generation;
  const isCurrent = () => state.generation === generation && state.active?.id === targetId;
  state.connecting = true;
  connectWorkspace.connectionError = "";
  if (state.activeWorkspace) state.activeWorkspace.connecting = true;
  renderSessionTabs();
  updateConnectionControls();
  try {
    const result = await requestConnection(target, isCurrent);
    if (!result) return false;
    if (!isCurrent()) {
      if (result.session_id && !result.reused && workspaceForId(targetId)?.session?.session_id !== result.session_id)
        await call("remote_disconnect", { session_id: result.session_id }).catch(() => {});
      return false;
    }
    state.session = result;
    state.active = { ...state.active, status: { ...result, connected: true, device_id: targetId, kind: target.kind } };
    state.devices = state.devices.map(item => item.id === targetId ? { ...item, status: state.active.status } : item);
    renderDevices();
    state.cwd = result.cwd || target.workspace || "~";
    updateConnectionControls();
    log(`已连接：${target.name}`, "info");
    if (result.workspace_error) log(`工作目录已回退：${result.workspace_error}`, "err");
    if (result.sftp_available === false) log("SSH 已连接，但目标板没有 SFTP；终端仍可用。", "info");
    let shellResult;
    try {
      shellResult = await call("remote_open_shell", { session_id: result.session_id });
      if (!isCurrent() || state.session?.session_id !== result.session_id) {
        await call("remote_disconnect", { session_id: result.session_id }).catch(() => {});
        return false;
      }
    } catch (shellError) {
      if (isCurrent() && state.session?.session_id === result.session_id) {
        await call("remote_disconnect", { session_id: result.session_id }).catch(() => {});
        markActiveDisconnected();
        clearSessionState();
        showError(`已连接设备，但无法打开交互终端：${shellError.message || shellError}`, "打开终端失败");
      }
      throw shellError;
    }
    state.shellToken = shellResult?.panel_token || null;
    if (result.kind === "ssh" && result.sftp_available !== false) await loadFiles(state.cwd);
    if (!isCurrent()) return false;
    startPolling(state.activeWorkspace);
    resizeRemoteShell();
    focusTerminalSurface();
    refreshProxyStatus({ silent: true, generation });
    syncActiveWorkspace();
    return true;
  } catch (error) {
    if (isCurrent()) {
      connectWorkspace.connectionError = error.message || String(error);
      log(`连接失败：${error.message}`, "err");
    }
    return false;
  }
  finally {
    // The user can switch tabs while authentication is in flight.  Clear the connecting
    // marker on the originating workspace even when it is no longer the visible tab.
    if (connectWorkspace) connectWorkspace.connecting = false;
    if (isCurrent()) {
      state.connecting = false;
      syncActiveWorkspace();
      renderSessionTabs();
      updateConnectionControls();
    } else if (connectWorkspace) {
      renderSessionTabs();
    }
  }
}
async function closeWorkspace(deviceId) {
  const workspace = workspaceForId(deviceId);
  if (!workspace) return;
  const device = workspace.device || state.devices.find(item => item.id === deviceId) || { id: deviceId };
  const active = state.activeWorkspace === workspace;
  try {
    if (active) await flushInteractiveWrites(workspace, { drain: true });
    else discardInteractiveWrites(workspace);
    if (workspace.session?.session_id) {
      if (active) {
        if (!await disconnect()) return;
      } else {
        await call("remote_disconnect", { session_id: workspace.session.session_id });
        stopPolling(workspace);
        workspace.session = null;
        workspace.shellToken = null;
        workspace.proxy = emptyProxyState();
        state.devices = state.devices.map(item => item.id === deviceId ? { ...item, status: { ...(item.status || {}), connected: false, device_id: deviceId, kind: item.kind } } : item);
      }
    } else stopPolling(workspace);
  } catch (error) {
    showError(`关闭 ${device.name || deviceId} 会话失败：${error.message || error}`, "关闭会话失败");
    return;
  }
  document.dispatchEvent(new CustomEvent("rda-disconnect", { detail:deviceId }));
  state.workspaces.delete(deviceId);
  if (active) {
    state.activeWorkspace = null;
    state.active = null;
    state.session = null;
    state.generation += 1;
    resetTerminal();
    const next = [...state.workspaces.values()].find(item => item.session || item.connecting);
    if (next) await selectDevice(next.device, { skipSelectionSync: true });
    else { $("target").textContent = "未选择设备"; updateConnectionControls(); }
  }
  renderDevices();
  renderSessionTabs();
  scheduleSelectionSync();
}
async function disconnect(options = {}) {
  await flushInteractiveWrites(state.activeWorkspace, { drain: true });
  const keepGeneration = Boolean(options.keepGeneration);
  if (!keepGeneration) state.generation += 1;
  const operationGeneration = state.generation;
  const session = state.session;
  if (!session) { clearSessionState(); renderSessionTabs(); return true; }
  const sessionId = session.session_id;
  try {
    await call("remote_disconnect", { session_id: sessionId });
  } catch (error) {
    if (state.generation !== operationGeneration || state.session?.session_id !== sessionId) return true;
    // Do not hide a possibly-live SOCKS listener when the bridge/network is unavailable.
    if (!/unknown session|session is disconnected|already disconnected/i.test(error.message || String(error))) {
      showError(error.message || String(error), "断开远程连接失败");
      log(`断开连接失败，保留当前会话和代理状态：${error.message || error}`, "err");
      return false;
    }
  }
  if (state.generation !== operationGeneration || state.session?.session_id !== sessionId) return true;
  document.dispatchEvent(new CustomEvent("rda-disconnect", { detail:session.device_id }));
  markActiveDisconnected();
  clearSessionState();
  log("连接已断开", "info");
  renderSessionTabs();
  return true;
}
async function togglePrivilege() {
  if (!state.session || state.session.kind !== "ssh") return;
  if (state.session.admin_expires_at && state.session.admin_expires_at * 1000 <= Date.now()) {
    state.session.admin_active = false;
  }
  const generation = state.generation;
  const sessionId = state.session.session_id;
  const isCurrent = () => state.generation === generation && state.session?.session_id === sessionId;
  if (state.session.admin_active) {
    try {
      const result = await call("remote_lock_privilege", { session_id: sessionId });
      if (!isCurrent()) return;
      state.session = { ...state.session, ...result };
      updateConnectionControls();
      log("当前 SSH 会话的管理员权限已锁定", "info");
    } catch (error) { log(`锁定管理员权限失败：${error.message}`, "err"); }
    return;
  }
  const device = state.active;
  const pendingAdminPassword = pendingCredentialsFor(device?.id)?.adminPassword || null;
  // A remembered administrator reference is tried before prompting when no fresh one-time
  // value is pending. The secret itself stays in the local credential store and is never
  // exposed to the UI or the model.
  const savedRef = device?.admin_password_ref || (device?.privilege_mode === "sudo" && device?.id ? `${device.id}:admin-password` : null);
  let result = null;
  if (pendingAdminPassword) {
    try {
      // A freshly entered value wins over an older remembered credential, but remains
      // process-local and is discarded immediately after this first elevation attempt.
      result = await call("remote_elevate", { session_id: sessionId, password: pendingAdminPassword, save_credential: false, remember_seconds: 900 });
      clearPendingCredential(device?.id, "adminPassword");
      if (!isCurrent()) return;
      log("已使用设备配置中的本次管理员密码激活权限。", "info");
    } catch (error) {
      clearPendingCredential(device?.id, "adminPassword");
      if (!isCurrent()) return;
      log("设备配置中的本次管理员密码不可用，继续尝试已保存凭据或提示输入。", "info");
    }
  }
  if (!result && savedRef) {
    try {
      result = await call("remote_elevate", { session_id: sessionId, credential_ref: savedRef, save_credential: false, remember_seconds: 900 });
      if (!isCurrent()) return;
      log("已使用保存的管理员凭据激活权限。", "info");
    } catch (error) {
      if (!isCurrent()) return;
      // A missing/expired keyring entry falls through to one explicit prompt. Do not log the
      // backend error because it can contain authentication details or remote paths.
      log("保存的管理员凭据不可用，请输入新的 sudo 密码。", "info");
    }
  }
  if (!result) {
    const credentials = await askSecret("激活管理员权限", "请输入 sudo 验证所需的密码，通常是当前 SSH 登录用户的密码。勾选记住后，验证成功会更新本机管理员凭据。", true, Boolean(device?.admin_password_ref));
    if (!credentials || !isCurrent()) return;
    try {
      result = await call("remote_elevate", {
        session_id: sessionId,
        password: credentials.secret || undefined,
        save_credential: false,
        remember_seconds: 900,
      });
      if (credentials.remember && credentials.secret && result?.admin_active && device?.id) {
        await rememberVerifiedPassword(device.id, "admin_password", credentials.secret);
      }
    } catch (error) {
      if (isCurrent()) log(`管理员提权失败：${error.message}`, "err");
      return;
    }
  }
  if (!result || !isCurrent()) return;
  try {
    state.session = { ...state.session, ...result };
    updateConnectionControls();
    log("管理员权限已激活（当前连接有效）", "info");
  } catch (error) { if (isCurrent()) log(`管理员提权结果处理失败：${error.message}`, "err"); }
}
function setView(view) {
  state.view = view;
  $("workspace").dataset.view = state.view;
  for (const button of document.querySelectorAll("#view-tabs [data-view]")) {
    const selected = button.dataset.view === state.view;
    button.classList.toggle("active", selected);
    button.setAttribute("aria-pressed", String(selected));
  }
  syncActiveWorkspace();
  renderBench();
}

export { clearSessionState, closeWorkspace, connect, disconnect, markActiveDisconnected, selectDevice, setView, togglePrivilege, updateConnectionControls };
