# Remote Device Agent

Remote Device Agent is a local-first Codex plugin for developing on Linux servers and ARM boards.
It provides SSH and serial sessions, an SSH remote file explorer with drag-and-drop transfer, a
multi-device terminal workspace, and a guarded serial-to-SSH bootstrap workflow.

## Multi-device sessions

Every connected device profile owns an independent session workspace. The panel shows one
MobaXterm-style tab per open SSH or serial session; switching tabs changes the visible terminal and
file outline without disconnecting the other sessions. The `＋` button at the right of the tab strip
opens and connects the next saved device that does not yet have a tab, or opens the add-device form
when another profile is needed. Closing a tab disconnects only that session; it does not delete the
saved device profile or change the batch selection.

The checkboxes in the device list are a separate, task-local agent target selection. **连接所选**
opens a tab and connects each selected profile. **批量命令** runs one command through
`remote_exec_batch` against the exact connected session snapshot and renders results grouped by
device. An unconnected selected profile is reported as `not_connected` and cannot receive a
command. The agent should use the focused tab's exact `session_id` for a single-device action, or
read `remote_get_target_selection` and use `remote_exec_batch` when the user asks for all selected
devices. The selection is not persisted in device profiles and is cleared when the MCP task ends.
Serial tabs provide the terminal and batch command path, but intentionally do not expose the SSH
file outline.

## Current status

This repository contains the first runnable prototype:

- local MCP server with device profiles and session tools;
- SSH sessions through Paramiko, SFTP listing and transfer;
- serial console sessions through pyserial when installed;
- host-key verification and a credential-store abstraction;
- session-scoped sudo/admin leases with an explicit lock action;
- high-risk command confirmation and audit events;
- a dependency-free MCP Apps UI resource with a device sidebar, terminal, and SSH file explorer;
- direct user keyboard/paste/control-key input to the live SSH or serial PTY, without routing each
  command through Codex reasoning;
- removable device profiles, including cleanup of credentials that are not shared by another
  profile;
- an ANSI-aware terminal renderer (SGR 16/256/true-color, cursor/OSC controls, prompt/path/file
  highlighting) with incremental remote-locale decoding to keep UTF-8/GBK/Big5 paths readable;
- a visible blinking PTY block cursor (including ANSI show/hide modes), detached frame-coalesced
  keyboard writes with a bounded four-batch in-flight window, non-blocking active polling, and
  incremental DOM rendering so fast typing does not build an RPC or repaint backlog;
- an opt-in, authenticated SOCKS5 listener that lets a trusted LAN device use this computer's
  current system/VPN route for TCP traffic;
- serial bootstrap planning and an opt-in execution path for installing OpenSSH.

The panel is opened by the `remote_open_panel` render tool (or the bundled
`remotecmd` command). Installing a plugin does not itself invoke an MCP tool, so a new Codex
task must call that entry point before a panel tab can be shown. On Codex builds with MCP Apps side
panel support, the tool opens a native right-side `Remote Device Agent` tab next to the built-in tabs;
the panel uses the standard MCP Apps bridge and requests the host's fullscreen/side workspace mode.
The public plugin manifest does not expose a permanent app-chrome sidebar registration field. Some
desktop builds additionally gate third-party MCP entries in the right-side **New tab** picker; when
that host gate is off, invoking the command still opens the right-side tab, but the item is not listed
in **+**. This is a host capability/allowlist decision, not something the plugin can safely override.

In a new Codex task, use the plugin starter prompt or run:

```text
/remote-device-agent:remotecmd
```

When no device profile exists, the panel opens the **Add remote device** form automatically.

## Run locally

Install Python dependencies:

```powershell
python -m pip install -r mcp-server/requirements.txt
```

Run the MCP server directly:

```powershell
node mcp-server/launch.js
```

Run the protocol smoke tests:

```powershell
python -m unittest discover -s mcp-server -p "test_*.py"
```

Device profiles are stored without secrets in the platform configuration directory. Credentials use
the OS keyring when the optional `keyring` package is available; otherwise they are session-only.
Passwords entered by the panel are session-only unless the user explicitly checks a “remember” box;
when entered in the Add Device form, an unchecked password is held only in panel memory until the
first connect/elevation (and a password-backed profile starts connecting immediately after save).
SFTP paths normalize `~`/`~/…` to the SSH login directory so the file tree and terminal share one cwd.
See `mcp-server/README.md` for setup and security details.

