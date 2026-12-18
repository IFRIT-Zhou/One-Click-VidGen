# MCP HTTP 接入

保留原 stdio；新增 Streamable HTTP（不是旧式 /sse）。先启动 OCV 并启用制作桥。

## 推荐：通过 OCV 界面开启

1. 进入「AI 助手 → 连接我的 AI → 网址连接」。Codex、Claude Code 等本机直连工具不需要开启网址入口。
2. 缺少连接组件时，在 OCV 根目录运行页面给出的安装命令，再刷新状态。只使用网址连接时安装命令带 `-NoRegister`，不登记本机 AI 工具。
3. 点「开启入口」。首次检查连接不必开放生成权限，也不必授权上传文件夹。
4. 在同一台电脑的客户端设置中添加 Streamable HTTP 服务，点「复制地址」填网址，再添加名为 `Authorization` 的请求头，点「复制请求头的值」粘贴完整值（已含 Bearer 前缀）。令牌只用于可信客户端设置，切勿发进聊天。保存后点 OCV「复制检查指令」，在 AI 新对话中验证。
5. 「随 OCV 自动开启」默认关闭，可按需启用。界面开启的入口随 OCV 开关：OCV 关闭约 10 秒后入口自行关闭。新版界面入口保存素材目录后自动刷新，也可直接导入选定文件并把引用交给 AI。更改生成权限或仍使用旧入口时，先确认没有在用的任务，再重启入口并让客户端重新连接。
6. OCV 未运行时客户端连不上入口。可让能在本机运行命令的 AI 执行 `runtime\ocv_mcp\Scripts\python.exe plugins\codex_bridge\mcp_server.py --start-app`（后台无窗口启动 OCV，已运行则不操作）。未勾选自动开启时，还要手动开启网址入口。

此面板仅支持本机免登录模式，不用于多用户共享服务。已通过界面开启时，不要再用脚本占用同一端口。

连接后先读 `ocv_guide(topic="start")`，再用 `ocv_connection` 查权限。按需读 `assets`（独立配音、出图、图生视频、对口型）、`creation`（选镜和验收）或 `workflows`（整片）。跨端取文件按回执的受控下载地址操作，不把 OCV 电脑上的文件路径当成本地路径。

## 备用：手动命令行启动

先安装独立 MCP 环境并启动 OCV，在项目根目录运行以下命令（默认不允许生成）：

```powershell
powershell -ExecutionPolicy Bypass -File tools/start_ocv_mcp_http.ps1
```

确实需要生成时再加开关：

```powershell
powershell -ExecutionPolicy Bypass -File tools/start_ocv_mcp_http.ps1 -AllowGeneration
```

默认不授权生成，只有明确需要生成时添加上述开关；删除权限不开放。上传目录不会自动授权。令牌首次随机生成，保存在本机 runtime/ocv_mcp/http-token.txt。一个入口代表一个受信任用户，共享其制作权限，不可作为多租户服务。

客户端选择 Streamable HTTP，URL 为 `http://127.0.0.1:8021/mcp`，添加请求头 `Authorization: Bearer <令牌文件内容>`。不能将令牌放进 URL。此地址仅适用于 OCV 本机，或远端已建立端口转发的本地端点。

远程电脑须经已有安全 SSH/VPN 隧道或受控 HTTPS 反向代理连接。未建立隧道时，远端 localhost 不是 OCV 电脑。不要把 8010 后台裸露公网。若客户端不支持自定义 Bearer 请求头或只支持旧 SSE，不能直接使用此入口；须核对客户端能力，不要关闭鉴权。浏览器跨域请求默认拒绝。

需要撤销连接时停止入口并删除本机 http-token.txt，下次启动生成新令牌。不要删除 OCV 的模型 API 配置。HTTP 状态独立保存在 runtime/ocv_mcp/http-state，原 stdio 状态不变。

脚本需要保持窗口运行，Ctrl+C 停止该入口；它不设置开机启动、不重启 OCV，也不会自动发起收费任务，也不会随 OCV 关闭而停止。界面入口的自动开关设置与此脚本不同。

本功能不会替你配置公网域名、隧道或防火墙。只使用本机连接时无需公网 HTTPS。
