# Local MCP server and standalone Web service

For integration start with [Agent API](../integration/AGENT_API.md).
Inspect exact schemas offline with `python mcp-server/tool_catalog.py --agent remote_list_devices remote_exec`
from the plugin root. The live MCP tools/list response uses this same catalog.
The [code map](../ARCHITECTURE.md) locates the transport, device and frontend entry points.

The server speaks newline-delimited JSON-RPC over stdio and implements the MCP methods needed by
Codex. It deliberately keeps the connection manager local: SSH and serial traffic never needs to
pass through a hosted service.

For an instant, model-independent UI, run `powershell -ExecutionPolicy Bypass -File
scripts/start-local-web.ps1` from the plugin root. `mcp-server/local_web.py` serves the same UI and
routes `/api/tools/call` to the in-process `App` over a loopback-only HTTP server. It uses a random
per-run token, accepts no non-loopback bind address, and does not require Codex, an MCP task, or
Internet access. The stdio entry point remains unchanged for the embedded Codex sidebar.

## Security model

- Device profiles contain connection metadata only.
- The panel-only `remote_update_device` accepts a patch in `device` with the existing ID.
  Optional top-level `password` and `admin_password` replace saved credentials. A replacement
  requires a writable OS keyring. A failed write keeps the previous profile and credentials.
  Empty fields leave the saved passwords untouched. One-time passwords stay in the panel until use.
- Passwords and key passphrases are stored by `keyring` when available; the fallback store is
  in-memory and is cleared when the process exits.
- SSH host keys are rejected by default unless already present in `known_hosts` or the caller
  explicitly passes `trust_on_first_use: true`.
- Commands matching destructive patterns return a confirmation request unless `approved: true`.
- Sustained NPU/GPU/accelerator stress commands also require explicit confirmation.
- Audit records are redacted and contain no credential values.
- The app-only `remote_clipboard_read` tool requires the active panel's opaque shell capability;
  it reads plain text only for an explicit Paste click, returns it through MCP app metadata, and
  never places clipboard contents in model-visible tool output or audit records.
- The optional LAN SOCKS5 proxy requires a random per-run credential, supports TCP `CONNECT` only,
  is owned by one live SSH session, and is stopped when that session or the MCP server closes.

`admin_username` optionally selects the sudo target user (normally `root`). The configured SSH user
must already be allowed to run sudo for that target; the plugin does not rewrite `sudoers`.

`remote_store_credential` is intended for the plugin UI or an explicit local setup action. The model
should not invent or request secret values in chat.

The panel uses `remote_proxy_start` with `mode=ssh` and an optional local `vpn_ip`. It requests
an SSH remote forward on 127.0.0.1 with an ephemeral port. An authenticated HTTP proxy handles
HTTP and HTTPS CONNECT through system routes or a configured local HTTP/SOCKS5 proxy. No local
LAN listener is required. The shell receives temporary proxy variables, as do `remote_exec` and
`remote_probe` in that session. Only enable on trusted boards at an idle shell prompt. The
automatic Google connectivity check uses remote curl. The legacy `mode=socks5` remains available
through MCP with the existing approval gate for non-loopback listeners.

## USB consoles and file transfers

Use `remote_list_usb_devices` to list ADB serials and optional Rockchip boot-mode observations.
Create an ADB profile with `kind=adb` and an explicit `adb_serial`. Interactive input goes to
an ADB PTY, while guarded commands start separate shells on the same device. Loader and Maskrom
observations are read-only. SSH privilege leases and serial bootstrap do not apply to ADB.

The panel-only `remote_transfer_start`, `remote_transfer_status` and `remote_transfer_cancel`
tools require the current shell capability. The server opens a local Tk chooser, stages the data
in a private directory and moves it into place on success. The tar stream uses an extra SSH
channel. A separate SFTP subsystem handles metadata and renames. The existing small-file
base64 tools keep their original size limits.

The panel uses `remote_drop_upload` for a dropped tree or file. Each root gets one job.
Send `begin`, directory entries and sequential `chunk` requests (up to 512 KiB decoded),
then `finish`. A private SFTP staging directory keeps partial uploads out of the final path.
On Windows, `remote_drag_out` starts a copy-only OLE drag while the mouse is held. It renders
CF_HDROP on demand in an isolated temporary folder and lets the receiving Shell folder
perform the copy. When OLE reports a drop with no copy and never fetched the data, a verified
release over the background of a local Shell folder can start a direct download. Ambiguous
targets are ignored. The explicit `remote_save_desktop` retry uses the Windows known desktop
folder. Both direct paths reject collisions. These tools require the current panel capability
and accept no local destination path from the panel. Progress and cancellation use the
existing transfer tools.

## Multi-device routing

`remote_connect` creates or reuses one live session per device profile, so several SSH, serial and ADB
sessions can coexist. `remote_set_target_selection` and `remote_get_target_selection` maintain an
ordered, task-local checkbox selection; it is intentionally not stored in device profiles.
`remote_exec_batch` resolves either that selection or explicit `device_ids`/`session_ids`, executes
independently (with a bounded worker pool), and returns one isolated result row per device in the
requested order. A missing live session is reported as `not_connected`; a missing admin lease is
reported as `needs_privilege` for that device only. High-risk commands are preflighted for the full
target set before any device is touched.
