"""The public contract must be inspectable offline, without a device or server."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import server
import ssh_transfer
import tool_catalog


class ToolCatalogTests(unittest.TestCase):
    def export(self, *args):
        # Isolate the CLI from both other plugin files and third-party packages.
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp, "profiles")
            proc = subprocess.run(
                [sys.executable, "-I", "-S", str(Path(tool_catalog.__file__).resolve()), *args],
                cwd=temp,
                env={**os.environ, "RDA_CONFIG_DIR": str(config)},
                capture_output=True,
                timeout=15,
            )
            self.assertFalse(config.exists())
        return proc

    def test_export_matches_live_tools_list(self):
        offline = self.export()
        self.assertEqual(offline.returncode, 0, offline.stderr)
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, RDA_CONFIG_DIR=temp):
            app = server.App()
            try:
                reply = app.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            finally:
                app.close()
        self.assertEqual(json.loads(offline.stdout), reply["result"])
        tools = reply["result"]["tools"]
        groups = tool_catalog.tool_groups()
        self.assertEqual([t["name"] for t in tools], [n for names in groups.values() for n in names])
        for item in tools:
            schema = item["inputSchema"]
            self.assertTrue(set(schema["required"]) <= schema["properties"].keys(), item["name"])
            ui = item.get("_meta", {}).get("ui")
            if ui:
                self.assertEqual(ui["resourceUri"], server.UI_URI)

    def test_agent_filter_tracks_visibility_and_rejects_app_only_queries(self):
        listed = self.export("--list", "--agent")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        groups = json.loads(listed.stdout)
        self.assertIn("remote_open_panel", groups["panel"])
        expected = [
            item for item in tool_catalog.tools()
            if "model" in item.get("_meta", {}).get("ui", {}).get("visibility", ["model"])
        ]
        self.assertEqual(tool_catalog.tools(agent=True), expected)
        self.assertEqual([n for names in groups.values() for n in names], [t["name"] for t in expected])
        for name in ["remote_update_device", "remote_clipboard_read", "remote_transfer_start", "remote_transfer_status",
                     "remote_transfer_cancel", "remote_drag_out", "remote_drop_upload", "remote_save_desktop"]:
            with self.assertRaises(ValueError):
                tool_catalog.tools(name, agent=True)

    def test_selection_in_request_order_and_failure_on_unknown_tool(self):
        names = ["remote_exec", "remote_get_target_selection"]
        selected = self.export("--agent", *names)
        self.assertEqual(selected.returncode, 0, selected.stderr)
        self.assertEqual([t["name"] for t in json.loads(selected.stdout)["tools"]], names)
        commands = self.export("--group", "commands")
        self.assertEqual(json.loads(commands.stdout)["tools"], tool_catalog.tools(group="commands"))
        missing = self.export("remote_exec", "does_not_exist")
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(missing.stdout)
        self.assertIn(b"does_not_exist", missing.stderr)

    def test_nested_schemas_can_be_modified_without_changing_other_calls(self):
        item = tool_catalog.tools("remote_open_panel")[0]
        item["_meta"]["ui"]["visibility"].clear()
        self.assertIn("remote_open_panel", tool_catalog.tool_groups(agent=True)["panel"])
        command = tool_catalog.tools("remote_exec")[0]
        command["inputSchema"]["properties"]["session_id"]["type"] = "integer"
        fresh = tool_catalog.tools("remote_exec")[0]
        self.assertEqual(fresh["inputSchema"]["properties"]["session_id"]["type"], "string")

    def test_transfer_helper_matches_panel_tools(self):
        self.assertEqual(
            list(ssh_transfer.transfer_tools(server.UI_URI)),
            [t for t in tool_catalog.tools(group="files") if t["name"].startswith("remote_transfer_")],
        )


if __name__ == "__main__":
    unittest.main()
