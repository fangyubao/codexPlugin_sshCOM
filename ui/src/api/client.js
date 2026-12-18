import { demoCall } from "./demo.js";

let onToolResult;
function subscribeToTools(handler) { onToolResult = handler; }

const openai = typeof window !== "undefined" ? window.openai : undefined;
const hostCall = openai && typeof openai.callTool === "function" ? openai.callTool.bind(openai) : null;
const pageParams = new URLSearchParams(location.search);
const standalone = pageParams.get("standalone") === "1" && /^(127\.0\.0\.1|localhost|\[::1\])$/i.test(location.hostname);
const standardHost = !standalone && window.parent && window.parent !== window;
const pendingBridge = new Map();
// Interactive keystrokes use a detached request path so the browser never waits for an
// MCP round-trip before accepting the next key.  Responses are still tracked for bounded
// back-pressure and asynchronous error reporting; they are deliberately not part of the
// keyboard's critical path.
const detachedBridge = new Map();
let bridgeSequence = 0;
let standardReady = false;
const localToken = pageParams.get("token") || "";
export const taskPanel = standalone && pageParams.get("task") === "1";
let taskPanelUrl;
function rememberTaskPanel(meta) {
  const url = meta?.remote_web?.url;
  if (!standalone && typeof url === "string" &&
      /^http:\/\/127\.0\.0\.1:\d+\/\?standalone=1&task=1&token=[A-Za-z0-9_-]+$/.test(url)) taskPanelUrl = url;
}
export function getTaskPanelUrl() {
  rememberTaskPanel(openai?.toolResponseMetadata);
  return taskPanelUrl;
}
let demo = !hostCall && !standalone && (location.protocol === "file:" || pageParams.get("demo") === "1");

const INTERACTIVE_ACK_TIMEOUT_MS = 15000;
function bridgeRequest(method, params = {}, timeoutMs = 2500) {
  if (!standardHost) return Promise.reject(new Error("MCP Apps 宿主不可用"));
  const id = ++bridgeSequence;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pendingBridge.delete(id);
      reject(new Error(`MCP Apps 请求超时：${method}`));
    }, timeoutMs);
    pendingBridge.set(id, { resolve, reject, timer });
    try {
      window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
    } catch (error) {
      clearTimeout(timer);
      pendingBridge.delete(id);
      reject(error);
    }
  });
}

function bridgeNotify(method, params = {}) {
  if (standardHost) window.parent.postMessage({ jsonrpc: "2.0", method, params }, "*");
}

// Send a tools/call request without putting its response on the input critical path.  MCP
// Apps hosts accept ordinary JSON-RPC requests over postMessage; retaining an id lets us
// observe failures without forcing the caller to await the response.  The fallback direct
// hostCall path is handled by dispatchInteractiveFast below because it has a different
// signature (tool name + arguments rather than tools/call params).
function bridgeDetachedRequest(method, params, timeoutMs = INTERACTIVE_ACK_TIMEOUT_MS, workspace = null) {
  if (!standardHost) return null;
  const id = ++bridgeSequence;
  let timer = null;
  const promise = new Promise(resolve => {
    const finish = value => {
      if (!detachedBridge.has(id)) return;
      detachedBridge.delete(id);
      if (timer) clearTimeout(timer);
      resolve(value);
    };
    timer = setTimeout(() => finish({ jsonrpc: "2.0", id, error: { message: "MCP Apps 请求超时" } }), timeoutMs);
    detachedBridge.set(id, { finish, timer, workspace });
    try {
      window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
    } catch (error) {
      finish({ jsonrpc: "2.0", id, error: { message: error.message || String(error) } });
    }
  });
  return promise;
}

function onBridgeMessage(event) {
  if (!standardHost || event.source !== window.parent) return;
  const message = event.data;
  if (!message || message.jsonrpc !== "2.0") return;
  const responseId = message.id !== undefined && pendingBridge.has(message.id) ? message.id : Number(message.id);
  if (message.id !== undefined && pendingBridge.has(responseId)) {
    const pending = pendingBridge.get(responseId);
    pendingBridge.delete(responseId);
    clearTimeout(pending.timer);
    if (message.error) pending.reject(new Error(message.error.message || "MCP Apps 请求失败"));
    else pending.resolve(message.result);
    return;
  }
  if (message.id !== undefined && detachedBridge.has(responseId)) {
    // Detached callers parse the complete JSON-RPC envelope so both transport errors and
    // tool-level isError/structuredContent failures can be surfaced consistently.
    const detached = detachedBridge.get(responseId);
    detached.finish(message);
    return;
  }
  if (message.method === "ui/notifications/tool-result") {
    const output = message.params && (message.params.structuredContent || message.params.toolOutput || message.params.result?.structuredContent);
    const appMeta = message.params && (message.params._meta || message.params.result?._meta || {});
    rememberTaskPanel(appMeta);
    onToolResult?.(output, appMeta);
  }
}
if (standardHost) window.addEventListener("message", onBridgeMessage, { passive: true });

async function initializeStandardBridge() {
  if (!standardHost) return false;
  try {
    await bridgeRequest("ui/initialize", {
      appInfo: { name: "remote-device-agent-widget", version: "0.8.2" },
      appCapabilities: {},
      protocolVersion: "2026-01-26"
    });
    bridgeNotify("ui/notifications/initialized", {});
    standardReady = true;
    demo = false;
    return true;
  } catch {
    return false;
  }
}
const bridgeReady = initializeStandardBridge();

