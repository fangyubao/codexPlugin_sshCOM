import { $, state } from "./state.js";
import { TerminalRenderer } from "./terminal/screen.js";
import { demo } from "./api/client.js";

let terminal = new TerminalRenderer($("terminal"));
if (demo) window.__rdaTerminal = terminal;
function log(message, kind = "info") { terminal.appendLog(message, kind); }
function emptyProxyState() { return { active: false, status: "stopped", proxy_id: null, endpoint: null, export_command: null, environment: null, token: null, health: null, cleanupRequired: false, error: null }; }
const WORKSPACE_FIELDS = ["session", "connecting", "shellToken", "rawLine", "cwd", "files", "shellTimer", "polling", "shellWriteQueue", "dragPath", "view", "terminalFocus", "proxy", "cwdRequest", "cwdSyncPending"];
function createWorkspace(device) {
  const renderer = new TerminalRenderer(null);
  return {
    device, session: null, connecting: false, shellToken: null, rawLine: "", cwd: device.workspace || "~", files: [],
    shellTimer: null, polling: false, lastShellPollAt: 0, shellWriteQueue: Promise.resolve(),
    interactiveWriteQueue: [], interactiveQueueBytes: 0, interactiveFlushTimer: null, interactiveFlushPromise: null,
    interactiveInFlight: 0, interactiveInFlightBytes: 0, interactiveEpoch: 0, interactiveDrainWaiters: [],
    interactivePumpActive: false, interactiveFailed: false, interactiveErrorShown: false,
    dragPath: null, view: "terminal", terminalFocus: false,
    proxy: emptyProxyState(), cwdRequest: 0, cwdSyncPending: false, renderer,
  };
}
function ensureWorkspace(device) {
  if (!device || !device.id) return null;
  let workspace = state.workspaces.get(device.id);
  if (!workspace) { workspace = createWorkspace(device); state.workspaces.set(device.id, workspace); }
  workspace.device = { ...workspace.device, ...device };
  if (!workspace.session && device.status?.connected && device.status.session_id) {
    workspace.session = { ...device.status, kind: device.kind, device_id: device.id };
  }
  return workspace;
}
function saveActiveWorkspace(options = {}) {
  const workspace = state.activeWorkspace;
  if (!workspace) return;
  workspace.device = state.active ? { ...workspace.device, ...state.active } : workspace.device;
  for (const field of WORKSPACE_FIELDS) workspace[field] = state[field];
  workspace.renderer = terminal;
  if (options.hideRenderer && workspace.renderer) workspace.renderer.setElement(null);
}
function loadWorkspace(workspace, device) {
  if (!workspace) return;
  state.activeWorkspace = workspace;
  state.active = { ...workspace.device, ...(device || {}) };
  workspace.device = state.active;
  for (const field of WORKSPACE_FIELDS) state[field] = workspace[field];
  if (!(state.shellWriteQueue instanceof Promise)) state.shellWriteQueue = Promise.resolve();
  terminal = workspace.renderer || new TerminalRenderer(null);
  workspace.renderer = terminal;
  terminal.setElement($("terminal"));
  terminal.cursorVisible = Boolean(workspace.session);
  terminal.render();
}
function syncActiveWorkspace() { if (state.activeWorkspace) saveActiveWorkspace(); }
function workspaceForId(deviceId) { return deviceId ? state.workspaces.get(deviceId) || null : null; }
function connectedWorkspaceList() { return [...state.workspaces.values()].filter(item => item.session && item.session.session_id); }

function resetTerminal() {
  terminal = new TerminalRenderer($("terminal"));
}

export { createWorkspace, emptyProxyState, ensureWorkspace, loadWorkspace, log, resetTerminal, saveActiveWorkspace, syncActiveWorkspace, terminal, workspaceForId };
