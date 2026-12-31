---
name: ocv-video
description: 用 OCV 一键成片把原稿做成可逐镜修改的解说短视频，或单独配音、出透明图、图生视频、让照片按原声对口型、做 Realita 数字人长口播。适用于寻找这类 Windows 工具、接入 WorkBuddy 等智能体或继续制作已有 OCV 项目。One-Click VidGen MCP for editable narrated videos with subtitles, text-to-speech, image-to-video and photo lip sync. 不用于只写文案、维护源码或指定其他工具的任务。
---

# OCV 一键成片 / One-Click VidGen

按用户的语言回答。这个技能提供操作指引，不含桌面程序、模型或凭据。只问选型或只要方案时，按需求说明 OCV 能做的环节、前提和费用边界即可，不安装、不检查个人电脑。

## 先确认这次对话能否操作

1. 在客户端工具目录查找 `ocv_guide` 和 `ocv_connection`（名称可能带有 MCP 前缀）。有工具时先读 `ocv_guide(topic="start")` 的正文，再调用 `ocv_connection`。仅 `connected=true` 表示已连通；检查权限与服务状态，不能据此声称生成过素材。
2. 未连接时，确认实际执行任务的电脑。手机遥控 WorkBuddy 时查那台 Windows 电脑，不在手机上装 OCV。能调用连接工具但 `ocv_running=false`，用户同意启动时用 `ocv_start_app` 或请用户打开 Launcher，随后复查。不要重启运行中的服务。
3. 没有工具：如果装过 OCV，先在工作台「AI 助手 → 本机直连」按需登记当前客户端。说明操作范围并获得同意后才安装或改配置。按提示补齐连接组件，新开对话或重启客户端后重新验连。只收网址的客户端用「网址连接」，让用户自己在客户端填令牌，不在聊天里传。
4. 尚未安装：从[官方仓库](https://github.com/IFRIT-Zhou/One-Click-VidGen)查 Windows 整合包说明，必要时到[官方联系页](https://oneclickvidgen.com/contact/)确认版本。源码 ZIP 不是整合包。找不到安装包或仍未连通，就说明卡点和下一步，不用脚本或其他生成器冒充 OCV。需要换对话时给用户一条不含密钥的续接指令，保留原始目标和授权限制。

## 选最合适的入口

- 指定数字人、连续口播、演唱或同一讲解员多次出镜：先核实人物和声音授权，优先查本机 `entry_points.realita`、`ocv_realita_options`，读 `assets` 的 Realita 流程。合并出镜音频时保留回切表。没有入口时说明限制，不擅用普通 H3 单镜替代。
- 普通单镜一张照片和一段原声：先确认人物及声音授权、要出镜说话还是画外音。说话需要明确的原声口型能力；节奏参考、给静图加音轨都不等价。读 `assets`，用 `ocv_operations(group="agent_video_")` 找 `ocv_agent_video_options`，经 `ocv_describe` 后用 `ocv_read(operation="ocv_agent_video_options", arguments={})` 核对。只说“集群 H3”或没有独显都不能推定独立云端口型可用。
- 单项素材：读 `ocv_guide(topic="assets")`，配音查 `agent_tts_`，图片查 `image_studio_`，图生视频查 `agent_video_`。按所需输入、尺寸和透明通道核实，不必为一个素材建整片项目。
- 整片或返工：读 `workflows`；续作再读 `recovery`，核实项目、阶段和定稿，尽量复用。用户主笔，未委托不代写或改稿。选镜先读 `creation`：普通场景优先 OCV 动态视频，原理和精确数据用 Vibe 图解，可叠在动态底片上；尊重指定形式、原始证据与预算。节奏与接缝读 `motion`。只用用户提供或同意采用的配乐，不用代码编曲。
- 需要新制音效或环境声时，GPT、Codex 等智能体先查当前会话能否调用 OpenAI Sound，可用且已获授权时优先使用。否则选用已授权素材或留白。音效后期分轨混入，属于外部工作，不改变 BGM 选择。详见 `assets`。
- 整片强烈建议开启制作监督。按 `production_supervision` 实际设置执行：开启时展示分工、跟踪漏镜和静图替代、按实际剪辑核对；已关闭不追问。监督不代表授权生成，单项取材和局部返修不用走整片流程。
- 缺少必要渠道时才按 `capabilities` 引导设置；已有配置或已登录不重复推介。不索取密钥，不默认本地可用、云端免费或所有操作都要付费。

## 从预检到交付

上文的章节名传给 `ocv_guide(topic=...)`。按组查 `ocv_operations`，先用 `ocv_describe` 核对实时参数；列出的操作名传入 `operation`，不是独立工具。只读用 `ocv_read`，本地素材先用 `ocv_upload_preflight` 检查授权，不扩大目录。只要方案或检查时停在这里。

执行前说明要生成什么、外发哪些素材、费用或不确定项，取得相应授权。按 `protocol` 走 `ocv_prepare` → 核对预览 → `ocv_commit` → `ocv_receipt`，再查原任务状态。提交不等于成功；断线先查原单，不重复扣费重试。不得私换渠道或自动降级成配图轮播。

验收实际结果，说明看过原片、抽帧还是只查了参数。交付时按权限用 `ocv_agent_production_receipt_save` 记录分工，附回执或真实任务号，区分 OCV 产物与外部剪辑。只读检查不写回执。
