"""Static contract checks for the multi-tab/multi-select MCP Apps panel.

The browser sandbox is not available to the server unit-test process, so these checks deliberately
stay at the DOM/script contract boundary.  They catch accidental cache/sync regressions such as a
button with no handler or a batch response renderer that ignores the nested ``result`` payload.
"""

import re
import unittest
from pathlib import Path


UI_PATH = Path(__file__).resolve().parents[1] / "ui" / "index.html"


class MultiDeviceUIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = UI_PATH.read_text(encoding="utf-8")

    def test_multidevice_controls_exist_and_are_bound(self):
        required_ids = (
            "device-list",
            "select-all",
            "connect-selected",
            "batch-command",
            "batch-form",
            "batch-close",
            "session-tabs",
            "new-terminal",
        )
        for element_id in required_ids:
            self.assertRegex(self.html, rf'id="{re.escape(element_id)}"')
        handlers = {
            "select-all": "onchange",
            "connect-selected": "onclick",
            "batch-command": "onclick",
            "batch-form": "onsubmit",
            "batch-close": "onclick",
            "new-terminal": "onclick",
        }
        for element_id, event_name in handlers.items():
            self.assertRegex(
                self.html,
                rf'\$\("{re.escape(element_id)}"\)\.{event_name}\s*=',
                msg=f"missing {event_name} handler for #{element_id}",
            )
        for function_name in ("closeWorkspace", "connectSelectedDevices", "openBatchDialog", "runBatchCommand"):
            self.assertRegex(self.html, rf"(?:async\s+)?function\s+{function_name}\b")

    def test_terminal_tab_strip_has_add_action_and_no_dead_live_input_tab(self):
        """The visible strip must switch real workspaces and expose a working + action.

        The former ``实时输入`` pseudo-tab only focused the terminal and looked selectable,
        which made it appear broken.  Direct PTY input is now activated by clicking the terminal
        surface itself; the strip is reserved for actual terminal workspaces.
        """
        self.assertIn('class="session-tabs-row"', self.html)
        self.assertIn('aria-label="远程终端标签"', self.html)
        self.assertIn('class="session-tab-new" id="new-terminal"', self.html)
        self.assertIn("function createTerminalTab", self.html)
        self.assertRegex(self.html, r'\$\("new-terminal"\)\.onclick\s*=')
        self.assertNotIn('id="live-terminal"', self.html)
        self.assertNotIn("实时输入", self.html)
        self.assertNotIn('id="terminal-tab"', self.html)
        self.assertNotIn('class="tabs"', self.html)

    def test_terminal_tabs_keep_active_state_and_are_device_bound(self):
        self.assertIn('tab.setAttribute("role", "tab")', self.html)
        self.assertIn('tab.setAttribute("aria-selected", state.activeWorkspace === workspace ? "true" : "false")', self.html)
        self.assertIn('tab.dataset.deviceId = device.id || ""', self.html)
        self.assertRegex(self.html, r'tab\.onclick = \(\) => selectDevice(?:\$\d+)?\(device\)')
        self.assertIn('title="新建终端标签（选择或添加远程设备）"', self.html)

    def test_new_terminal_action_opens_and_connects_a_real_profile(self):
        """The plus action must create a usable PTY-backed tab, not a dead label."""
        self.assertRegex(self.html, r"const opened = await selectDevice(?:\$\d+)?\(device\)")
        self.assertRegex(self.html, r"const connected = await connect(?:\$\d+)?\(\)")
        self.assertIn("终端标签已创建，但", self.html)

    def test_workspace_and_batch_operations_are_session_bound(self):
        self.assertIn("workspaces: new Map()", self.html)
        self.assertIn("selectedIds: new Set()", self.html)
        self.assertIn("function workspaceForId", self.html)
        self.assertRegex(self.html, r"function\s+startPolling\(workspace")
        self.assertRegex(self.html, r"function\s+stopPolling\(workspace")
        self.assertIn("session_id: sessionId", self.html)
        self.assertIn("remote_exec_batch", self.html)
        self.assertIn("use_selection: false", self.html)

    def test_selection_response_and_nested_batch_result_are_rendered(self):
        self.assertIn("result?.selection || result || {}", self.html)
        self.assertIn("row.result && typeof row.result === \"object\"", self.html)
        self.assertIn("const normalized = unwrapBatchRow(row)", self.html)
        self.assertIn("state.selectionSequence", self.html)

    def test_selection_sync_does_not_clobber_pending_local_edits(self):
        """Refresh/hydration must yield to a newer local selection revision.

        These checks intentionally assert the important guard terms rather than the exact
        implementation shape.  A future UI refactor may move the helper, but it must retain a
        dirty bit, a monotonic revision, and an epoch that invalidates reads completed after a
        write.
        """
        self.assertIn("selectionDirty", self.html)
        self.assertRegex(self.html, r"function\s+markSelectionDirty\b")
        self.assertRegex(self.html, r"state\.selectionSequence\s*\+=\s*1\s*;")
        self.assertRegex(self.html, r"requestSelectionSequence\s*=\s*state\.selectionSequence")
        self.assertRegex(self.html, r"requestSelectionWriteEpoch\s*=\s*state\.selectionWriteEpoch")
        self.assertRegex(self.html, r"!state\.selectionDirty\s*&&\s*!state\.selectionSyncTimer")
        self.assertRegex(self.html, r"requestSelectionWriteEpoch\s*===\s*state\.selectionWriteEpoch")
        self.assertRegex(self.html, r"writeEpoch\s*!==\s*state\.selectionWriteEpoch")
        self.assertRegex(self.html, r"if\s*\(sequence\s*!==\s*state\.selectionSequence\)\s*return;")
        self.assertIn("state.selectionWriteEpoch += 1", self.html)

    def test_bridge_selection_notifications_yield_to_local_edits(self):
        self.assertIn("output.selection || output.target_selection", self.html)
        self.assertRegex(self.html, r"selection && !state\.selectionDirty && !state\.selectionSyncTimer")
        self.assertIn("const known = new Set(state.devices.map(device => device.id))", self.html)

    def test_external_model_sessions_are_adopted_without_stealing_focus(self):
        self.assertIn("function adoptExternalSessionResult", self.html)
        self.assertIn("function workspaceBySessionId", self.html)
        self.assertIn("function syncExternalWorkspaceCwd", self.html)
        self.assertIn("output.connected === true", self.html)
        self.assertIn("renderSessionTabs()", self.html)
        self.assertIn("appMeta.remote_shell?.panel_token", self.html)

    def test_remote_directory_updates_stay_bound_to_the_matching_workspace(self):
        self.assertIn("workspace.cwdSyncPending", self.html)
        self.assertIn("syncExternalWorkspaceCwd(sessionId, output.cwd, output.device_id)", self.html)
        self.assertIn("workspace.cwdRequest += 1", self.html)

    def test_live_terminal_has_visible_cursor_and_batched_keyboard_writes(self):
        """The PTY surface must feel local even though writes cross the MCP bridge."""
        self.assertIn(".terminal .terminal-cursor", self.html)
        self.assertIn('classes.unshift("terminal-cursor")', self.html)
        self.assertIn('caret.textContent = cell.char || ""', self.html)
        self.assertIn('const cell = cells[index] || { char: "", style:', self.html)
        self.assertIn("this.remoteCursorVisible", self.html)
        self.assertIn("interactiveWriteQueue", self.html)
        self.assertIn("interactiveFlushPromise", self.html)
        self.assertIn("detachedBridge", self.html)
        self.assertIn("dispatchInteractiveFast", self.html)
        self.assertIn("INTERACTIVE_MAX_IN_FLIGHT", self.html)
        self.assertIn("INTERACTIVE_MAX_PENDING_BYTES", self.html)
        self.assertIn("onAck", self.html)
        self.assertRegex(self.html, r"setTimeout\(\(\)\s*=>\s*\{[\s\S]*?flushInteractiveWrites\(workspace\)[\s\S]*?\},\s*16\)")
        self.assertIn("coalesce: true", self.html)
        self.assertRegex(self.html, r"writeTerminalImmediate\(payload,\s*\{[^}]*notify:[^}]*\},\s*workspace\)")

    def test_terminal_output_render_is_incremental_between_history_trims(self):
        self.assertIn("renderedCommittedCount", self.html)
        self.assertIn("renderInvalidated", self.html)
        self.assertIn("requestAnimationFrame(flush)", self.html)
        self.assertIn("insertBefore(this.renderLine(this.lines[index])", self.html)
        self.assertIn("lastElementChild.replaceWith(current)", self.html)
        self.assertRegex(self.html, r"trimLines\(\).*renderInvalidated\s*=\s*true")

    def test_terminal_output_follows_bottom_after_viewport_overflow(self):
        """New output stays visible unless the user deliberately scrolls upward."""
        self.assertIn("overflow-anchor:none", self.html)
        self.assertIn("min-height:0; height:0", self.html)
        self.assertNotIn('class="command-row"', self.html)
        self.assertIn("this.followOutput = true", self.html)
        self.assertIn("this.suppressScrollTracking", self.html)
        self.assertIn("this.scrollPinToken = 0", self.html)
        self.assertIn("addEventListener(\"scroll\", this.onScroll", self.html)
        self.assertIn("const shouldFollowOutput = this.followOutput || wasAtBottom", self.html)
        self.assertIn("scrollToBottom(element)", self.html)
        self.assertIn("const maxScrollTop = Math.max(0, element.scrollHeight - element.clientHeight)", self.html)
        self.assertIn("new ResizeObserver(handleTerminalResize)", self.html)
        self.assertIn("terminal?.keepAtBottom()", self.html)
        self.assertIn("scroll-behavior:auto", self.html)

    def test_terminal_layout_survives_short_embedded_panels(self):
        """A compact MCP side panel must leave a real viewport for the PTY surface."""
        self.assertRegex(self.html, r"\.app\s*\{[^}]*grid-template-rows:40px minmax\(0,1fr\)")
        self.assertRegex(self.html, r"aside\s*\{[^}]*min-height:0[^}]*overflow:auto")
        self.assertRegex(self.html, r"\.explorer\s*\{[^}]*min-height:0[^}]*overflow:hidden")
        self.assertIn("grid-template-rows:34px 36px minmax(0,1fr) 27px", self.html)
        self.assertIn("flex-wrap:nowrap", self.html)
        self.assertIn("overflow-x:auto", self.html)
        self.assertIn("white-space:pre-wrap", self.html)
        self.assertIn("word-break:break-word", self.html)
        self.assertIn("overflow-wrap:anywhere", self.html)
        self.assertIn(".terminal-content", self.html)
        self.assertIn("contentResizeObserver", self.html)
        self.assertIn("userScrollIntentUntil", self.html)
        self.assertRegex(self.html, r"#terminal-ime\s*\{[^}]*min-height:0[^}]*max-height:100%")

    def test_terminal_surface_supports_ime_and_screen_clear(self):
        """The terminal is the only visible input surface and accepts CJK composition."""
        self.assertNotIn('id="command"', self.html)
        self.assertNotIn('class="command-row"', self.html)
        self.assertNotIn('id="send"', self.html)
        self.assertIn('id="terminal-ime"', self.html)
        self.assertIn("imeComposing: false", self.html)
        self.assertIn("imeCommit: null", self.html)
        self.assertIn("imeLastCommit: null", self.html)
        self.assertIn('imePendingCommit: ""', self.html)
        self.assertRegex(self.html, r"function\s+rememberPendingImeCommit\b")
        self.assertIn('const input = $("terminal-ime");', self.html)
        self.assertRegex(self.html, r"function\s+flushImeInput\b")
        self.assertIn('["compositionstart", handleImeCompositionStart]', self.html)
        self.assertIn('["compositionupdate", handleImeCompositionUpdate]', self.html)
        self.assertIn('["compositionend", handleImeCompositionEnd]', self.html)
        self.assertIn('["beforeinput", handleImeBeforeInput]', self.html)
        self.assertIn('["input", handleImeInput]', self.html)
        self.assertIn("document.addEventListener(eventName, routeTerminalImeEvent, true);", self.html)
        self.assertIn("event.target !== terminalIme && !path.includes(terminalIme)", self.html)
        self.assertIn('$("terminal").onmousedown = beginTerminalSelection;', self.html)
        self.assertIn('$("terminal").onfocus = () => { state.terminalFocus = true;', self.html)
        self.assertRegex(self.html, r"function\s+selectedTerminalText\b")
        self.assertRegex(self.html, r"function\s+copySelectedTerminalText\b")
        self.assertIn('document.execCommand("copy")', self.html)
        self.assertIn('event.clipboardData?.setData("text/plain", value)', self.html)
        self.assertIn('helper.setSelectionRange(0, helper.value.length)', self.html)
        self.assertIn('selection.removeAllRanges(); ranges.forEach(range => selection.addRange(range))', self.html)
        self.assertIn('lowerKey === "c"', self.html)
        self.assertIn('event.isComposing || state.imeComposing || state.imeCommit', self.html)
        self.assertIn('const fallback = String(event?.data || "") || String(state.imePendingCommit || "") || String(input?.value || "");', self.html)
        self.assertIn('const pending = { fallback, flushed: false }', self.html)
        self.assertIn("const IME_COMMIT_GRACE_MS = 120", self.html)
        self.assertIn("rememberImeCommit(flushImeInput(commit.fallback, { preferFallback: true }))", self.html)
        self.assertIn("event.isComposing", self.html)
        self.assertIn('const committed = eventData || commit.fallback || String(state.imePendingCommit || "") || value', self.html)
        self.assertIn('rememberPendingImeCommit(event.data)', self.html)
        self.assertIn('if (state.imeComposing) {', self.html)
        self.assertIn('resetImeState({ flushPending: true })', self.html)
        self.assertIn('inputType === "insertCompositionText"', self.html)
        self.assertIn('key === "Process"', self.html)
        self.assertIn("imeKeyCode === 229", self.html)
        self.assertIn("The hidden textarea must remain a genuine native text editor", self.html)
        self.assertRegex(self.html, r"function\s+isScreenClearCommand\b")
        self.assertIn("/^clean$/i.test(line.trim())", self.html)
        self.assertIn('const lineTerminator = state.session.kind === "serial" ? "\\r\\n" : "\\r";', self.html)
        self.assertIn('const enterPayload = /^clean$/i.test(line.trim()) ? `\\x15clear${lineTerminator}` : lineTerminator;', self.html)
        self.assertIn("writeTerminal(enterPayload, { notify: true })", self.html)
        self.assertNotIn("writeTerminal(`${outgoingLine}", self.html)
        self.assertRegex(self.html, r"function\s+clearLocalTerminal\b")
        self.assertIn("terminal.resetScreen();", self.html)
        self.assertIn("terminal.render();", self.html)
        self.assertIn('key.toLowerCase() === "l"', self.html)
        self.assertIn("flushPendingImeCommit()", self.html)
        self.assertIn("this.renderedElement = null", self.html)

    def test_interactive_terminal_has_visible_cursor_and_batched_input(self):
        self.assertIn(".terminal-cursor", self.html)
        self.assertIn("#terminal-ime", self.html)
        self.assertIn("caret-color:transparent", self.html)
        self.assertIn('mode === 25', self.html)
        self.assertRegex(self.html, r"renderLine\(entry, live = false\)")
        self.assertIn('classes.unshift("terminal-cursor")', self.html)
        self.assertIn('caret.textContent = cell.char || ""', self.html)
        self.assertIn('const cell = cells[index] || { char: "", style:', self.html)
        self.assertRegex(self.html, r"function\s+flushInteractiveWrites\b")
        self.assertRegex(self.html, r"function\s+enqueueInteractiveWrite\b")
        self.assertIn("interactiveWriteQueue", self.html)
        self.assertIn("interactiveFlushPromise", self.html)
        self.assertIn("bridgeDetachedRequest", self.html)
        self.assertRegex(self.html, r"interactiveInFlight\s*\|\|\s*0\)\s*<\s*INTERACTIVE_MAX_IN_FLIGHT")
        self.assertIn("interactiveQueueBytes", self.html)
        self.assertIn("discardInteractiveWrites", self.html)
        self.assertIn("coalesce: true", self.html)
        self.assertIn("minimumDelay = workspace === state.activeWorkspace ? 55 : 300", self.html)
        self.assertIn("const waitMs = workspace === state.activeWorkspace ? 20 : 45", self.html)
        self.assertIn("low_latency: true", self.html)
        self.assertIn("setInterval(() => pollShell(workspace), 55)", self.html)


if __name__ == "__main__":
    unittest.main()
