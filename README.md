# Remote Device Agent · v0.8.2

[中文](#中文文档) · [English](#english-documentation) · [Agent API](integration/AGENT_API.md) · [代码导航 / Code map](ARCHITECTURE.md)

Remote Device Agent 是一个 local-first 的 Codex 插件，让 Codex 可以通过 SSH、串口或 USB ADB 连接 Linux
服务器和 ARM 开发板，并在同一个远程工作区中使用终端、文件大纲和文件传输功能。

This is a local-first Codex plugin for connecting to Linux servers and ARM boards over SSH,
serial or USB ADB. It provides a remote terminal, an SSH file outline, file transfer, multi-device tabs, and
guarded bootstrap and privilege workflows.

## 中文文档

### v0.8.2 使用指南

升级后请在本机运行 `python -m pip install -r mcp-server/requirements.txt` 并重启插件。连接 SSH 后可以使用共享文件夹、系统监控、外设树、开发环境、环境变量和编译部署。远程桌面根据系统选择 Xpra、RDP 或 Shadow。

1. **查找设备**。在设备列表打开「搜索局域网设备」，选择开发板所在网卡。mDNS、SSDP 响应与邻居缓存分开显示。未发布服务的新设备可能只在路由器 DHCP 列表里出现。
2. **绑定目录**。在「共享文件夹」点击「＋ 绑定」，选择本机目录，填写已有的远端目录。建议先用两个空目录测试，再放入项目文件。请勿绑定含密钥或凭据的目录。
3. **开启自动双向同步**。在绑定卡片勾选开关并确认。修改任一端的文件后，可以切换到终端继续工作。若双方都修改了同一文件，请先备份并手动合并，让两端内容一致。关闭开关可恢复手动推送和拉取。

同步通过 SFTP 轮询，大目录耗时会更长。服务端需支持 OpenSSH 的原子重命名扩展才能替换远端已有文件。环境变量值会直接显示在名称下方，录屏或分享窗口前请检查敏感信息。

### 工作区与 Agent 接入

宽窗口并排显示设备、远程文件和终端。窄窗口从左上角展开设备列表，在终端和文件之间切换。
点击标签栏右端的专注按钮可放大终端，点击底部 VPN 可打开本机网络共享。
顶部可切换深浅色，终端保留深色底和 ANSI 配色。

搜索后，“全选”只作用于当前结果。搜索隐藏的已选设备仍是批量目标，侧栏会标出数量。
单机目标跟随当前标签。关闭最后一个标签会清除单机目标，保留独立的批量勾选。

接入其他 Agent 请从 [Agent API](integration/AGENT_API.md) 开始。使用 MCP 时可按需查询工具定义。
使用独立 Web 时可直接复用 [Python 适配器](integration/remote_agent.py) 和当前登录会话。

```sh
python mcp-server/tool_catalog.py --agent --list
python mcp-server/tool_catalog.py --agent remote_list_devices remote_exec
```

### 适用场景

- SSH 已可用的 Linux/ARM 主机：直接进行开发、运行命令、浏览文件和传输文件。
- 还没有 SSH 的新开发板：先通过串口进入系统，安装并配置 OpenSSH，再切换到 SSH 开发模式。
- 多台设备并行开发：每台设备都有独立的终端标签页，也可以勾选多台设备执行批量命令。

### 主要功能

- SSH、串口及 USB OTG 上的 ADB 终端，支持多设备选择。
- MobaXterm 风格的多终端标签页；`+` 可打开新的设备终端。
- 侧边设备列表、任务级多选和批量命令执行。
- SSH/SFTP 文件大纲、当前目录同步、拖拽上传和下载；串口不显示通用文件大纲。
- ANSI 终端颜色、路径/文件类型高亮、UTF-8/GBK/Big5 增量解码和可见的块状光标。
- 终端原生键盘输入、中文 IME、复制/粘贴、Ctrl/Alt/方向键和常用控制键。
- 本机剪贴板的面板专用桥接；只在明确点击“粘贴”时读取一次，不持久化、不写入日志。
- 有界的交互输入队列和稳定的长文本换行，避免高延迟和长粘贴导致卡顿或字符重叠。
- 按会话维持的 sudo/管理员权限租约，可随时锁定。
- 通过 SSH 反向转发共享本机 VPN、HTTP 或 SOCKS5 代理。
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
task，也可以使用。终端窗口关闭后服务随之退出。也可以加 `-NoOpen`，只打印带本次服务令牌的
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
连接类型和连接信息。可点击“显示”核对刚输入的密码。“取消”、右上角 × 或 Esc 均可放弃新建，
关窗后会清空密码输入框。独立 Web 和 Codex 共用已保存的配置，实时会话与设备勾选各自独立。

在 **我的设备** 中点设备右侧的铅笔，修改名称或连接配置，点 **保存修改**。改名会保留设备
ID、当前终端和批量勾选。已连接时，修改主机、账号、串口参数或 ADB 序列号需先断开该设备。

密码框留空会保留原密码。输入新的 SSH 或管理员密码并勾选对应的“记住”，会替换本机凭据库
中的记录，供下次登录或提权使用。未勾选时仅使用一次。插件不会更改远端系统密码。

### USB OTG

新建时选 **USB OTG · ADB**，点击“检测 USB 设备”，选择序列号后保存。
电脑需安装 [Android SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools)，
板端固件需启用 USB 设备模式和 ADB，并完成调试授权。未授权和离线设备会显示状态。
如果系统识别出 COM 或 ttyACM 端口，改选“串口”。安装 `rkdeveloptool` 后还会只读查询
Rockchip Loader / Maskrom 状态。这两种模式没有通用 shell，本插件不会刷写固件。

插件安装不会自动调用 MCP 工具；如果刚安装或更新插件，请在新 task 中运行命令，让 Codex
加载新的工具和面板资源。

### SSH 开发工作台

**共享文件夹** 支持按设备添加、修改与解除本机和远端目录绑定。推送或拉取前会统计缺失文件，同名项和符号链接跳过，解绑保留两端文件。每个绑定可开启自动双向同步。SSH 连接期间每轮后等待约 2 秒，重连恢复。自动复制新增和单端修改，不传播删除，冲突保留两端版本。修改绑定路径后需重新开启。**外设** 支持分级展开和筛选。**环境变量** 直接显示变量值，分享屏幕时请注意隐私。支持名称与远端路径补全，方向键选择、Tab 接受。保存写入 Windows 用户环境或远端用户的 .bashrc、.zshrc、.profile，按字面保存，需新会话加载。请勿存放密钥。

连接后选择 **监控、外设、环境、部署**。监控页约每 2.5 秒采样，其他视图每 10 秒更新底栏，页面隐藏时暂停。仅显示系统提供的指标。外设页展示设备与可读取的驱动信息，未进行功能测试。

环境页根据命令路径检查工具，允许审核并修改安装命令。部署页可使用远程工程，或将所选本地目录全部上传至新的子目录（POSIX SFTP），包括可能存在的密钥文件，请先检查。确认后以当前 SSH 账号执行，单步限时 100 秒。编译失败会跳过运行，超时不保证远端进程退出。已上传的目录保留在服务器。

### Xpra 远程桌面

已有服务时，点顶栏 **桌面**，输入 Xpra HTML5 的 HTTPS 地址，例如 `https://board.example:14500/`。
在 Xpra 自己的登录页认证。桌面直连不依赖 SSH、模型或外网。远端必须能从此电脑访问。
**返回** 保留桌面连接，**+** 可打开另一台主机，**×** 关闭当前客户端标签。
如果服务器禁止嵌入、证书有问题或宿主限制了框架，点 **新窗口打开** 查看浏览器提示。

在 Codex 中运行 `remotecmd`。如果宿主限制嵌入网页，点 **桌面 → 打开当前任务的联动面板**，在这个面板中操作。它和当前任务共用会话，单独启动的本地 Web 则只与连接它的本地适配器共用会话。

- **打开桌面时连接 SSH** 默认开启。可选已保存的 SSH 设备，或输入桌面地址，由插件按已保存的地址或唯一主机匹配。多个账号共用地址时请手动选定。没有关联的桌面会清除单机目标。
- **Agent 跟随桌面** 默认开启。切换面板内的桌面标签会切换单机目标。只要有勾选，就以勾选列表为准，全部离线也不会转投其他设备。取消最后一个勾选后恢复当前目标。切换外部浏览器窗口不会触发联动。
- **断线重连** 默认开启。异常断开后自动尝试一次，不会反复弹出密码窗口。SSH 登录失败时可继续使用桌面并点 **重试 SSH**。关闭桌面保留 SSH，主动断开设备会关闭该设备关联的桌面标签。
- 要持久修改默认值，在设备列表中编辑 SSH 设备，展开桌面设置。地址框内的开关仅用于当前桌面标签。首次连接仍要核对 SSH 主机指纹并按需登录，Xpra 和 SSH 的密码分别输入。

还没有部署服务时，先连上设备，再点终端工具栏的 **桌面** 状态。

| 已成功连接的接口 | 检测和安装行为 |
| --- | --- |
| SSH | 连接后自动检测。Agent 使用同一 SSH 会话，普通账号按需在面板授权 sudo。 |
| USB OTG 上的 ADB | 需要已授权的 Linux root shell。普通 Android、烧录和引导模式无法部署独立 X11 桌面。 |
| 串口 UART | 登录 Linux，确认停在空闲的 root 提示符。Agent 独占串口直至部署结束。切勿在登录、引导或烧录界面确认。 |

**在 Linux 上部署独立桌面**

1. 在已连接的终端点 **桌面 → Agent 一键部署**。核对设备、连接方式和权限后确认。任务锁定这个标签页原有的连接。切换标签或更改多选不会更换目标。断线后重新检测，已完成的操作会保留。
2. 本机需要已登录、可联网的 Codex CLI。插件在后台启动临时 Codex 任务，发送系统类型、架构、依赖和服务状态等有限信息。设备地址、凭据和原始终端输出不会写入提示词。Agent 选择处理步骤，插件通过当前连接执行受限的安装、配置、启动和验证操作。打开面板和使用终端无需调用模型。
3. 展开 **部署权限** 可关闭索引修复和官方网页客户端下载，也可选择开机自启（默认关闭）。Agent 只会临时使用已配置并通过签名设置检查的 PowerTools 或 CRB，且仅限这次安装。下载 [Xpra 官方网页客户端](https://xpra.org/src/) 时，SSH 使用 SFTP 传送，ADB 和串口由设备使用 curl 下载，均核对固定 SHA-256。**高级 · 本地部署选项** 保留无需模型的 SSH 方案。新增 EPEL 源须在这里单独确认。
4. 自动配置需要运行中的 systemd 235+ 和系统 Python 3.6+。专用服务 `rda-xpra.service` 在虚拟显示 `:100` 使用临时普通用户，仅监听远端 `127.0.0.1:14500`。点击 **通过 SSH 连接桌面**，面板会在兼容的 Xpra 登录页自动填写本次服务启动生成的独立密码。需要手动输入时点底部 **显示桌面密码** 或 **复制密码**。外部直连服务需要其自身的凭据。SSH 需允许本地转发。断开 SSH 会关闭隧道，桌面服务可继续运行。服务停止时，临时主目录 `/run/rda-xpra` 会被清空，请将需要保留的文件存到持久目录。

**连接已有服务**
**依赖齐全** 表示找到了所需组件。端口是否监听、证书是否受信任、能否成功登录需要分别确认。自定义路径和外置网页服务可能需要手动核实。
首次部署请按检测窗口里的版本示例，以普通用户启动独立桌面，使用带认证的 WSS 和可信证书。密码文件只允许本人读取，内容不要带行尾换行。
仅本机回环服务允许 HTTP。不要把密码、令牌或查询参数放入地址栏。
如果 Xpra 3.x 登录页超时，检查浏览器是否正在请求客户端证书。新建的纯密码认证服务可参考面板内的兼容提示。已有的双向 TLS 服务应保留证书认证，也可联系管理员配置支持 WebSocket 的 HTTPS 反向代理。
连接 SSH 后打开 **桌面**。Linux 使用内嵌 Xpra，Windows 专业版、企业版、教育版及服务器版优先使用 RDP。Windows 家庭版和 macOS 使用 [Xpra Shadow](https://github.com/Xpra-org/xpra/blob/master/docs/Usage/Shadow.md) 共享已登录且解锁的桌面。

- RDP 使用本机 MSTSC 或 FreeRDP，通过当前 SSH 隧道连接。核对证书后在客户端登录 Windows。Agent 可在管理员会话中启用 RDP 并启动 TermService，要求 NLA 已开启。插件不改防火墙，现有规则仍可能允许网络访问。**断开 RDP 隧道** 保留 SSH 和系统服务。
- Shadow 要求本机有 Xpra 客户端。Agent 可在远端用 WinGet 或经校验的 macOS 12+ 安装包安装 Xpra。Mac 需允许写入应用目录并手动授权录屏和辅助功能。原生客户端会独立验证 SSH，退出客户端结束共享。已有 HTTPS 服务仍可内嵌。
- 原生窗口在插件外运行。Agent 跟随插件中选中的 SSH 标签，设备多选优先。切换外部窗口焦点不会改变目标。

### 终端和文件工作区

SSH 连接后，终端和文件大纲共享当前远程目录。直接点击终端即可输入，不需要经过 Codex
逐字思考；输入会直接发送到活动 PTY。终端支持 Enter、Tab、退格、方向键、功能键、Ctrl+C、
Ctrl+D、中文输入法和常用全屏程序。

窄侧栏先切到“文件”。每台 SSH 设备可同时传输一个任务，切换标签不会改变已开始传输的目标。

- **下载到 Windows**。按住远程文件或文件夹的名称，移动鼠标，看到整行高亮后拖到桌面或
  资源管理器目录的空白处松开。按 Esc 可取消。本机服务和面板需在同一个 Windows 桌面会话中。
  Windows 接收拖放时负责复制和同名处理，请预留系统临时空间。如果 Windows 未接收文件，
  插件会尝试确认鼠标松开时的本机目录，确认后下载到该目录，不覆盖已有内容。
  如果无法确认位置或松开过早，可点底部的“保存到桌面”或“选择位置”，无需再次拖动。
  大目录也可以点行尾下载按钮，在目标盘暂存。
- **上传到指定目录**。把本机文件、文件夹或多项选择拖到高亮的远程文件夹上，松开即可上传。
  拖到路径栏、列表空白处或上传区会传到当前目录。分块 SFTP 上传保留空目录，同名目标不会被覆盖。
  多项依次上传，遇到错误会停止，已完成的项目会保留。
- **面板内下载**。Windows 按住 Shift 开始拖动，其他系统直接拖到[面板底部的下载区](docs/drag-download.png)。
  不超过 1 MiB 的单个文件交给浏览器下载，其他项目弹出目录选择框。如果宿主限制拖放，请使用行尾下载按钮或上传按钮。

Windows 拖出下载和路径选择框传输需要远端 tar、SFTP 和可用的额外 SSH 通道。选择框还需要本机 Python Tk。
这些传输会跳过符号链接、归档中的硬链接及特殊节点。中断后不支持续传，断线可能留下 `.rda-*` 临时目录。
串口和 ADB 仅提供终端。

### 多设备和权限

每个设备配置拥有独立的会话、终端、目录和代理状态。切换标签页不会断开其他设备。设备列表
复选框是当前 Codex task 的批量目标选择，不会写入设备配置；未连接但被选中的设备会明确标记为
`not_connected`，不会被错误地替换成另一台设备。

管理员权限默认按会话维持短期 sudo 租约。SSH 用户必须已经获得 sudoers 授权，插件不会修改
sudoers。可以使用已保存的管理员凭据，也可以在第一次提权时临时输入；不勾选“记住”时密码只
保留在当前进程内。断开或锁定权限后租约立即失效。

### 本机 VPN/代理转发

在电脑上连接 VPN，在可信设备的 SSH 终端回到空闲 shell 提示符，点击“本机网络共享”中的
“启用”。留空会优先使用系统设置中的本机回环 HTTP 或 SOCKS5 代理，否则走系统路由。可选填
电脑 VPN 网卡上的 IPv4 来指定出站源地址。若填 `127.0.0.1`，需已配置对应的系统代理端口。

插件请求 SSH 服务端在开发板回环地址分配临时端口，并通过隧道转发 HTTP 和 HTTPS CONNECT。
启用时会尝试用远端 curl 访问 Google 的 generate_204 地址，检查失败会停止转发并提示原因。
缺少 curl 时保留转发并标记未验证。检查成功仅说明该站点可访问，具体出口由本机分流规则决定。
当前 shell 会收到含临时凭据的代理变量，可能留下 shell 历史。停止时会清除这些变量，已有值不会恢复。
同一会话的 Agent 命令也会使用代理。其他会话、忽略代理变量的程序、UDP 和默认路由不受影响。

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

测试覆盖 SSH/串口会话、模拟 ADB、多设备路由、代理、终端、SSH 文件流和资源协议。
另可在已安装 Playwright 和 Chromium 的环境执行
`npm --prefix ui test` 来验证面板交互。已安装 Python、Paramiko 和 tar 时，还可运行
`npm --prefix ui run test:drag`，通过本机 SSH/SFTP 测试通道核对双向拖拽的内容和目录结构。

### 当前限制与排障

- SSH 是完整开发模式；串口是初始化、恢复和调试通道，尤其在 bootloader 阶段不提供通用文件大纲。
- 远端 sshd 需要允许反向端口转发。暂不支持 PAC 脚本或上游另需账号密码的代理。
- SSH host-key/banner 错误通常表示主机密钥未信任或远端端口不是 SSH 服务；请先确认端口和服务状态。
- 串口不可用时检查 `pyserial`、端口驱动、用户权限和其他占用串口的程序。
- `keyring` 不可用时不会持久化密码；这是预期的安全降级。
- 更新插件后仍看到旧面板时，关闭旧标签页并新建 task；必要时重启 Codex 以清理宿主缓存。

## English documentation

### Getting started with v0.8.2

After upgrading, run `python -m pip install -r mcp-server/requirements.txt` locally and restart the plugin. Connect over SSH to use shared folders, monitoring, the hardware tree, development tools, environment variables, and build and deployment workflows. Desktop options include Xpra, RDP and Shadow depending on the host.

1. **Find a device.** Open **搜索局域网设备** and choose the network adapter connected to your board. The panel distinguishes mDNS and SSDP replies from cached neighbors. For silent devices, check the router’s DHCP leases.
2. **Pair directories.** In **共享文件夹**, choose **＋ 绑定**, select a local folder and enter an existing remote directory. Try two empty folders first. Keep keys and credentials outside the pair.
3. **Turn on automatic two-way sync.** Check **自动双向同步** and confirm. Changes propagate while you work in another tab. If both sides change the same file, back up and merge the two versions manually until their contents match. Turn the switch off to restore manual push and pull.

SFTP polling can take longer on large trees. Replacing existing remote files requires the OpenSSH atomic rename extension. Environment values appear directly below their names. Check for sensitive values before recording or sharing the screen.

### Workspace and Agent integration

Wide windows show devices, remote files and the terminal together. In a narrow panel, open the
device drawer at the top left and switch between terminal and files. The focus button expands
the terminal. The VPN shortcut opens network sharing. Light and dark themes keep the terminal
on a dark background for ANSI output.

Select all applies to the current search results. Previously checked devices that are hidden
by a filter remain batch targets. Closing the last tab clears the single-device focus and keeps
the checked batch targets.

Start with the [Agent API](integration/AGENT_API.md). MCP clients can request just the tool
schemas they use. The [Python adapter](integration/remote_agent.py) shares active sessions with
the standalone Web process. See the [code map](ARCHITECTURE.md) for builds and tests.

### Use cases

- **Linux/ARM host with SSH:** develop, run commands, inspect files, and transfer project files.
- **New board without SSH:** use a serial console to prepare the system and install OpenSSH, then
  switch the same profile to SSH mode.
- **Several devices at once:** keep independent terminal tabs and optionally run a command on a
  selected group of connected devices.

### Features

- SSH, serial and USB ADB terminals with per-device selection.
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
- Share the local network, VPN or a system-configured HTTP/SOCKS5 proxy over SSH.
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
stops the service. Use `-NoOpen` to print a URL with a per-run token and open it manually.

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
with the device name and connection details. Use Show to check a password you just entered.
Cancel, × or Escape dismisses the form without saving and clears password inputs. Standalone
and embedded panels share saved profiles but maintain independent live sessions and selections.

Select the pencil beside a saved device and choose **保存修改** (Save changes) after editing.
Renaming keeps the device ID, terminal and batch selection. Disconnect that device before
changing the host, account, serial settings or ADB serial number.

Leave a password blank to keep it. To replace the locally saved SSH or administrator password,
enter a new one and check its Remember box. Unchecked entries are used once. The change applies
at the next login or elevation and leaves the account password on the remote system unchanged.

### USB OTG

Choose **USB OTG · ADB**, scan for devices, select the serial number and save. Install
[Android SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools) on the host.
The board must support USB device mode and have ADB enabled and authorized. For a COM or ttyACM
device, select Serial. If available, `rkdeveloptool ld` also reports Rockchip Loader and Maskrom
devices. The panel does not flash firmware or provide shells in these boot modes.

Installing or updating a plugin does not invoke an MCP tool automatically. Start a new task after an
install/update so Codex loads the current tools and panel resource.

### SSH development workbench

**共享文件夹** pairs local and remote directories per device. Preview and copy missing files over SFTP in either direction. Existing files and symlinks are skipped. Unbinding preserves both directories. Enable automatic two-way sync per pair to propagate new files and single-sided edits over SSH. Polling resumes on reconnect with a two-second delay between passes. Deletes and conflicts do not overwrite the other side. Changing paths disables automatic sync. **外设** shows a searchable hierarchy. **环境变量** shows unmasked values and suggests names and remote paths (arrows and Tab). Values are literal and persist in the Windows user environment or .bashrc, .zshrc or .profile. Start a session that loads the profile. Keep secrets out of these files.

Open **监控** for metrics, **外设** for hardware and driver inventory, **环境** for tool detection and reviewed installs, or **部署** for build and run. Metrics depend on OS support. Sampling pauses when the document is hidden. Inventory does not test device functionality.

Use a remote project or upload a complete local folder to a fresh POSIX SFTP subdirectory. Check for secrets first. Commands run as the SSH account after confirmation. Each step has a 100-second timeout, which may leave remote processes running. A failed build skips execution. Uploaded projects remain on the host.

### Xpra remote desktop

For an existing server, open **桌面** (Desktop) in the header, enter the Xpra HTML5 HTTPS address
such as `https://board.example:14500/`, and sign in on the server's own page. The browser connects directly
without an SSH session or model. **返回** keeps the desktop open, **+** adds another host, and **×** closes
the current client tab. Use **新窗口打开** if embedding is restricted or to inspect certificate errors.

Run `remotecmd` in Codex. If embedding is restricted, choose **桌面 → 打开当前任务的联动面板**
to use the panel served by this task. Its SSH sessions and selection are shared with this task.
A separately launched Web service shares its sessions only with clients of that service.

- SSH linking defaults to on. Pick a saved SSH profile or enter the desktop address. Matching uses an
  explicit saved address or a unique host. Pick an account manually for ambiguous addresses.
- The Agent follows desktop tabs in the panel by default. Any checked set wins, even if every checked device
  is offline. Clearing all checks restores the focused target. An unbound desktop clears single-device focus.
  Switching external browser windows cannot change the target.
- Unexpected SSH loss triggers one silent reconnect by default. Retry manually if authentication is needed.
  Closing a desktop keeps SSH open. Disconnecting a device closes its associated desktop tabs.
- Edit the SSH profile to save defaults. Switches in the desktop connection dialog apply to that tab only.
  Verify SSH host keys and authenticate to SSH and Xpra separately.

To set up a host, connect first and click the desktop status in the terminal toolbar.

| Connected transport | Readiness and installation |
| --- | --- |
| SSH | The agent uses the connected session. Authorize sudo through the panel if needed. |
| USB OTG with ADB | Requires an authorized Linux root shell. Android, bootloader and flashing modes cannot host this desktop. |
| UART | Confirm an idle Linux root prompt. The agent reserves the console for the entire job. Never confirm at a login prompt, bootloader or flashing screen. |

Linux checks cover Xpra server components, HTML5 assets, a virtual display, X authorization and a desktop or window manager.

**Deploy a headless Linux desktop**

1. Choose **桌面 → Agent 一键部署** in a connected terminal. Review the device, connection and permissions, then confirm. The job stays with that connection even when you switch tabs or change the multi-selection. After a disconnect, check again. Completed steps remain in place.
2. Agent deployment needs a signed-in Codex CLI with network access on the local computer. A temporary background task receives a limited set of system, architecture, package and service facts. Its prompt excludes addresses, credentials and raw terminal output. Codex selects the next action. The plugin runs predefined installation, configuration, startup and verification steps through the original connection. The panel and terminal work independently of the model.
3. Expand **部署权限** to opt out of index repairs and [official HTML5 downloads](https://xpra.org/src/) or enable boot startup (off by default). The agent may use an existing PowerTools or CRB repository for a single installation after checking its signature settings. HTML5 assets use SFTP over SSH or curl on the device over ADB and UART. All paths verify a pinned SHA-256. **高级 · 本地部署选项** offers a model-free SSH workflow. Adding EPEL requires separate approval there.
4. Automatic service configuration requires systemd 235+ running and a system Python 3.6+. A dedicated `rda-xpra.service` runs as a temporary unprivileged user on display `:100`, listening only on remote `127.0.0.1:14500`. Choose **通过 SSH 连接桌面** for automatic sign-in on compatible embedded Xpra pages. Use **显示桌面密码** or **复制密码** for manual entry. Direct connections require the credentials of that Xpra service. SSH must permit local forwarding. Disconnecting SSH closes the tunnel and leaves the service running. Save work outside the temporary home `/run/rda-xpra`, which is removed when the service stops.

**Connect to an existing service**
Check the listening port, TLS certificate and login separately. Custom installations might need manual verification.
For a new service, adapt the version-specific example in the panel to start a headless desktop as a regular user.
Configure authenticated WSS with a trusted certificate and a private password file without a trailing newline.
HTTP is accepted only on loopback. Keep credentials and query parameters out of URLs.
If Xpra 3.x stalls at login, check for a client certificate prompt. The panel includes a compatibility hint for new password-only services. Keep mutual TLS on existing deployments or ask the administrator for an HTTPS reverse proxy with WebSocket support.
After SSH login, open **桌面**. Linux uses embedded Xpra. Windows Pro, Enterprise, Education and Server prefer RDP over the current SSH tunnel using local MSTSC or FreeRDP. Verify the certificate and sign in to Windows. With approval, an elevated SSH session can enable RDP and start TermService when NLA is already on. Existing firewall rules remain in effect. Disconnecting the tunnel leaves SSH and the service running.

Windows Home and macOS use Xpra Shadow on an unlocked graphical session. Install Xpra locally. The Agent can install the remote app via WinGet or a verified macOS 12+ disk image with a writable Applications directory. Grant Mac screen recording and accessibility permissions locally. The native client authenticates SSH separately. Close it to end sharing. External window focus does not change Agent targeting. The selected SSH tab controls the target unless devices are checked.
See [Xpra Desktop](https://github.com/Xpra-org/xpra/blob/master/docs/Usage/Desktop.md), [authentication](https://github.com/Xpra-org/xpra/blob/master/docs/Usage/Authentication.md) and [Shadow](https://github.com/Xpra-org/xpra/blob/master/docs/Usage/Shadow.md).

### Terminal and file workspace

For SSH, the terminal and remote file tree share the active working directory. Click the terminal and
type directly; keystrokes are sent to the active PTY without a Codex reasoning round trip. Enter, Tab,
Backspace, navigation/function keys, Ctrl+C/Ctrl+D, CJK IME input, and common full-screen programs are
supported.

Switch to Files (文件) in a narrow sidebar. Each SSH device runs one transfer at a time.
Switching tabs does not redirect a running transfer.

- **Download to Windows** by dragging a remote file or folder by its name. Once the row is highlighted,
  release over blank space on the desktop or in a File Explorer folder. Press Esc to cancel.
  Run the panel and service on the same interactive Windows desktop. Native copies use the system
  temp directory and Windows handles conflicts. If Windows declines the drop, the service can save
  directly to a verified local folder under the release point without overwriting existing items.
  If the location is unclear or you release too early, choose “保存到桌面” (Save to desktop) or
  “选择位置” (Choose location) below the file list. For large folders, the row's download button
  stages the transfer on the destination drive.
- **Upload to a specific folder** by dropping local files, folders or a mixed selection onto the
  highlighted remote folder. Drop onto the path bar, empty list space or upload area for the current
  directory. Chunked SFTP uploads preserve empty directories and reject existing destinations.
  A multi-item upload stops on the first error and keeps previously completed items.
- **Download inside the panel** by holding Shift at the start of a Windows drag, or dragging normally on
  other systems, then dropping on the [download area](docs/drag-download.png). Individual files up to 1 MiB
  go to the browser. Other items open a directory picker. Use the transfer buttons if the host blocks dragging.

Windows drag-out and picker-based transfers require remote tar, SFTP and spare SSH channels.
The picker also requires local Python Tk. These jobs skip symlinks, archived hard links and special entries.
Interrupted jobs do not resume and can leave remote `.rda-*` staging directories after a disconnect.
Serial and ADB sessions are terminal-only.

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

Connect the computer to the VPN. At an idle shell prompt on a trusted board, click Enable.
Leave the address blank to use a configured loopback HTTP/SOCKS5 proxy or the system route.
Optionally specify a local VPN adapter IPv4 as the source address. A loopback IP requires
a matching system proxy configuration including its port.

The app requests a remote loopback port over SSH for authenticated HTTP and HTTPS CONNECT.
It checks Google generate_204 with curl on the board. Failure stops forwarding and shows an
error. Without curl, the route remains active but unverified. A successful check verifies
reachability, not which VPN route was used. Proxy variables apply to the current shell and agent
commands on this session. Temporary credentials may appear in shell history. Stopping clears
those variables without restoring previous values. Other sessions, applications ignoring proxy
variables, UDP and the default route are unaffected.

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

The suite covers SSH/serial sessions, simulated USB ADB devices, multi-device routing, proxy
forwarding, terminal input, SSH transfers and MCP resources. With Playwright and Chromium
installed, run `npm --prefix ui test` for panel interaction tests. With Python, Paramiko and tar
available, run `npm --prefix ui run test:drag` to check file contents and folder structure in both
directions over local SSH/SFTP test channels.

### Scope, limitations, and troubleshooting

SSH is the full development mode. Serial is an initialization, recovery, and debug console and does
not provide a generic file tree, especially during bootloader use. Network sharing requires SSH
remote port forwarding. PAC scripts and upstream proxies requiring authentication are unsupported.

SSH host-key or banner errors usually mean that the host key is not trusted or that the remote port is
not an SSH service; verify the port and service first. If serial is unavailable, check `pyserial`, the
port driver, OS permissions, and other programs holding the port. If `keyring` is unavailable,
non-persistent credentials are the expected secure fallback. After an update, close stale panels and
start a new task; restart Codex if the host still serves an older cached panel.
