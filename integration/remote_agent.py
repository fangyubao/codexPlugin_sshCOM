"""Share sessions with an existing standalone panel. See AGENT_API.md."""

from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
import json
import re


class AgentError(RuntimeError):
    """Stop and inspect the panel. A failed request may already have executed."""


@dataclass(frozen=True)
class Device:
    device_id: str
    name: str
    kind: str
    session_id: str | None
    active: bool
    selected: bool


class Agent:
    """Standard-library client. No connection setup, privilege or approval operations."""

    def __init__(self, port: int, token: str):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Expected a local panel port")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise ValueError("Expected the standalone panel token")
        self._port = port
        self._token = token

    def _call(self, name, arguments, timeout=5):
        # A literal loopback address, no environment proxies, redirects or automatic retries.
        conn = HTTPConnection("127.0.0.1", self._port, timeout=timeout)
        try:
            body = json.dumps({"name": name, "arguments": arguments}).encode()
            headers = {"Content-Type": "application/json", "X-RDA-Token": self._token}
            conn.request("POST", "/api/call", body, headers)
            with conn.getresponse() as response:
                if response.status != 200:
                    raise AgentError(f"{name} failed with HTTP {response.status}")
                envelope = json.load(response)
            if "error" in envelope:
                raise AgentError(f"{name} failed with a JSON-RPC error")
            result = envelope["result"]
            if result.get("isError") or not isinstance(result.get("structuredContent"), dict):
                raise AgentError(f"{name} failed. Check the local panel.")
            return result["structuredContent"]
        except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
            # Never put a raw response, authentication header or command in exceptions.
            raise AgentError(f"{name} unavailable or malformed reply. Do not retry automatically.") from None
        finally:
            conn.close()

    def devices(self) -> list[Device]:
        """Return configured profiles. A disconnected profile has session_id=None."""
        data = self._call("remote_list_devices", {})
        try:
            return [
                Device(
                    d["id"], d["name"], d["kind"],
                    d["status"]["session_id"] if d["status"]["connected"] else None,
                    d["id"] == data["active_device_id"], d["id"] in data["selected_device_ids"],
                )
                for d in data["devices"]
            ]
        except (KeyError, TypeError):
            raise AgentError("Invalid device list") from None

    def targets(self) -> list[Device]:
        """Resolve the current scope, including offline checked devices."""
        devices = self.devices()
        return [d for d in devices if d.selected] or [d for d in devices if d.active]

    def run(self, targets: list[Device], command: str, *, timeout: int = 60) -> list[dict]:
        """Pin exact sessions, then submit one batch. Inspect each returned row's status."""
        targets = tuple(targets)
        if not targets or len({t.device_id for t in targets}) != len(targets):
            raise ValueError("Specify distinct devices from devices()")
        if not isinstance(command, str) or not command.strip() or type(timeout) is not int or timeout < 1:
            raise ValueError("Expected a command and a positive timeout in seconds")
        current = {d.device_id: d for d in self.devices()}
        for t in targets:
            live = current.get(t.device_id)
            if not t.session_id or not live or live.session_id != t.session_id:
                raise AgentError("Disconnected or replaced session. Review devices again.")
            if not (t.selected and live.selected or len(targets) == 1 and t.active and live.active):
                raise AgentError("Use the focused device or explicitly checked devices.")
        data = self._call("remote_exec_batch", {
            "session_ids": [t.session_id for t in targets],
            "use_selection": False, "command": command, "timeout": timeout,
        }, timeout * len(targets) + 5)
        rows = data.get("results")
        if not isinstance(rows, list) or len(rows) != len(targets):
            raise AgentError("Incomplete batch response")
        fields = ("device_id", "status", "stdout", "stderr", "exit_code", "error", "reason")
        for t, row in zip(targets, rows):
            if not isinstance(row, dict) or row.get("device_id") != t.device_id or not row.get("status"):
                raise AgentError("Inconsistent batch response")
        return [{k: row[k] for k in fields if k in row} for row in rows]
