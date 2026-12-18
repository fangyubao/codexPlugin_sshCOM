import { call, cancelPendingInput, demo, dispatchInteractiveFast } from "../api/client.js";
import { log } from "../workspace.js";
import { showError } from "../dialogs.js";
import { state } from "../state.js";
import { serialReserved } from "./poll.js";

const INTERACTIVE_MAX_IN_FLIGHT = 4;
const INTERACTIVE_MAX_PENDING_BYTES = 64 * 1024;
const INTERACTIVE_BATCH_BYTES = 256;
function notifyInteractiveAck(options, ok, error = "") {
  if (typeof options.onAck === "function") options.onAck(Boolean(ok), error || "");
}
function writeTerminalImmediate(data, options = {}, targetWorkspace = state.activeWorkspace) {
  const workspace = targetWorkspace || state.activeWorkspace;
  const session = workspace?.session || (workspace === state.activeWorkspace ? state.session : null);
  if (!session || !data) { notifyInteractiveAck(options, false, "终端会话已断开"); return Promise.resolve(false); }
  const payload = String(data);
  const panelToken = workspace?.shellToken || (workspace === state.activeWorkspace ? state.shellToken : null);
  const sessionId = session.session_id;
  // Key events can arrive faster than an MCP round trip. Serialize writes so control bytes
  // (for example Ctrl-C followed by Enter) reach the PTY in the same order as the user.
  const send = async () => {
    try {
      if (workspace?.session?.session_id !== sessionId && !(workspace === state.activeWorkspace && state.session?.session_id === sessionId)) {
        notifyInteractiveAck(options, false, "终端会话已切换");
        return false;
      }
      if (serialReserved(workspace)) {
        notifyInteractiveAck(options, false, "远程桌面任务正在使用串口");
        return false;
      }
      const writeArgs = { session_id: sessionId, data: payload };
      if (!panelToken && !demo) throw new Error("当前面板没有拿到终端 capability，请重新打开远程连接面板。");
      if (panelToken) {
        writeArgs.interactive = true;
        writeArgs.panel_token = panelToken;
      }
      if (options.fast && panelToken) {
        const detached = dispatchInteractiveFast(writeArgs, workspace);
        if (detached) {
          detached.ack.then(outcome => {
            notifyInteractiveAck(options, outcome.ok, outcome.error || "");
            if (!outcome.ok && !options.onAck) {
              const message = `终端输入发送失败：${outcome.error || "远程终端未确认已接收输入"}`;
              if (workspace === state.activeWorkspace) log(message, "err"); else workspace?.renderer?.appendLog(message, "err");
              if (options.notify) showError(outcome.error || "远程终端未确认已接收输入", "终端输入发送失败");
            }
          });
          // The request has been handed to the host. Do not make the browser wait for its
          // response; the acknowledgement is consumed by the interactive write window.
          return true;
        }
      }
      const result = await call("remote_shell_write", writeArgs);
      if (result?.needs_confirmation) {
        throw new Error(result.reason || "该终端输入需要重新确认；请重新打开远程面板后再试。");
      }
      if (result && result.bytes_written === undefined && !demo) {
        throw new Error("远程终端未确认已接收输入，请重新打开面板后再试。");
      }
      if (options.echo) {
        const message = options.echo === true ? payload.replace(/\r/g, "\\r").replace(/\n/g, "\\n") : options.echo;
        if (workspace === state.activeWorkspace) log(message, "cmd"); else workspace?.renderer?.appendLog(message, "cmd");
      }
      notifyInteractiveAck(options, true);
      return true;
    } catch (error) {
      notifyInteractiveAck(options, false, error.message || String(error));
      const message = `终端输入发送失败：${error.message || error}`;
      if (workspace === state.activeWorkspace) log(message, "err"); else workspace?.renderer?.appendLog(message, "err");
      if (options.notify) showError(error.message || error, "终端输入发送失败");
      return false;
    }
  };
  const prior = workspace?.shellWriteQueue instanceof Promise ? workspace.shellWriteQueue : Promise.resolve();
  const queued = prior.then(send, send);
  const settled = queued.catch(() => false);
  if (workspace) workspace.shellWriteQueue = settled;
  if (!workspace || workspace === state.activeWorkspace) state.shellWriteQueue = settled;
  return queued;
}
// Printable PTY input is sent through a detached, bounded window.  The old implementation
// awaited one MCP response before allowing the next batch, which made high-RTT links feel
// like a relay.  Four small batches may cross the bridge concurrently; the queue is capped
// so a stuck host cannot grow browser memory without bound.
function reportInteractiveFailure(workspace, error, notify = true) {
  const message = error || "远程终端未确认已接收输入，请重新打开面板后再试。";
  if (workspace === state.activeWorkspace) log(`终端输入发送失败：${message}`, "err"); else workspace?.renderer?.appendLog(`终端输入发送失败：${message}`, "err");
  if (notify && workspace === state.activeWorkspace && !workspace.interactiveErrorShown) {
    workspace.interactiveErrorShown = true;
    showError(message, "终端输入发送失败");
  }
}
function resolveInteractiveDrain(workspace) {
  if (!workspace || workspace.interactiveWriteQueue?.length || workspace.interactiveInFlight) return;
  const ok = !workspace.interactiveFailed;
  const waiters = workspace.interactiveDrainWaiters?.splice(0) || [];
  waiters.forEach(resolve => resolve(ok));
}
function waitForInteractiveDrain(workspace) {
  if (!workspace) return Promise.resolve(true);
  if (!workspace.interactiveWriteQueue?.length && !workspace.interactiveInFlight) return Promise.resolve(!workspace.interactiveFailed);
  return new Promise(resolve => { workspace.interactiveDrainWaiters ||= []; workspace.interactiveDrainWaiters.push(resolve); });
}
function takeInteractiveBatch(workspace) {
  const batch = [];
  let bytes = 0;
  while (workspace.interactiveWriteQueue?.length) {
    const item = workspace.interactiveWriteQueue[0];
    const size = String(item.data || "").length;
    if (batch.length && bytes + size > INTERACTIVE_BATCH_BYTES) break;
    workspace.interactiveWriteQueue.shift();
    workspace.interactiveQueueBytes = Math.max(0, (workspace.interactiveQueueBytes || 0) - size);
    batch.push(item);
    bytes += size;
  }
  return { batch, payload: batch.map(item => item.data).join(""), bytes };
}
function completeInteractiveBatch(workspace, batch, bytes, epoch, ok, error = "") {
  if (!workspace || epoch !== workspace.interactiveEpoch) return;
  workspace.interactiveInFlight = Math.max(0, (workspace.interactiveInFlight || 0) - 1);
  workspace.interactiveInFlightBytes = Math.max(0, (workspace.interactiveInFlightBytes || 0) - bytes);
  batch.forEach(item => item.resolve(Boolean(ok)));
  if (!ok) {
    workspace.interactiveFailed = true;
    const pending = workspace.interactiveWriteQueue?.splice(0) || [];
    workspace.interactiveQueueBytes = 0;
    pending.forEach(item => item.resolve(false));
    reportInteractiveFailure(workspace, error, batch.some(item => item.notify));
  }
  pumpInteractiveWrites(workspace);
  resolveInteractiveDrain(workspace);
}
function pumpInteractiveWrites(workspace) {
  if (!workspace || workspace.interactivePumpActive || workspace.interactiveFailed || !workspace.session) return;
  workspace.interactivePumpActive = true;
  try {
    while (workspace.interactiveWriteQueue?.length && (workspace.interactiveInFlight || 0) < INTERACTIVE_MAX_IN_FLIGHT) {
      const { batch, payload, bytes } = takeInteractiveBatch(workspace);
      if (!batch.length || !payload) break;
      const epoch = workspace.interactiveEpoch;
      workspace.interactiveInFlight = (workspace.interactiveInFlight || 0) + 1;
      workspace.interactiveInFlightBytes = (workspace.interactiveInFlightBytes || 0) + bytes;
      let completed = false;
      const finish = (ok, error = "") => {
        if (completed) return;
        completed = true;
        completeInteractiveBatch(workspace, batch, bytes, epoch, ok, error);
      };
      const accepted = writeTerminalImmediate(payload, { fast: true, notify: false, onAck: finish }, workspace);
      Promise.resolve(accepted).then(ok => { if (!completed && !ok) finish(false, "远程终端未确认已接收输入"); });
    }
  } finally {
    workspace.interactivePumpActive = false;
  }
  resolveInteractiveDrain(workspace);
}
function flushInteractiveWrites(workspace = state.activeWorkspace, options = {}) {
  if (!workspace) return Promise.resolve(true);
  if (workspace.interactiveFlushTimer) { clearTimeout(workspace.interactiveFlushTimer); workspace.interactiveFlushTimer = null; }
  pumpInteractiveWrites(workspace);
  if (!options.drain) return Promise.resolve(!workspace.interactiveFailed);
  const promise = waitForInteractiveDrain(workspace);
  workspace.interactiveFlushPromise = promise;
  promise.then(() => { if (workspace.interactiveFlushPromise === promise) workspace.interactiveFlushPromise = null; }, () => { if (workspace.interactiveFlushPromise === promise) workspace.interactiveFlushPromise = null; });
  return promise;
}
function discardInteractiveWrites(workspace = state.activeWorkspace) {
  if (!workspace) return;
  workspace.lineEdited = false;
  if (workspace.interactiveFlushTimer) clearTimeout(workspace.interactiveFlushTimer);
  workspace.interactiveFlushTimer = null;
  workspace.interactiveEpoch = (workspace.interactiveEpoch || 0) + 1;
  const pending = workspace.interactiveWriteQueue?.splice(0) || [];
  workspace.interactiveQueueBytes = 0;
  pending.forEach(item => item.resolve(false));
  (workspace.interactiveDrainWaiters?.splice(0) || []).forEach(resolve => resolve(false));
  cancelPendingInput(workspace);
  workspace.interactiveInFlight = 0;
  workspace.interactiveInFlightBytes = 0;
  workspace.interactiveFailed = false;
  workspace.interactiveErrorShown = false;
}
function enqueueInteractiveWrite(data, options = {}) {
  const workspace = state.activeWorkspace;
  if (!workspace) return writeTerminalImmediate(data, options);
  const value = String(data || "");
  const size = value.length;
  if (workspace.interactiveFailed || !workspace.session || serialReserved(workspace)) return Promise.resolve(false);
  if ((workspace.interactiveQueueBytes || 0) + size > INTERACTIVE_MAX_PENDING_BYTES) {
    reportInteractiveFailure(workspace, "终端输入队列已满，请稍候再输入。", true);
    return Promise.resolve(false);
  }
  return new Promise(resolve => {
    workspace.interactiveWriteQueue ||= [];
    workspace.interactiveQueueBytes = (workspace.interactiveQueueBytes || 0) + size;
    workspace.interactiveWriteQueue.push({ data: value, notify: Boolean(options.notify), resolve });
    if (!workspace.interactiveFlushTimer) {
      workspace.interactiveFlushTimer = setTimeout(() => {
        workspace.interactiveFlushTimer = null;
        flushInteractiveWrites(workspace).catch(() => {});
      }, 16);
    }
  });
}
function writeTerminal(data, options = {}) {
  if (options.coalesce) return enqueueInteractiveWrite(data, options);
  const workspace = state.activeWorkspace;
  if (workspace?.interactiveWriteQueue?.length || workspace?.interactiveInFlight || workspace?.interactiveFlushPromise) {
    return flushInteractiveWrites(workspace, { drain: true }).then(ok => ok ? writeTerminalImmediate(data, options, workspace) : false);
  }
  return writeTerminalImmediate(data, options);
}

export { discardInteractiveWrites, flushInteractiveWrites, writeTerminal };