function parseResult(raw) {
  if (!raw) return {};
  let appMeta = raw._meta || {};
  if (raw.result && (raw.result.structuredContent || raw.result.content)) {
    appMeta = { ...appMeta, ...(raw.result._meta || {}) };
    raw = raw.result;
  }
  let result;
  if (raw.structuredContent) result = raw.structuredContent;
  else {
    const block = (raw.content || []).find(x => x.type === "text");
    if (!block) result = raw;
    else {
      try { result = JSON.parse(block.text); } catch { result = { text: block.text }; }
    }
  }
  // Secret/app-only values are delivered through MCP _meta.  Clipboard text follows the
  // same route so it never lands in model-visible structuredContent or the chat transcript.
  rememberTaskPanel(appMeta);
  const hiddenMeta = { ...(appMeta.remote_proxy || {}), ...(appMeta.remote_shell || {}), ...(appMeta.remote_clipboard || {}), ...(appMeta.remote_desktop || {}), ...(appMeta.remote_settings || {}) };
  return Object.keys(hiddenMeta).length && result && typeof result === "object" ? { ...result, ...hiddenMeta } : result;
}
async function localCall(name, args = {}) {
  const response = await fetch("/api/tools/call", {
    method: "POST", redirect: "error",
    headers: { "Content-Type": "application/json", "X-RDA-Token": localToken },
    body: JSON.stringify({ id: Date.now(), name, arguments: args }),
  });
  let payload = null;
  try { payload = await response.json(); } catch { throw new Error(`本地服务返回无效响应（HTTP ${response.status}）`); }
  const result = parseResult(payload);
  if (!response.ok || payload?.error || payload?.result?.isError || payload?.isError) {
    throw new Error(result?.error || result?.text || payload?.error || "本地工具调用失败");
  }
  return result;
}
async function call(name, args = {}) {
  // Standalone mode deliberately bypasses the MCP Apps bridge and its model round trip.
  // This is the fast path used by the local web launcher, including when Codex/network is
  // unavailable.  Keep the existing bridge paths unchanged for the embedded panel.
  if (standalone) return localCall(name, args);
  await bridgeReady;
  if (standardReady) {
    const longRunning = ["remote_exec", "remote_probe", "remote_upload", "remote_drop_upload", "remote_download", "remote_bootstrap_ssh", "remote_proxy_start", "remote_proxy_stop", "remote_proxy_check", "remote_list_usb_devices"].includes(name);
    const timeout = name === "remote_workspace_settings" ? 620000 : name === "remote_xpra_install" ? 680000 : name === "remote_xpra_stop" ? 100000 : name.startsWith("remote_xpra_") || name === "remote_workbench" ? 60000 : longRunning ? 120000 : 15000;
    const response = await bridgeRequest("tools/call", { name, arguments: args }, timeout);
    const result = parseResult(response);
    if (response && (response.isError || response.error)) throw new Error(result.error || result.text || response.error?.message || "工具调用失败");
    return result;
  }
  if (hostCall) {
    const response = await hostCall(name, args);
    const result = parseResult(response);
    if (response && (response.isError || response.error || response.result?.isError || response.result?.error)) throw new Error(result.error || result.text || response.error?.message || response.result?.error?.message || "工具调用失败");
    return result;
  }
  if (!demo) throw new Error("当前面板未连接到 Codex 的 MCP Apps 桥接，请重新打开插件面板。");
  return demoCall(name, args);
}
function normalizeInteractiveAck(raw) {
  const result = parseResult(raw);
  const transportError = raw?.error?.message || raw?.error || (raw?.isError ? result?.error || result?.text : "");
  if (transportError) return { ok: false, error: String(transportError), result };
  if (result?.needs_confirmation) return { ok: false, error: result.reason || "该终端输入需要重新确认", result };
  if (!demo && (!result || result.bytes_written === undefined)) {
    return { ok: false, error: "远程终端未确认已接收输入，请重新打开面板后再试。", result };
  }
  return { ok: true, result };
}
function dispatchInteractiveFast(writeArgs, workspace = null) {
  if (standalone) return null;
  // Prefer the direct host API when available. It avoids the extra JSON-RPC hop used by the
  // standard bridge while still returning an acknowledgement promise for the bounded
  // in-flight window and error reporting.
  if (hostCall) {
    try {
      return { ack: Promise.resolve(hostCall("remote_shell_write", writeArgs)).then(normalizeInteractiveAck, error => ({ ok: false, error: error.message || String(error) })) };
    } catch (error) {
      return { ack: Promise.resolve({ ok: false, error: error.message || String(error) }) };
    }
  }
  if (standardHost && standardReady) {
    const response = bridgeDetachedRequest("tools/call", { name: "remote_shell_write", arguments: writeArgs }, INTERACTIVE_ACK_TIMEOUT_MS, workspace);
    if (response) return { ack: response.then(normalizeInteractiveAck, error => ({ ok: false, error: error.message || String(error) })) };
  }
  return null;
}

function cancelPendingInput(workspace) {
  for (const [id, record] of detachedBridge) {
    if (record.workspace === workspace) record.finish({ jsonrpc: "2.0", id, error: { message: "终端会话已切换" } });
  }
}

export { bridgeReady, call, cancelPendingInput, demo, dispatchInteractiveFast, hostCall, openai, parseResult, standalone, subscribeToTools };
