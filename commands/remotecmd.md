---
description: Open Remote Connections for SSH, serial, USB ADB and linked Xpra desktops.
---

# Remote Connections

Call the `remote_open_panel` tool immediately with no arguments. This is a UI-opening action: do
not answer with a setup guide and do not call only the `remote-device-operations` skill. Keep the
returned Remote Connections panel open so the user can add or select devices, open independent
SSH/serial tabs, use the terminal, and mark multiple devices for batch commands. Open the current
task's linked Web panel in the sidebar when the host provides its private panel URL. Do not
start a second standalone service or expose that URL in chat. If the tool is
unavailable, explain that a new Codex task is required after the plugin is installed or reloaded.
