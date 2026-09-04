"""Regression contracts for native terminal selection and clipboard actions.

The remote panel is an MCP App, so the server test process cannot mount a real WebView.  These
checks intentionally sit at the HTML/JavaScript contract boundary: they catch regressions where a
transparent IME sink steals a drag, the host's context menu is allowed to replace the terminal
menu, or a clipboard failure is silently swallowed.  The assertions describe user-visible
behaviour rather than a particular framework implementation.
"""

import re
import unittest
from pathlib import Path


UI_PATH = Path(__file__).resolve().parents[1] / "ui" / "index.html"


def _script_source(html: str) -> str:
    """Return the panel's inline script (the panel deliberately has one script block)."""

    scripts = re.findall(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", html, flags=re.I)
    if not scripts:
        return ""
    return scripts[-1]


def _function_body(source: str, name: str) -> str:
    """Extract a best-effort JavaScript function body for focused contract assertions.

    This is not a JavaScript parser.  It only skips quoted strings and comments while balancing
    braces, which is enough for the small named handlers in the panel and keeps this test free of
    third-party dependencies.
    """

    match = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\(", source)
    if not match:
        return ""
    opening = source.find("{", match.end())
    if opening < 0:
        return ""
    depth = 0
    state = "normal"
    escaped = False
    index = opening
    while index < len(source):
        char = source[index]
        next_char = source[index + 1] if index + 1 < len(source) else ""
        if state == "normal":
            if char in ("'", '"', "`"):
                state = char
            elif char == "/" and next_char == "/":
                state = "line-comment"
                index += 1
            elif char == "/" and next_char == "*":
                state = "block-comment"
                index += 1
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return source[opening + 1 : index]
        elif state == "line-comment":
            if char in ("\n", "\r"):
                state = "normal"
        elif state == "block-comment":
            if char == "*" and next_char == "/":
                state = "normal"
                index += 1
        else:  # quoted string/template; template expressions are irrelevant to brace matching here
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == state:
                state = "normal"
        index += 1
    return ""


def _without_line_comments(source: str) -> str:
    """Drop line comments for checks that distinguish executable bindings from compatibility notes."""

    return re.sub(r"(?m)^\s*//[^\n]*", "", source)


class TerminalClipboardUIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = UI_PATH.read_text(encoding="utf-8")
        cls.script = _script_source(cls.html)

    def assertRegexAny(self, text: str, patterns, message: str = ""):
        for pattern in patterns:
            if re.search(pattern, text, flags=re.I | re.S):
                return
        self.fail(message or f"none of the patterns matched: {patterns!r}")

    def test_terminal_text_is_selectable_and_ime_sink_cannot_cover_drag(self):
        """A mouse drag must create a native selection in the visible terminal surface."""

        self.assertRegex(
            self.html,
            r"\.terminal(?:\s*,[^\{]+)?\s*\{[^}]*user-select\s*:\s*text",
            "#terminal must explicitly opt into native text selection",
        )
        self.assertRegex(
            self.html,
            r"(?:\.terminal\s*,\s*\.terminal\s+\*|\.terminal[^\{]*)\s*\{[^}]*-webkit-user-select\s*:\s*text",
            "WebView/WebKit selection must not be disabled",
        )
        self.assertRegex(self.html, r"#terminal-ime[^\{]*\{[^}]*pointer-events\s*:\s*none")
        # This was the original bug: every mousedown immediately rendered/replaced the live row
        # and focused the hidden textarea before the browser could establish a range.
        self.assertNotRegex(
            _without_line_comments(self.script),
            r'\$\("terminal"\)\.onmousedown\s*=\s*focusTerminalSurface',
        )
        self.assertRegexAny(
            self.script,
            (
                r"\.onpointerdown\s*=",
                r"\.onmousedown\s*=\s*(?!focusTerminalSurface)",
                r"\.addEventListener\(\s*[\"']pointerdown[\"']",
                r"\.addEventListener\(\s*[\"']mousedown[\"']",
            ),
            "terminal must have a pointer/selection gesture handler",
        )
        self.assertRegexAny(
            self.script,
            (r"terminalSelection(?:Active|Moved)", r"selection(?:Drag|Pointer|Gesture)", r"pointer(?:Down|Up)"),
            "drag state must be tracked so focus is deferred until a click",
        )
        begin_body = _function_body(self.script, "beginTerminalSelection")
        self.assertTrue(begin_body, "terminal selection start handler is required")
        self.assertNotIn("focusTerminalSurface", begin_body)
        self.assertNotIn("terminal.render", begin_body)
        self.assertNotIn("preventDefault", begin_body, "left-button drag must retain the browser's native selection gesture")

    def test_context_menu_has_copy_paste_and_select_all_actions(self):
        """Right-clicking the PTY must expose an app-owned menu, not a dead browser menu."""

        required = {
            "terminal-context-menu": "终端菜单",
            "terminal-menu-copy": "复制",
            "terminal-menu-paste": "粘贴",
            "terminal-menu-select-all": "全选",
        }
        for element_id, label in required.items():
            self.assertRegex(self.html, rf'id="{re.escape(element_id)}"')
            self.assertIn(label, self.html)
        self.assertRegexAny(
            self.script,
            (
                r"\.oncontextmenu\s*=",
                r"\.addEventListener\(\s*[\"']contextmenu[\"']",
            ),
            "the terminal must bind contextmenu",
        )
        self.assertRegexAny(
            self.script,
            (r"function\s+handleTerminalContextMenu\b", r"function\s+showTerminalContextMenu\b"),
            "contextmenu needs a named handler",
        )
        self.assertRegexAny(
            self.script,
            (r"function\s+(?:hide|close)TerminalContextMenu\b", r"terminalContextMenuOpen"),
            "context menu must have an explicit close path",
        )
        context_body = _function_body(self.script, "handleTerminalContextMenu") or _function_body(
            self.script, "showTerminalContextMenu"
        )
        self.assertIn("preventDefault", context_body)
        self.assertRegexAny(
            context_body,
            (r"selectedTerminalText", r"selectionSnapshot", r"terminalContextSnapshot"),
            "selection must be captured before a menu click collapses it",
        )
        self.assertRegex(self.script, r'\$\("terminal-menu-copy"\)\.onclick\s*=')
        self.assertRegex(self.script, r'\$\("terminal-menu-paste"\)\.onclick\s*=')
        self.assertRegex(self.script, r'\$\("terminal-menu-select-all"\)\.onclick\s*=')
        # Escape/outside click is important in an embedded panel where the native menu is absent.
        self.assertRegexAny(
            self.script,
            (r"key\s*===\s*[\"']Escape[\"']", r"document\.addEventListener\(\s*[\"']click[\"']"),
            "context menu must be dismissible",
        )

    def test_copy_uses_selected_range_and_restores_it(self):
        """Copy must copy the selected terminal text, even when one endpoint is at a boundary."""

        selected_body = _function_body(self.script, "selectedTerminalText")
        self.assertTrue(selected_body, "selectedTerminalText helper is required")
        self.assertIn("selection.toString", selected_body)
        capture_body = _function_body(self.script, "captureTerminalSelection")
        self.assertRegexAny(
            selected_body + "\n" + capture_body,
            (r"intersectsNode", r"commonAncestorContainer", r"range\s*\.intersectsNode", r"captureTerminalSelection\("),
            "selection detection must tolerate a range endpoint at #terminal's boundary",
        )

        copy_body = _function_body(self.script, "copySelectedTerminalText")
        self.assertTrue(copy_body, "copySelectedTerminalText helper is required")
        self.assertRegexAny(copy_body, (r"clipboardData[^\n]*setData", r"navigator\.clipboard\.writeText", r"execCommand\([\"']copy"))
        self.assertRegexAny(
            copy_body,
            (r"cloneRange", r"removeAllRanges", r"addRange"),
            "copy must preserve the user's selection after the fallback textarea is removed",
        )
        # A failed clipboard operation must not be reported as success.  Requiring a boolean/result
        # return and an error surface catches the former unconditional `return true` regression.
        self.assertRegexAny(copy_body, (r"return\s+(?:copied|success|ok|result)", r"Promise\.resolve\(false\)"))
        # The visible error may be emitted by the menu/shortcut caller rather than the low-level
        # helper; inspect those callers as well as the helper itself.
        copy_callers = "\n".join(
            _function_body(self.script, name)
            for name in ("terminalMenuCopy", "pasteFromTerminalClipboard")
        )
        self.assertRegexAny(
            f"{copy_body}\n{copy_callers}",
            (r"showError", r"log\([^\n]*(?:复制|copy)[^\n]*err", r"复制失败"),
        )
        self.assertNotRegex(copy_body, r"writeText\([^)]*\)\.catch\(\s*\(\)\s*=>\s*\{?\s*\}?\s*\)")

    def test_ctrl_shift_c_and_ctrl_shift_v_are_explicit_terminal_shortcuts(self):
        """MobaXterm-style Ctrl/Cmd+Shift+C/V must work without relying on a hidden textarea."""

        key_body = _function_body(self.script, "handleTerminalSurfaceKeydown")
        self.assertTrue(key_body, "terminal keydown handler is required")
        # Permit either key-normalisation spelling, but require both modifiers and a C branch that
        # invokes the copy action.
        self.assertRegexAny(
            key_body,
            (
                r"(?:ctrlKey|metaKey)[\s\S]{0,260}(?:shiftKey[\s\S]{0,160})?(?:lowerKey|key\.toLowerCase\(\))\s*===\s*[\"']c[\"']",
                r"(?:ctrlKey|metaKey)[\s\S]{0,260}(?:lowerKey|key\.toLowerCase\(\))\s*===\s*[\"']c[\"'][\s\S]{0,160}shiftKey",
            ),
            "Ctrl/Cmd+Shift+C must be recognised",
        )
        self.assertRegexAny(key_body, (r"copySelectedTerminalText", r"copyTerminalSelection"))
        self.assertRegexAny(
            key_body,
            (
                r"(?:ctrlKey|metaKey)[\s\S]{0,260}(?:shiftKey[\s\S]{0,160})?(?:lowerKey|key\.toLowerCase\(\))\s*===\s*[\"']v[\"']",
                r"(?:ctrlKey|metaKey)[\s\S]{0,260}(?:lowerKey|key\.toLowerCase\(\))\s*===\s*[\"']v[\"'][\s\S]{0,160}shiftKey",
            ),
            "Ctrl/Cmd+Shift+V must be recognised",
        )
        self.assertRegexAny(
            key_body,
            (r"readText", r"handleTerminalSurfacePaste", r"pasteTerminalText", r"pasteFromTerminalClipboard"),
        )
        # Both shortcuts must consume the browser event, otherwise WebView2 may move focus or show
        # its own (unavailable) menu instead of operating on the terminal.
        self.assertGreaterEqual(len(re.findall(r"preventDefault\(\)", key_body)), 2)

    def test_paste_reads_clipboard_and_writes_to_the_active_pty(self):
        """Paste actions must send text to the active session rather than the local page."""

        paste_body = _function_body(self.script, "handleTerminalSurfacePaste")
        self.assertTrue(paste_body, "terminal paste handler is required")
        self.assertIn("preventDefault", paste_body)
        self.assertRegexAny(paste_body, (r"clipboardData", r"navigator\.clipboard\.readText", r"readText"))
        send_body = _function_body(self.script, "sendTerminalPaste")
        self.assertRegexAny(
            paste_body + "\n" + send_body,
            (r"writeTerminal", r"sendTerminalPaste", r"remote_shell_write"),
        )
        self.assertRegexAny(paste_body, (r"session", r"session_id"))
        # Multiline paste must become PTY line endings, not a browser form submission.
        self.assertRegexAny(
            paste_body + "\n" + send_body,
            (r"replace\(\/\\r\\n", r"replace\(\/\\n", r"normalized", r"lineTerminator"),
        )
        self.assertRegexAny(
            self.script,
            (r"navigator\.clipboard\.readText", r"function\s+(?:paste|read)TerminalText\b"),
            "the context-menu paste action needs a user-gesture clipboard path",
        )

    def test_context_menu_paste_prefers_native_user_gesture_event(self):
        """Embedded WebViews may reject readText; menu paste must try a trusted paste event first."""

        host_body = _function_body(self.script, "readTerminalClipboardFromHost")
        self.assertTrue(host_body, "the panel needs the local clipboard bridge when iframe reads are denied")
        self.assertIn('remote_clipboard_read', host_body)
        self.assertRegex(host_body, r"session_id")
        self.assertRegex(host_body, r"panel_token")
        native_body = _function_body(self.script, "readTerminalClipboardFromNativePaste")
        self.assertTrue(native_body, "native paste bridge is required for WebView clipboard permissions")
        self.assertRegex(native_body, r"terminal-ime")
        self.assertRegex(native_body, r"addEventListener\(\s*[\"']paste[\"']")
        self.assertRegex(native_body, r"execCommand\(\s*[\"']paste[\"']\s*\)")
        self.assertRegex(native_body, r"clipboardData")
        self.assertRegex(native_body, r"stopImmediatePropagation")
        self.assertRegex(native_body, r"if\s*\(!settled\)\s*timer\s*=\s*setTimeout")
        read_body = _function_body(self.script, "readTerminalClipboard")
        self.assertRegex(read_body, r"preferHost")
        self.assertRegex(read_body, r"readTerminalClipboardFromHost")
        self.assertRegex(read_body, r"preferNative")
        menu_body = _function_body(self.script, "pasteFromTerminalClipboard")
        self.assertRegex(menu_body, r"readTerminalClipboard\([^)]*options")
        self.assertRegex(
            self.script,
            r'terminal-menu-paste"\)\.onclick\s*=\s*\(\)\s*=>[\s\S]{0,260}preferNative\s*:\s*true',
            "right-click paste must opt into the native user-gesture path",
        )
        self.assertRegex(
            self.script,
            r'terminal-menu-paste"\)\.onclick\s*=\s*\(\)\s*=>[\s\S]{0,220}preferHost\s*:\s*true',
            "right-click paste must try the permission-independent local bridge",
        )

    def test_clipboard_and_context_menu_failures_are_visible_to_the_user(self):
        """Permission-denied clipboard APIs must produce an error dialog/toast, never a silent no-op."""

        self.assertRegex(self.html, r'id="error-dialog"')
        self.assertRegex(self.script, r"function\s+showError\b")
        copy_body = _function_body(self.script, "copySelectedTerminalText")
        paste_body = _function_body(self.script, "handleTerminalSurfacePaste")
        clipboard_helpers = "\n".join(
            _function_body(self.script, name)
            for name in (
                "copySelectedTerminalText",
                "terminalMenuCopy",
                "readTerminalClipboard",
                "pasteFromTerminalClipboard",
                "handleTerminalSurfacePaste",
            )
        )
        combined = clipboard_helpers
        self.assertRegexAny(
            combined,
            (
                r"showError\([^)]*(?:复制|粘贴|clipboard|Clipboard|copy|paste)",
                r"(?:复制|粘贴)[^\n]{0,100}(?:失败|拒绝|不可用)",
                r"clipboard[^\n]{0,100}(?:showError|error-dialog|error-text)",
            ),
            "clipboard failures need a visible explanation",
        )
        # A bare catch that discards read/write errors is specifically forbidden.
        self.assertNotRegex(combined, r"clipboard\.readText\(\)[\s\S]{0,100}catch\(\s*\(\)\s*=>\s*\{?\s*\}?\s*\)")
        self.assertNotRegex(combined, r"clipboard\.writeText\([^)]*\)[\s\S]{0,100}catch\(\s*\(\)\s*=>\s*\{?\s*\}?\s*\)")


if __name__ == "__main__":
    unittest.main()
