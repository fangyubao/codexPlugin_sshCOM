"""MCP wire protocol shared by the stdio launcher and standalone HTTP adapter.

Device drivers and session management belong to the application. This module
only frames messages, dispatches requests and separates panel data from model data.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from copy import deepcopy
import json
from pathlib import Path
import sys
from typing import Any, BinaryIO, TYPE_CHECKING

from tool_catalog import UI_ENTRYPOINT_META, UI_URI, tools

if TYPE_CHECKING:
    from server import App

Message = dict[str, Any]

SERVER_NAME = "remote-device-agent"
SERVER_VERSION = "0.8.2"
# Inline icon for the MCP catalog. Other surfaces use the plugin manifest.
SERVER_ICON = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none'%3E%3Crect x='2.5' y='3.5' width='19' height='14' rx='2.5' stroke='%237aa2f7' stroke-width='1.7'/%3E%3Cpath d='m6.5 8 3 2.5-3 2.5M11.5 13h4' stroke='%237aa2f7' stroke-width='1.7' stroke-linecap='round' stroke-linejoin='round'/%3E%3Cpath d='M7 20.5h10' stroke='%237aa2f7' stroke-width='1.7' stroke-linecap='round'/%3E%3C/svg%3E"
PANEL_MIME = "text/html;profile=mcp-app"


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _initialize(params: Message) -> Message:
    return {
        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
        "capabilities": {"tools": {}, "resources": {"subscribe": False}},
        "serverInfo": {
            "name": SERVER_NAME,
            "version": SERVER_VERSION,
            "icons": [{"src": SERVER_ICON, "mimeType": "image/svg+xml", "sizes": ["any"]}],
        },
    }


def _panel_resource() -> Message:
    return {
        "uri": UI_URI,
        "name": "Remote Connections",
        "description": "Remote device sidebar and terminal UI",
        "mimeType": PANEL_MIME,
        "_meta": {"ui": {"permissions": {"clipboardWrite": {}}}},
    }


def read_panel(uri: str) -> Message:
    """Read only the installed panel. A requested URI never becomes a file path."""
    if uri != UI_URI:
        raise ValueError(f"unknown resource: {uri}")
    path = Path(__file__).resolve().parent.parent / "ui" / "index.html"
    if not path.is_file():
        raise ValueError("UI resource is not installed")
    meta = _panel_resource()["_meta"]
    meta["ui"].update(prefersBorder=True, csp={"connectDomains": [], "resourceDomains": []})
    meta["openai/widgetDescription"] = (
        "Interactive Remote Connections workspace with device selection, terminal, "
        "SSH file tree, linked Xpra desktops and drag-and-drop transfer."
    )
    return {"contents": [{
        "uri": uri,
        "mimeType": PANEL_MIME,
        "text": path.read_text(encoding="utf-8"),
        "_meta": meta,
    }]}


def _tool_result(name: str, data: Message) -> Message:
    """Only the owning panel receives credentials and clipboard text through _meta."""
    meta = {}
    if name == "remote_proxy_start" and data.get("token"):
        private = {"token", "endpoint", "environment", "export_command", "curl_example"}
        meta["remote_proxy"] = {k: v for k, v in data.items() if k in private}
        data = {k: v for k, v in data.items() if k not in private}
    elif name == "remote_open_shell" and data.get("panel_token"):
        meta["remote_shell"] = {"panel_token": data["panel_token"]}
        data = {k: v for k, v in data.items() if k != "panel_token"}
    elif name == "remote_xpra_tunnel":
        meta["remote_desktop"] = {"desktop_password": data["desktop_password"], "url": data["url"]}
        data = {"tunnel": True}
    elif name == "remote_workspace_settings":
        meta["remote_settings"] = data
        data = {"panel": True}
    elif name == "remote_clipboard_read":
        meta["remote_clipboard"] = {"text": str(data.get("text") or "")}
        data = {k: v for k, v in data.items() if k != "text"}
    elif name == "remote_open_panel":
        meta = deepcopy(UI_ENTRYPOINT_META)

    result = {
        "content": [{"type": "text", "text": json_text(data)}],
        "structuredContent": data,
    }
    if meta:
        result["_meta"] = meta
    return result


def _call_tool(app: App, params: Message) -> Message:
    name = params.get("name", "")
    try:
        result = _tool_result(name, app.dispatch_tool(name, params.get("arguments") or {}))
        if name == "remote_open_panel" and getattr(app, "_task_panel", None) is not None:
            try:
                result["_meta"]["remote_web"] = {"url": app._task_panel.url()}
            except OSError:
                # A host that disallows a loopback listener can still use the MCP panel.
                pass
        return result
    except Exception as exc:
        message = str(exc)
        app.audit.record(name or "unknown", None, {"error": message}, ok=False)
        return {
            "isError": True,
            "content": [{"type": "text", "text": message}],
            "structuredContent": {"error": message},
        }


def _error(request_id: Any, code: int, message: str) -> Message:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle(app: App, request: Message, *, list_tools: Callable = tools) -> Message | None:
    """Serve one JSON-RPC message. Both HTTP and stdio use this exact envelope."""
    method = request.get("method")
    request_id = request.get("id")
    params = request.get("params") or {}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "initialize":
        result = _initialize(params)
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list_tools()}
    elif method == "tools/call":
        result = _call_tool(app, params)
    elif method == "resources/list":
        result = {"resources": [_panel_resource()]}
    elif method == "resources/read":
        try:
            result = app.resource_read(params.get("uri", ""))
        except Exception as exc:
            return _error(request_id, -32000, str(exc))
    elif method == "prompts/list":
        result = {"prompts": []}
    else:
        return _error(request_id, -32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def iter_requests(stream: BinaryIO | None = None) -> Iterable[Message]:
    """Accept newline JSON and legacy Content-Length frames, measured in UTF-8 bytes."""
    if stream is None:
        stream = sys.stdin.buffer
    while first := stream.readline():
        payload = first
        if first.lower().startswith(b"content-length:"):
            try:
                length = int(first.split(b":", 1)[1].strip())
            except ValueError:
                continue
            while stream.readline() not in (b"", b"\r\n", b"\n"):
                pass
            if length <= 0:
                continue
            payload = stream.read(length)
            if not payload:
                return
        try:
            value = json.loads(payload.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            yield value


def run_stdio(app_factory: Callable[[], App], read_requests: Callable[[], Iterable[Message]]) -> int:
    """Run until EOF. An unexpected handler error must not close sibling sessions."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    app = app_factory()
    try:
        for request in read_requests():
            try:
                response = app.handle(request)
                if response is None:
                    continue
                line = json_text(response)
            except Exception as exc:
                line = json_text(_error(request.get("id"), -32603, str(exc)))
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
    finally:
        app.close()
    return 0
