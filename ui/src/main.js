import { $, state } from "./state.js";
import { applyProxyToTerminal, copyProxyEndpoint, refreshProxyStatus, renderProxy, startProxy, stopProxy } from "./proxy.js";
import {
  beginTerminalSelection, finishTerminalSelection, focusTerminalSurface, hideTerminalContextMenu,
  pasteFromTerminalClipboard, selectAllTerminalText, showTerminalContextMenu, terminalMenuCopy,
  terminalSelectionFrame, trackTerminalSelection,
} from "./terminal/clipboard.js";
import { bridgeReady, demo, hostCall, openai, parseResult, standalone, subscribeToTools } from "./api/client.js";
import { changeDir, loadFiles, setFileDownloadHandler } from "./files.js";
import { clearSessionState, closeWorkspace, connect, disconnect, selectDevice, setView, togglePrivilege, updateConnectionControls } from "./connection.js";
import { connectSelectedDevices, openBatchDialog, runBatchCommand } from "./batch.js";
import { bindDeviceActions, createTerminalTab, refreshDevices, renderDevices, setAllDeviceSelection, setBridgeStatus, updateSelectionControls } from "./devices.js";
import { initLayout } from "./layout.js";
import { initXpraCheck } from "./xpra-check.js";
import { initXpraViewer, openViewer, desktopConnectionLost } from "./xpra-viewer.js";
import { downloadDragged, startTransfer } from "./transfers.js";
import { installDropUpload } from "./drop-upload.js";
import { handleImeBeforeInput, handleImeCompositionEnd, handleImeCompositionStart, handleImeCompositionUpdate, handleImeInput, resetImeState } from "./terminal/ime.js";
import { handleTerminalSurfaceKeydown, handleTerminalSurfacePaste } from "./terminal/input.js";
import { setShellDisconnectHandler, stopPolling } from "./terminal/poll.js";
import { log, terminal } from "./workspace.js";
import { maskPasswords, resetCredentialForm, showError } from "./dialogs.js";
import { adoptExternalSessionResult, processToolResult } from "./host-events.js";
import { restoreTerminalSelection } from "./terminal/selection.js";
import { saveDevice, showDialog, toggleKind } from "./device-form.js";

bindDeviceActions({ clearSessionState, closeWorkspace, connect, disconnect, selectDevice, showDialog, updateConnectionControls });
initLayout({ showDialog, setView, updateSelectionControls, focusTerminalSurface });
initXpraViewer();
initXpraCheck(openViewer, togglePrivilege);
let handedOff = false;
document.addEventListener("rda-task-handoff", () => {
  handedOff = true;
  for (const workspace of state.workspaces.values()) stopPolling(workspace);
  setBridgeStatus("转到联动面板，刷新可恢复", true);
});
setFileDownloadHandler((file, nativeDrag = false) => startTransfer("download", file.type, file.path, nativeDrag));
setShellDisconnectHandler((sessionId, deviceId) => {
  adoptExternalSessionResult({ session_id: sessionId, disconnected: true });
  if (deviceId) desktopConnectionLost(deviceId);
});

