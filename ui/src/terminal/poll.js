import { $, state } from "../state.js";
import { call } from "../api/client.js";
import { syncActiveWorkspace, terminal } from "../workspace.js";

let onShellDisconnect;
function setShellDisconnectHandler(handler) { onShellDisconnect = handler; }

// A UART has a single input/output stream, unlike SSH or USB ADB.
export function serialReserved(workspace) {
  const session = workspace?.session;
  return session?.kind === "serial" && (workspace.xpraSerialSession === session.session_id || session.xpra_agent_busy);
}

async function pollShell(workspace = state.activeWorkspace) {
  if (!workspace) return;
  const session = workspace.session;
  const sessionId = session?.session_id;
  if (!session || workspace.polling || serialReserved(workspace)) return;
  const now = Date.now();
  const minimumDelay = workspace === state.activeWorkspace ? 55 : 300;
  if (now - (workspace.lastShellPollAt || 0) < minimumDelay) return;
  workspace.lastShellPollAt = now;
  workspace.polling = true;
  try {
    // Keep the active poll short so an in-flight read never monopolises the MCP
    // bridge while the user is typing. A subsequent tick picks up the rest of the
    // PTY stream; inactive tabs retain the longer wait to avoid idle traffic.
    const waitMs = workspace === state.activeWorkspace ? 20 : 45;
    const result = await call("remote_shell_read", {
      session_id: sessionId,
      max_bytes: 65536,
      wait_ms: waitMs,
      // The backend's low-latency mode drains bytes already buffered by the PTY without
      // sleeping in the stdio dispatcher. This keeps detached key writes flowing even on a
      // high-RTT bridge; inactive tabs retain the ordinary long-poll behaviour.
      ...(workspace === state.activeWorkspace ? { low_latency: true } : {}),
    });
    if (workspace.session?.session_id === sessionId && result.output && workspace.renderer) workspace.renderer.appendStream(result.output);
  } catch (error) {
    if (workspace.session?.session_id === sessionId && !serialReserved(workspace)) {
      if (workspace.renderer) workspace.renderer.appendLog(error.message || String(error), "err");
      stopPolling(workspace);
      if (session.kind === "adb") {
        void call("remote_disconnect", { session_id: sessionId }).catch(() => {});
        onShellDisconnect(sessionId);
      } else if (session.kind === "ssh") {
        let status;
        try { status = await call("remote_session_status", { session_id: sessionId }); }
        catch (checkError) {
          if (/unknown session|session is disconnected/i.test(checkError.message)) status = { connected:false, explicit:true };
        }
        if (workspace.session?.session_id !== sessionId) return;
        if (status?.connected === false) {
          onShellDisconnect(sessionId, status.explicit ? null : session.device_id || workspace.device.id);
          if (status.explicit) document.dispatchEvent(new CustomEvent("rda-disconnect", { detail:workspace.device.id }));
        } else if (!workspace.shellTimer) {
          startPolling(workspace);
          workspace.lastShellPollAt = Date.now() + 1000;
        }
      }
    }
  } finally {
    workspace.polling = false;
    if (workspace === state.activeWorkspace) { state.polling = false; syncActiveWorkspace(); }
  }
}
function startPolling(workspace = state.activeWorkspace) {
  if (!workspace || !workspace.session || serialReserved(workspace)) return;
  stopPolling(workspace);
  workspace.polling = false;
  // Keep the focused terminal responsive without multiplying idle traffic across every
  // background tab. The poller itself dynamically throttles inactive workspaces.
  workspace.lastShellPollAt = 0;
  workspace.shellTimer = setInterval(() => pollShell(workspace), 55);
  if (workspace === state.activeWorkspace) { state.shellTimer = workspace.shellTimer; state.polling = false; syncActiveWorkspace(); }
}
function stopPolling(workspace = state.activeWorkspace) {
  if (!workspace) return;
  if (workspace.shellTimer) clearInterval(workspace.shellTimer);
  workspace.shellTimer = null;
  workspace.polling = false;
  if (workspace === state.activeWorkspace) { state.shellTimer = null; state.polling = false; }
}
let resizeTimer = null;
const metric = document.createElement("canvas").getContext("2d");
function resizeRemoteShell() {
  if (!state.session) return;
  const surface = $("terminal");
  if (!surface || surface.clientWidth < 40 || surface.clientHeight < 40) return;
  const style = getComputedStyle(surface);
  const fontSize = Number.parseFloat(style.fontSize) || 12;
  const lineHeight = Number.parseFloat(style.lineHeight) || fontSize * 1.45;
  metric.font = style.font || (fontSize + "px " + style.fontFamily);
  const charWidth = metric.measureText("0").width || fontSize * 0.60;
  const width = Math.max(20, Math.floor((surface.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)) / charWidth));
  const height = Math.max(4, Math.floor((surface.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)) / lineHeight));
  $("terminal-size").textContent = width + " × " + height;
  const generation = state.generation;
  const sessionId = state.session.session_id;
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    if (state.generation !== generation || state.session?.session_id !== sessionId || surface.clientWidth < 40) return;
    call("remote_shell_resize", { session_id: sessionId, width, height }).catch(() => {});
  }, 120);
}
// Keep the visual viewport and the remote PTY in sync.  In an embedded side panel the
// terminal can become shorter after output was rendered; the browser keeps the previous
// scrollTop in that case, so the newest rows would sit below the fold unless we re-pin it.
const handleTerminalResize = () => { resizeRemoteShell(); terminal?.keepAtBottom(); };
if (typeof ResizeObserver === "function") new ResizeObserver(handleTerminalResize).observe($("terminal"));
window.addEventListener("resize", handleTerminalResize, { passive: true });

export { resizeRemoteShell, setShellDisconnectHandler, startPolling, stopPolling };
