// Resolve desktop endpoints to stable SSH profile IDs. Never send the Xpra
// address or its credentials to the terminal authentication flow.
import { $, state } from "./state.js";
import { call, standalone, taskPanel } from "./api/client.js";
import { requestConnection, selectDevice } from "./connection.js";
import { renderSessionTabs, scheduleSelectionSync } from "./devices.js";
import { adoptExternalSessionResult } from "./host-events.js";
import { ensureWorkspace, workspaceForId } from "./workspace.js";
import { startPolling, resizeRemoteShell } from "./terminal/poll.js";
import { loadFiles } from "./files.js";
import { desktopUrl } from "./desktop-url.js";

const pending = new Map();
const reconnectTimers = new Map();
let current, revision = 0;
const sshProfiles = () => state.devices.filter(device => device.kind === "ssh");
const byId = id => sshProfiles().find(d => d.id === id);
const identity = d => d && JSON.stringify([d.id, d.host, d.port || 22, d.username || ""]);

function defaultUrl(host) {
  if (typeof host !== "string" || !host || /[\s/\\?#@]/.test(host)) return "";
  const name = host.includes(":") && !host.startsWith("[") ? "[" + host + "]" : host;
  try { return desktopUrl("https://" + name + ":14500/").href; } catch { return ""; }
}

function configuredUrl(device) {
  const saved = device.metadata?.xpra?.url;
  try { return saved ? desktopUrl(saved).href : defaultUrl(device.host); } catch { return ""; }
}

function showProfile(device, note = "") {
  const saved = device?.metadata?.xpra;
  $("desktop-device").value = device?.id || "";
  $("desktop-options").hidden = !device;
  $("desktop-match").textContent = note || (device ?
    "SSH · " + (device.username ? device.username + "@" : "") + device.host + ":" + (device.port || 22) :
    "仅打开桌面。可选择已保存的 SSH 设备，或输入地址自动匹配。");
  for (const flag of ["ssh", "follow", "reconnect"]) $("desktop-" + flag).checked = saved?.[flag] !== false;
  $("desktop-reconnect").disabled = !$("desktop-ssh").checked;
}

export function matchDesktop(url) {
  if (!url) return showProfile(null);
  const profiles = sshProfiles();
  const exact = profiles.filter(d => d.metadata?.xpra?.url && configuredUrl(d) === url.href);
  const matches = exact.length ? exact : profiles.filter(d => {
    if (d.metadata?.xpra?.url) return false;
    const base = defaultUrl(d.host);
    return base && new URL(base).hostname === url.hostname;
  });
  if (matches.length === 1) return showProfile(matches[0]);
  showProfile(null, matches.length ? "匹配到多个账号，请选择 SSH 设备。未选择时只打开桌面。" :
    "没有唯一匹配的 SSH 设备。可手动选择，或仅打开桌面。");
}

export function prepareDesktop(host, id) {
  const select = $("desktop-device");
  select.replaceChildren(new Option("仅打开桌面", ""));
  for (const d of sshProfiles()) select.add(new Option(d.name + " · " + (d.username ? d.username + "@" : "") + d.host + ":" + (d.port || 22), d.id));
  const device = byId(id);
  const url = device ? configuredUrl(device) : defaultUrl(host);
  $("desktop-url").value = url;
  if (device) showProfile(device);
  else matchDesktop(url && new URL(url));
  select.onchange = () => {
    const selected = byId(select.value);
    const field = $("desktop-url");
    if (selected && (!field.value || !field.dataset.custom)) field.value = configuredUrl(selected);
    showProfile(selected);
    $("desktop-url").dispatchEvent(new Event("change"));
  };
  delete $("desktop-url").dataset.custom;
  $("desktop-ssh").onchange = () => { $("desktop-reconnect").disabled = !$("desktop-ssh").checked; };
}

export function desktopOptions() {
  const d = byId($("desktop-device").value);
  return {
    id:d?.id || "", identity:identity(d), name:d?.name || "",
    ssh:!!d && $("desktop-ssh").checked, follow:!d || $("desktop-follow").checked,
    reconnect:!!d && $("desktop-ssh").checked && $("desktop-reconnect").checked,
    error:"", failed:false,
  };
}

function bound(tab) {
  const device = byId(tab.id);
  return device && identity(device) === tab.identity ? device : null;
}

function draw() {
  const tab = current;
  if (!tab) return;
  const d = bound(tab);
  const ws = d && workspaceForId(d.id);
  const status = $("desktop-link-status");
  const live = !!(ws?.session?.connected && ws.shellToken);
  const busy = d && (pending.has(d.id) || ws?.connecting || reconnectTimers.has(d.id));
  status.dataset.state = live ? "live" : busy ? "pending" : tab.error ? "failed" : "";
  status.textContent = !d ? (tab.id ? "SSH 配置已变更，请重新关联" : "仅桌面 · 未关联 SSH") :
    live ? "SSH 已连接 · " + d.name : busy ? "SSH 连接中 · " + d.name :
    tab.error ? "SSH 失败 · " + tab.error.slice(0, 85) : "SSH 未连接 · " + d.name;
  status.title = tab.error || status.textContent;
  $("desktop-retry").hidden = !d || live || !!busy;
  $("desktop-retry").textContent = tab.error ? "重试 SSH" : "连接 SSH";
  const targets = state.devices.filter(device => state.selectedIds.has(device.id));
  const focused = state.devices.find(device => device.id === (state.desktopFocus ?? state.active?.id));
  const label = standalone && !taskPanel ? "本地目标" : "Agent";
  const agent = $("desktop-agent");
  agent.textContent = label + " · " + (state.selectionApiSupported === false ? "未同步" :
    state.selectionDirty ? "同步中…" : targets.length ? "已选 " + targets.length + " 台" :
    focused ? focused.name + (workspaceForId(focused.id)?.session?.connected ? "" : "（离线）") : "无目标");
  agent.title = (targets.length ? targets.map(t => t.name).join("、") : agent.textContent) +
    (standalone && !taskPanel ? " · 独立网页仅供接入此服务的 Agent 使用" : "");
}

// Connect in the tab's own workspace. A late reply may populate its terminal,
// but never changes the currently focused desktop or the checked set.
async function attachShell(tab, device, interactive) {
  const ws = ensureWorkspace(device);
  if (ws.session?.connected && ws.shellToken) return;
  const sameDevice = () => !tab.disconnected && !!bound(tab) && workspaceForId(tab.id) === ws;
  const canPrompt = () => sameDevice() && !tab.removed &&
    (!interactive || current === tab && $("desktop-view").open);
  const existing = ws.session;
  const session = existing || await requestConnection(device, canPrompt, interactive);
  if (!session?.session_id || !session.connected || session.device_id !== device.id || session.kind !== "ssh")
    throw new Error("未确认设备身份或 SSH 连接。");
  const releaseUnused = async () => {
    if (!existing && !session.reused && ![...state.workspaces.values()].some(item => item.session?.session_id === session.session_id)) {
      await call("remote_disconnect", { session_id:session.session_id }).catch(() => {});
    }
  };
  if (!sameDevice()) return releaseUnused();
  let result;
  try {
    result = await call("remote_open_shell", { session_id: session.session_id });
    if (!result?.panel_token || result.shell_open === false || result.session_id && result.session_id !== session.session_id)
      throw new Error("无法打开 SSH 终端，请重试。");
  } catch (error) {
    await releaseUnused();
    throw error;
  }
  if (!sameDevice() || ws.session && ws.session.session_id !== session.session_id) return releaseUnused();
  if (!ws.session) ws.cwd = session.cwd || device.workspace || "~";
  adoptExternalSessionResult(session);
  adoptExternalSessionResult({ session_id:session.session_id, shell_open:true }, { panel_token:result.panel_token });
  startPolling(ws);
  if (ws === state.activeWorkspace) {
    resizeRemoteShell();
    if (session.sftp_available !== false) void loadFiles(ws.cwd);
  }
}

function connectTab(tab, interactive) {
  const d = bound(tab);
  if (!d) return;
  const ws = workspaceForId(d.id);
  if (ws?.session?.connected && ws.shellToken || ws?.connecting) return draw();
  tab.error = "";
  tab.failed = false;
  let job = pending.get(d.id);
  if (!job) {
    job = attachShell(tab, d, interactive).finally(() => { pending.delete(d.id); renderSessionTabs(); });
    pending.set(d.id, job);
  }
  draw();
  return job.catch(error => {
    tab.error = String(error.message || error);
    tab.failed = true;
  }).finally(draw);
}

export async function activateLink(tab) {
  const epoch = ++revision;
  const isCurrent = () => current === tab && revision === epoch && $("desktop-view").open;
  current = tab;
  const d = bound(tab);
  state.desktopFocus = tab.follow ? d?.id || "" : null;
  void scheduleSelectionSync(true).then(draw);
  draw();
  if (!d) return;
  if (tab.follow && state.active?.id !== d.id) {
    if (!await selectDevice(d, { skipSelectionSync:true, isCurrent }) || !isCurrent()) return;
  }
  if (tab.ssh && !tab.failed && !reconnectTimers.has(d.id)) await connectTab(tab, true);
  if (isCurrent()) draw();
}

export function releaseFocus() {
  if (!current) return;
  current = null;
  revision++;
  state.desktopFocus = null;
  void scheduleSelectionSync(true);
}

export function dropLink(tab, disconnected = false) {
  tab.removed = true;
  tab.disconnected = disconnected;
  if (reconnectTimers.get(tab.id)?.tab === tab) {
    clearTimeout(reconnectTimers.get(tab.id).timer);
    reconnectTimers.delete(tab.id);
  }
}

export function reconnectTab(tab) {
  if (!tab || !bound(tab)) return draw();
  tab.failed = true;
  tab.error = "连接已中断";
  if (!tab.reconnect || reconnectTimers.has(tab.id)) return draw();
  const timer = setTimeout(async () => {
    reconnectTimers.delete(tab.id);
    if (!tab.removed && bound(tab)) {
      tab.failed = false;
      await connectTab(tab, false);
    }
  }, 1300);
  reconnectTimers.set(tab.id, { tab, timer });
  draw();
}

export function initDesktopLink() {
  $("desktop-retry").onclick = () => {
    if (!current) return;
    current.failed = false;
    void connectTab(current, true);
  };
  // Updates can also originate from a host event or a manual terminal login.
  new MutationObserver(draw).observe($("agent-scope"), { childList:true });
}
