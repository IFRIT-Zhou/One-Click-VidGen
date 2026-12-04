# MCP HTTP 接入

保留原 stdio；新增 Streamable HTTP（不是旧式 /sse）。先启动 OCV 并启用制作桥。

## 推荐：通过 OCV 界面开启

1. 进入「插件与设置 → AI 制作桥 → AI 客户端连接（MCP 入口）」。
2. 未安装独立 MCP 运行环境时，先在 OCV 根目录运行 `tools/setup_ocv_mcp.ps1`，再刷新面板。
3. 按需设置端口、生成权限及允许上传的具体文件夹，保存后开启入口。生成可能计费；不要授权不必要的目录。
4. 使用面板的复制连接信息按钮，向客户端填写 HTTP 地址与 Bearer Token。不要公开令牌。
5. 「随 OCV 自动开启」默认关闭，可按需启用。界面开启的入口随 OCV 开关：OCV 关闭约 10 秒后入口自行关闭。更改权限后重启入口并让客户端重新连接；先确认没有正在使用的任务。
6. OCV 未运行时客户端连不上入口。可让能在本机运行命令的 AI 执行 `runtime\ocv_mcp\Scripts\python.exe plugins\codex_bridge\mcp_server.py --start-app`（后台无窗口启动 OCV，已运行则不操作），入口随 OCV 开启。

此面板仅支持本机免登录模式，不用于多用户共享服务。已通过界面开启时，不要再用脚本占用同一端口。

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
