import { $, state } from "./state.js";
import { clearSessionState, markActiveDisconnected, updateConnectionControls } from "./connection.js";
import { emptyProxyState, ensureWorkspace, loadWorkspace, syncActiveWorkspace, workspaceForId } from "./workspace.js";
import { loadFiles, renderFiles } from "./files.js";
import { renderDevices, renderSessionTabs, updateSelectionControls } from "./devices.js";
import { stopPolling } from "./terminal/poll.js";

function workspaceBySessionId(sessionId) {
  if (!sessionId) return null;
  return [...state.workspaces.values()].find(workspace => workspace.session?.session_id === sessionId) || null;
}
function syncExternalWorkspaceCwd(sessionId, cwd, deviceId = null) {
  if (typeof cwd !== "string" || !cwd.trim()) return;
  const workspace = (sessionId && workspaceBySessionId(sessionId)) || (deviceId && workspaceForId(deviceId));
  if (!workspace || (sessionId && workspace.session?.session_id !== sessionId) || workspace.cwdSyncPending) return;
  const nextCwd = cwd.trim();
  if (workspace.session) workspace.session = { ...workspace.session, cwd: nextCwd };
  if (workspace.cwd === nextCwd && workspace.files.length) return;
  workspace.cwd = nextCwd;
  workspace.files = [];
  workspace.cwdRequest += 1;
  if (workspace !== state.activeWorkspace) return;
  state.cwd = nextCwd;
  state.files = [];
  state.cwdRequest = workspace.cwdRequest;
  $("cwd").textContent = nextCwd;
  renderFiles();
  if (workspace.session?.kind === "ssh" && workspace.session.sftp_available !== false) {
    const request = workspace.cwdRequest;
    void loadFiles(nextCwd, { request }).then(() => {
      if (state.activeWorkspace === workspace && state.cwdRequest === request) syncActiveWorkspace();
    });
  }
}
function adoptExternalSessionResult(output, appMeta = {}) {
  if (!output || typeof output !== "object") return;
  const sessionId = output.session_id || output.sessionId;
  let workspace = output.device_id ? workspaceForId(output.device_id) : workspaceBySessionId(sessionId);
  const device = output.device_id ? state.devices.find(item => item.id === output.device_id) : workspace?.device;
  // A model-initiated remote_connect should appear as a new tab without stealing the tab
  // currently being used by the developer.  The next refresh/open-shell action will attach
  // the panel capability and file outline when the user focuses it.
  if (device && sessionId && output.connected === true) {
    workspace = ensureWorkspace({ ...device, status: { ...(device.status || {}), ...output, connected: true, session_id: sessionId } });
    if (workspace.session?.session_id && workspace.session.session_id !== sessionId) {
      stopPolling(workspace);
      workspace.shellToken = null;
      workspace.proxy = emptyProxyState();
      workspace.rawLine = "";
      workspace.files = [];
    }
    workspace.session = { ...(workspace.session || {}), ...output, session_id: sessionId, device_id: device.id, kind: output.kind || device.kind, connected: true };
    workspace.connecting = false;
    state.devices = state.devices.map(item => item.id === device.id ? { ...item, status: { ...(item.status || {}), ...output, connected: true, session_id: sessionId } } : item);
    if (workspace === state.activeWorkspace) {
      loadWorkspace(workspace, workspace.device);
      updateConnectionControls();
    }
    renderDevices();
    renderSessionTabs();
  }
  if (workspace && sessionId && output.shell_open) {
    const panelToken = appMeta.remote_shell?.panel_token || appMeta.panel_token;
    if (panelToken) workspace.shellToken = panelToken;
    if (workspace === state.activeWorkspace) {
      loadWorkspace(workspace, workspace.device);
      updateConnectionControls();
    }
  }
  if (workspace && sessionId && (output.connected === false || output.disconnected === true)) {
    stopPolling(workspace);
    workspace.session = null;
    workspace.shellToken = null;
    workspace.proxy = emptyProxyState();
    workspace.rawLine = "";
    workspace.files = [];
    workspace.cwdSyncPending = false;
    workspace.cwdRequest += 1;
    state.devices = state.devices.map(item => item.id === workspace.device.id ? { ...item, status: { ...(item.status || {}), connected: false, session_id: null, device_id: item.id, kind: item.kind } } : item);
    if (workspace === state.activeWorkspace) {
      markActiveDisconnected();
      clearSessionState();
    } else {
      renderDevices();
      renderSessionTabs();
    }
  }
  // Tool-result notifications are the only immediate signal available when the model
  // changes a remote directory or runs a batch command outside this panel.  Update the
  // matching workspace (never the focused tab by accident) and lazily reload its SFTP tree.
  syncExternalWorkspaceCwd(sessionId, output.cwd, output.device_id);
}

function processToolResult(output, appMeta) {
  adoptExternalSessionResult(output, appMeta);
  const selection = output && (output.selection || output.target_selection);
  // A notification can arrive while a local checkbox edit is waiting for its debounced
  // write, or while the corresponding response is in flight.  Let the local revision win
  // in that window; the direct call response will reconcile it once the write completes.
  if (selection && !state.selectionDirty && !state.selectionSyncTimer) {
    const ids = selection.device_ids || selection.selected_device_ids;
    if (Array.isArray(ids)) {
      const known = new Set(state.devices.map(device => device.id));
      state.selectedIds = new Set(ids.filter(id => known.size === 0 || known.has(id)));
      state.selectionWriteEpoch += 1;
      updateSelectionControls();
    }
  }
  if (output && output.devices) {
    state.devices = output.devices;
    renderDevices();
  }
}

export { adoptExternalSessionResult, processToolResult };
