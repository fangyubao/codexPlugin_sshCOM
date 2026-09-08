# Local MCP server and standalone Web service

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

The proxy is opt-in and does not modify remote routes. Its outbound sockets follow the local
computer's operating-system routing/VPN. The panel can export the returned SOCKS5 URL to the active
PTY; while the listener is running, model-driven `remote_exec` and the read-only hardware probe
receive the same internal environment automatically. SFTP transfer remains on the existing SSH
channel. Bind it only to a trusted LAN interface and stop it after use.

## Multi-device routing

`remote_connect` creates or reuses one live session per device profile, so several SSH and serial
sessions can coexist. `remote_set_target_selection` and `remote_get_target_selection` maintain an
ordered, task-local checkbox selection; it is intentionally not stored in device profiles.
`remote_exec_batch` resolves either that selection or explicit `device_ids`/`session_ids`, executes
independently (with a bounded worker pool), and returns one isolated result row per device in the
requested order. A missing live session is reported as `not_connected`; a missing admin lease is
reported as `needs_privilege` for that device only. High-risk commands are preflighted for the full
target set before any device is touched.
