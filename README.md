# OCV 一键成片 · One-Click VidGen

[English](./README.en.md) · [图文成片](https://www.bilibili.com/video/BV1ouY16zE8j?p=2) · [动态口播《逍遥游》](https://www.bilibili.com/video/BV1tmHQ6UExA) · [Windows 安装](#windows) · [连接我的 AI](#connect-ai) · [AGPL-3.0-only](./LICENSE)

**把一篇原稿做成有配音、字幕和分镜的解说视频。** 哪句话没念好就单独重配，哪个镜头不满意就只改那一镜，不必整条重做。

可以自己用 Windows 工作台，也可以让 WorkBuddy、Codex、Claude 或 Cursor 通过本地 MCP 服务调用其中一项能力。**只要一段素材，不用先建项目。**

| 你手里有什么 | 想做什么 | 从哪里开始 |
| --- | --- | --- |
| 一篇文案或一段旁白 | 做带字幕的科普、故事或口播短片 | 图文 / 动态视频项目，可分步检查提示词和分镜 |
| 一张获授权的人像和一段原声 | 让照片里的人按录音开口说话 | 原声对口型，先检查可用引擎，别把配上旁白当成口型同步 |
| 一张获授权的人像和一条原声 | 复用角色图和音频，选择景别、选段及是否自动分段，可选高清 4+2 或四步单采（实验） | [数字人工作室](docs/realita-lab.md) · 本地 Realita，需专用引擎和模型，建议至少 14GB 空闲显存。支持自定义输出、查看任务日志、导出诊断包，保留原声对口型入口 |
| 一句台词、一张参考图或一段 BGM | 只取配音、生成透明 PNG、图生视频或找音乐卡点 | [独立素材工具](./plugins/codex_bridge/AI_GUIDE.md)，按当前渠道能力选择 |
| 做过的 OCV 项目 | 改字幕、换画面、调整节奏再导出 | 打开原项目，保留已经满意的素材 |

<a id="windows"></a>
## 在 Windows 上开始

1. **第一次用**：查看[作者的图文教程与整合包说明](https://www.bilibili.com/video/BV1ouY16zE8j)。教程展示的是当时的版本，最新包请通过[官方联系页](https://oneclickvidgen.com/contact/)核对。GitHub 的 Download ZIP 是源码，不带便携环境和模型。
2. **已经装好**：打开 `OCV_Launcher.exe` 进入工作台。只想手动制作，到这里就可以开始，不需要安装技能或 MCP。
3. **没有独显**：可用已有配音，或选择可用的云端服务。集群、个人 API 可能收费及外发素材；本地 H3 需要相应显卡、模型和许可。项目和 OCV-T 都可查询[集群 Tela 4+2](docs/h3-cluster-status.md)，图生视频、音频节奏参考和原声对口型以实际返回的可用模式为准。

**自定义字幕字体**：勾选字幕版，在图文项目的「成片版本与字幕」或动态项目的「画面布局与字幕」点「导入字体」。可多选有权使用的 TTF / OTF 文件（单个最多 32 MiB），无需装进 Windows。导入后可在「我的字体」中搜索、切换并生成真实预览帧。字体仅保存在当前账号的本机字体库，项目不打包字体；换电脑或误删后，重新导入同一份文件即可恢复。SRT 文件本身不携带字体样式。

<a id="connect-ai"></a>
## 让 AI 帮你做视频 / For AI agents

可选的 [OCV 视频技能（SKILL.md）](./skills/ocv-video/SKILL.md) 帮助智能体识别任务、检查安装和选择工具。**导入技能不等于安装 OCV，也不会自动授权生成。** 已经连好 MCP 的用户可以直接说：

> 我想用一张照片和自己的录音做一段说话视频。先检查这台电脑能不能做、哪些步骤会收费。不要上传，也不要开始生成。

初次连接，请在运行 OCV 的电脑上打开左侧「AI 助手」。用手机遥控 WorkBuddy 时，也要在那台电脑上连接。

1. WorkBuddy、Codex、Claude Code、Claude 桌面版和 Cursor 选「本机直连 → 登记到本机 AI 工具」，不需要开启网址入口。未检测到 WorkBuddy 时，可按[手动连接步骤](plugins/codex_bridge/README_MCP.md#workbuddy)操作。Cindy 等客户端选[网址连接](plugins/codex_bridge/README_HTTP.md)。如果缺少连接组件，按页面提示安装并刷新。
2. 点「复制检查指令」，在 AI 工具里新开对话，粘贴并发送。登记过不代表当前对话已经连通。以前已连接、保存文件夹后仍被拒？在「本机直连 → 素材授权未生效？检查旧连接」选择当前工具，按提示[升级素材授权](plugins/codex_bridge/README_MCP.md#权限与素材)。
3. 从「接上后，试着这样说」里复制「首次设置」或直接说需求。首次设置可跳过：AI 会先看已有配置，再询问个人接口或号池、整片制作监督（默认开启）和常用素材目录。只取单项素材不用走整片流程。登录、授权目录和调整监督开关仍由本人操作。检查连接不用开放生成；实际制作前按需设置「AI 权限」和「AI 预算」。详见 [AGENTS.md](./AGENTS.md)。
4. 交片后在「AI 助手 → AI 制作回执」按编号核对。比如 OCV 生成了配音、你的 AI 自己剪辑并导出，两边会分开列。外部工作由 AI 自述；未提供回执时可看最近的制作记录，不能把多次任务当作一部作品。没记录时，请 AI 出示任务号，不要重新生成来补证明。

**做整片时强烈建议保持监督开启**：开工先看分镜和费用，制作中查漏镜和动态变静图，交片按实际剪辑核对。普通场景优先推荐 OCV 动态视频，原理和精确数据用 Vibe 图解，也可以叠在动态画面上。你可以指定其他形式或关闭监督；开启监督不代表同意生成或付费。

**保存多个接口**：在「接口与服务」的语言或视频页面可新增节点，也可以让 AI 在确认后代填名称、地址、模型和协议。点击「刷新节点 → 补填 Key → 保存节点」，核对目标后再「设为当前」，以后也能让 AI 在确认后切换。不同站点分别存节点；视频同一站点的多个 Key 用于并发。**Key 只在 OCV 本机填写，不要发给 AI，也不要分享本机的 `.env`。** 个人节点不代替号池登录，不会改变项目的云端选择。

**给智能体**：安装前先核实执行电脑和现有安装。在当前对话调用 `ocv_guide(topic="start")` 和 `ocv_connection`，确认 `connected=true` 后核对实际能力。未连通时报告卡点，不擅自改用别的工具代做。按原稿区分出镜与画外音，不把口播改成配图轮播；配乐用用户提供的音乐或经授权的音乐服务，不用代码编曲。交付时附可核对的任务号或结果引用，区分 OCV 和外部剪辑。详见 [AI 创作与操作指南](plugins/codex_bridge/AI_GUIDE.md)。

OCV's local MCP server supports text-to-speech, image-to-video, photo lip sync and editable narrated videos. [English quick start](./README.en.md) · [Agent instructions](./AGENTS.md)

[Codex 制作桥使用指南](plugins/codex_bridge/README.md)、
[模型安装指引](docs/MODEL_INSTALL_GUIDE.md)、[可选组件目录与安装](docs/OPTIONAL_COMPONENTS.md)、[本地 Tela 视频](docs/MODEL_INSTALL_GUIDE.md)。
本地 H3 使用 Tela，默认均衡 4+2，可选高品质 6+3，两档都支持本镜配音。普通源码更新不包含运行环境和模型。旧版用户无需重装整个 OCV，可在「本地 Tela → 模型安装指引」扫描和迁移已有模型，详见[升级与组件制包](docs/TELA_PACKAGING.md)。

## 源码与整合包

- **源码部署版（本仓库）**：适合开发者和协作者。包含完整源码、测试、依赖清单与锁文件，
  依赖通过包管理器安装。
- **Windows 完整整合包**：包含 Python/PyTorch/CUDA、Node.js、FFmpeg、Chrome Headless
  Shell、IndexTTS-2.5 权重和其他运行资源，解压后可直接使用本地 GPU 配音。
- **Windows 轻便整合包**：与完整包使用同一套程序和更新通道，只省略约 10.2 GiB 的
  IndexTTS-2.5 权重。集群 GPU、Qwen-TTS、已有配音、字幕和视频渲染均可直接使用；需要
  本地配音时可在声音设置中继续下载安装权重。

普通用户请参阅 [Windows 安装](#windows)。以下是 FastAPI 后端和 Vue 前端的源码部署说明。
便携运行时、模型权重、API Key、任务数据、日志和生成媒体不随源码分发。

## 环境要求

- Python 3.10+
- Node.js 与 npm
- FFmpeg（需要加入 `PATH`）
- 需要分镜规划、生成图片时，按需配置对应的个人 API 或登录已开通相关服务的云端账户
- 使用本地 IndexTTS-2.5 时，需要另行准备官方模型权重；没有合适显卡可改用 Qwen-TTS
- 客户端可直接使用下方正式网关；自建集群才需要部署兼容的 cloud-api 服务

不会填写个人 API 的用户，可查看 [OCV API 配置说明](./API_SETUP_GUIDE.md)。

**用户交流与反馈 QQ 群：1091539845**。遇到安装、配置或使用方面的问题，或希望反馈故障、提出建议，都欢迎加群交流，作者会在群内协助排查和处理。

集群服务端文档：

- [服务设计](./docs/cluster/集群云端加速服务设计文档.md)
- [接口契约](./docs/cluster/集群云端加速接口文档.md)
- [服务端待完善清单](./docs/cluster/集群端待完善清单_2026-08-01.md)

## 安装

```bash
cp .env.example .env
pip install -r requirements.txt
npm install
npm --prefix frontend ci
```

**已有安装：** 只更新源码不会替换正在运行的前端。请等制作任务结束，停止旧服务，再更新。

- **源码版**：同步修复版源码及 `frontend/package-lock.json`，在仓库根目录重新执行 `npm --prefix frontend ci`，再用 `npm --prefix frontend ls vite --depth=0` 核对实际安装版本。不必重新复制 `.env`。
- **Windows 整合包**：先停止旧服务，再用启动器更新并启动。含本修复的版本会在启动时核对实装的 Vite 6，必要时从随包提供的官方 npm 包离线升级，不下载模型、不重装其他依赖。可打开 `frontend\node_modules\vite\package.json` 查看 `version`。若提示旧前端仍在运行，请先将其关闭；校验失败请重新获取完整更新包。

本项目使用 Vite 6.x，修复 [CVE-2026-140097](https://github.com/vitejs/vite/security/advisories/GHSA-p4f5-76q4-ffq7) 需要 **6.4.6 或更高的 6.x 版本**。核对版本后再启动。

本地版本默认使用 SQLite，无需安装 MySQL。新安装默认选择 Gemini 官方 API；也可在
界面中选择其他官方 API，或自行填写兼容 OpenAI `/chat/completions` 的接口地址、模型
ID 和 API Key。不要把包含真实密钥的 `.env` 提交到 Git。

OCV 不指定或推荐任何第三方接口服务商。除非另有明确说明，OCV 与可兼容的第三方服务商
不存在商业合作、赞助或背书关系；用户应自行比较价格、稳定性与隐私政策，并只向可信地址
发送 API Key。旧版本中已经明确保存的兼容接口配置会继续保留，更新不会擅自覆盖。

## 图文分镜失败后怎么办？

「叙事增强」按镜头分批定稿。遇到模型明确拒绝超长输出，会尝试缩小批次。中断后请保留原项目，点「断点续跑」复用匹配的时间轴、分镜草稿和已定稿批次。

如果某张分镜图被内容审核拒绝，打开失败项目的「处理失败图片」，按分段和画面编号选择：

- 修改提示词或取消不适用的参考图（记得同步核对提示词中的图号）。保存时不出图，续跑时重新生成，可能收费。
- 上传有权使用的 JPG、PNG 或 WebP 静态图片作为本地替换，这一张不提交生图。

全部保存后再点「断点续跑」。原项目已完成的图片会复用，尚未完成的其他图片仍可能产生费用。提交结果尚不明确时应先核对原单，不能当作审核失败换单。旧版未记录失败镜头的项目可能没有单图处理入口。

## 集群 GPU 加速

**本机配音失败怎么办？** 如果没检测到可用的 NVIDIA 显卡或驱动，工作台会建议改用集群，不会自动提交。已在配音阶段失败的项目，打开原项目点「切换引擎续跑」，在「执行方式」选择「集群 GPU · IndexTTS-2.5」或其他已配置的引擎，选好音色后点「确认切换并续跑」。使用集群或 Qwen 时需确认文案外发与可能的费用。换引擎会从头配音，保留原项目和文案，继续原定流程。「原引擎续跑」沿用原任务配置；已有成品或待核对的云端任务请先核对原结果。

客户端未设置 `CLOUD_API_BASE_URL` 时会自动使用正式业务网关
`https://oneclickvidgen.com/api/v1`，同步源码后无需手工填写服务器地址。私有部署或本地
模拟环境可以在 `.env` 中覆盖该地址；不要填写 Ray Head、Ray Serve 或 MinIO 的内部地址：

```dotenv
CLOUD_API_BASE_URL=https://oneclickvidgen.com/api/v1
CLOUD_API_CONNECT_TIMEOUT=15
CLOUD_API_READ_TIMEOUT=180
CLOUD_API_RETRY_COUNT=2
CLOUD_API_RETRY_DELAY_SECONDS=1
CLOUD_JOB_POLL_INTERVAL=2
CLOUD_JOB_MAX_WAIT_SECONDS=3600
```

正式业务网关为 `https://oneclickvidgen.com/api/v1`。域名备案和 HTTPS 已于
2026-08-04 完成，HTTP 会强制跳转到 HTTPS。公网客户端只能配置 cloud-api 业务网关，
不能直接访问 Ray 的 `/api/tts` 或内部端口。

启动后在“语音参数”中选择“集群 GPU”，登录云端账户后可以选择云端默认音色，或者
上传 WAV、MP3、FLAC 参考音频。音色保持“不选择”也可以直接提交，
此时自动使用集群 `/cloud/voices` 接口返回的第一个默认音色；前端不会自行假设集群
支持的音色。用户上传音色需要云端部署
`/cloud/voices` 查询、上传和删除接口。浏览器只访问本地 FastAPI；Access Token 和
Refresh Token 只保存在后端进程内存中，后端重启后需要重新登录云端账户。

登录集群账户后可点击账户栏中的“支付宝充值”。桌面客户端通过本机 FastAPI 代理读取
`/recharge/products` 套餐、创建充值订单并在新窗口打开支付宝官方收银台；随后轮询订单
状态，确认 `paid` 后自动刷新积分。客户端不会接收支付宝密码、银行卡信息或支付回调，
也不会根据浏览器返回页面自行增加积分。支付宝跳转地址只允许官方生产或沙箱网关域名。
未完成订单会在本机浏览器存储中短暂保留，客户端刷新后仍可继续查询。

选择集群配音时，文案分块提交给 cloud-api，完成后逐块下载 WAV，在本机
合并 `final_output.wav` 和 `final_output.srt`。这不会自动改变其他环节的渠道。
动态视频项目可另选集群 H3，参考音频是否可用以当前账号和节点为准。

界面的“并发 0/2”表示当前账户占用的云端任务槽数/账户上限，不表示 GPU 数量，也不
表示单任务文本分块数。当前服务端并发领取、任务崩溃恢复和 Ray 全局容量对齐仍需按
[服务端待完善清单](./docs/cluster/集群端待完善清单_2026-08-01.md) 完成后，才可视为
生产级并发控制。

## 启动

Windows 双击 `start_windows.bat`；Linux 可运行 `./start.sh`。

注意：`start_windows.bat` 面向包含 `runtime/` 和 `tools/ffmpeg/` 的 Windows 便携整合包；
IndexTTS-2.5 权重在轻便包中是可选组件，不会阻止 OCV 启动。纯 Git 源码部署请分别运行：

```bash
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8010
npm --prefix frontend run dev
```

默认前端 `http://127.0.0.1:5173` 和后端 `http://127.0.0.1:8010` 均只监听本机。
不要将开发服务器绑定到 `0.0.0.0`，也不要通过端口转发或隧道将其开放到局域网或公网。
发现安全问题请按 [安全报告说明](./SECURITY.md) 私下联系维护者。

## 扩展与插件（框架预览）

OCV 根目录的 [`plugins`](./plugins) 文件夹用于放置社区扩展。当前版本只扫描并展示
`plugin.json` 清单，不会导入或执行第三方代码；用户可以在左侧“扩展与插件”页面查看清单、
记录启用状态、重新扫描或打开插件目录。Launcher 安全更新会保留所有第三方插件文件。

后续计划优先开放 ComfyUI/图像模型适配器，再逐步提供 TTS、Agent、提示词处理和渲染后处理
扩展点。第三方插件不代表 OCV 官方审核、担保或授权，插件应单独说明依赖、权限、许可证和
数据处理行为。

## 仓库说明

仓库包含前后端源码、自动化测试、Python/Node 依赖清单、启动脚本和源码部署辅助脚本。
本地模型、便携运行时、API 密钥、依赖安装目录、音色文件、任务数据、日志和生成媒体不纳入
版本控制。官方 IndexTTS-2.5 项目见 <https://github.com/index-tts/index-tts>。

## 开源许可证

OCV 自研代码依据 [GNU Affero General Public License Version 3 only](./LICENSE)
（`AGPL-3.0-only`）发布。你可以使用、研究、修改、再分发和商业使用本项目，但必须遵守
AGPL-3.0-only 的全部条件。修改后通过网络向用户提供服务时，应按照许可证要求向这些
用户提供运行版本的对应源代码。

对于周若雨、何允拥有版权的 OCV 原创部分，另适用严格限定在 AGPL 第 7(b)、7(c) 和
7(e) 条允许范围内的[附加条款](./ADDITIONAL_TERMS.md)：保留合理作者归属、清楚标记
修改版本并保留商标权。该条款不禁止商业使用，也不适用于第三方组件、模型和媒体。

官方源码仓库：<https://github.com/IFRIT-Zhou/One-Click-VidGen>

> **官方声明：截至 2026 年 8 月 22 日，OCV 未授权任何培训机构、付费课程、代运营机构或
> 软件售卖方以“OCV 官方”“官方授权”“官方合作”等名义招生、收费或提供售后。**
> 第三方可以在遵守 AGPL-3.0-only 和品牌使用规则的前提下自行提供收费服务，但这不代表
> OCV 官方授权、认证或背书，其收费、交付和售后责任均由该第三方自行承担。遇到相关宣传时，
> 请以本仓库和 <https://oneclickvidgen.com/> 公布的信息为准。

软件按“原样”提供，不附带任何明示或默示担保。版权与贡献说明见 [NOTICE](./NOTICE) 和
[AUTHORS.md](./AUTHORS.md)。
One-Click VidGen、OCV、一键成片、润物工坊及官方 Logo 不随软件许可证授权，衍生版本
不得冒充官方；详见 [品牌使用规则](./TRADEMARKS.md)。第三方组件、模型权重、字体和媒体
仍遵守各自条款，详见 [第三方软件与资源说明](./THIRD_PARTY_NOTICES.md)。