async function requestWorkspaceMode(silent = false) {
  if (!openai || typeof openai.requestDisplayMode !== "function") {
    if (!silent) log("当前宿主不支持侧边驻留，面板仍可在当前视图使用。", "info");
    return false;
  }
  try {
    await openai.requestDisplayMode({ mode: "fullscreen" });
    if (!silent) log("已请求 Codex 在侧边打开远程工作区。", "info");
    return true;
  } catch (error) {
    if (!silent) log(`侧边显示请求未被宿主接受：${error.message || error}`, "err");
    return false;
  }
}
$("refresh").onclick = async () => {
  await refreshDevices();
  if (handedOff && state.active) await selectDevice(state.active);
  handedOff = false;
};
$("add").onclick = () => showDialog();
$("select-all").onchange = event => setAllDeviceSelection(Boolean(event.target.checked));
$("connect-selected").onclick = connectSelectedDevices;
$("batch-command").onclick = openBatchDialog;
$("dock").onclick = () => requestWorkspaceMode(false);
$("connect").onclick = connect;
$("disconnect").onclick = disconnect;
$("privilege").onclick = togglePrivilege;
$("new-terminal").onclick = () => { createTerminalTab().catch(error => log(`新建终端失败：${error.message || error}`, "err")); };
// Do not focus the transparent IME textarea from mousedown: doing so before the browser
// establishes the native range prevents drag selection.  Focus it only for a plain click.
$("terminal").onclick = event => {
  if (state.terminalSelectionMoved) return;
  focusTerminalSurface();
};
$("terminal").onmousedown = beginTerminalSelection;
$("terminal").oncontextmenu = showTerminalContextMenu;
$("terminal").onfocus = () => { state.terminalFocus = true; if (terminal) terminal.cursorVisible = true; };
$("terminal").onkeydown = handleTerminalSurfaceKeydown;
$("terminal").onpaste = handleTerminalSurfacePaste;
$("terminal-ime").onkeydown = handleTerminalSurfaceKeydown;
$("terminal-ime").onpaste = handleTerminalSurfacePaste;
$("terminal-ime").onfocus = () => { state.terminalFocus = true; };
const terminalIme = $("terminal-ime");
const terminalImeEventHandlers = new Map([
  ["compositionstart", handleImeCompositionStart],
  ["compositionupdate", handleImeCompositionUpdate],
  ["compositionend", handleImeCompositionEnd],
  ["beforeinput", handleImeBeforeInput],
  ["input", handleImeInput],
]);
// Current Windows WebView2 can expose compositionend to a document capture listener while
// silently skipping the textarea's oncompositionend property callback.  Route all IME
// lifecycle events from capture phase so the committed candidate can never disappear
// between TSF and remote_shell_write.
function routeTerminalImeEvent(event) {
  const path = typeof event.composedPath === "function" ? event.composedPath() : [];
  if (event.target !== terminalIme && !path.includes(terminalIme)) return;
  terminalImeEventHandlers.get(event.type)?.(event);
}
for (const eventName of terminalImeEventHandlers.keys()) {
  document.addEventListener(eventName, routeTerminalImeEvent, true);
}
$("terminal-ime").onblur = () => {
  // A focus transition can be caused by WebView2 while TSF is finishing a candidate.
  // Flush the retained commit before clearing the IME state instead of losing the text.
  resetImeState({ flushPending: true });
  state.terminalFocus = false;
};
document.addEventListener("mousemove", trackTerminalSelection, { passive: true });
document.addEventListener("mouseup", finishTerminalSelection, { passive: true });
document.addEventListener("mousedown", event => {
  const menu = $("terminal-context-menu");
  if (!state.terminalContextMenuOpen || menu?.contains(event.target)) return;
  hideTerminalContextMenu({ clearSnapshot: true });
}, true);
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && state.terminalContextMenuOpen) {
    event.preventDefault();
    hideTerminalContextMenu({ clearSnapshot: true });
  }
}, true);
window.addEventListener("blur", () => { hideTerminalContextMenu(); finishTerminalSelection(); });
$("terminal-menu-copy").onclick = terminalMenuCopy;
$("terminal-menu-paste").onclick = () => {
  hideTerminalContextMenu();
  void pasteFromTerminalClipboard({ preferHost: true, preferNative: true }).finally(() => focusTerminalSurface({ deferRender: true }));
};
$("terminal-menu-select-all").onclick = () => {
  const selected = selectAllTerminalText();
  hideTerminalContextMenu();
  if (selected) {
    // Keep the terminal itself focused.  Focusing the transparent IME textarea here clears
    // the native highlight in WebView2, which makes a subsequent Ctrl+C appear ineffective.
    const surface = $("terminal");
    try { surface.focus({ preventScroll: true }); } catch { surface.focus(); }
    terminalSelectionFrame(() => restoreTerminalSelection(surface, state.terminalContextSnapshot));
  }
};
$("vpn-ip").oninput = event => { if (state.activeWorkspace) state.activeWorkspace.vpnIp = event.target.value; };
$("proxy-start").onclick = startProxy;
$("proxy-stop").onclick = stopProxy;
$("proxy-refresh").onclick = () => refreshProxyStatus({ silent: false });
$("proxy-copy").onclick = copyProxyEndpoint;
$("proxy-apply").onclick = applyProxyToTerminal;
renderProxy();
$("device-close").onclick = $("device-cancel").onclick = () => $("device-dialog").close("cancel");
$("device-dialog").onclose = () => {
  if (!$("device-dialog").open) resetCredentialForm($("device-form"));
};
$("secret-cancel").onclick = () => $("secret-dialog").close("cancel");
$("device-form").elements.kind.onchange = () => {
  maskPasswords($("device-form"));
  toggleKind();
};
$("device-form").onsubmit = saveDevice;
$("batch-form").onsubmit = runBatchCommand;
$("batch-close").onclick = () => $("batch-dialog").close();
$("up").onclick = () => { if (state.cwd && state.cwd !== "/") changeDir(state.cwd.replace(/\/+$/, "").replace(/\/[^/]+$/, "") || "/"); };
$("reload-files").onclick = () => loadFiles(state.cwd);
document.querySelectorAll("#view-tabs [data-view]").forEach(button => {
  button.onclick = () => {
    setView(button.dataset.view);
    if (state.view === "terminal") focusTerminalSurface();
  };
});
installDropUpload();
$("download-drop").ondragover = e => {
  if (!state.dragPath || state.dragPath.sessionId !== state.session?.session_id) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = "copy";
  $("download-drop").classList.add("over");
};
$("download-drop").ondragleave = () => $("download-drop").classList.remove("over");
$("download-drop").ondrop = e => {
  e.preventDefault();
  $("download-drop").classList.remove("over");
  if (state.dragPath && state.dragPath.sessionId === state.session?.session_id &&
      e.dataTransfer.getData("application/x-rda-session") === state.dragPath.key) downloadDragged();
};
function seedToolOutput() {
  const initial = openai && (openai.toolOutput || openai.toolResponseMetadata);
  const output = parseResult(initial);
  if (output && output.devices) { state.devices = output.devices; }
  const selection = output?.selection || output?.target_selection;
  const ids = selection?.device_ids || selection?.selected_device_ids;
  if (Array.isArray(ids)) state.selectedIds = new Set(ids);
  if (output && output.devices) renderDevices();
}
async function startPanel() {
  $("dock").hidden = typeof openai?.requestDisplayMode !== "function";
  if (standalone) {
    $("dock").hidden = true;
    setBridgeStatus("本机服务已连接", true);
    seedToolOutput();
    renderProxy();
    await refreshDevices();
    return;
  }
  const ready = await bridgeReady;
  if (ready) {
    setBridgeStatus("MCP Apps 已连接", true);
    await requestWorkspaceMode(true);
  } else if (hostCall) {
    setBridgeStatus("兼容桥接已连接", true);
  } else if (demo) {
    setBridgeStatus("演示模式", true);
  } else {
    setBridgeStatus("等待 Codex MCP Apps 桥接", false);
  }
  seedToolOutput();
  renderProxy();
  await refreshDevices();
}
subscribeToTools(processToolResult);
startPanel();
