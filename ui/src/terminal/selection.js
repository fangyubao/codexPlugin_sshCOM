import { $ } from "../state.js";

// ---- Native terminal selection -------------------------------------------------------
// The terminal is deliberately rendered as ordinary text nodes rather than a canvas so
// Chromium/WebView can provide the same drag-selection semantics as xterm/MobaXterm.  A
// renderer update may replace the live row, though, so selection endpoints are represented
// as (line index, text offset) while the DOM is rebuilt and then restored.
function terminalSelectionContent(surface = $("terminal")) {
  return surface?.querySelector?.(".terminal-content") || surface || null;
}
function terminalSelectionElement(node) {
  if (!node) return null;
  return node.nodeType === 1 ? node : node.parentElement || null;
}
function terminalSelectionLine(content, node) {
  const element = terminalSelectionElement(node);
  return element?.closest?.(".line") && content?.contains(element.closest(".line")) ? element.closest(".line") : null;
}
function terminalSelectionPoint(surface, node, offset) {
  const content = terminalSelectionContent(surface);
  if (!content || !node) return null;
  const lines = [...content.children].filter(item => item.classList?.contains("line"));
  const insideContent = content.contains(node) || node === content || node === surface;
  if (!insideContent) {
    // Exact edge drags may report the wrapper as an endpoint.  Clamp that point to the
    // nearest terminal edge so a later renderer pass can still restore the selection.
    const wrapper = surface?.parentElement;
    if (!wrapper || node !== wrapper || !lines.length) return null;
    const surfaceIndex = [...wrapper.childNodes].indexOf(surface);
    const edgeOffset = Math.max(0, Number(offset) || 0);
    return edgeOffset <= surfaceIndex ? { lineIndex: 0, offset: 0 } : { lineIndex: lines.length - 1, offset: lines[lines.length - 1].textContent.length };
  }
  let line = terminalSelectionLine(content, node);
  if (!line && (node === content || node === surface)) {
    if (!lines.length) return { lineIndex: 0, offset: 0 };
    const childOffset = Math.max(0, Number(offset) || 0);
    const index = Math.min(lines.length - 1, childOffset >= lines.length ? lines.length - 1 : childOffset);
    line = lines[index];
    return { lineIndex: index, offset: childOffset >= lines.length ? line.textContent.length : 0 };
  }
  if (!line) return null;
  const lineIndex = lines.indexOf(line);
  if (lineIndex < 0) return null;
  const range = document.createRange();
  try {
    range.selectNodeContents(line);
    const numericOffset = Math.max(0, Math.min(Number(offset) || 0, node.nodeType === 3 ? (node.nodeValue || "").length : node.childNodes?.length || 0));
    range.setEnd(node, numericOffset);
    return { lineIndex, offset: range.toString().length };
  } catch {
    return { lineIndex, offset: 0 };
  }
}
function captureTerminalSelection(surface = $("terminal")) {
  const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
  if (!surface || !selection || selection.rangeCount === 0 || selection.isCollapsed) return null;
  const range = selection.getRangeAt(0);
  let intersects = false;
  try { intersects = typeof range.intersectsNode === "function" ? range.intersectsNode(surface) : false; } catch {}
  const common = range.commonAncestorContainer;
  const commonInside = common === surface || surface.contains(common);
  const inside = node => node && (node === surface || surface.contains(node));
  // WebView2 can expose the terminal wrapper as one endpoint when the pointer lands exactly
  // on the padding edge.  Accept that boundary when the actual range intersects the surface;
  // selectedTerminalText applies the same rule below.
  if ((!inside(selection.anchorNode) || !inside(selection.focusNode)) && !intersects && !commonInside) return null;
  const anchor = terminalSelectionPoint(surface, selection.anchorNode, selection.anchorOffset);
  const focus = terminalSelectionPoint(surface, selection.focusNode, selection.focusOffset);
  if (!anchor || !focus) return null;
  return { anchor, focus, text: selection.toString() || "" };
}
function terminalSelectionPointNode(line, offset) {
  if (!line) return null;
  const walker = document.createTreeWalker(line, 4 /* NodeFilter.SHOW_TEXT */);
  let remaining = Math.max(0, Number(offset) || 0);
  let current = walker.nextNode();
  let last = null;
  while (current) {
    last = current;
    const length = (current.nodeValue || "").length;
    if (remaining <= length) return { node: current, offset: remaining };
    remaining -= length;
    current = walker.nextNode();
  }
  if (last) return { node: last, offset: (last.nodeValue || "").length };
  return { node: line, offset: line.childNodes.length };
}
function restoreTerminalSelection(surface, snapshot) {
  if (!surface || !snapshot) return false;
  const content = terminalSelectionContent(surface);
  const lines = [...(content?.children || [])].filter(item => item.classList?.contains("line"));
  if (!content || !lines.length) return false;
  const pointFor = point => {
    const index = Math.max(0, Math.min(lines.length - 1, Number(point?.lineIndex) || 0));
    return terminalSelectionPointNode(lines[index], point?.offset || 0);
  };
  const anchor = pointFor(snapshot.anchor);
  const focus = pointFor(snapshot.focus);
  if (!anchor || !focus) return false;
  const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
  if (!selection) return false;
  try {
    selection.removeAllRanges();
    if (typeof selection.setBaseAndExtent === "function") selection.setBaseAndExtent(anchor.node, anchor.offset, focus.node, focus.offset);
    else {
      const range = document.createRange();
      range.setStart(anchor.node, anchor.offset);
      range.setEnd(focus.node, focus.offset);
      selection.addRange(range);
    }
    return true;
  } catch {
    return false;
  }
}
function clearTerminalNativeSelection() {
  const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
  if (!selection || selection.isCollapsed) return;
  const surface = $("terminal");
  const inside = node => node && surface && (node === surface || surface.contains(node));
  if (inside(selection.anchorNode) || inside(selection.focusNode)) {
    try { selection.removeAllRanges(); } catch {}
  }
}

export { captureTerminalSelection, clearTerminalNativeSelection, restoreTerminalSelection, terminalSelectionContent };
