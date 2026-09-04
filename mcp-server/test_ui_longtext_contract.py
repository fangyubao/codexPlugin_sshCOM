"""Regression contracts for long terminal lines and paste bursts."""

import re
import unittest
from pathlib import Path


UI_PATH = Path(__file__).resolve().parents[1] / "ui" / "index.html"


class TerminalLongTextUIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = UI_PATH.read_text(encoding="utf-8")
        scripts = re.findall(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", cls.html, flags=re.I)
        cls.script = scripts[-1] if scripts else ""

    def test_long_rows_have_stable_block_line_boxes_and_wrapping(self):
        """A large ANSI span run must wrap in a block line box, never overlay adjacent rows."""

        self.assertRegex(self.html, r"\.terminal\s*\{[^}]*white-space\s*:\s*pre-wrap")
        self.assertRegex(
            self.html,
            r"\.terminal\s+\.line\s*\{[^}]*display\s*:\s*block[^}]*line-height\s*:\s*inherit",
        )
        self.assertRegex(self.html, r"\.terminal\s+\.line\s*\{[^}]*overflow-wrap\s*:\s*anywhere")
        self.assertRegex(self.html, r"\.terminal\s+\.line\s*>\s*span\s*\{[^}]*white-space\s*:\s*inherit")

    def test_renderer_does_not_reuse_a_10k_column_cell_for_long_paste(self):
        """The former 10,000-column clamp overwrote the tail of long pasted commands."""

        ensure = re.search(r"ensureCursor\s*\(\)\s*\{([\s\S]*?)\n\s*\}", self.script)
        self.assertIsNotNone(ensure, "TerminalRenderer.ensureCursor must remain explicit")
        body = ensure.group(1)
        self.assertNotRegex(body, r"this\.cursor\s*=\s*10000(?:;|$)")
        self.assertRegex(self.script, r"MAX_RENDER_COLUMNS\s*=\s*1024\s*\*\s*1024")
        # If a hostile/oversized stream exceeds the safety bound, the renderer must drop new
        # cells rather than repeatedly assigning the final cell (which is what looked like glyph
        # overlap in the old implementation).
        write = re.search(r"write\(character\)\s*\{([\s\S]*?)\n\s*\}", self.script)
        self.assertIsNotNone(write, "TerminalRenderer.write must remain explicit")
        self.assertRegex(write.group(1), r"this\.cursor\s*>=\s*MAX_RENDER_COLUMNS")

    def test_paste_is_bounded_by_the_interactive_queue(self):
        """A paste burst must have a finite queue limit and fixed-size batches."""

        self.assertRegex(self.script, r"INTERACTIVE_MAX_PENDING_BYTES\s*=\s*64\s*\*\s*1024")
        self.assertRegex(self.script, r"INTERACTIVE_BATCH_BYTES\s*=\s*256")
        self.assertRegex(self.script, r"sendTerminalPaste[\s\S]{0,1200}writeTerminal\(normalized")


if __name__ == "__main__":
    unittest.main()
