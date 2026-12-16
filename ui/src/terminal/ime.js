import { $, state } from "../state.js";
import { writeTerminal } from "./queue.js";

const IME_COMMIT_GRACE_MS = 120;
function rememberImeCommit(value) {
  const textValue = String(value || "");
  if (!textValue) return;
  const marker = { value: textValue };
  state.imeLastCommit = marker;
  setTimeout(() => {
    if (state.imeLastCommit === marker) state.imeLastCommit = null;
  }, IME_COMMIT_GRACE_MS);
}
function rememberPendingImeCommit(value) {
  const textValue = String(value || "");
  if (textValue) state.imePendingCommit = textValue;
}
function flushImeInput(fallback = "", options = {}) {
  if (!state.session) return "";
  const input = $("terminal-ime");
  const fallbackValue = String(fallback || "");
  const pendingValue = String(state.imePendingCommit || "");
  const value = options.preferFallback && (fallbackValue || pendingValue)
    ? (fallbackValue || pendingValue)
    : String(input?.value || fallbackValue || pendingValue || "");
  if (input) input.value = "";
  state.imePendingCommit = "";
  if (!value) return "";
  state.rawLine = (state.rawLine + value).slice(-8192);
  writeTerminal(value, { notify: true, coalesce: true });
  return value;
}
function handleImeCompositionStart() {
  flushPendingImeCommit();
  state.imeLastCommit = null;
  state.imeComposing = true;
}
function handleImeCompositionUpdate() {
  // A few Chromium/WebView builds omit compositionstart for the first IME keystroke but do
  // expose compositionupdate/beforeinput.  Treat either event as authoritative so the
  // terminal key handler never consumes a candidate-selection key as a PTY space/Enter.
  state.imeComposing = true;
}
function handleImeBeforeInput(event) {
  const inputType = String(event?.inputType || "");
  if (inputType === "insertCompositionText") {
    state.imeComposing = true;
    return;
  }
  // WebView2/TSF can deliver the final insertText/insertFromComposition before
  // compositionend. Preserve its payload; otherwise compositionend often has empty data.
  if ((inputType === "insertText" || inputType === "insertFromComposition") && event?.data) {
    rememberPendingImeCommit(event.data);
  }
}
function handleImeCompositionEnd(event) {
  // WebViews differ on whether the final input event arrives before or after compositionend.
  // Keep the IME-owned state alive until that commit is flushed, so a space/Enter keydown
  // cannot be mistaken for an ordinary PTY key while the candidate window is committing.
  const input = $("terminal-ime");
  const fallback = String(event?.data || "") || String(state.imePendingCommit || "") || String(input?.value || "");
  const pending = { fallback, flushed: false };
  state.imeCommit = pending;
  setTimeout(() => {
    if (state.imeCommit !== pending) return;
    const commit = pending;
    state.imeCommit = null;
    state.imeComposing = false;
    if (!commit.flushed) {
      commit.flushed = true;
      rememberImeCommit(flushImeInput(commit.fallback, { preferFallback: true }));
    }
  }, IME_COMMIT_GRACE_MS);
}
function handleImeInput(event) {
  const inputType = String(event?.inputType || "");
  if (event.isComposing || inputType === "insertCompositionText") return;
  const input = $("terminal-ime");
  const value = String(input?.value || "");
  const eventData = String(event?.data || "");
  const commit = state.imeCommit;
  if (commit) {
    const committed = eventData || commit.fallback || String(state.imePendingCommit || "") || value;
    if (!committed) return;
    commit.flushed = true;
    state.imeCommit = null;
    state.imeComposing = false;
    rememberImeCommit(flushImeInput(committed, { preferFallback: true }));
    return;
  }
  if (state.imeComposing) {
    // The final non-composing input may precede compositionend. Keep it for the grace
    // timer instead of discarding it while the state flag is still true.
    rememberPendingImeCommit(eventData || value);
    return;
  }
  const marker = state.imeLastCommit;
  const lateValue = eventData || value || String(state.imePendingCommit || "");
  if (marker && lateValue === marker.value) {
    state.imeLastCommit = null;
    if (input) input.value = "";
    state.imePendingCommit = "";
    return;
  }
  // ``input.value`` is the canonical payload for normal typing, while ``event.data`` is the
  // only payload exposed by a few WebViews after they clear the IME sink themselves.
  flushImeInput(lateValue, { preferFallback: Boolean(eventData || state.imePendingCommit) });
}
function flushPendingImeCommit() {
  const commit = state.imeCommit;
  const fallback = commit?.fallback || String(state.imePendingCommit || "");
  if (!commit && !fallback) return;
  if (commit) {
    state.imeCommit = null;
    state.imeComposing = false;
    if (!commit.flushed) {
      commit.flushed = true;
      rememberImeCommit(flushImeInput(fallback, { preferFallback: true }));
    }
    return;
  }
  state.imeComposing = false;
  rememberImeCommit(flushImeInput(fallback, { preferFallback: true }));
}
function resetImeState(options = {}) {
  if (options.flushPending) flushPendingImeCommit();
  const input = $("terminal-ime");
  if (input) input.value = "";
  state.imeComposing = false;
  state.imeCommit = null;
  state.imeLastCommit = null;
  state.imePendingCommit = "";
}

export {
  flushPendingImeCommit,
  handleImeBeforeInput,
  handleImeCompositionEnd,
  handleImeCompositionStart,
  handleImeCompositionUpdate,
  handleImeInput,
  resetImeState,
};
