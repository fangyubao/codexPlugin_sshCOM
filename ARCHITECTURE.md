# 代码导航 / Code map

## 只接入 Agent / Integrate an Agent

先读 [Agent API](integration/AGENT_API.md)。独立 Web 通过同一进程的端口和令牌共用会话。
MCP 客户端通过当前任务的工具访问设备。两个进程的会话、活动标签和勾选各自独立。

Start with the [Agent API](integration/AGENT_API.md). Standalone clients share one Web process.
MCP clients use their task's server. Session IDs and selected targets are local to that process.

| 需求 / Task | 入口 / Entry |
| --- | --- |
| 查看目标与执行命令 / Discover and execute | [integration/remote_agent.py](integration/remote_agent.py) · [example.py](integration/example.py) |
| 工具和字段 / Tool schema | [mcp-server/tool_catalog.py](mcp-server/tool_catalog.py) |
| 启动与传输 / Transport | [launch.js](mcp-server/launch.js) · [mcp_transport.py](mcp-server/mcp_transport.py) · [local_web.py](mcp-server/local_web.py) |
| 会话和命令分发 / Session and command dispatch | [server.py](mcp-server/server.py) · `App.dispatch_tool` |
| 编辑设备 / Edit a saved device | [device-form.js](ui/src/device-form.js) · [profile_edit.py](mcp-server/profile_edit.py) |
| 设备扩展 / Device features | [ssh_proxy.py](mcp-server/ssh_proxy.py) · [ssh_transfer.py](mcp-server/ssh_transfer.py) · [usb_otg.py](mcp-server/usb_otg.py) |
| 界面与弹窗 / Markup and styles | [panel.html](ui/panel.html) · [dialogs.html](ui/dialogs.html) · [styles](ui/styles/) |
| 绑定与通信 / Bindings and transport | [main.js](ui/src/main.js) · [api/client.js](ui/src/api/client.js) · [host-events.js](ui/src/host-events.js) |
| 会话与标签 / Sessions and tabs | [workspace.js](ui/src/workspace.js) · [connection.js](ui/src/connection.js) · [devices.js](ui/src/devices.js) |
| 已连接设备的桌面检测与安装 / Connected desktop checks and install | [xpra-check.js](ui/src/xpra-check.js) · [xpra_support.py](mcp-server/xpra_support.py) |
| 部署选项、任务和进度 / Deployment options and jobs | [xpra-deploy.js](ui/src/xpra-deploy.js) · [xpra_deploy.py](mcp-server/xpra_deploy.py) |
| Agent 部署与决策 / Agent workflow and decisions | [xpra_agent.py](mcp-server/xpra_agent.py) · [xpra_planner.py](mcp-server/xpra_planner.py) |
| 连接锁定与依赖预检 / Transport binding and DNF preflight | [xpra_transport.py](mcp-server/xpra_transport.py) · [xpra_solver.py](mcp-server/xpra_solver.py) |
| 软件包与网页客户端 / Packages and HTML5 assets | [xpra_packages.py](mcp-server/xpra_packages.py) · [xpra_assets.py](mcp-server/xpra_assets.py) |
| 独立桌面、SSH 隧道和凭据 / Service, tunnel and credentials | [xpra_service.py](mcp-server/xpra_service.py) · [xpra_tunnel.py](mcp-server/xpra_tunnel.py) · [xpra-credentials.js](ui/src/xpra-credentials.js) |
| 独立桌面标签 / Direct Xpra HTML5 clients | [xpra-viewer.js](ui/src/xpra-viewer.js) · [xpra-viewer.css](ui/styles/xpra-viewer.css) |
| 桌面联动与任务会话 / Desktop routing and shared task sessions | [desktop-link.js](ui/src/desktop-link.js) · [task_panel.py](mcp-server/task_panel.py) |
| 终端 / Terminal | [terminal](ui/src/terminal/) · `screen`, `input`, `queue`, `poll`, `selection`, `clipboard`, `ime` |
| 文件与网络 / File and network UI | [files.js](ui/src/files.js) · [transfers.js](ui/src/transfers.js) · [proxy.js](ui/src/proxy.js) |
| 拖放 / Drag and drop | [drop-upload.js](ui/src/drop-upload.js) · [drop_upload.py](mcp-server/drop_upload.py) · [windows_drag.py](mcp-server/windows_drag.py) · [shell_destination.py](mcp-server/shell_destination.py) |

```text
Codex panel -> ui/src/api/client.js -> MCP tools/call --+
Web panel   -> ui/src/api/client.js -> local_web.py ----+-> mcp_transport.handle -> App.dispatch_tool
Agent       -> integration/remote_agent.py -> /api/call +
```

## 修改和验证 / Build and verify

前端使用 ES 模块。修改后运行构建并提交生成的 `ui/index.html`。运行插件无需 npm 或外部静态资源。
`build.mjs` 拒绝循环引用和分块输出。面板变更发布时同步更新 `tool_catalog.UI_URI` 并递增插件版本。

Edit ES modules, rebuild, and include the generated `ui/index.html` in the release.
The build rejects import cycles and multi-chunk output. Both launchers serve the same offline artifact.
Bump the resource URI in `tool_catalog.py` when publishing panel changes. The runtime needs no npm install.

```sh
npm --prefix ui ci
npm --prefix ui run build
npm --prefix ui run check
python -m unittest discover -s mcp-server -p "test_*.py"
python -m unittest discover -s integration -p "test_*.py"
```

安装 Playwright 的 Chromium 或指定本机浏览器。浏览器测试使用隔离的模拟设备。
Install Playwright Chromium or select an installed browser via `RDA_BROWSER_CHANNEL` (`chrome` or `msedge`).
Browser tests use isolated device fixtures.
Run `npm run test:task` in `ui/` to test the stdio server, its HTTP panel, two loopback SSH peers
and desktop selection together. This test uses temporary SSH keys and simulated HTML5 pages.

```powershell
$env:RDA_BROWSER_CHANNEL = "chrome"
npm --prefix ui test
npm --prefix ui run test:drag
```

## 扩展工具 / Add a tool

1. 在 `tool_catalog.py` 定义输入和可见范围，在 `App.dispatch_tool` 验证会话、权限和参数。
   Define the schema and visibility in the catalog. Enforce authorization and input checks on the server.
2. 界面通过 `call(name, args)` 调用。面板凭据只通过 `_meta` 传递，避免写入模型上下文或日志。
   Use the shared UI client. Keep panel capabilities in `_meta`, outside model output and logs.
3. 加入会话切换、失败和越权测试。异步回调更新当前界面前，核对原始设备与会话。
   Test errors, access boundaries and tab switches. Check the original session before updating a live view.
