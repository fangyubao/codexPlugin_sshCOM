import { captureTerminalSelection, restoreTerminalSelection } from "./selection.js";
import { state } from "../state.js";

// Keep the renderer aligned with the server's 1 MiB input limit.  A 100k-column cap still
// caused the tail of unusually large (but valid) paste payloads to overwrite one cell.
const MAX_RENDER_COLUMNS = 1024 * 1024;

// A small dependency-free terminal renderer.  The SSH PTY deliberately returns raw ANSI
// bytes (like MobaXterm/Netcatty); interpreting them here keeps color, prompt styling and
// cursor-control output intact without injecting remote text as HTML.
const ANSI_PALETTE = ["#1d2021", "#cc6666", "#b5bd68", "#f0c674", "#81a2be", "#b294bb", "#8abeb7", "#c5c8c6", "#666666", "#e06c75", "#98c379", "#e5c07b", "#61afef", "#c678dd", "#56b6c2", "#ffffff"];
const FILE_EXTENSIONS = {
  source: new Set(["c", "h", "cc", "cpp", "cxx", "hpp", "rs", "go", "java", "kt", "swift", "py", "rb", "php", "js", "jsx", "ts", "tsx", "sh", "bash", "zsh"]),
  config: new Set(["json", "yaml", "yml", "toml", "ini", "cfg", "conf", "env", "xml", "service", "desktop"]),
  data: new Set(["csv", "tsv", "db", "sqlite", "sql", "log", "md", "rst", "txt"]),
  image: new Set(["png", "jpg", "jpeg", "gif", "svg", "webp", "bmp", "ico"]),
  archive: new Set(["zip", "tar", "gz", "bz2", "xz", "7z", "rar", "tgz", "deb", "rpm"]),
  binary: new Set(["so", "a", "bin", "elf", "img", "iso", "o", "ko", "wasm"]),
};
function defaultAnsiStyle() { return { fg: null, bg: null, bold: false, dim: false, italic: false, underline: false, inverse: false }; }
function copyAnsiStyle(style) { return { ...style }; }
function ansiColor(index) {
  const value = Math.max(0, Math.min(255, Number(index) || 0));
  if (value < 16) return ANSI_PALETTE[value];
  if (value >= 232) { const shade = 8 + (value - 232) * 10; return `rgb(${shade},${shade},${shade})`; }
  const cube = value - 16;
  const red = Math.floor(cube / 36); const green = Math.floor((cube % 36) / 6); const blue = cube % 6;
  const channel = part => part === 0 ? 0 : 55 + part * 40;
  return `rgb(${channel(red)},${channel(green)},${channel(blue)})`;
}
function fileClassForName(name) {
  const clean = String(name || "").toLowerCase().split(/[?#]/, 1)[0].replace(/[),;:]+$/, "");
  const match = clean.match(/\.([a-z0-9]+)$/);
  if (!match) return "";
  for (const [kind, extensions] of Object.entries(FILE_EXTENSIONS)) if (extensions.has(match[1])) return `token-file-${kind}`;
  return "";
}
function tokenRanges(text, kind = "output") {
  const ranges = [];
  const add = (start, end, className, priority) => { if (end > start && className) ranges.push({ start, end, className, priority }); };
  const command = String(text).match(/(?:[$#>➜]\s*)([A-Za-z_][\w.+:@/-]*)/);
  if (command) add(command.index + command[0].length - command[1].length, command.index + command[0].length, "token-command", 4);
  else if (kind === "cmd") {
    const first = String(text).match(/^\s*(?:[$#>➜]\s*)?([A-Za-z_][\w.+:@/-]*)/);
    if (first) add(first.index + first[0].length - first[1].length, first.index + first[0].length, "token-command", 4);
  }
  const optionPattern = /(^|\s)(--?[A-Za-z0-9][\w-]*)/g;
  let match;
  while ((match = optionPattern.exec(text))) add(match.index + match[1].length, match.index + match[0].length, "token-option", 3);
  const pathPattern = /(?:~(?:\/[^\s"'`<>;,|]*)?|\/[^\s"'`<>;,|]+|\.\.?\/[^\s"'`<>;,|]+|[\w\u0080-\uFFFF.-]+\.[A-Za-z0-9]{1,12})/gu;
  while ((match = pathPattern.exec(text))) {
    const value = match[0];
    add(match.index, match.index + value.length, "token-path", 1);
    const fileClass = fileClassForName(value);
    if (fileClass) add(match.index, match.index + value.length, fileClass, 2);
  }
  return ranges;
}
class TerminalRenderer {
  constructor(element) {
    this.element = null;
    this.maxLines = 2000;
    this.lines = [];
    this.current = [];
    this.cursor = 0;
    this.currentKind = "output";
    this.style = defaultAnsiStyle();
    this.savedCursor = 0;
    this.cursorVisible = false;
    this.remoteCursorVisible = true;
    this.state = "normal";
    this.csi = "";
    this.osc = "";
    this.stringState = "";
    this.renderedCommittedCount = 0;
    this.renderedElement = null;
    this.renderInvalidated = true;
    this.renderQueued = false;
    this.followOutput = true;
    this.suppressScrollTracking = false;
    this.scrollPinToken = 0;
    this.contentElement = null;
    this.contentResizeObserver = null;
    this.contentResizeQueued = false;
    this.userScrollIntentUntil = 0;
    this.markUserScrollIntent = () => { this.userScrollIntentUntil = Date.now() + 500; };
    this.onScroll = () => {
      if (!this.element || this.suppressScrollTracking) return;
      const distance = Math.max(0, this.element.scrollHeight - this.element.scrollTop - this.element.clientHeight);
      // Chromium/WebView can dispatch the scroll event from a programmatic scrollTop write
      // after the DOM has grown.  Only a preceding real wheel/touch/pointer gesture is
      // allowed to opt out of follow mode; delayed layout events must not turn it off.
      if (Date.now() <= this.userScrollIntentUntil) {
        this.followOutput = distance <= 24;
        this.userScrollIntentUntil = 0;
      }
    };
    this.setElement(element);
  }
  setElement(element) {
    if (this.element === element) return;
    if (this.contentResizeObserver) this.contentResizeObserver.disconnect();
    this.contentResizeObserver = null;
    this.contentResizeQueued = false;
    if (this.element) {
      this.element.removeEventListener("scroll", this.onScroll);
      this.element.removeEventListener("wheel", this.markUserScrollIntent);
      this.element.removeEventListener("touchstart", this.markUserScrollIntent);
      this.element.removeEventListener("touchmove", this.markUserScrollIntent);
      this.element.removeEventListener("pointerdown", this.markUserScrollIntent);
    }
    this.scrollPinToken += 1;
    this.element = element || null;
    this.contentElement = null;
    // The same DOM node is reused for every device tab.  Force a full rebuild whenever a
    // renderer is detached or attached; otherwise equal child counts can make an old tab's
    // incremental render look valid and leak its lines into the newly selected tab.
    this.renderedElement = null;
    this.renderInvalidated = true;
    if (this.element) {
      let content = this.element.firstElementChild;
      if (!content || !content.classList.contains("terminal-content")) {
        content = document.createElement("div");
        content.className = "terminal-content";
        while (this.element.firstChild) content.appendChild(this.element.firstChild);
        this.element.appendChild(content);
      }
      this.contentElement = content;
      this.element.addEventListener("scroll", this.onScroll, { passive: true });
      this.element.addEventListener("wheel", this.markUserScrollIntent, { passive: true });
      this.element.addEventListener("touchstart", this.markUserScrollIntent, { passive: true });
      this.element.addEventListener("touchmove", this.markUserScrollIntent, { passive: true });
      this.element.addEventListener("pointerdown", this.markUserScrollIntent, { passive: true });
      if (typeof ResizeObserver === "function") {
        this.contentResizeObserver = new ResizeObserver(() => {
          if (!this.followOutput || this.contentResizeQueued) return;
          const distance = Math.max(0, this.element.scrollHeight - this.element.scrollTop - this.element.clientHeight);
          if (distance <= 0.5) return;
          this.contentResizeQueued = true;
          const defer = typeof requestAnimationFrame === "function" ? requestAnimationFrame : setTimeout;
          defer(() => {
            this.contentResizeQueued = false;
            this.keepAtBottom();
          }, 0);
        });
        this.contentResizeObserver.observe(content);
      }
    }
  }
  scrollToBottom(element = this.element) {
    if (!element) return;
    const wrapper = element.parentElement;
    // The wrapper is a layout container, never the scrollback surface.  Older WebViews can
    // still retain a non-zero parent scrollTop after focusing an absolutely positioned IME
    // textarea, so clear that hidden offset whenever the terminal is re-pinned.
    if (wrapper?.classList.contains("terminal-wrap")) {
      if (wrapper.scrollTop) wrapper.scrollTop = 0;
      if (wrapper.scrollLeft) wrapper.scrollLeft = 0;
    }
    const maxScrollTop = Math.max(0, element.scrollHeight - element.clientHeight);
    if (Math.abs(element.scrollTop - maxScrollTop) > 0.5) element.scrollTop = maxScrollTop;
  }
  keepAtBottom() {
    const element = this.element;
    if (!element || !this.followOutput) return;
    const distance = Math.max(0, element.scrollHeight - element.scrollTop - element.clientHeight);
    if (distance <= 0.5) return;
    const token = ++this.scrollPinToken;
    let passes = 0;
    const pin = () => {
      if (this.element !== element || token !== this.scrollPinToken || !this.followOutput) return;
      this.suppressScrollTracking = true;
      try { this.scrollToBottom(element); }
      finally { this.suppressScrollTracking = false; }
      // A host resize, font fallback, or a wrapped CJK/long line can settle over more than
      // one frame.  Recalculate from the final scrollHeight for a few frames; the resize
      // observer on terminal-content handles later font/layout changes as well.
      passes += 1;
      const remaining = Math.max(0, element.scrollHeight - element.scrollTop - element.clientHeight);
      if (passes < 2 && remaining > 0.5) defer(pin, 0);
    };
    const defer = typeof requestAnimationFrame === "function" ? requestAnimationFrame : setTimeout;
    pin();
  }
  scheduleRender() {
    if (!this.element || this.renderQueued) return;
    if (state.terminalSelectionActive) {
      // Keep the existing text nodes alive until the browser finishes a drag selection.
      // Parser state continues advancing in memory; pointerup will flush this render.
      state.terminalSelectionRenderPending = true;
      return;
    }
    this.renderQueued = true;
    const flush = () => { this.renderQueued = false; this.render(); };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(flush);
    else setTimeout(flush, 0);
  }
  appendStream(value, kind = "output") { this.feed(value, kind); this.scheduleRender(); }
  appendLog(value, kind = "info") {
    const parser = new TerminalRenderer(null);
    const raw = String(value == null ? "" : value);
    parser.feed(raw, kind);
    if (parser.current.length || !parser.lines.length || !raw.endsWith("\n")) parser.commitLine();
    this.lines.push(...parser.lines);
    this.trimLines();
    this.scheduleRender();
  }
  appendCommand(command, admin = false) { this.appendLog(`${admin ? "#" : "$"} ${command}`, "cmd"); }
  feed(value, kind = "output") {
    this.currentKind = kind || "output";
    for (const character of String(value == null ? "" : value)) this.consume(character);
  }
  consume(character) {
    if (this.state === "normal") return this.consumeNormal(character);
    if (this.state === "escape") {
      if (character === "[") { this.state = "csi"; this.csi = ""; return; }
      if (character === "]") { this.state = "osc"; this.osc = ""; return; }
      if ("PX^_".includes(character)) { this.state = "string"; this.stringState = character; return; }
      if (character === "7") { this.savedCursor = this.cursor; this.state = "normal"; return; }
      if (character === "8") { this.cursor = this.savedCursor; this.state = "normal"; return; }
      if (character === "c") { this.resetScreen(); return; }
      this.state = "normal";
      return;
    }
    if (this.state === "csi") {
      this.csi += character;
      if (character >= "@" && character <= "~") { const body = this.csi.slice(0, -1); this.handleCSI(body, character); this.state = "normal"; this.csi = ""; }
      return;
    }
    if (this.state === "osc") {
      if (character === "\x07") { this.state = "normal"; this.osc = ""; }
      else if (character === "\x1b") this.state = "osc-escape";
      else if (this.osc.length < 4096) this.osc += character;
      return;
    }
    if (this.state === "osc-escape") { this.state = character === "\\" ? "normal" : "osc"; return; }
    if (this.state === "string") { if (character === "\x1b") this.state = "string-escape"; return; }
    if (this.state === "string-escape") { this.state = character === "\\" ? "normal" : "string"; }
  }
  consumeNormal(character) {
    if (character === "\x1b") { this.state = "escape"; return; }
    if (character === "\n") { this.commitLine(); return; }
    if (character === "\r") { this.cursor = 0; return; }
    if (character === "\b") { this.cursor = Math.max(0, this.cursor - 1); return; }
    if (character === "\t") { const spaces = 8 - (this.cursor % 8); for (let i = 0; i < spaces; i += 1) this.write(" "); return; }
    if (character.charCodeAt(0) < 32 || character.charCodeAt(0) === 127) return;
    this.write(character);
  }
  write(character) {
    // Once a remote line reaches the same bound enforced for a single PTY write, drop
    // additional cells instead of clamping and overwriting the last visible cell.  The old
    // clamp made the tail of a very large paste paint as repeated/overlapping glyphs.
    if (this.cursor >= MAX_RENDER_COLUMNS) return;
    this.ensureCursor();
    this.current[this.cursor] = { char: character, style: copyAnsiStyle(this.style) };
    this.cursor += 1;
  }
  ensureCursor() {
    // Do not clamp at 10k columns: a long paste/compile command is valid terminal input,
    // and repeatedly writing the 10,001st cell made characters appear to overlap.  Keep a
    // bound aligned with the server's 1 MiB payload limit while preserving valid tails.
    if (this.cursor > MAX_RENDER_COLUMNS) this.cursor = MAX_RENDER_COLUMNS;
    while (this.current.length < this.cursor) this.current.push({ char: " ", style: copyAnsiStyle(this.style) });
  }
  commitLine() {
    this.lines.push({ cells: this.current.slice(), kind: this.currentKind || "output" });
    this.current = [];
    this.cursor = 0;
    this.trimLines();
  }
  trimLines() { if (this.lines.length > this.maxLines) { this.lines.splice(0, this.lines.length - this.maxLines); this.renderInvalidated = true; } }
  resetScreen() { this.lines = []; this.current = []; this.cursor = 0; this.style = defaultAnsiStyle(); this.state = "normal"; this.remoteCursorVisible = true; this.renderedCommittedCount = 0; this.renderedElement = null; this.renderInvalidated = true; }
  handleCSI(body, final) {
    const match = String(body).match(/^([?>!]?)(.*)$/);
    const prefix = match ? match[1] : "";
    const raw = match ? match[2] : body;
    const params = raw ? raw.split(";").map(value => { const number = parseInt(value, 10); return Number.isFinite(number) ? number : 0; }) : [];
    const value = (index, fallback = 1) => params[index] == null || params[index] === 0 ? fallback : params[index];
    if (prefix === "?" || prefix === ">" || prefix === "!") {
      // Private modes mostly toggle bracketed paste/cursor visibility.  They are state
      // instructions, not printable text, so deliberately consume them.
      if (prefix === "?" && (final === "h" || final === "l")) {
        params.forEach(mode => {
          if (mode === 25) this.remoteCursorVisible = final === "h";
          if ([47, 1047, 1049].includes(mode)) this.alternateScreen = final === "h";
        });
      }
      if (final === "h" || final === "l" || final === "p") return;
    }
    if (final === "m") { this.applySGR(params.length ? params : [0]); return; }
    if (final === "K") {
      const mode = params.length ? params[0] : 0;
      const start = mode === 1 ? 0 : this.cursor;
      const end = mode === 1 ? this.cursor + 1 : mode === 2 ? Math.max(this.cursor, this.current.length) : this.current.length;
      for (let i = start; i < end; i += 1) this.current[i] = { char: " ", style: copyAnsiStyle(this.style) };
      return;
    }
    if (final === "J") {
      const mode = params.length ? params[0] : 0;
      if (mode === 2 || mode === 3) { this.lines = []; this.current = []; this.cursor = 0; this.renderInvalidated = true; }
      else if (mode === 0) for (let i = this.cursor; i < this.current.length; i += 1) this.current[i] = { char: " ", style: copyAnsiStyle(this.style) };
      else if (mode === 1) for (let i = 0; i <= this.cursor; i += 1) this.current[i] = { char: " ", style: copyAnsiStyle(this.style) };
      return;
    }
    if (final === "G" || final === "`") { this.cursor = Math.max(0, value(0) - 1); return; }
    if (final === "C" || final === "a") { this.cursor += value(0); this.ensureCursor(); return; }
    if (final === "D") { this.cursor = Math.max(0, this.cursor - value(0)); return; }
    if (final === "P") { const count = value(0); this.current.splice(this.cursor, count); return; }
    if (final === "@") { const count = value(0); for (let i = 0; i < count; i += 1) this.current.splice(this.cursor, 0, { char: " ", style: copyAnsiStyle(this.style) }); return; }
    if (final === "X") { const count = value(0); for (let i = 0; i < count; i += 1) this.current[this.cursor + i] = { char: " ", style: copyAnsiStyle(this.style) }; return; }
    if (final === "s") { this.savedCursor = this.cursor; return; }
    if (final === "u") { this.cursor = this.savedCursor; return; }
    // A full screen emulator would model vertical cursor addressing.  Shell prompts and
    // ls output use it only for status toggles; consuming A/B/H/f prevents escape garbage
    // while leaving the stream's normal line flow intact.
  }
  applySGR(params) {
    for (let i = 0; i < params.length; i += 1) {
      const code = params[i];
      if (code === 0) this.style = defaultAnsiStyle();
      else if (code === 1) this.style.bold = true;
      else if (code === 2) this.style.dim = true;
      else if (code === 3) this.style.italic = true;
      else if (code === 4) this.style.underline = true;
      else if (code === 7) this.style.inverse = true;
      else if (code === 22) { this.style.bold = false; this.style.dim = false; }
      else if (code === 23) this.style.italic = false;
      else if (code === 24) this.style.underline = false;
      else if (code === 27) this.style.inverse = false;
      else if (code === 39) this.style.fg = null;
      else if (code === 49) this.style.bg = null;
      else if (code >= 30 && code <= 37) this.style.fg = ansiColor(code - 30);
      else if (code >= 40 && code <= 47) this.style.bg = ansiColor(code - 40);
      else if (code >= 90 && code <= 97) this.style.fg = ansiColor(code - 90 + 8);
      else if (code >= 100 && code <= 107) this.style.bg = ansiColor(code - 100 + 8);
      else if (code === 38 || code === 48) {
        const target = code === 38 ? "fg" : "bg";
        const mode = params[++i];
        if (mode === 5 && params[i + 1] != null) this.style[target] = ansiColor(params[++i]);
        else if (mode === 2 && params[i + 3] != null) { this.style[target] = `rgb(${params[i + 1]},${params[i + 2]},${params[i + 3]})`; i += 3; }
      }
    }
  }
  render() {
    this.renderQueued = false;
    if (!this.element) return;
    if (state.terminalSelectionActive) {
      state.terminalSelectionRenderPending = true;
      return;
    }
    const content = this.contentElement || this.element;
    const selectionSnapshot = captureTerminalSelection(this.element) ||
      (state.terminalContextMenuOpen ? state.terminalContextSnapshot : null);
    const wasAtBottom = this.element.scrollHeight - this.element.scrollTop - this.element.clientHeight < 24;
    const shouldFollowOutput = this.followOutput || wasAtBottom;
    this.suppressScrollTracking = true;
    const fullRender = this.renderInvalidated || this.renderedElement !== this.element ||
      this.renderedCommittedCount > this.lines.length || content.childElementCount !== this.renderedCommittedCount + 1;
    if (fullRender) {
      const fragment = document.createDocumentFragment();
      for (const entry of this.lines) fragment.appendChild(this.renderLine(entry));
      fragment.appendChild(this.renderLine({ cells: this.current, kind: this.currentKind || "output" }, true));
      content.replaceChildren(fragment);
    } else {
      // Committed lines are immutable between trims. Append only new rows and replace the
      // live row instead of rebuilding as many as 2,000 DOM nodes on every output poll.
      for (let index = this.renderedCommittedCount; index < this.lines.length; index += 1) {
        content.insertBefore(this.renderLine(this.lines[index]), content.lastElementChild);
      }
      const current = this.renderLine({ cells: this.current, kind: this.currentKind || "output" }, true);
      if (content.lastElementChild) content.lastElementChild.replaceWith(current);
      else content.appendChild(current);
    }
    this.renderedCommittedCount = this.lines.length;
    this.renderedElement = this.element;
    this.renderInvalidated = false;
    if (selectionSnapshot) restoreTerminalSelection(this.element, selectionSnapshot);
    if (shouldFollowOutput) {
      this.followOutput = true;
      this.keepAtBottom();
    }
    this.suppressScrollTracking = false;
  }
  renderLine(entry, live = false) {
    const line = document.createElement("div");
    line.className = `line ${entry.kind || "output"}`;
    const cells = entry.cells || [];
    const plain = cells.map(cell => cell.char).join("");
    const ranges = tokenRanges(plain, entry.kind);
    // Resolve syntax colouring once per cell. The previous filter/sort for every character
    // became quadratic on long compiler logs and competed with keyboard handling.
    const tokenClasses = new Array(cells.length).fill("");
    const tokenPriorities = new Array(cells.length).fill(-1);
    for (const range of ranges) {
      const end = Math.min(cells.length, range.end);
      for (let index = Math.max(0, range.start); index < end; index += 1) {
        if (range.priority >= tokenPriorities[index]) {
          tokenPriorities[index] = range.priority;
          tokenClasses[index] = range.className;
        }
      }
    }
    const tokenAt = index => tokenClasses[index] || "";
    const styleKeys = cells.map(cell => JSON.stringify(cell.style));
    const applyCellStyle = (element, cell, token, cursor = false) => {
      const classes = [];
      if (cell.style.bold) classes.push("ansi-bold");
      if (cell.style.dim) classes.push("ansi-dim");
      if (cell.style.italic) classes.push("ansi-italic");
      if (cell.style.underline) classes.push("ansi-underline");
      if (token) classes.push(token);
      if (cursor) classes.unshift("terminal-cursor");
      element.className = classes.join(" ");
      let fg = cell.style.fg;
      let bg = cell.style.bg;
      if (cell.style.inverse) {
        const swap = fg;
        fg = bg;
        bg = swap;
        if (!fg) fg = "var(--bg)";
        if (!bg) bg = "var(--text)";
      }
      // A cursor inside existing text replaces that cell instead of inserting an extra
      // blank column. This keeps the visual position aligned after Left/Home/readline edits.
      if (cursor) {
        element.style.color = "var(--bg)";
        element.style.backgroundColor = "var(--accent)";
      } else {
        if (fg) element.style.color = fg;
        if (bg) element.style.backgroundColor = bg;
      }
    };
    let start = 0;
    const cursorAt = live && this.cursorVisible && this.remoteCursorVisible ? Math.max(0, Math.min(this.cursor, cells.length)) : -1;
    const appendCursor = index => {
      const cell = cells[index] || { char: "", style: copyAnsiStyle(this.style) };
      const caret = document.createElement("span");
      applyCellStyle(caret, cell, tokenAt(index), true);
      caret.setAttribute("aria-hidden", "true");
      // Leave an empty end-of-line caret textless so copying the terminal does not add a
      // phantom trailing space; min-width supplies the visible blank cell.
      caret.textContent = cell.char || "";
      line.appendChild(caret);
    };
    while (start < cells.length) {
      if (cursorAt === start) {
        appendCursor(start);
        start += 1;
        continue;
      }
      const cell = cells[start];
      const token = tokenAt(start);
      const key = `${styleKeys[start]}|${token}`;
      let end = start + 1;
      while (end < cells.length && `${styleKeys[end]}|${tokenAt(end)}` === key) end += 1;
      // Split a style run at the caret so the marker is placed at the exact PTY column,
      // including after readline moves left into text that has already been echoed.
      if (cursorAt > start && cursorAt < end) end = cursorAt;
      const span = document.createElement("span");
      applyCellStyle(span, cell, token);
      span.textContent = cells.slice(start, end).map(item => item.char).join("");
      line.appendChild(span);
      start = end;
    }
    if (cursorAt === cells.length) appendCursor(cells.length);
    return line;
  }
}

export { TerminalRenderer, fileClassForName };