The terminal requests `xterm-256color` from SSH and reports the detected remote `locale charmap` in
the toolbar. PTY bytes are decoded incrementally across polling boundaries; ANSI escape sequences
are interpreted in the panel instead of being shown as literal `^[` text. The file outline uses
matching colors for directories, source/config/data/image/archive/binary files. A device profile may
override detection with `metadata.terminal_encoding` when a minimal image reports no locale.

After connecting, click anywhere in the terminal and type directly—there is no visible command-input
bar. A transparent, internal IME sink gives Windows/Chinese input methods a native composition target
without changing the MobaXterm-style terminal surface. The active PTY has a blinking block cursor
that follows the remote readline position; paste, Enter, Tab, arrows, function keys, Ctrl+C/Ctrl+D
and other common terminal control sequences are delivered to the same interactive PTY used by the
remote shell. Ctrl+C copies selected terminal text and sends an interrupt when there is no selection.
Drag across terminal output to select ordinary text. Right-click the selection for **复制**, **粘贴**,
and **全选**; `Ctrl/Cmd+C` copies a selection, while `Ctrl/Cmd+Shift+C` and
`Ctrl/Cmd+Shift+V` are explicit terminal shortcuts (plain `Ctrl/Cmd+V` also works through the
native paste event). The selected range is preserved while live SSH output is refreshed, and a
clipboard permission failure is shown in an error dialog instead of being silently ignored.
When the Codex side-panel iframe denies direct clipboard reads, that explicit Paste action uses a
capability-gated local clipboard bridge; it reads plain text once, does not persist or log the
content, and rejects payloads above the terminal's 1 MiB input limit. Plain Ctrl/Cmd+V remains
available as the browser-native fallback.
Printable bytes are coalesced into small batches and sent through a detached, bounded input window;
Enter and control keys drain that window first so byte order is preserved. The active poller uses a
non-blocking PTY drain, while the output view repaints incrementally. These panel actions call the
local MCP service directly, so Codex does not need to reason before every keystroke or command.
The delete button beside a device asks for confirmation, disconnects that device, removes its
profile, and deletes only saved credential references that no other profile uses.

The **Local VPN/proxy forwarding** control starts an authenticated SOCKS5 TCP proxy on a selected
local IPv4 interface. Automatic mode chooses the interface used to reach the SSH host, which is
normally the shared LAN interface. Outbound connections follow the computer's current operating
system routing/VPN. This is not a transparent router and does not replace the board's default
route. The default one-click mode immediately applies the one-time proxy environment to the active
remote terminal; you can disable it and instead use **Apply to current terminal**, copy the proxy
URL, or configure a remote tool with `ALL_PROXY`/its SOCKS5 option. The generated credential is
valid only while the listener is running. Bind only on trusted networks, keep the firewall
restricted, and stop forwarding after use.

The proxy environment is session-scoped: it affects commands launched inside the active remote PTY
after export. While the listener is running, independent `remote_exec` calls and the
  read-only hardware probe receive the same short-lived proxy environment automatically. SFTP,
  upload, and download continue over their normal SSH channel; the proxy never changes the board's
  default route or silently affects unrelated devices.

The first administrator elevation on an SSH session is explicit. The UI can use a saved admin
credential or prompt once, then the server keeps a short sudo lease for that session only and revokes
it on disconnect/lock. In a batch command, `as_admin` is evaluated independently for every selected
session, so one device without an active lease is reported as `needs_privilege` without changing
the other devices.

## Scope boundary

SSH is the full development mode: terminal, remote file tree, current-directory sync, and transfer.
Serial is the initialization/recovery/debug console. It can produce an SSH bootstrap plan, but it
does not promise a generic serial file tree, especially while a board is still in a bootloader.
The proxy supports authenticated SOCKS5 TCP `CONNECT`; it does not provide UDP forwarding,
transparent routing, or automatic chaining to a separately configured HTTP proxy.
