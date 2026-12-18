import { $, state } from "./state.js";
import { askConfirm, clearPendingCredential, showError } from "./dialogs.js";
import { call, demo, standalone, taskPanel } from "./api/client.js";
import { closeDrawer, deviceAddress, filterDevices, icon, renderScope } from "./layout.js";
import { createWorkspace, emptyProxyState, ensureWorkspace, loadWorkspace, log, workspaceForId } from "./workspace.js";
import { loadFiles } from "./files.js";
import { refreshProxyStatus, renderProxy } from "./proxy.js";
import { stopPolling } from "./terminal/poll.js";

// main.js supplies actions so the list can be rendered without importing its controllers.
let clearSessionState, closeWorkspace, connect, disconnect, selectDevice, showDialog, updateConnectionControls;
export function bindDeviceActions(actions) {
  ({ clearSessionState, closeWorkspace, connect, disconnect, selectDevice, showDialog, updateConnectionControls } = actions);
}

function renderSessionTabs() {
  const container = $("session-tabs");
  if (!container) return;
  container.replaceChildren();
  const workspaces = [...state.workspaces.values()].filter(item => item.session || item.connecting || (state.active && item.device.id === state.active.id));
  if (!workspaces.length) {
    const empty = document.createElement("span");
    empty.className = "session-tabs-empty";
    empty.textContent = "会话";
    container.appendChild(empty);
  }
  for (const workspace of workspaces) {
    const device = workspace.device || {};
    const tab = document.createElement("div");
    tab.tabIndex = 0;
    tab.className = `session-tab ${state.activeWorkspace === workspace ? "active" : ""} ${workspace.connecting ? "connecting" : ""}`;
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", state.activeWorkspace === workspace ? "true" : "false");
    tab.setAttribute("aria-label", `${device.name || device.id} 终端${workspace.session ? "（已连接）" : "（未连接）"}`);
    tab.dataset.deviceId = device.id || "";
    tab.title = `${device.name || device.id}${workspace.session ? " · 已连接" : " · 未连接"}`;
    const dot = document.createElement("span"); dot.className = `dot ${workspace.session ? "good" : workspace.connecting ? "warn" : ""}`;
    const name = document.createElement("span"); name.className = "tab-name"; name.textContent = device.name || device.id;
    const close = document.createElement("button"); close.type = "button"; close.className = "tab-close"; close.textContent = "×"; close.title = "关闭终端标签"; close.setAttribute("aria-label", `关闭 ${device.name || device.id} 终端`);
    close.onclick = event => { event.preventDefault(); event.stopPropagation(); closeWorkspace(device.id); };
    tab.append(dot, name, close);
    tab.onclick = () => selectDevice(device);
    tab.onkeydown = event => { if (event.target === tab && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); selectDevice(device); } };
    container.appendChild(tab);
  }
  container.querySelector(".active")?.scrollIntoView({block:"nearest",inline:"nearest"});
}
async function createTerminalTab() {
  /*
   * A terminal tab is backed by one remote device workspace.  Reuse the first saved
   * profile that is not already open; if every profile is already represented, open the
   * device form so the user can add another host/serial profile instead of creating a
   * misleading tab that has no PTY behind it.  This keeps the tab click deterministic and
   * avoids sending keystrokes to a different device while a connection is being created.
   */
  const candidates = state.devices
    .filter(device => {
      const workspace = workspaceForId(device.id);
      return !workspace || (!workspace.session && !workspace.connecting);
    })
    .sort((left, right) => Number(left.id === state.active?.id) - Number(right.id === state.active?.id));
  if (candidates.length) {
    const device = candidates[0];
    const opened = await selectDevice(device);
    if (!opened) return false;
    // `＋` is an action, not just a visual placeholder: connect the newly selected
    // profile immediately when it is not already live. Authentication and host-key
    // prompts still use the normal guarded flow in connect().
    if (state.active?.id === device.id && !state.session) {
      const connected = await connect();
      if (!connected) log(`终端标签已创建，但 ${device.name || device.id} 尚未连接。`, "err");
      return connected;
    }
    return true;
  }
  if (!state.devices.length) {
    showDialog();
    return false;
  }
  log("已打开的设备都有终端标签；请在此处添加另一台设备以新建终端。", "info");
  showDialog();
  return false;
}
function renderDevices() {
  const list = $("device-list");
  const scroll = list.scrollTop;
  list.replaceChildren();
  $("device-count").textContent = state.devices.length;
  $("device-search").disabled = !state.devices.length;
  if (!state.devices.length) {
    list.classList.remove("no-match");
    list.innerHTML = '<div class="empty">暂无已保存的设备</div>';
    updateSelectionControls();
    renderSessionTabs();
    return;
  }
  state.devices.forEach(device => {
    const status = device.status || {};
    const row = document.createElement("div"); row.className = `device ${state.active && state.active.id === device.id ? "active" : ""} ${state.selectedIds.has(device.id) ? "selected" : ""}`;
    const checkbox = document.createElement("input"); checkbox.type = "checkbox"; checkbox.className = "device-select"; checkbox.checked = state.selectedIds.has(device.id); checkbox.title = "加入批量目标"; checkbox.setAttribute("aria-label", `选择 ${device.name || device.id}`);
    checkbox.onclick = event => { event.stopPropagation(); toggleDeviceSelection(device.id, checkbox.checked); };
    const dot = document.createElement("span"); dot.className = `dot ${status.connected ? "good" : ""}`;
    const info = document.createElement("div"); info.className = "info";
    const name = document.createElement("div"); name.className = "name"; name.textContent = device.name;
    const meta = document.createElement("div"); meta.className = "meta";
    meta.textContent = deviceAddress(device);
    info.title = device.name + " · " + meta.textContent;
    info.tabIndex = 0;
    info.setAttribute("role", "button");
    info.onkeydown = event => { if (["Enter"," "].includes(event.key)) { event.preventDefault(); row.click(); } };
    info.append(name, meta);
    const kind = document.createElement("span"); kind.className = "kind"; kind.textContent = device.kind.toUpperCase();
    const actions = document.createElement("div"); actions.className = "device-actions";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "ghost device-edit";
    edit.title = "编辑 " + (device.name || "设备");
    edit.setAttribute("aria-label", edit.title);
    edit.appendChild(icon("edit"));
    edit.onclick = event => {
      event.stopPropagation();
      showDialog(device.kind, device);
    };
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "ghost device-delete";
    remove.title = "删除 " + (device.name || "设备");
    remove.setAttribute("aria-label", remove.title);
    remove.onclick = event => removeDevice(device, event);
    actions.append(edit, remove);
    remove.replaceChildren(icon("trash"));
    row.dataset.deviceId = device.id;
    row.append(checkbox, dot, info, kind, actions);
    row.onclick = async () => {
      closeDrawer();
      if (workspaceForId(device.id)?.connecting) return;
      if (!await selectDevice(device)) return;
      if (device.kind === "ssh" && device.password_ref && state.active?.id === device.id &&
          !state.session && !state.connecting) await connect();
    };
    list.appendChild(row);
  });
  filterDevices();
  list.scrollTop = scroll;
  updateSelectionControls();
  renderSessionTabs();
}
function updateSelectionControls() {
  renderScope();
  const ids = visibleDeviceIds();
  const selected = [...state.selectedIds];
  const visibleSelected = ids.filter(id => state.selectedIds.has(id));
  const all = ids.length > 0 && visibleSelected.length === ids.length;
  const selectAll = $("select-all");
  if (selectAll) {
    selectAll.checked = all;
    selectAll.disabled = !ids.length;
    selectAll.indeterminate = visibleSelected.length > 0 && !all;
  }
  const connectSelected = $("connect-selected");
  if (connectSelected) { connectSelected.disabled = selected.length === 0 || state.batchConnecting; connectSelected.textContent = state.batchConnecting ? "连接中…" : `连接所选${selected.length ? ` (${selected.length})` : ""}`; }
  const batchCommand = $("batch-command");
  if (batchCommand) batchCommand.disabled = selected.length === 0 || state.batchConnecting;
}
function toggleDeviceSelection(deviceId, checked) {
  if (!deviceId) return;
  if (checked) state.selectedIds.add(deviceId); else state.selectedIds.delete(deviceId);
  updateSelectionControls();
  scheduleSelectionSync();
}
function visibleDeviceIds() {
  return [...$("device-list").querySelectorAll(".device:not([hidden])")].map(row => row.dataset.deviceId);
}
function setAllDeviceSelection(checked) {
  for (const id of visibleDeviceIds()) {
    if (checked) state.selectedIds.add(id);
    else state.selectedIds.delete(id);
  }
  updateSelectionControls();
  scheduleSelectionSync();
}
// A checkbox change is a local revision.  Bump the revision before any asynchronous
// request starts so an older list/hydration/sync response cannot overwrite the user's
// pending choice.  The dirty bit remains set until the matching write succeeds.
function markSelectionDirty(revision = true) {
  state.selectionDirty = true;
  if (revision) state.selectionSequence += 1;
}
let selectionWrites = Promise.resolve();
function scheduleSelectionSync(immediate = false) {
  // Selection sync is also scheduled after tab/session changes.  Treat that write as
  // a new local revision even when the checkbox set itself did not change.  Incrementing
  // here invalidates an older in-flight write when the active target changes, so its
  // response cannot clear the dirty bit for the newer target.
  markSelectionDirty();
  if (state.selectionSyncTimer) clearTimeout(state.selectionSyncTimer);
  const revision = state.selectionSequence;
  const queue = () => {
    state.selectionSyncTimer = null;
    // ThreadingHTTPServer can finish concurrent requests in reverse order.
    // Only send the latest queued value after the previous write finishes.
    selectionWrites = selectionWrites.then(() => {
      if (revision === state.selectionSequence) return syncTargetSelection();
    });
    return selectionWrites;
  };
  if (immediate === true) return queue();
  state.selectionSyncTimer = setTimeout(queue, 80);
}
async function syncTargetSelection() {
  const sequence = state.selectionSequence;
  const payload = { device_ids: [...state.selectedIds], active_device_id: state.desktopFocus ?? (state.active?.id || "") };
  // Older installed servers do not know the optional selection tool.  Keep local
  // multi-select usable there while silently upgrading when the new contract exists.
  try {
    const result = await call("remote_set_target_selection", payload);
    if (sequence !== state.selectionSequence) return;
    state.selectionApiSupported = true;
    const selection = result?.selection || result || {};
    const returnedIds = selection.device_ids || selection.selected_device_ids;
    if (Array.isArray(returnedIds)) {
      state.selectedIds = new Set(returnedIds.filter(id => state.devices.some(device => device.id === id)));
    }
    state.selectionDirty = false;
    // Invalidate refresh/hydration calls that started before this write completed.  The
    // local revision alone is insufficient when a refresh and a same-revision write
    // overlap (for example after switching session tabs).
    state.selectionWriteEpoch += 1;
    updateSelectionControls();
  } catch (error) {
    if (sequence !== state.selectionSequence) return;
    if (state.selectionApiSupported === null && !/unknown|not found|未找到|不存在|unsupported|不支持/i.test(error.message || String(error))) log(`后端暂不支持多选目标同步，已保留本地多选：${error.message || error}`, "info");
    state.selectionApiSupported = false;
    renderScope();
  }
}
async function hydrateTargetSelection() {
  const sequence = state.selectionSequence;
  const writeEpoch = state.selectionWriteEpoch;
  try {
    const result = await call("remote_get_target_selection");
    // Do not hydrate over a local edit that is waiting for its debounced write (or whose
    // write is still in flight).  The sequence/epoch checks also reject responses from an
    // older panel request after a later checkbox change or write completion.
    if (sequence !== state.selectionSequence) return;
    state.selectionApiSupported = true;
    if (writeEpoch !== state.selectionWriteEpoch || state.selectionDirty || state.selectionSyncTimer) return;
    const selection = result?.selection || result || {};
    const returnedIds = selection.device_ids || selection.selected_device_ids;
    if (Array.isArray(returnedIds)) state.selectedIds = new Set(returnedIds.filter(id => state.devices.some(device => device.id === id)));
    updateSelectionControls();
  } catch (error) {
    if (sequence !== state.selectionSequence) return;
    state.selectionApiSupported = false;
    renderScope();
  }
}
async function removeDevice(device, event) {
  if (event) { event.preventDefault(); event.stopPropagation(); }
  const label = device.name || device.host || device.serial_port || device.id;
  if (!await askConfirm(`确定删除设备“${label}”？这会移除保存的连接配置，并断开该设备的活动会话。`, "删除远程设备")) return;
  try {
    if (state.active && state.active.id === device.id && state.session && !await disconnect()) return;
    const result = await call("remote_remove_device", { device_id: device.id, delete_credentials: true, approved: true });
    if (result?.needs_confirmation || result?.removed !== true) throw new Error(result?.reason || "远程服务未确认已删除设备配置");
    const workspace = workspaceForId(device.id);
    const removingActive = state.active?.id === device.id;
    document.dispatchEvent(new CustomEvent("rda-disconnect", { detail:device.id }));
    if (removingActive) {
      state.generation += 1;
      clearSessionState({ clearActive: true });
      state.activeWorkspace = null;
    } else if (workspace) {
      stopPolling(workspace);
      workspace.session = null;
      workspace.shellToken = null;
    }
    state.workspaces.delete(device.id);
    clearPendingCredential(device.id);
    const selectionChanged = state.selectedIds.delete(device.id);
    state.devices = state.devices.filter(item => item.id !== device.id);
    renderDevices();
    if (selectionChanged || removingActive) scheduleSelectionSync();
    log(`已删除设备：${label}`, "info");
  } catch (error) {
    showError(error.message || error, "删除设备失败");
    log(`删除设备失败：${error.message || error}`, "err");
  }
}
async function refreshDevices() {
  const requestGeneration = state.generation;
  const requestSelectionSequence = state.selectionSequence;
  const requestSelectionWriteEpoch = state.selectionWriteEpoch;
  try {
    const result = await call("remote_list_devices");
    if (state.generation !== requestGeneration) return;
    state.devices = result.devices || [];
    const knownIds = new Set(state.devices.map(device => device.id));
    // A model call or another panel can change the task-local selection.  Reconcile it
    // before rendering so the checkboxes never silently drift from the server state.
    const serverSelection = result.target_selection || result.selection;
    const serverSelectedIds = serverSelection?.device_ids || serverSelection?.selected_device_ids || result.selected_device_ids;
    const selectionSnapshotCurrent = requestSelectionSequence === state.selectionSequence &&
      requestSelectionWriteEpoch === state.selectionWriteEpoch &&
      !state.selectionDirty && !state.selectionSyncTimer;
    if (Array.isArray(serverSelectedIds) && state.selectionApiSupported !== false && selectionSnapshotCurrent) {
      state.selectedIds = new Set(serverSelectedIds.filter(id => knownIds.has(id)));
    }
    for (const device of state.devices) {
      if (device.status?.connected && device.status.session_id) ensureWorkspace(device);
    }
    // Reconcile every open workspace independently.  A status update for device B must
    // never tear down the active terminal for device A.  Keep a pending file-tree refresh
    // for the active workspace so a directory changed by an agent call is reflected in the
    // sidebar without making inactive tabs steal focus.
    let activeCwdRefresh = null;
    for (const [deviceId, workspace] of [...state.workspaces.entries()]) {
      const current = state.devices.find(device => device.id === deviceId);
      if (!current) {
        if (workspace.session?.session_id) call("remote_disconnect", { session_id: workspace.session.session_id }).catch(() => {});
        stopPolling(workspace);
        state.workspaces.delete(deviceId);
        if (state.selectedIds.delete(deviceId)) markSelectionDirty();
        if (state.activeWorkspace === workspace) { state.activeWorkspace = null; state.active = null; state.session = null; }
        continue;
      }
      workspace.device = { ...workspace.device, ...current };
      const currentStatus = current.status || {};
      if (currentStatus.connected && currentStatus.session_id && !workspace.session) {
        workspace.session = { ...currentStatus, kind: current.kind, device_id: current.id };
        if (!workspace.renderer) workspace.renderer = createWorkspace(current).renderer;
      } else if (workspace.session && currentStatus.connected === false) {
        stopPolling(workspace);
        workspace.session = null;
        workspace.shellToken = null;
        workspace.proxy = emptyProxyState();
        workspace.rawLine = "";
        workspace.files = [];
        workspace.cwdSyncPending = false;
        workspace.cwdRequest += 1;
      } else if (workspace.session && currentStatus.connected && currentStatus.session_id &&
        (workspace.session.session_id !== currentStatus.session_id || workspace.session.kind !== current.kind)) {
        // The server may have replaced a session after a reconnect.  Do not keep sending
        // keyboard/file requests to the old session or reuse its capability token.  A kind
        // change (for example serial -> SSH bootstrap) is also a new transport even if a
        // host preserves the profile's session identifier.
        const oldSessionId = workspace.session.session_id;
        stopPolling(workspace);
        workspace.session = { ...currentStatus, kind: current.kind, device_id: current.id };
        workspace.shellToken = null;
        workspace.proxy = emptyProxyState();
        workspace.rawLine = "";
        workspace.files = [];
        workspace.cwdSyncPending = false;
        workspace.cwdRequest += 1;
        if (oldSessionId !== currentStatus.session_id) call("remote_disconnect", { session_id: oldSessionId }).catch(() => {});
      } else if (workspace.session && currentStatus.connected && currentStatus.session_id === workspace.session.session_id) {
        // Keep status fields (cwd, encoding, admin lease and SFTP availability) fresh while
        // preserving the panel-only shell token and renderer for this tab.
        const remoteCwd = typeof currentStatus.cwd === "string" ? currentStatus.cwd : "";
        if (remoteCwd && remoteCwd !== workspace.cwd && !workspace.cwdSyncPending) {
          workspace.cwd = remoteCwd;
          workspace.files = [];
          workspace.cwdRequest += 1;
          if (state.activeWorkspace === workspace && current.kind === "ssh" && currentStatus.sftp_available !== false) {
            activeCwdRefresh = { path: remoteCwd, request: workspace.cwdRequest };
          }
        }
        workspace.session = { ...workspace.session, ...currentStatus, kind: current.kind, device_id: current.id };
      }
    }
    state.selectedIds = new Set([...state.selectedIds].filter(id => knownIds.has(id)));
    if (state.active) {
      const current = state.devices.find(device => device.id === state.active.id);
      if (current) {
        state.active = { ...state.active, ...current };
        if (state.activeWorkspace) state.activeWorkspace.device = state.active;
      }
      else { state.active = null; state.activeWorkspace = null; state.session = null; }
    }
    if (state.activeWorkspace) {
      loadWorkspace(state.activeWorkspace, state.active);
      if (activeCwdRefresh && state.session?.session_id === state.activeWorkspace.session?.session_id) {
        loadFiles(activeCwdRefresh.path, { request: activeCwdRefresh.request });
      }
    }
    renderDevices();
    renderProxy();
    setBridgeStatus(taskPanel ? "当前任务已联动" : standalone ? "本机服务已连接" : demo ? "演示模式" : "MCP 已连接", true);
    updateConnectionControls();
    if (!state.devices.length && !state.firstRunPrompted) showDialog();
    const focusedId = serverSelection?.active_device_id || result.active_device_id;
    if (!state.active && focusedId && selectionSnapshotCurrent) {
      const focused = state.devices.find(device => device.id === focusedId);
      if (focused) await selectDevice(focused, { skipSelectionSync:true });
    }
    if (state.selectionApiSupported === null) await hydrateTargetSelection();
    if (state.active && state.session) refreshProxyStatus({ silent: true });
  } catch (error) { setBridgeStatus(error.message, false); $("device-list").textContent = error.message; }
}
function setBridgeStatus(message, good = false) { $("bridge-status").textContent = message; $("global-dot").className = `dot ${good ? "good" : "warn"}`; }

export { createTerminalTab, refreshDevices, renderDevices, renderSessionTabs, scheduleSelectionSync, setAllDeviceSelection, setBridgeStatus, updateSelectionControls };
