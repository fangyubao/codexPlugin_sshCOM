---
name: remote-device-operations
description: Connect Codex to configured Linux hosts or ARM boards over SSH or serial, use the active remote workspace, inspect and edit remote files, transfer files, install missing development dependencies, and bootstrap SSH through a serial console when needed.
---

# Remote device operations

Use the Remote Device Agent MCP tools when the user asks to work on a configured remote host,
development board, or serial console.

## Panel-first startup

When the user activates this plugin, asks to open Remote Connections, or asks to choose a remote
host, immediately call `remote_open_panel` and leave the returned UI open. Do not stop at a textual
description of the workflow and do not treat loading this skill as the user-visible result. If the
tool is not available in the current task, tell the user to start a new Codex task after enabling or
reinstalling the plugin; do not silently fall back to a pretend terminal.

## Desktop deployment

For headless Linux deployments, the connected terminal offers **桌面 → Agent 一键部署**.
Only the panel can authorize this job. It is bound to that SSH, Linux root ADB or idle
Linux root UART session. Leave the console alone while `xpra_agent_busy` is true.
The local Codex CLI receives reduced diagnostic facts and chooses predefined steps.
The desktop viewer still needs an SSH tunnel. The advanced SSH options work without a model.

## Operating rules

1. When the user asks to use the remote side panel, call `remote_open_panel` first. Start with
   `remote_list_devices` and identify the exact target. Never guess between devices with
   similar names or addresses.
2. Before each operation on the current device(s), call `remote_get_target_selection` and inspect
   `selection.agent_targets`. Checked devices take precedence, including when only one is checked
   or all are offline. With no checks, follow the active linked Xpra desktop or terminal.
   Verify each device and live session ID. Send batch commands to the verified session IDs with
   `use_selection=false`. For an explicitly named single device, keep the command on that device.
   If a target is offline or ambiguous, never substitute a different tab. A standalone Web
   process is separate from this task. Use the task's own linked panel for shared SSH sessions.
3. Each SSH/serial profile may have its own open tab and live session. Switching tabs must not be
   treated as disconnecting siblings. Keep batch output separated by `device_id`; a selected but
   disconnected profile is `not_connected` and must not be retried against another session.
4. Prefer an existing SSH session for development. Use serial for first-boot setup, recovery, and
   debugging; serial does not provide a remote file tree.
5. Before changing a device, use `remote_probe` to learn its architecture, distribution, package
   manager, available disk, and current working directory.
6. Use `remote_list_files`, `remote_upload`, and `remote_download` for SSH/SFTP file work. Keep the
   active workspace path explicit in every operation.
7. When SSH is not available, connect over serial and ask for confirmation before
   `remote_bootstrap_ssh` performs an installation plan. The tool returns a plan first by default.
8. Install only missing dependencies. Prefer the device's package manager and verify versions after
   installation. Make setup steps idempotent.
9. Treat passwords and private-key passphrases as secrets. Use `remote_store_credential` only from
   the plugin UI or an explicit local setup action; never ask the user to paste a secret into chat,
   never echo a secret, and never include one in a command or report.
10. For a privileged SSH action, call `remote_elevate` after the user confirms the target. If the
   profile has an `admin_username`, it is used as the sudo target (the SSH user must already be
   authorized by sudoers). The lease is session-scoped; call `remote_lock_privilege` when the user
   asks to revoke it. High-risk commands require explicit `approved: true`. Explain the target and command before asking
   for approval. Stop immediately if the user cancels.
11. After a change, verify the result and report the device, command, exit status, and any remaining
   issue. Keep output from multiple devices clearly separated.
12. If the user enables local VPN/proxy forwarding, verify the listener and a bounded remote
   connectivity check first. The active SSH session's `remote_exec` and probe calls inherit the
   proxy while it is running; never print or copy the one-time proxy credential into chat.

## Typical workflows

### SSH development

Connect, select a workspace directory, inspect the remote tree, upload or edit files, install only
missing tools, then run the project's build and tests on the remote host.

### Serial to SSH handoff

Connect to the serial console, detect whether it is a Linux shell or bootloader, probe the system,
prepare an SSH plan, get confirmation, install/configure OpenSSH, verify the network and SSH login,
then switch the same device profile to SSH mode. If there is no Linux userland, stop and explain that
a board-specific flashing or bootloader workflow is required.
