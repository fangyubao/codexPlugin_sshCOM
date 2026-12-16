import { $, state } from "../state.js";
import { call, demo } from "../api/client.js";
import { captureTerminalSelection, restoreTerminalSelection, terminalSelectionContent } from "./selection.js";
import { resetImeState } from "./ime.js";
import { syncRawCdLine } from "../files.js";
import { showError } from "../dialogs.js";
import { terminal } from "../workspace.js";
import { writeTerminal } from "./queue.js";

function focusTerminalSurface(options = {}) {
  const surface = $("terminal");
  if (!surface || !state.session) return;
  const selectionSnapshot = options.preserveSelection ? captureTerminalSelection(surface) || state.terminalContextSnapshot : null;
  state.terminalFocus = true;
  const wrapper = surface.parentElement;
  if (wrapper?.classList.contains("terminal-wrap")) {
    wrapper.scrollTop = 0;
    wrapper.scrollLeft = 0;
  }
  const ime = $("terminal-ime");
  if (terminal) {
    terminal.cursorVisible = true;
    // A click after a drag can still arrive in a few WebView builds.  Do not rebuild the
    // live row synchronously in that case; the selection snapshot/restore path will flush
    // any pending parser output after pointerup.
    if (!state.terminalSelectionActive && !options.deferRender) terminal.render();
  }
  // The transparent textarea is the same kind of IME sink used by xterm.js/MobaXterm:
  // it is not a visible command input, and pointer events still belong to the terminal so
  // selection and scrolling behave normally.
  if (ime) {
    resetImeState({ flushPending: true });
    try { ime.focus({ preventScroll: true }); } catch { ime.focus(); }
    if (wrapper?.classList.contains("terminal-wrap")) wrapper.scrollTop = 0;
  } else {
    try { surface.focus({ preventScroll: true }); } catch { surface.focus(); }
  }
  if (selectionSnapshot) terminalSelectionFrame(() => restoreTerminalSelection(surface, selectionSnapshot));
}
function terminalSelectionFrame(callback) {
  const defer = typeof requestAnimationFrame === "function" ? requestAnimationFrame : fn => setTimeout(fn, 0);
  defer(callback);
}
function beginTerminalSelection(event) {
  if (!event) return;
  if (event.button === 2) {
    // Browsers normally collapse an existing selection on right-button mousedown.  Capture
    // it before that default action so the custom Copy item still has the exact text.
    const snapshot = captureTerminalSelection($("terminal"));
    state.terminalContextSnapshot = snapshot || null;
    state.terminalContextGesture = true;
    return;
  }
  if (event.button !== 0 || !state.session) return;
  hideTerminalContextMenu();
  state.terminalSelectionActive = true;
  state.terminalSelectionMoved = false;
  state.terminalSelectionPointerId = event.pointerId ?? null;
  state.terminalSelectionRenderPending = false;
  state.terminalSelectionStartX = Number(event.clientX) || 0;
  state.terminalSelectionStartY = Number(event.clientY) || 0;
}
function trackTerminalSelection(event) {
  if (!state.terminalSelectionActive) return;
  if (event?.buttons === 0 && event?.type === "mousemove") return;
  const dx = (Number(event?.clientX) || 0) - (state.terminalSelectionStartX || 0);
  const dy = (Number(event?.clientY) || 0) - (state.terminalSelectionStartY || 0);
  if (Math.abs(dx) > 2 || Math.abs(dy) > 2) state.terminalSelectionMoved = true;
}
function finishTerminalSelection() {
  if (!state.terminalSelectionActive) return;
  state.terminalSelectionActive = false;
  state.terminalSelectionPointerId = null;
  terminalSelectionFrame(() => {
    const snapshot = captureTerminalSelection($("terminal"));
    if (snapshot) state.terminalContextSnapshot = snapshot;
    else if (state.terminalSelectionMoved) state.terminalContextSnapshot = null;
    const pending = state.terminalSelectionRenderPending;
    state.terminalSelectionRenderPending = false;
    if (pending && terminal && !state.terminalSelectionActive) terminal.render();
    // click fires after mouseup.  Keep this flag through that event so a drag never focuses
    // the IME textarea (which would otherwise steal the native range).
    const moved = state.terminalSelectionMoved;
    setTimeout(() => { if (!state.terminalSelectionActive && moved) state.terminalSelectionMoved = false; }, 0);
  });
}
function terminalContextMenuText() {
  return selectedTerminalText() || state.terminalContextSnapshot?.text || "";
}
function updateTerminalContextMenu() {
  const menu = $("terminal-context-menu");
  if (!menu) return;
  const copy = $("terminal-menu-copy");
  const paste = $("terminal-menu-paste");
  const selectAll = $("terminal-menu-select-all");
  const selected = Boolean(terminalContextMenuText());
  if (copy) { copy.disabled = !selected; copy.setAttribute("aria-disabled", String(!selected)); }
  if (paste) { paste.disabled = !state.session; paste.setAttribute("aria-disabled", String(!state.session)); }
  if (selectAll) {
    const content = terminalSelectionContent($("terminal"));
    const hasText = Boolean(content?.textContent);
    selectAll.disabled = !hasText;
    selectAll.setAttribute("aria-disabled", String(!hasText));
  }
}
function hideTerminalContextMenu(options = {}) {
  const menu = $("terminal-context-menu");
  if (menu) menu.hidden = true;
  state.terminalContextMenuOpen = false;
  state.terminalContextGesture = false;
  if (options.clearSnapshot) state.terminalContextSnapshot = null;
}
function showTerminalContextMenu(event) {
  const menu = $("terminal-context-menu");
  const surface = $("terminal");
  const wrapper = surface?.parentElement;
  if (!menu || !surface || !wrapper) return;
  event?.preventDefault?.();
  event?.stopPropagation?.();
  const snapshot = captureTerminalSelection(surface);
  if (snapshot) state.terminalContextSnapshot = snapshot;
  else if (!state.terminalContextGesture) state.terminalContextSnapshot = null;
  state.terminalContextGesture = false;
  updateTerminalContextMenu();
  menu.hidden = false;
  state.terminalContextMenuOpen = true;
  const wrapperRect = wrapper.getBoundingClientRect();
  const x = (Number(event?.clientX) || wrapperRect.left) - wrapperRect.left + wrapper.scrollLeft;
  const y = (Number(event?.clientY) || wrapperRect.top) - wrapperRect.top + wrapper.scrollTop;
  const maxX = Math.max(4, wrapper.clientWidth - menu.offsetWidth - 4);
  const maxY = Math.max(4, wrapper.clientHeight - menu.offsetHeight - 4);
  menu.style.left = `${Math.max(4, Math.min(x, maxX))}px`;
  menu.style.top = `${Math.max(4, Math.min(y, maxY))}px`;
  // Restore the captured range after WebView context-menu dispatch has finished.  This
  // keeps the highlight visible behind the menu and lets Copy use the native selection path.
  if (state.terminalContextSnapshot) terminalSelectionFrame(() => {
    if (state.terminalContextMenuOpen) restoreTerminalSelection(surface, state.terminalContextSnapshot);
  });
}
function selectAllTerminalText() {
  const surface = $("terminal");
  const content = terminalSelectionContent(surface);
  if (!surface || !content || !content.textContent) return false;
  const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
  if (!selection) return false;
  try {
    const range = document.createRange();
    range.selectNodeContents(content);
    selection.removeAllRanges();
    selection.addRange(range);
    state.terminalContextSnapshot = captureTerminalSelection(surface);
    return true;
  } catch {
    return false;
  }
}
async function terminalMenuCopy() {
  const value = terminalContextMenuText();
  const snapshot = state.terminalContextSnapshot;
  hideTerminalContextMenu();
  if (!value) return;
  if (snapshot && !selectedTerminalText()) restoreTerminalSelection($("terminal"), snapshot);
  await copyTerminalSelectionWithFeedback(value);
}
async function readTerminalClipboardFromHost() {
  const session = state.session;
  const panelToken = state.shellToken;
  if (demo || !session?.session_id || !panelToken) throw new Error("当前终端没有可用的面板剪贴板权限");
  const result = await call("remote_clipboard_read", { session_id: session.session_id, panel_token: panelToken });
  if (result?.truncated) throw new Error("剪贴板内容超过终端输入上限（1 MiB）");
  return String(result?.text || "");
}
function readTerminalClipboardFromNativePaste() {
  // A custom menu button is a user gesture, but some embedded WebViews deny
  // navigator.clipboard.readText() inside an MCP iframe.  Use the same native
  // paste route as a real Ctrl+V first: focus the live IME sink and ask the
  // browser to deliver a trusted paste event while the gesture is active.
  const sink = $("terminal-ime");
  if (!sink || typeof document.execCommand !== "function") {
    return Promise.reject(new Error("当前 WebView 不支持原生粘贴事件"));
  }
  return new Promise((resolve, reject) => {
    let settled = false;
    let timer = null;
    const finish = (error, value = "") => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      sink.removeEventListener("paste", onPaste, true);
      if (error) reject(error);
      else resolve(String(value || ""));
    };
    const onPaste = event => {
      const value = event.clipboardData?.getData("text/plain") || event.clipboardData?.getData("text") || "";
      // Consume the event even when the clipboard is empty; otherwise the permanent sink
      // handler would recursively start another clipboard read attempt.
      event.preventDefault();
      event.stopImmediatePropagation();
      finish(null, value);
    };
    sink.addEventListener("paste", onPaste, true);
    try { sink.focus({ preventScroll: true }); } catch { try { sink.focus(); } catch {} }
    let commandError = null;
    try {
      if (!document.execCommand("paste")) commandError = new Error("浏览器未授权原生粘贴操作");
    } catch (error) { commandError = error; }
    // execCommand may return before an embedded WebView dispatches paste.  Give it a
    // short window, then let the Clipboard API/secondary fallback explain the failure.
    // Chromium may dispatch the paste event synchronously from execCommand.  In that
    // case finish() has already removed the listener; avoid leaving a needless timer
    // behind (and avoid making the successful path look like a delayed failure).
    if (!settled) timer = setTimeout(() => finish(commandError || new Error("未收到浏览器原生粘贴事件")), 180);
  });
}
async function readTerminalClipboard(options) {
  options = options || {};
  let hostError = null;
  // A sandboxed MCP iframe cannot rely on clipboard-read Permission Policy.  Ask the local
  // app-only bridge first when this panel owns a live shell capability; the server reads the
  // desktop clipboard only for this explicit Paste gesture and returns the text in _meta.
  if (options.preferHost !== false && !demo && state.session?.session_id && state.shellToken) {
    try {
      const hostValue = await readTerminalClipboardFromHost();
      if (hostValue) return hostValue;
    } catch (error) { hostError = error; }
  }
  let apiError = null;
  if (options.preferNative) {
    try {
      const nativeValue = await readTerminalClipboardFromNativePaste();
      if (nativeValue) return nativeValue;
    } catch (error) { apiError = error; }
  }
  if (navigator.clipboard?.readText) {
    try { return String(await navigator.clipboard.readText() || ""); }
    catch (error) { apiError = error; }
  }
  // execCommand("paste") is only available in a user gesture and is intentionally a
  // fallback for older WebViews.  Most hosts expose navigator.clipboard instead.
  const helper = document.createElement("textarea");
  helper.setAttribute("aria-hidden", "true");
  helper.style.cssText = "position:fixed;left:-10000px;top:0;width:1px;height:1px;opacity:0;pointer-events:none;";
  document.body.appendChild(helper);
  try {
    helper.focus({ preventScroll: true });
    if (!document.execCommand("paste")) throw new Error("浏览器未授权粘贴操作");
    return String(helper.value || "");
  } catch (fallbackError) {
    const fallbackMessage = fallbackError?.message || String(fallbackError);
    const causes = [hostError, apiError].filter(Boolean).map(error => error?.message || String(error));
    causes.push(`备用粘贴也不可用：${fallbackMessage}`);
    throw new Error(`读取剪贴板失败：${causes.join("；")}`);
  } finally { helper.remove(); }
}
function sendTerminalPaste(pasted) {
  if (!state.session || pasted == null || pasted === "") return Promise.resolve(false);
  const sessionId = state.session.session_id;
  const logical = String(pasted).replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const normalized = state.session.kind === "serial" ? logical.replace(/\n/g, "\r\n") : logical;
  const lines = `${state.rawLine}${logical}`.split("\n");
  state.rawLine = lines.pop().slice(-8192);
  return writeTerminal(normalized, { notify: true }).then(ok => {
    if (ok && state.session?.session_id === sessionId) lines.forEach(line => syncRawCdLine(line, sessionId));
    return Boolean(ok);
  });
}
async function pasteFromTerminalClipboard(options) {
  options = options || {};
  if (!state.session) return false;
  try {
    const value = await readTerminalClipboard(options);
    if (!value) return false;
    return await sendTerminalPaste(value);
  } catch (error) {
    showError(`${error.message || error}\n\n可改用 Ctrl+V 触发系统原生粘贴；若仍失败，请检查 Codex 的剪贴板权限。`, "粘贴失败");
    return false;
  }
}
function selectedTerminalText() {
  const surface = $("terminal");
  const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
  if (!surface || !selection || selection.isCollapsed) return "";
  const inside = node => node && (node === surface || surface.contains(node));
  if (inside(selection.anchorNode) && inside(selection.focusNode)) return selection.toString() || "";
  try {
    const range = selection.getRangeAt(0);
    const common = range.commonAncestorContainer;
    const commonInside = common === surface || surface.contains(common);
    const intersects = typeof range.intersectsNode === "function" && range.intersectsNode(surface);
    return (intersects || commonInside) ? selection.toString() || "" : "";
  } catch { return ""; }
}
async function copySelectedTerminalText(value = selectedTerminalText()) {
  if (!value) return false;
  const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
  const ranges = [];
  if (selection) for (let index = 0; index < selection.rangeCount; index += 1) ranges.push(selection.getRangeAt(index).cloneRange());
  const menu = $("terminal-context-menu");
  // Clicking a custom-menu item makes that button active.  Restore focus to the IME sink
  // (or terminal) after the synchronous fallback instead of leaving keyboard input trapped
  // in the menu.
  const active = menu?.contains(document.activeElement) ? $("terminal-ime") : document.activeElement;
  const fallback = () => {
    const helper = document.createElement("textarea");
    helper.value = value;
    helper.setAttribute("readonly", "");
    helper.setAttribute("aria-hidden", "true");
    helper.style.cssText = "position:fixed;left:-10000px;top:0;width:1px;height:1px;opacity:0;pointer-events:none;";
    document.body.appendChild(helper);
    let copied = false;
    const onCopy = event => {
      try {
        event.clipboardData?.setData("text/plain", value);
        event.preventDefault();
      } catch {}
    };
    try {
      document.addEventListener("copy", onCopy, true);
      helper.focus({ preventScroll: true });
      helper.select();
      helper.setSelectionRange(0, helper.value.length);
      copied = Boolean(document.execCommand("copy"));
    } catch {}
    document.removeEventListener("copy", onCopy, true);
    helper.remove();
    if (active && typeof active.focus === "function") {
      try { active.focus({ preventScroll: true }); } catch { try { active.focus(); } catch {} }
    }
    if (selection && ranges.length) {
      try { selection.removeAllRanges(); ranges.forEach(range => selection.addRange(range)); } catch {}
    }
    return copied;
  };
  // Prefer the Clipboard API when the host exposes it.  Some WebViews return `true` from
  // execCommand("copy") even though their isolated clipboard bridge was not updated; using
  // the API first avoids reporting that false success (especially from the custom menu).
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      if (active && typeof active.focus === "function") {
        try { active.focus({ preventScroll: true }); } catch { try { active.focus(); } catch {} }
      }
      if (selection && ranges.length) {
        try { selection.removeAllRanges(); ranges.forEach(range => selection.addRange(range)); } catch {}
      }
      return true;
    } catch {}
  }
  // Fall back to the synchronous path while the Ctrl+C user gesture is still active.  This
  // covers older embedded WebViews that do not expose navigator.clipboard at all.
  return fallback();
}
function copyTerminalSelectionWithFeedback(value = selectedTerminalText()) {
  if (!value) return Promise.resolve(false);
  return copySelectedTerminalText(value).then(ok => {
    if (!ok) showError("浏览器拒绝了剪贴板写入，请使用 Ctrl+C 或检查面板权限。", "复制失败");
    return ok;
  }).catch(error => {
    showError(`复制失败：${error.message || error}`, "复制失败");
    return false;
  });
}

export { beginTerminalSelection, copyTerminalSelectionWithFeedback, finishTerminalSelection, focusTerminalSurface, hideTerminalContextMenu, pasteFromTerminalClipboard, selectAllTerminalText, selectedTerminalText, sendTerminalPaste, showTerminalContextMenu, terminalMenuCopy, terminalSelectionFrame, trackTerminalSelection };
