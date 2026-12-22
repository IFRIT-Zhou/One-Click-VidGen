# H3 集群：当前接入说明与历史验收

## 2026-12-23 · 项目版与 OCV-T 共用集群 Tela 4+2

两种入口都支持询问账号实际可用的模式和尺寸。新协议把普通图生视频、参考配音节奏、原声对口型分开；只有明确声明可用的模式才可新建相应订单。旧单按原始报价和引擎恢复。集群有 H3 不等于有 Tela，旧接口接受音频也不代表支持对口型。

管理员短片已验证项目图生视频、独立节奏参考、原声对口型与结果取回。服务端按账号权限、实际节点状态和队列决定是否接单，不能凭版本号判断。新客户端查询能力时携带 `tela_protocol=ocv-h3/1`，旧客户端不带标记时仍收到原引擎的规格。运维见[隔离验收与切换顺序](../deploy/h3-node/TELA42_VALIDATION.md)。

## 独立 OCV-T · 使用条件

无需独显、本地模型或个人视频 Key。使用前登录云端账号并确认 H3 许可；询价需要上传素材，生成可能消耗积分。客户端默认可查询独立入口，`OCV_T_CLOUD_H3_ENABLED=0` 可关闭独立入口的新单，不影响原单查询、取消和取回。详见[集群接口](cluster/StandaloneH3/README.md)。

### 新 Agent 一屏示例：两镜先询价，再按依赖提交

以下为 MCP 调用示意。每个写操作都走 `ocv_prepare(operation, arguments, request_id)` → 展示范围并获明确授权 → `ocv_commit(plan_id, confirmed=true)` → `ocv_receipt(plan_id)`；不同意图用不同请求号，同一意图重试沿用原号。示例编号和金额不是实际授权。

1. **查能力。** `ocv_guide(topic="start")` → `ocv_connection` 确认已连接 → `ocv_read(operation="ocv_agent_video_options", arguments={})`。要求 `h3_access.accepted`、`cloud_h3.available` 均为真，所需模式和尺寸已列出；否则说明原因并停下，不自行换渠道。旧版 `audio_supported` 不等于支持口型。
2. **逐镜只询价。** 用 `ocv_agent_video_create`，从 `cloud_h3.examples.image` 和 `cloud_h3.examples.lip` 复制 arguments，**先将 `form.quote_only` 设为 `true`**。替换顶层 `local_path`、口型的 `audio_path` 及 `form.prompt` 六段式提示词。`image` 填时长不带音频；`rhythm` 带音频和时长，只参考节奏；`lip` 用终稿原声，省略时长，短于下限须另确认最低计价并显式填该值。预检不上传素材；确认询价会外发图片、所选音频、提示词和参数，**不建生成单**。按回执的 task_id 查 `ocv_agent_video_status`，等 `awaiting_confirmation`，核对两份 `quote`。有可靠上限时，确认 `quote_only=false` 会直接发单。
3. **再确认付费。** 单镜用 `ocv_agent_video_cloud_confirm`，参数 `{"path":{"task_id":"vid_aaaaaaaaaaaaaaaa"}}`；或一次用 `ocv_agent_video_batch_confirm`，其 arguments 如下。两者勿同时用。先核对账号、素材、规格、积分合计和最早到期时间；每镜占 1 个付费视频预算，预算不是实扣。

```json
{"body":{"shots":[{"task_id":"vid_aaaaaaaaaaaaaaaa"},{"task_id":"vid_bbbbbbbbbbbbbbbb","after":["vid_aaaaaaaaaaaaaaaa"]}],"max_points":"1.00"}}
```

4. **查单与取回。** 批次限同账号 1–20 个不重复的已报价任务，按列表串行；`after` 只能指前面的镜头，依赖成功才发。用 `ocv_agent_video_batch_status` 查 `{"path":{"batch_id":"batch_0123456789abcdef"}}`，再用 `ocv_agent_assets` 查 `{"query":{"ids":"vid_aaaaaaaaaaaaaaaa,vid_bbbbbbbbbbbbbbbb"}}`。看逐镜 `billing`：预留不是实扣，未知不是零；按 `recommended_trim` 取画，口型成片已带原声，勿重复叠音。
5. **中断先查原回执。** 单镜 `ocv_agent_video_resume` 只恢复集群原单；`ocv_agent_video_batch_resume` **可能继续发出未提交的付费镜头**，不是查询。授权自准备起 10 分钟，另受最早报价到期限制，建议小批次。`partial`（部分完成）或 `expired`（已过期）时保留好镜头，仅对需要返工且确认失败或 `not_sent`（未发单）的项重新询价、授权；状态不明禁止重投。`ocv_agent_video_batch_cancel` 只停后续派发，在途单另用 `ocv_agent_video_cancel` 并核实终态。

## 项目版：历史部署与验收（2026-10-12）

以下是当日测试记录，**不是当前免费承诺或独立 Tela 实机证据**。后续项目版代码已有计费报价、参考音频能力判断与原单恢复；当前费用、模式和可用性以登录账号的实时能力、报价及结算为准。

