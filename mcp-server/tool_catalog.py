"""Offline MCP tool definitions shared by the server and client integrations.

    python mcp-server/tool_catalog.py --agent --list
    python mcp-server/tool_catalog.py --agent remote_get_target_selection remote_exec
    python mcp-server/tool_catalog.py --group commands

With no arguments the output matches the MCP tools/list result. Importing this
module never loads device drivers, opens a connection, or reads a profile.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Iterator

Tool = dict[str, Any]

# These limits are also used by server.py when dispatching calls.
MAX_BATCH_TARGETS = 32
MAX_BATCH_WORKERS = 8
MAX_PROXY_CONNECTIONS = 64
MAX_PROXY_IDLE_TIMEOUT = 3600

# MCP hosts can cache HTML across reinstalls. Bump the URI with panel changes.
UI_URI = "ui://remote-device-agent/remote-panel-v30.html"
UI_ENTRYPOINT_META = {
    "ui": {"resourceUri": UI_URI, "visibility": ["app", "model"]},
    # Codex Desktop uses the thread entrypoint in the side panel's new-tab picker.
    "openai/ui": {
        "entrypoints": [{"type": "thread"}],
        "preferredModelDisplayMode": "fullscreen",
    },
    "openai/outputTemplate": UI_URI,
}

_STRING = {"type": "string"}
_INTEGER = {"type": "integer"}
_BOOLEAN = {"type": "boolean"}
_IDS = {
    "type": "array",
    "items": _STRING,
    "maxItems": MAX_BATCH_TARGETS,
    "uniqueItems": True,
}
_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "openWorldHint": False,
    "idempotentHint": True,
}


def tool_definition(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
    **metadata: Any,
) -> Tool:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required or []},
        **metadata,
    }


def _panel() -> list[Tool]:
    return [
        tool_definition(
            "remote_open_panel",
            "Open Remote Connections for SSH, serial, USB ADB or linked Xpra desktops. The task panel shares this server's live sessions.",
            {},
            title="远程连接",
            annotations=_READ_ONLY,
            _meta={
                **UI_ENTRYPOINT_META,
                "openai/toolInvocation/invoking": "Opening Remote Connections",
                "openai/toolInvocation/invoked": "Remote Connections is ready",
            },
        ),
    ]


def _devices() -> list[Tool]:
    return [
        tool_definition(
            "remote_list_devices",
            "List configured SSH, serial and USB ADB devices, live sessions and the current "
            "target selection.",
            {},
        ),
        tool_definition(
            "remote_lan_neighbors",
            "Discover local multicast services on a selected private IPv4 interface.",
            {"interface":_STRING}, _meta={"ui":{"resourceUri":UI_URI,"visibility":["app"]}},
        ),
        tool_definition(
            "remote_list_usb_devices",
            "List ADB devices and Rockchip Loader/Maskrom devices with local tools. Does not "
            "flash or reboot.",
            {},
        ),
        tool_definition(
            "remote_set_target_selection",
            "Set the ordered device selection that the local panel authorizes Codex to treat as "
            "its current multi-device target. This only records intent for the current MCP task; "
            "it does not connect, disconnect, or run commands.",
            {
                "device_ids": _IDS,
                "selected_device_ids": _IDS,
                "session_ids": _IDS,
                "active_device_id": {"type": "string", "description": "Focused profile ID. An empty string clears focus. Omit to preserve existing focus."},
            },
        ),
        tool_definition(
            "remote_get_target_selection",
            "Resolve current Agent targets before acting. Use selection.agent_targets. Checked devices always "
            "take priority over the focused desktop or terminal. Never substitute another session for an offline target.",
            {},
        ),
        tool_definition(
            "remote_upsert_device",
            "Create or update a device profile. For SSH, metadata.xpra may contain url, ssh, reconnect and follow. Never include plaintext secrets.",
            {"device": {"type": "object"}},
            ["device"],
        ),
        tool_definition(
            "remote_update_device",
            "Edit one saved device by stable ID from the local panel. Blank secrets keep current credentials.",
            {"device": {"type": "object"}, "expected_updated_at": _STRING,
             "password": _STRING, "admin_password": _STRING},
            ["device"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
        ),
        tool_definition(
            "remote_remove_device",
            "Remove a saved device profile after explicit approval, disconnect its active "
            "session, and delete unshared credentials unless delete_credentials=false.",
            {"device_id": _STRING, "delete_credentials": _BOOLEAN, "approved": _BOOLEAN},
            ["device_id"],
        ),
        tool_definition(
            "remote_list_serial_ports",
            "List serial ports visible to the local machine.",
            {},
        ),
        tool_definition(
            "remote_store_credential",
            "UI/local setup action: store one secret in the OS keyring or an ephemeral process "
            "store. Never ask the model to invent a secret.",
            {"credential_ref": _STRING, "secret": _STRING, "kind": _STRING, "require_persistent": {"type":"boolean"}},
            ["credential_ref", "secret"],
        ),
    ]


def _sessions() -> list[Tool]:
    return [
        tool_definition(
            "remote_connect",
            "Connect over SSH, serial, or USB ADB (kind=adb, adb_serial required). Passwords are "
            "session-only unless save_credential=true.",
            {
                "device_id": _STRING,
                "trust_on_first_use": _BOOLEAN,
                "password": _STRING,
                "passphrase": _STRING,
                "save_credential": _BOOLEAN,
            },
            ["device_id"],
        ),
        tool_definition(
            "remote_disconnect",
            "Close a remote session.",
            {"session_id": _STRING},
            ["session_id"],
        ),
        tool_definition(
            "remote_session_status",
            "Get connection state, active workspace path, and transport.",
            {"session_id": _STRING},
            ["session_id"],
        ),
        tool_definition(
            "remote_elevate",
            "Activate administrator/sudo privilege for the current SSH session. The password is "
            "accepted only as a local UI input and is never returned; save_credential controls "
            "whether a new secret is persisted.",
            {
                "session_id": _STRING,
                "credential_ref": _STRING,
                "password": _STRING,
                "remember_seconds": _INTEGER,
                "save_credential": _BOOLEAN,
            },
            ["session_id"],
        ),
        tool_definition(
            "remote_lock_privilege",
            "Revoke the active administrator privilege lease for an SSH session.",
            {"session_id": _STRING},
            ["session_id"],
        ),
        tool_definition(
            "remote_change_directory",
            "Set the active SSH workspace directory and, by default, synchronize the live PTY. "
            "Serial sessions do not expose a file tree.",
            {"session_id": _STRING, "path": _STRING, "sync_shell": _BOOLEAN},
            ["session_id", "path"],
        ),
    ]


def _commands() -> list[Tool]:
    arguments = {
        "command": _STRING,
        "cwd": _STRING,
        "timeout": _INTEGER,
        "get_pty": _BOOLEAN,
        "approved": _BOOLEAN,
        "as_admin": _BOOLEAN,
    }
    return [
        tool_definition(
            "remote_workspace_settings",
            "Panel-only SSH folder bindings and user environment.",
            {"session_id":_STRING,"panel_token":_STRING,"action":_STRING,"id":_STRING,"local":_STRING,
             "remote":_STRING,"key":_STRING,"value":_STRING,"direction":_STRING,"approved":_BOOLEAN},
            ["session_id","panel_token","action"], _meta={"ui":{"resourceUri":UI_URI,"visibility":["app"]}},
        ),
        tool_definition(
            "remote_workbench",
            "Read SSH system metrics, hardware inventory or development tools.",
            {"session_id":_STRING,"page":{"type":"string","enum":["monitor","hardware","environment"]}},
            ["session_id","page"], annotations=_READ_ONLY,
        ),
        tool_definition(
            "remote_exec",
            "Execute a command on a connected device. Use as_admin=true only after "
            "remote_elevate; destructive commands require approved=true.",
            {"session_id": _STRING, **arguments},
            ["session_id", "command"],
        ),
        tool_definition(
            "remote_exec_batch",
            "Execute the same command independently on multiple connected devices. Provide "
            "explicit device_ids/session_ids, or omit them to use the current panel target "
            "selection. Results are isolated and grouped per device; destructive commands still "
            "require approved=true for the complete target set.",
            {
                "device_ids": _IDS,
                "session_ids": _IDS,
                "use_selection": {
                    "type": "boolean",
                    "description": (
                        "Use the current panel selection. Defaults to true only when no explicit "
                        "targets are supplied."
                    ),
                },
                **arguments,
                "max_parallel": {
                    "type": "integer",
                    "description": f"Maximum simultaneous commands, 1-{MAX_BATCH_WORKERS}.",
                },
            },
            ["command"],
        ),
    ]


def _terminal() -> list[Tool]:
    return [
        tool_definition(
            "remote_open_shell",
            "Open or reuse an interactive SSH or serial terminal.",
            {"session_id": _STRING, "width": _INTEGER, "height": _INTEGER},
            ["session_id"],
        ),
        tool_definition(
            "remote_shell_write",
            "Write text, raw base64 bytes, or a named control key to an interactive session. Use "
            "key for Ctrl/arrow/function keys; use append_newline only when a line terminator is "
            "intended.",
            {
                "session_id": _STRING,
                "data": _STRING,
                "data_base64": _STRING,
                "key": {
                    "type": "string",
                    "description": "enter, tab, backspace, escape, arrow keys, F1-F12, or Ctrl-C/Ctrl-D/etc.",
                },
                "append_newline": _BOOLEAN,
                "interactive": {
                    "type": "boolean",
                    "description": (
                        "Set by the local panel for raw PTY keyboard input; model command "
                        "execution should use remote_exec."
                    ),
                },
                "panel_token": {
                    "type": "string",
                    "description": "Opaque token supplied to the local panel; never invent one in chat.",
                },
                "approved": _BOOLEAN,
            },
            ["session_id"],
        ),
        tool_definition(
            "remote_xpra_check",
            "Check this connected device for Xpra desktop prerequisites. Serial requires user confirmation at a Linux shell.",
            {"session_id": _STRING, "device_id": _STRING, "panel_token": _STRING, "confirm_serial": _BOOLEAN},
            ["session_id", "device_id", "panel_token"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
        ),
        tool_definition(
            "remote_xpra_install",
            "Recheck and install the specific Xpra package plan approved in this device's panel.",
            {"session_id": _STRING, "device_id": _STRING, "panel_token": _STRING, "plan_id": _STRING, "confirmed": _BOOLEAN},
            ["session_id", "device_id", "panel_token", "plan_id", "confirmed"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
        ),
        tool_definition(
            "remote_xpra_deploy",
            "Start the deployment approved in the current SSH panel. No client commands or URLs.",
            {"session_id": _STRING, "device_id": _STRING, "panel_token": _STRING,
             "plan_id": _STRING, "approved": _BOOLEAN, "asset_approved": _BOOLEAN,
             "options": {"type": "object", "oneOf": [
                        {"additionalProperties": False, "properties": {"source": {"const": True}}, "required": ["source"]},
                        {"additionalProperties": False,
                         "properties": {flag: _BOOLEAN for flag in ("install", "configure", "start", "autostart")},
                         "required": ["install", "configure", "start", "autostart"]}]}},
            ["session_id", "device_id", "panel_token", "plan_id", "approved", "options"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
        ),
        tool_definition(
            "remote_xpra_native",
            "Launch the current SSH device's verified native desktop client or disconnect its RDP tunnel.",
            {"session_id":_STRING, "device_id":_STRING, "panel_token":_STRING, "operation":_STRING,
             "protocol":_STRING, "port":{"type":"integer"}, "approved":_BOOLEAN},
            ["session_id","device_id","panel_token","operation","approved"],
            _meta={"ui":{"resourceUri":UI_URI,"visibility":["app"]}},
        ),
        tool_definition(
            "remote_xpra_agent",
            "Use local Codex to deploy an Xpra desktop via this confirmed SSH, Linux ADB or UART session.",
            {"session_id": _STRING, "device_id": _STRING, "panel_token": _STRING,
             "approved": _BOOLEAN, "confirm_serial": _BOOLEAN, "native_action":_STRING,
             "options": {"type": "object", "additionalProperties": False,
                         "properties": {flag: _BOOLEAN for flag in ("autostart", "allow_assets", "allow_repo")},
                         "required": ["autostart", "allow_assets", "allow_repo"]}},
            ["session_id", "device_id", "panel_token", "approved", "options"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
        ),
        tool_definition(
            "remote_xpra_progress",
            "Read a bounded deployment log from this connected device.",
            {"session_id": _STRING, "device_id": _STRING, "panel_token": _STRING, "job_id": _STRING},
            ["session_id", "device_id", "panel_token", "job_id"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
        ),
        tool_definition(
            "remote_xpra_stop",
            "Stop only the verified plugin desktop after explicit confirmation. Keep SSH and boot settings.",
            {"session_id": _STRING, "device_id": _STRING, "panel_token": _STRING, "approved": {"type":"boolean"}},
            ["session_id", "device_id", "panel_token", "approved"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
        ),
        tool_definition(
            "remote_xpra_tunnel",
            "Connect the managed desktop over this SSH session only. The panel gets the address and password privately.",
            {"session_id": _STRING, "device_id": _STRING, "panel_token": _STRING},
            ["session_id", "device_id", "panel_token"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
        ),
        # The clipboard text is available only to the panel through MCP _meta.
        tool_definition(
            "remote_clipboard_read",
            "Read plain text from the local computer only for the active panel Paste action. This "
            "app-only tool never persists or logs clipboard contents.",
            {
                "session_id": _STRING,
                "panel_token": {
                    "type": "string",
                    "description": "Opaque capability supplied to the active Remote Connections panel.",
                },
            },
            ["session_id", "panel_token"],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
            annotations=_READ_ONLY,
        ),
        tool_definition(
            "remote_shell_read",
            "Read streamed output from an interactive session. Set low_latency=true for the local "
            "terminal poller; this drains already-buffered bytes without waiting and keeps "
            "keyboard input responsive.",
            {
                "session_id": _STRING,
                "max_bytes": _INTEGER,
                "wait_ms": _INTEGER,
                "low_latency": _BOOLEAN,
                "poll_only": {
                    "type": "boolean",
                    "description": "Alias for low_latency used by older panels.",
                },
            },
            ["session_id"],
        ),
        tool_definition(
            "remote_shell_resize",
            "Resize an interactive SSH terminal.",
            {"session_id": _STRING, "width": _INTEGER, "height": _INTEGER},
            ["session_id", "width", "height"],
        ),
        tool_definition(
            "remote_shell_close",
            "Close the SSH shell or disconnect an interactive USB ADB session.",
            {"session_id": _STRING},
            ["session_id"],
        ),
    ]


def transfer_tools(uri: str) -> Iterator[Tool]:
    text = {"type": "string"}
    start = {
        "direction": {"type": "string", "enum": ["upload", "download"]},
        "kind": {"type": "string", "enum": ["file", "directory"]},
        "remote_path": {
            "type": "string",
            "description": "Absolute destination directory for upload or source path for download.",
        },
    }
    for action, description in (
        ("start", "Choose a local file/directory and stream a file or directory over SSH without overwriting."),
        ("status", "Read progress for the panel's current SSH transfer."),
        ("cancel", "Cancel the current SSH transfer."),
    ):
        fields = start if action == "start" else {"job_id": text}
        fields = {"session_id": text, "panel_token": text, **fields}
        descriptor = tool_definition(
            "remote_transfer_" + action,
            description,
            fields,
            list(fields),
            _meta={"ui": {"resourceUri": uri, "visibility": ["app"]}},
            annotations={"readOnlyHint": action == "status", "destructiveHint": False},
        )
        descriptor["inputSchema"]["additionalProperties"] = False
        yield descriptor


def _drag_tools() -> Iterator[Tool]:
    common = {"session_id": _STRING, "panel_token": _STRING}
    target = {"remote_path": _STRING, "kind": {"type": "string", "enum": ["file", "directory"]}}
    for name, description, properties, required in (
        ("remote_drag_out", "Start a user-initiated Windows copy drag from an SSH file row.",
         target, ["remote_path", "kind"]),
        ("remote_save_desktop", "Save one SSH file or folder to the local Windows desktop without overwriting.",
         target, ["remote_path", "kind"]),
        ("remote_drop_upload", "Stage and publish one dropped file or folder using SFTP.",
         {**target, "action": {"type": "string", "enum": ["begin", "directory", "chunk", "finish"]},
          "job_id": _STRING, "name": _STRING, "path": _STRING, "content_base64": _STRING,
          "offset": _INTEGER, "final": _BOOLEAN}, ["action"]),
    ):
        descriptor = tool_definition(
            name, description, {**common, **properties}, [*common, *required],
            _meta={"ui": {"resourceUri": UI_URI, "visibility": ["app"]}},
            annotations={"readOnlyHint": False, "destructiveHint": False},
        )
        descriptor["inputSchema"]["additionalProperties"] = False
        yield descriptor


def _files() -> list[Tool]:
    return [
        tool_definition(
            "remote_list_files",
            "List an SSH/SFTP directory. Serial and USB ADB have no file tree.",
            {"session_id": _STRING, "path": _STRING},
            ["session_id"],
        ),
        *transfer_tools(UI_URI),
        *_drag_tools(),
        tool_definition(
            "remote_upload",
            "Upload a local file or UI-provided base64 payload to an SSH/SFTP device.",
            {
                "session_id": _STRING,
                "local_path": _STRING,
                "remote_path": _STRING,
                "content_base64": _STRING,
                "filename": _STRING,
                "overwrite": _BOOLEAN,
            },
            ["session_id", "remote_path"],
        ),
        tool_definition(
            "remote_download",
            "Download an SSH/SFTP file to the local machine, or return a base64 payload to a UI.",
            {
                "session_id": _STRING,
                "remote_path": _STRING,
                "local_path": _STRING,
                "overwrite": _BOOLEAN,
                "as_base64": _BOOLEAN,
            },
            ["session_id", "remote_path"],
        ),
    ]


def _setup() -> list[Tool]:
    return [
        tool_definition(
            "remote_probe",
            "Inspect OS, architecture, package manager, disk, and common development tools.",
            {"session_id": _STRING},
            ["session_id"],
        ),
        tool_definition(
            "remote_bootstrap_ssh",
            "Create or execute a guarded serial-to-SSH installation plan. Returns a plan unless "
            "approved=true.",
            {
                "session_id": _STRING,
                "approved": _BOOLEAN,
                "username": _STRING,
                "public_key": _STRING,
                "ssh_port": _INTEGER,
            },
            ["session_id"],
        ),
    ]


def _proxy() -> list[Tool]:
    return [
        tool_definition(
            "remote_proxy_start",
            "Use mode=ssh to share this computer's network via an authenticated HTTP proxy on the "
            "board's loopback SSH forward. Legacy mode=socks5 listens locally. No default route "
            "changes.",
            {
                "session_id": _STRING,
                "device_id": _STRING,
                "mode": {"type": "string", "enum": ["ssh", "socks5"], "default": "ssh"},
                "vpn_ip": {
                    "type": "string",
                    "description": (
                        "Optional local VPN adapter IPv4 for ssh mode. Omit to use the configured "
                        "loopback HTTP/SOCKS5 proxy or system routes."
                    ),
                },
                "listen_host": {
                    "type": "string",
                    "description": "Local IPv4 interface. Omit to select the route to the connected SSH host.",
                },
                "listen_port": {"type": "integer", "description": "0 chooses a free port; otherwise 1-65535."},
                "local_port": {
                    "type": "integer",
                    "description": "Alias for listen_port used by older panels.",
                },
                "max_connections": {"type": "integer", "description": f"1-{MAX_PROXY_CONNECTIONS}."},
                "idle_timeout": {
                    "type": "integer",
                    "description": f"Idle timeout in seconds, 10-{MAX_PROXY_IDLE_TIMEOUT}.",
                },
                "approved": {
                    "type": "boolean",
                    "description": "Required when the listener is reachable from the LAN or all IPv4 interfaces.",
                },
            },
            ["session_id"],
        ),
        tool_definition(
            "remote_proxy_stop",
            "Stop the proxy owned by an SSH session and close its forwarded connections.",
            {"session_id": _STRING, "device_id": _STRING, "proxy_id": _STRING},
            ["session_id"],
        ),
        tool_definition(
            "remote_proxy_status",
            "Return proxy state for an SSH session without exposing its authentication token.",
            {"session_id": _STRING, "device_id": _STRING, "proxy_id": _STRING},
            ["session_id"],
        ),
        tool_definition(
            "remote_proxy_check",
            "Probe the active proxy from the remote SSH host using a bounded Google connectivity "
            "check. No proxy credential is returned.",
            {
                "session_id": _STRING,
                "device_id": _STRING,
                "proxy_id": _STRING,
                "timeout": _INTEGER,
            },
            ["session_id"],
        ),
    ]


_GROUPS = {
    "panel": _panel,
    "devices": _devices,
    "sessions": _sessions,
    "commands": _commands,
    "terminal": _terminal,
    "files": _files,
    "setup": _setup,
    "proxy": _proxy,
}


def _visible(tool: Tool) -> bool:
    """When visibility is omitted, MCP tools are available to the model."""
    visibility = tool.get("_meta", {}).get("ui", {}).get("visibility")
    return visibility is None or "model" in visibility


def tools(*names: str, group: str | None = None, agent: bool = False) -> list[Tool]:
    """Return independent descriptors, preserving requested or MCP registration order.

    agent=True excludes app-only tools. It does not grant permission to execute
    commands or to supply credentials. Unknown or excluded names raise ValueError.
    """
    if group is not None and group not in _GROUPS:
        raise ValueError(f"Unknown group: {group}")
    available: dict[str, Tool] = {}
    builders = [_GROUPS[group]] if group else _GROUPS.values()
    for build in builders:
        for item in build():
            if agent and not _visible(item):
                continue
            name = item["name"]
            if name in available:
                raise ValueError(f"Duplicate tool: {name}")
            available[name] = item
    missing = [name for name in names if name not in available]
    if missing:
        raise ValueError("Unknown or excluded tools: " + ", ".join(missing))
    order = dict.fromkeys(names) if names else available.keys()
    return [deepcopy(available[name]) for name in order]


def tool_groups(*, agent: bool = False) -> dict[str, list[str]]:
    """List tool names by feature without returning the full schemas."""
    return {
        group: [item["name"] for item in tools(group=group, agent=agent)]
        for group in _GROUPS
    }


def main() -> None:
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", help="Exact MCP tool names, in the desired order")
    parser.add_argument("--list", action="store_true", help="Show tool names by group")
    parser.add_argument("--group", choices=_GROUPS, help="Include tools from one group")
    parser.add_argument("--agent", action="store_true", help="Omit tools visible only to the panel")
    args = parser.parse_args()
    if args.list:
        if args.names or args.group:
            parser.error("--list shows every group. Omit it to select a group or individual tools.")
        output = tool_groups(agent=args.agent)
    else:
        try:
            output = {"tools": tools(*args.names, group=args.group, agent=args.agent)}
        except ValueError as error:
            parser.error(str(error))
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
