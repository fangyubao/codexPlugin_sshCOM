import { state } from "../state.js";
import { syncRawCdLine } from "../files.js";
import { flushPendingImeCommit } from "./ime.js";
import { copyTerminalSelectionWithFeedback, pasteFromTerminalClipboard, selectedTerminalText, sendTerminalPaste } from "./clipboard.js";
import { terminal } from "../workspace.js";
import { writeTerminal } from "./queue.js";

function terminalControlSequence(event) {
  const key = String(event.key || "");
  const lower = key.toLowerCase();
  const control = event.ctrlKey || event.metaKey;
  if (control && lower === "v") return ""; // allow the paste event to carry clipboard text
  if (control && lower.length === 1 && lower >= "a" && lower <= "z") return String.fromCharCode(lower.charCodeAt(0) - 96);
  if (control && key === " ") return "\x00";
  if (control && key === "[") return "\x1b";
  if (control && key === "]") return "\x1d";
  if (control && (key === "\\" || key === "|")) return "\x1c";
  if (control && (key === "?" || key === "/")) return "\x7f";
  const sequences = {
    Tab: "\t", Escape: "\x1b", Backspace: state.session?.kind === "serial" ? "\x08" : "\x7f", ArrowUp: "\x1b[A", ArrowDown: "\x1b[B",
    ArrowRight: "\x1b[C", ArrowLeft: "\x1b[D", Home: "\x1b[H", End: "\x1b[F",
    Insert: "\x1b[2~", Delete: "\x1b[3~", PageUp: "\x1b[5~", PageDown: "\x1b[6~",
    F1: "\x1bOP", F2: "\x1bOQ", F3: "\x1bOR", F4: "\x1bOS", F5: "\x1b[15~", F6: "\x1b[17~",
    F7: "\x1b[18~", F8: "\x1b[19~", F9: "\x1b[20~", F10: "\x1b[21~", F11: "\x1b[23~", F12: "\x1b[24~",
  };
  if (sequences[key]) return sequences[key];
  if (event.altKey && key.length === 1) return `\x1b${key}`;
  return "";
}
function handleTerminalSurfacePaste(event) {
  if (!state.session) return;
  const pasted = event.clipboardData?.getData("text/plain") || event.clipboardData?.getData("text") || "";
  if (!pasted) {
    // Some embedded WebViews deliver a paste event without clipboardData.  Fall back to the
    // permission-aware Clipboard API rather than silently dropping Ctrl+V.
    event.preventDefault();
    void pasteFromTerminalClipboard({ preferHost: true, preferNative: true });
    return;
  }
  event.preventDefault();
  // A real PTY should receive pasted newlines as line terminators, not as browser input.
  void sendTerminalPaste(pasted);
}
function isScreenClearCommand(command) { return /^(?:clear|clean)$/i.test(String(command || "").trim()); }
function clearLocalTerminal() {
  if (!terminal) return;
  terminal.resetScreen();
  terminal.render();
}
function handleTerminalSurfaceKeydown(event) {
  if (!state.session) return;
  const isImeSink = event.currentTarget?.id === "terminal-ime";
  const key = String(event.key || "");
  // Some Windows IME/WebView combinations report isComposing=false on the first pinyin key
  // or on the Space key that selects a candidate.  Keep those keys native so TSF can create
  // and finish the composition; committed text is delivered by the textarea input event.
  const imeKeyCode = Number(event.keyCode || event.which || 0);
  if (event.isComposing || state.imeComposing || state.imeCommit || key === "Process" || key === "Unidentified" || imeKeyCode === 229) return;
  // The hidden textarea must remain a genuine native text editor.  Intercepting printable
  // keydown here prevents the browser from starting Microsoft Pinyin/Japanese/Korean IME
  // composition at all. The IME input handler forwards the resulting text to the PTY.
  if (isImeSink && !event.ctrlKey && !event.metaKey && !event.altKey && key.length === 1 && key >= " ") return;
  flushPendingImeCommit();
  const lowerKey = key.toLowerCase();
  if ((event.ctrlKey || event.metaKey) && lowerKey === "v") {
    // Ctrl+V on the native IME sink is left to the browser so its clipboardData paste
    // event remains available.  Ctrl+Shift+V, and Ctrl+V when the terminal itself owns
    // focus, use the async clipboard path because a plain div has no native paste target.
    if (!isImeSink || event.shiftKey) {
      event.preventDefault();
      void pasteFromTerminalClipboard({ preferHost: true, preferNative: true });
    }
    return;
  }
  if ((event.ctrlKey || event.metaKey) && lowerKey === "c") {
    const selected = selectedTerminalText();
    if (selected || event.shiftKey) {
      event.preventDefault();
      if (selected) void copyTerminalSelectionWithFeedback(selected);
      return;
    }
  }
  if ((event.ctrlKey || event.metaKey) && key.toLowerCase() === "l") {
    event.preventDefault();
    if (state.activeWorkspace && state.rawLine) state.activeWorkspace.lineEdited = true;
    state.rawLine = "";
    clearLocalTerminal();
    writeTerminal("\x0c", { notify: true });
    return;
  }
  if (key === "Enter") {
    event.preventDefault();
    if (state.activeWorkspace) state.activeWorkspace.lineEdited = false;
    const line = state.rawLine;
    state.rawLine = "";
    const sessionId = state.session.session_id;
    const screenClear = isScreenClearCommand(line);
    const lineTerminator = state.session.kind === "serial" ? "\r\n" : "\r";
    // Printable input has already reached the PTY key by key. Enter must only terminate
    // that existing line; resending `line` duplicates every command. The local `clean`
    // alias is the one exception: erase the already-typed alias, replace it with `clear`,
    // then terminate the line.
    const enterPayload = /^clean$/i.test(line.trim()) ? `\x15clear${lineTerminator}` : lineTerminator;
    if (screenClear) clearLocalTerminal();
    writeTerminal(enterPayload, { notify: true }).then(ok => {
      // Raw PTY input bypasses the line-editor path, so mirror simple `cd` lines locally
      // after Enter. Complex shell expressions are left to the prompt/file refresh path.
      if (ok) syncRawCdLine(line, sessionId);
    });
    return;
  }
  // Printable keys go straight to the PTY. The remote shell echoes them back through the
  // normal output poll, which makes readline, password prompts, vim/top, and other TUI
  // programs usable without waiting for Codex or a local line editor.
  const nonPrintable = new Set(["Tab", "Escape", "Backspace", "Enter", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "Insert", "Delete", "PageUp", "PageDown", "F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8", "F9", "F10", "F11", "F12", "Shift", "Control", "Alt", "Meta", "CapsLock", "NumLock", "ScrollLock", "Fn", "Dead", "Unidentified"]);
  if (!event.ctrlKey && !event.metaKey && !event.altKey && key.length === 1 && !nonPrintable.has(key) && key >= " ") {
    event.preventDefault();
    state.rawLine = (state.rawLine + key).slice(-8192);
    writeTerminal(key, { notify: true, coalesce: true });
    return;
  }
  const sequence = terminalControlSequence(event);
  if (!sequence) return;
  event.preventDefault();
  // Readline history and completion can insert text unknown to the local raw line tracker.
  // Never append a proxy command to such a line before Enter or Ctrl+C.
  if (state.activeWorkspace && key !== "Backspace") state.activeWorkspace.lineEdited = sequence !== "\x03";
  if (event.key === "Backspace") state.rawLine = state.rawLine.slice(0, -1);
  else if (event.ctrlKey || event.metaKey) state.rawLine = "";
  else if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "Escape"].includes(event.key)) state.rawLine = "";
  const coalesceNavigation = !event.ctrlKey && !event.metaKey && ["Backspace", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "Delete"].includes(event.key);
  writeTerminal(sequence, { notify: true, coalesce: coalesceNavigation });
}

export { handleTerminalSurfaceKeydown, handleTerminalSurfacePaste };