2026-10-12 已部署并启用。当时客户端选择“集群 H3（测试免费）”，通过已登录账号调用 .1 Cloud API；.1 统一调度 .3 两个独立 GPU 容器。当日 H3 测试不扣积分。

### 当时的操作流程

按当时动态视频流程先配音、确认分镜和核心图，再在动态镜头阶段选择“集群 H3（测试免费）”生成片段，最后合成导出。该测试版本尚未开放参考音频/对口型，原配音在导出时合成；同一批次需统一 H3 渠道。界面展示允许的尺寸和时长，超限需拆分。

客户端只连接 Cloud API，不连接 .3 ComfyUI。接口前缀 `/api/v1/cloud/video`，包含 capabilities、assets、quotes、jobs、jobs/by-client-id、cancel 和认证 result 下载。任务编号由客户端内部生成并持久保存；网络中断继续查询原任务，避免重复提交。该版本仅接受免费测试报价。

动态镜头页面的生成按钮上方提供“批量视频生成设置”，可选择集群 H3 等渠道及尺寸，确认后应用到全部动态镜头。应用只保存下次生成配置，保留现有素材；单镜头仍可独立调整。有未应用的批量修改时，需先应用或取消修改再批量生成。任务正在执行或结果尚未确认时禁止批量修改。

管理后台分别显示 TTS 与 H3 状态。空闲且调度器、队列和节点探针健康时显示“按需休眠”，不要求两个模型同时驻留。TTS 就绪需模型及音频处理服务正常；H3 就绪需容器、CUDA 引擎与队列探针正常，模型权重在任务执行时加载。探针过期或两容器同时运行会标记异常。

### 当时的按需启停

.1 `ocv-gpu-scheduler.service` 已 enabled/active，空闲停止两容器。TTS：`ray-worker-managed`；H3：`ocv-h3-comfyui`。互斥切换前确认旧阶段无活动任务，恢复 TTS 必须确认模型就绪和派发恢复。调度器优先恢复未决执行，通常在阶段边界优先 TTS；TTS 有连续积压时采用120秒接单窗口后等待已接任务完成。不会为了新任务中断正在生成的正式 H3 片段。

部署期间按用户要求每30秒检查 .1 Ray 队列、活动任务及未转发 CloudJob；发现 TTS 时已中止可丢弃的 H3 测试并恢复配音，完成后继续部署。常驻调度器负责后续正式任务；上述30秒监测是部署期运维监测。

### 项目版实机证据

- GPU 直接测试：640×384，24fps，56帧，MP4实际时长2.333333秒；ComfyUI执行208.81秒，包含模型加载和首次算子准备。
- 登录账号 Cloud API 全流程任务 `h3job_59500528cd5947699e3abd50726a65c0`：上传/报价/持久队列/.1调度/.3推理/认证下载成功。服务从关闭到API就绪15.12秒，任务约41.32秒；87675字节MP4经ffprobe确认H264、640×384、24fps、56帧、2.333333秒。随后自动停止H3。
- 内部免费TTS测试 `tts_ea921a26df01440fa1ad`：从休眠启动到模型就绪36.92秒，生成176178字节有效WAV，24kHz、88050采样、3.66875秒，结束后自动停机。
- 上述单次时延受模型缓存、首次编译、输出尺寸和时长影响，不代表所有任务固定耗时。仅640×384短片做了GPU实机验收，其他声明尺寸未逐项实测。
- 客户端、报价幂等与恢复、节点执行隔离、取消、云API权限、调度状态机和Vue尺寸行为测试已通过，Vite构建通过。浏览器工具不可用，未做自动截图验收。

### 当时的部署位置与模型缓存

.1 `/opt/cloud-api`；服务配置 `/etc/cloud-api-h3.env` 包含 `CLOUD_VIDEO_ENABLED=1` 和 `GPU_SCHEDULER_ENABLED=1`。API与scheduler共享私有存储 `/var/lib/cloud-api/h3`，结果需用户身份认证。

.3 `/opt/ocv-h3`，H3镜像 `ocv-h3-runtime:torch2.11-cu130-sage2.2`，ComfyUI0.38.2，torch2.11/cu130，官方SageAttention2.2编译支持RTX4090。仅快速版四个模型复制到 `/opt/ocv-h3/models-cache`，41.35GiB，容器只读挂载 `/models`。Windows原模型 `G:\trae_voice_over_video\models\comfyui` 保留。原TTS镜像及其依赖未修改。

跨WSL的9p顺序读取较慢，采用Windows原生FileStream→WSL stdin→ext4复制，四文件复制及校验合计254.91秒；源流、接收流、目标复读SHA256一致。manifest在models-cache/manifest.json。构建与回滚资料位于 `/opt/ocv-h3/build`，旧停止容器保留。不要同时运行旧手动phase脚本与常驻调度器。

API部署备份在 `/opt/ops-backups/h3-api-20261012-161501`、`h3-admission-20261012-162411`、`h3-enable-20261012-172523`。源码部署说明见 `deploy/cloud-api/H3_TEST_DEPLOYMENT.md`，节点配置见 `deploy/h3-node`。密钥和生命周期凭据只留在服务器，不入库。
