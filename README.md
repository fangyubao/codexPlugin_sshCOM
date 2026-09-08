# Remote Device Agent

[中文](#中文文档) · [English](#english-documentation)

Remote Device Agent 是一个 local-first 的 Codex 插件，让 Codex 可以通过 SSH 或串口连接 Linux
服务器和 ARM 开发板，并在同一个远程工作区中使用终端、文件大纲和文件传输功能。

This is a local-first Codex plugin for connecting to Linux servers and ARM boards over SSH or
serial. It provides a remote terminal, an SSH file outline, file transfer, multi-device tabs, and
guarded bootstrap and privilege workflows.

## 中文文档

### 适用场景

- SSH 已可用的 Linux/ARM 主机：直接进行开发、运行命令、浏览文件和传输文件。
- 还没有 SSH 的新开发板：先通过串口进入系统，安装并配置 OpenSSH，再切换到 SSH 开发模式。
- 多台设备并行开发：每台设备都有独立的终端标签页，也可以勾选多台设备执行批量命令。

### 主要功能

- SSH 和串口会话；串口用于初始化、救援和调试。
- MobaXterm 风格的多终端标签页；`+` 可打开新的设备终端。
- 侧边设备列表、任务级多选和批量命令执行。
- SSH/SFTP 文件大纲、当前目录同步、拖拽上传和下载；串口不显示通用文件大纲。
- ANSI 终端颜色、路径/文件类型高亮、UTF-8/GBK/Big5 增量解码和可见的块状光标。
- 终端原生键盘输入、中文 IME、复制/粘贴、Ctrl/Alt/方向键和常用控制键。
- 本机剪贴板的面板专用桥接；只在明确点击“粘贴”时读取一次，不持久化、不写入日志。
- 有界的交互输入队列和稳定的长文本换行，避免高延迟和长粘贴导致卡顿或字符重叠。
- 按会话维持的 sudo/管理员权限租约，可随时锁定。
- 可选的、带认证的 SOCKS5 转发，让远程主机使用本机当前的 VPN/网络出口。
- 串口到 SSH 的安装计划和显式确认后的 OpenSSH 引导流程。

### 支持范围

- 本机：Windows、macOS 或 Linux；需要 Python 3.10+ 和 Node.js。
- 远端：Linux/ARM 主机；串口功能需要 `pyserial` 及操作系统串口驱动/权限。
- SSH 使用 Paramiko；保存凭据需要可选的 OS keyring，否则凭据只保留在当前进程。

### 快速开始

#### 独立本地 Web（推荐，启动不依赖 LLM）

如果希望打开即用、完全不等待 Codex 回复或外网连接，请直接运行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/start-local-web.ps1
```

Windows 也可以直接双击 `scripts/start-local-web.cmd`。

脚本只绑定 `127.0.0.1`，会启动本机服务并打开一个独立窗口/浏览器页面。页面中的设备登录、
终端、SSH 文件树和文件传输都直接调用本机 Python 服务；即使 Codex 没有联网或当前没有聊天
task，也可以使用。终端窗口关闭后服务随之退出。也可以加 `-NoOpen`，只打印带一次性 token 的
本地 URL，交给自己选择的浏览器打开。

这是插件的快速入口；Codex 侧边栏仍可通过 `remotecmd` 打开，用于让 agent 调用同一套设备和
会话能力。侧边栏的打开时机受 Codex 宿主调度，独立本地 Web 不受该调度影响。

从插件根目录安装依赖并运行本地 MCP 服务：

```powershell
python -m pip install -r mcp-server/requirements.txt
node mcp-server/launch.js
```

在 Codex 中新建一个 task，运行 `remotecmd`（某些 Codex 版本会显示为
`/remote-device-agent:remotecmd`），打开 Remote Connections 面板。首次使用时填写设备名称、
连接类型、主机/串口、账号和工作目录，然后连接设备。

插件安装不会自动调用 MCP 工具；如果刚安装或更新插件，请在新 task 中运行命令，让 Codex
加载新的工具和面板资源。

### 终端和文件工作区

SSH 连接后，终端和文件大纲共享当前远程目录。直接点击终端即可输入，不需要经过 Codex
逐字思考；输入会直接发送到活动 PTY。终端支持 Enter、Tab、退格、方向键、功能键、Ctrl+C、
Ctrl+D、中文输入法和常用全屏程序。

拖拽文件到文件大纲的上传区域即可上传；从远程文件条目拖拽到下载区域即可下载。文件传输
走 SSH/SFTP 通道，串口会话不承诺文件树能力。

### 多设备和权限

每个设备配置拥有独立的会话、终端、目录和代理状态。切换标签页不会断开其他设备。设备列表
复选框是当前 Codex task 的批量目标选择，不会写入设备配置；未连接但被选中的设备会明确标记为
`not_connected`，不会被错误地替换成另一台设备。

管理员权限默认按会话维持短期 sudo 租约。SSH 用户必须已经获得 sudoers 授权，插件不会修改
sudoers。可以使用已保存的管理员凭据，也可以在第一次提权时临时输入；不勾选“记住”时密码只
保留在当前进程内。断开或锁定权限后租约立即失效。

### 本机 VPN/代理转发

“本地 VPN/代理转发”会启动带随机认证凭据的 SOCKS5 TCP 监听器。它让远程主机的 TCP 连接
通过本机当前的系统路由/VPN 出口访问网络，但不会修改远程主机的默认路由，也不是透明路由器。
该功能不能保证所有目标网站（例如 Google）都可访问，实际结果取决于本机 VPN、DNS、防火墙和目标网络。

- 默认只对当前 SSH 会话生效。
- 监听非回环地址前需要显式确认，并应限制在可信局域网和防火墙范围内。
- 代理停止后凭据失效；UDP、透明代理和自动 HTTP 代理链不在支持范围内。

### 安全边界

- 设备配置只保存连接元数据和凭据引用，不保存明文密码。
- SSH 主机密钥默认需要已知主机记录，首次信任必须显式选择。
- 高风险命令、批量命令和非回环代理监听会经过确认/风险门。
- 面板键盘输入使用会话级 capability；模型应使用受保护的 `remote_exec` 执行命令。
- 本机剪贴板读取工具只对活动面板可见，文本通过应用元数据传递，不进入模型可见结果或审计日志。
- 不要把密码、私钥或设备配置放进聊天、设备 profile 或 Git；不要提交 `devices.json`、凭据库、
  `known_hosts`、日志或运行时目录。

### 测试

```powershell
python -m unittest discover -s mcp-server -p "test_*.py"
node --check mcp-server/launch.js
```

测试覆盖 SSH/串口会话、多设备路由、批量命令、管理员租约、代理、终端输入、剪贴板、长文本
布局、文件传输和资源协议。

### 当前限制与排障

- SSH 是完整开发模式；串口是初始化、恢复和调试通道，尤其在 bootloader 阶段不提供通用文件大纲。
- 代理只转发经过认证的 TCP `CONNECT`；板端必须能访问本机监听地址，且目标网络必须允许该连接。
- SSH host-key/banner 错误通常表示主机密钥未信任或远端端口不是 SSH 服务；请先确认端口和服务状态。
- 串口不可用时检查 `pyserial`、端口驱动、用户权限和其他占用串口的程序。
- `keyring` 不可用时不会持久化密码；这是预期的安全降级。
- 更新插件后仍看到旧面板时，关闭旧标签页并新建 task；必要时重启 Codex 以清理宿主缓存。

## English documentation

### Use cases

- **Linux/ARM host with SSH:** develop, run commands, inspect files, and transfer project files.
- **New board without SSH:** use a serial console to prepare the system and install OpenSSH, then
  switch the same profile to SSH mode.
- **Several devices at once:** keep independent terminal tabs and optionally run a command on a
  selected group of connected devices.

### Features

- SSH and serial sessions; serial is intended for bring-up, recovery, and debugging.
- MobaXterm-style terminal tabs; the `+` button opens another device terminal.
- A device sidebar with task-local multi-selection and isolated batch execution.
- An SSH/SFTP remote file tree with working-directory synchronization and drag-and-drop upload/download.
  Serial sessions intentionally do not expose a generic file tree.
- ANSI colors, command/path/file highlighting, incremental UTF-8/GBK/Big5 decoding, and a visible
  block cursor.
- Direct PTY keyboard input, CJK IME support, copy/paste, Ctrl/Alt/navigation keys, and common
  control sequences.
- A panel-only local clipboard bridge. It reads plain text once after an explicit Paste action and
  never persists or logs the content.
- A bounded interactive input queue and stable block-level long-line wrapping to keep typing
  responsive and prevent large pastes from overlapping or overwriting glyphs.
- Session-scoped sudo/admin leases with explicit lock/revoke behavior.
- An optional authenticated SOCKS5 forwarder so a remote host can use this computer's current
  VPN/system network route.
- A serial-to-SSH bootstrap plan and an explicit-confirmation OpenSSH setup path.

### Supported platforms

- **Local host:** Windows, macOS, or Linux; Python 3.10+ and Node.js are required.
- **Remote host:** Linux/ARM systems; serial support also needs `pyserial` and the operating system's
  serial driver/permissions.
- SSH uses Paramiko. Persisted credentials require the optional OS keyring; without it, credentials
  remain process-local.

### Quick start

#### Standalone local Web (recommended for instant startup)

To open the connector without waiting for an LLM turn, a Codex task, or Internet access, run:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/start-local-web.ps1
```

On Windows, double-click `scripts/start-local-web.cmd` for the same launcher.

The launcher binds only to `127.0.0.1`, starts the local Python service, and opens an independent
browser/app window. Device login, terminal I/O, the SSH file tree, and transfers stay on this
machine, so the UI remains usable while Codex or the network is unavailable. Closing the launcher
stops the service. Use `-NoOpen` to print a one-time-token URL and open it manually.

The standalone Web UI is the fast path. The Codex sidebar remains available through `remotecmd` for
agent-driven operations, but its opening time is controlled by the Codex host; it is not required by
the local Web UI.

From the plugin root, install dependencies and run the local MCP service:

```powershell
python -m pip install -r mcp-server/requirements.txt
node mcp-server/launch.js
```

Create a new Codex task and run `remotecmd` (some Codex versions display the full
`/remote-device-agent:remotecmd` slash command) to open the Remote Connections panel. Add a profile
with the device name, transport, host/serial port, account, and workspace, then connect.

Installing or updating a plugin does not invoke an MCP tool automatically. Start a new task after an
install/update so Codex loads the current tools and panel resource.

### Terminal and file workspace

For SSH, the terminal and remote file tree share the active working directory. Click the terminal and
type directly; keystrokes are sent to the active PTY without a Codex reasoning round trip. Enter, Tab,
Backspace, navigation/function keys, Ctrl+C/Ctrl+D, CJK IME input, and common full-screen programs are
supported.

Drag local files onto the upload drop zone in the tree, or drag a remote entry to the download zone.
Transfers use the existing SSH/SFTP channel. Serial sessions do not promise file-tree support.

### Multiple devices and privilege

Each profile owns an independent session, terminal, working directory, and proxy state. Switching a
tab does not disconnect sibling sessions. Device checkboxes define a task-local batch selection and
are not stored in profiles. A selected profile with no live session is reported as `not_connected`
and is never silently replaced by another device.

Administrator access is held as a short-lived sudo lease per SSH session. The SSH user must already
be authorized by sudoers; the plugin does not modify sudoers. The UI can use a saved credential or
request a one-time password. If “remember” is not selected, the password remains only in the current
process. Disconnecting or locking the session revokes the lease.

### Local VPN/proxy forwarding

The **Local VPN/proxy forwarding** control starts an authenticated SOCKS5 TCP listener. Remote TCP
connections can then follow this computer's current system/VPN route. It does not change the remote
host's default route and is not a transparent router. It cannot guarantee access to every destination
(for example, Google); results depend on the local VPN, DNS, firewall, and target network.

- The default applies only to the active SSH session.
- Binding to a non-loopback address requires explicit confirmation; restrict it to a trusted LAN
  and firewall rule.
- Credentials expire when the listener stops. UDP, transparent routing, and automatic HTTP-proxy
  chaining are outside the scope.

### Security boundaries

- Profiles store connection metadata and credential references, never plaintext passwords.
- SSH host-key verification is enabled by default; first-use trust is explicit.
- High-risk commands, batch operations, and non-loopback proxy binds pass a confirmation/risk gate.
- Panel keyboard input uses a session capability; model-driven commands should use guarded
  `remote_exec`.
- Local clipboard reads are app-only and capability-gated. Text is returned through application
  metadata rather than model-visible tool output or audit logs.
- Never put passwords or private keys in chat or device profiles, and never commit `devices.json`,
  credential stores, `known_hosts`, logs, or runtime directories.

### Tests

```powershell
python -m unittest discover -s mcp-server -p "test_*.py"
node --check mcp-server/launch.js
```

The suite covers SSH/serial sessions, multi-device routing, batch execution, admin leases, proxy
forwarding, terminal input, clipboard handling, long-text layout, file transfer, and MCP resource
protocol behavior.

### Scope, limitations, and troubleshooting

SSH is the full development mode. Serial is an initialization, recovery, and debug console and does
not provide a generic file tree, especially during bootloader use. The proxy supports authenticated
TCP `CONNECT` only; the board must be able to reach the selected local listener and the target network
must permit the connection.

SSH host-key or banner errors usually mean that the host key is not trusted or that the remote port is
not an SSH service; verify the port and service first. If serial is unavailable, check `pyserial`, the
port driver, OS permissions, and other programs holding the port. If `keyring` is unavailable,
non-persistent credentials are the expected secure fallback. After an update, close stale panels and
start a new task; restart Codex if the host still serves an older cached panel.
