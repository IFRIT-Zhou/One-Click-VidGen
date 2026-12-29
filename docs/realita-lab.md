# 数字人工作室 · 本地 Realita Streaming 4+2

## 制作一条数字人口播

本地模式启动 OCV，左侧「附加功能 → 数字人工作室」。这个独立工具不创建视频项目，不替换原有的本镜配音或原声对口型。更新源码后请等任务结束再重新启动 OCV。启动时设置 `OCV_REALITA_STUDIO=0` 可关闭该入口。不要为了显示此入口关闭账号认证。

1. 选一张已获授权的单人图，建议脸和嘴无遮挡。支持静态 JPG、PNG、WebP，最多 30 MiB、1600 万像素。选择「画幅」和「输出清晰度」，在「取景预览」里检查脸和嘴是否完整。图片按照片方向校正，居中裁切，不拉伸，透明区域填白。竖图转横屏会裁掉上下部分，若嘴被裁掉，请换图或先调整构图。
2. 选一段有权使用的说话或歌唱原声（单声道或立体声 WAV、MP3、M4A、AAC、FLAC、OGG，≤100 MiB，最长 60 秒）。建议先用 4 秒短样检查嘴型。可选填表情或动作描述，无需填写台词。
3. 确认素材授权后预检。文件进入本机素材库；预检解码素材，不启动生成模型、不申请节点。在本页切换画幅或清晰度后需重新预检，不用重新上传同一份素材。过长原声需自行分段，不会自动截短。
4. 本人确认 H3 使用条件、显卡空闲后提交。生成只在本地运行，不会把素材外发给第三方。期间不要启动其他占用显卡的程序。完成后可预览、保存 MP4，最近 20 项可在列表回看。后端重启只恢复已交付成片，不续跑中断的任务。

## 选择画幅和清晰度

默认仍为 3:4 高清。下表是每档的「前 4 步采样尺寸 → 后 2 步精修及成片尺寸」，按宽 × 高标注。轻量档在生成阶段就减少像素，不是把高清成片缩小。各档均为 24 fps，保留原声。

| 画幅 | 高清 | 轻量 |
| --- | --- | --- |
| 3:4 竖屏 | 576×768 → 1056×1408 | 384×512 → 768×1024 |
| 16:9 横屏 | 1024×576 → 1536×864 | 512×288 → 1024×576 |
| 9:16 竖屏 | 576×1024 → 864×1536 | 288×512 → 576×1024 |

若看不到画幅选项，先核对前后端是否均已更新，并在任务结束后重启 OCV。旧版后端只支持 3:4 高清。

## 运行准备

本地验证环境为 Windows、RTX 4090 24 GiB（SM89）、单卡，进入时至少空闲 20000 MiB；其他硬件未验证。轻量档仍会检查显存。16gb 是引擎内部分配参数，并不表示 16 GB 显卡足够。暂存盘至少空余 4 GiB。3:4 高清一分钟样片本机渲染约 12 分 35 秒，整卡显存采样峰值 21.15 GiB，具体耗时不含首次载入前的权重核验。其他画幅和清晰度的耗时、峰值可能不同。

- 数字人专用二进制：`runtime/realita/bin/tela.exe` 和 `tela.dll`，与普通 Tela 分开。该目录不要混放其他 DLL。只接受本机已核准版本，不能直接把普通包、未知下载或不同编译的同名二进制拷进去。
- Realita INT8 主模型：`models/realita/diffusion_models/minimax_h3_sensenova_realita_v1_pruned_int8_convrot.safetensors`。共用本地 Tela 的编码器、VAE、LoRA、放大模型、CUDA 运行库和 FFmpeg 工具。专用目录缺失时，开发机允许复用指定的已验收构建与原始 INT8 文件；路径、文件长度和校验见 [realita_c.py](../backend/app/realita_c.py)。不依赖 ComfyUI 服务。
- 此次本地集成不含二进制、模型安装器、集群代跑或远端发布。独立 [C 组工作流与实测数据](https://github.com/IFRIT-Zhou/Tela-Realita-Windowed-Split) 仅作技术参考。分发前需另核组件及模型许可。

## 机主节点协调（可选）

普通用户不需要配置节点。默认检测到运行中的 WSL 会保护显卡，不启动本地推理。只有机主的已核验 RayWorker 节点，才支持本机配置文件 `runtime/realita/node.json`（内容为 `{"schema":1,"rayworker_idle_yield":true}`）。它不是通用集群开关，不在网页或项目中授权。只在本机明确授权后启用，不随项目分发。

- 生成时需要有效的集群管理员登录。只读取调度和接单状态，不发送素材。检查本机任务、队列、节点版本、心跳和显卡；活跃、未知或不匹配时拒绝借卡。状态页的「可用」不等于已锁卡。
- 除原有按需休眠外，固定节点模式须同时升级调度器和管理接口（`desktop_yield_v1`）。主节点独立配音时，只借用已确认没有排队、执行中或取消中视频的本机冷预留。两个推理容器仍须停止，预留必须属于本次开机。旧服务不提供确认时不会尝试固定节点借卡。
- 借卡期间视频通道暂停新提交，配音保持独立。例行空闲探测不抢锁；已入队的视频、切回本机配音或失去有效调度信号均会触发让卡。结束后确认视频通道就绪且可接单再继续。
- 在已核验的节点上使用现有调度锁；调度需要显卡、心跳失效或手动取消时停止本地推理，不自动重跑。释放后检查接单状态。如果提示无法确认恢复，请机主检查集群状态再继续。无需手动停服或切换用户。
- 要撤销授权，请等任务结束后移除该机主配置。不要给其他机器照搬本机授权。

## 历史实验（独立 LocAvatar CLI，非工作室生成路径）

- [商汤模型说明](https://huggingface.co/sensenova/SenseNova-Realita-V1.0)；本次使用的是社区量化引擎，不是商汤官方 Windows 二进制。
- [LocAvatar 源码](https://github.com/locraftapp/locavatar/tree/66b7b6bfe0d82b136bca0bc0b02c140ab8648cac/engines/nvidia/h3)，只按单次 `h3_stream_daemon.exe request.json` 协议使用。GPU 实验目标为 Windows 4090 SM89，ConvRot NVFP4、4 步、FAST8。输入不经 H3 文本改写或在线 API。
- [固定权重目录](https://huggingface.co/locraftapp/h3-realtime/tree/64c03c22a68cc1ed24b68ca78fbe816a08ae789d)，相对路径、长度和 SHA-256 见 [清单](../backend/app/realita_weights.json)。只读复用 Tela 的音频 VAE 和完整视频条件编码器。主模型、文本编码器和 8 层解码器不能拿同名近似包代替。
- 编译产物、上游源码、模型及测试素材均不入库。对外打包或在线提供服务前另行核对所有组件许可和权重来源，不将“可以在这台机器试验”视为分发许可。

### LocAvatar CLI 本机复核

从 OCV 根目录执行。下列命令不下载、不触发模型；预处理只需要分词器和本地媒体工具。素材用本人或明确获授权的测试数据，示例占位符须替换，不从用户项目自动找人像或录音。

```powershell
$lab = (Resolve-Path runtime/dev/realita-20261223).Path
$py = 'runtime/python/python.exe'
$engine = "$lab/win-sm89/bin/h3_stream_daemon.exe"
& $py -B -X utf8 -m backend.app.realita_lab doctor --models "$lab/models" --verify --engine $engine --check-gpu
& $py -B -X utf8 -m backend.app.realita_lab prepare --models "$lab/models" --image <角色图路径> --audio <声音路径> --confirm-rights
```

`doctor` 不带 `--verify` 时大文件只检查字节数，`unverified` 不是可用结论。即使权重全部通过、引擎存在也不代表可推理。首次构建需本地 Windows 适配：POSIX 文件映射换成 Win32 只读映射、启用 H3 的 MSVC/CUDA 分支，配置 cuDNN 9 开发头和导入库。当前本机隔离目录保留派生源码与 `build-win-sm89.cmd`（VS 2022 BuildTools、CUDA 12.4、cuDNN 9.10.2.21），并非正式安装包的一部分。

`doctor --check-gpu` 只读检查本机 WSL 和显存，不分配显卡、不运行推理。即使 `gpu.available=true` 也只是当时的采样，不代表已取得独占许可；`gpu.available=false` 时查看 `gpu.reason`。实际试跑会在读取素材前和引擎启动前各检查一次。

### LocAvatar CLI 试跑与验收

本地 `sm89-native-windows.patch` 对应上述固定源码（正常检出后在其根目录用 `git apply --check` 复核，当前隔离副本已应用，勿重复打补丁）。包括将 cuBLAS/cuBLASLt 的六处线程句柄改为首次使用才创建，避免程序在解析参数前卡住。构建后可先在禁用 GPU 的子进程中无参调用，预期打印 usage 并返回 2；这只说明启动通过，不代表已推理。

CPU 回归（原生对照用例会导入隔离目录的四个上游 Python 文件，只在该目录来源可信且固定在上述修订时启用，未设置环境变量时跳过）：

```powershell
$env:OCV_REALITA_LAB = $lab
$env:PATH = "$PWD/tools/ffmpeg/bin;$env:PATH"
& $py -B -X utf8 -m unittest discover -s tests -p 'test_realita*.py' -v
```

只有在确认有权使用全部组件和素材、显卡有专用离线窗口后才能执行 `run`。不要为试验自行退出 RayWorker 或停止集群。试验锁只保护同一 OCV 根目录下的其他 Realita CLI；跨应用、跨 WSL 的互斥尚未接入调度器，现场须另行保证。检测到运行中的 WSL、显存不足或无法核实可用量就终止。引擎路径只允许指定自行核验的程序；不要把这个 CLI 直接暴露为外部工具。

```powershell
& $py -B -X utf8 -m backend.app.realita_lab run --models "$lab/models" --engine $engine --image <角色图路径> --audio <不超过5秒的授权配音路径> --output <全新MP4路径> --confirm-rights --exclusive-gpu
```

- 同一份 48 kHz 母带派生 32 kHz 平面双声道驱动，图像和临时文件去除原始文件名。24 fps，模型帧数为 17n+5，多余画面不交付。成片音轨由原声编码为 AAC，不用模型音轨，不保证码流逐字节相同。
- 预处理允许 60 秒。首轮推理限制 5 秒、900 秒超时，不排队、不自动重试或切换引擎。核验实际 RGB 字节数、原声驱动回执、输出帧时间戳及音频时长后发布。正常结束或捕获失败时清理中间文件；异常强杀后须检查子进程和残留的临时目录。
- 4090 试验将 DiT 权重缓存限制为 10240 MiB、预留 6144 MiB，关闭异步 VAE 和 INT8 权重提升。只记录白名单指标；显存为阶段采样，不代表连续峰值。

### 早期 LocAvatar 短样记录

512×288，24 fps，原声 4.183 秒，模型 107 帧，交付 101 帧。单次原生墙钟 43.97 秒（不含权重校验），首帧 23.59 秒，显存采样最高 19435 MiB。能看到眨眼、口型和头部运动，开头约 0.4 秒静音仍张嘴；不足以证明口型准确或长段连续。与之前的 Tela 4+2 同素材片对照时注意分辨率和推理设置不同。

这次由维护人员单独持有本机调度器的阶段锁，确认云端暂停接单后调用原生试验，结束核实恢复接单。仅限该节点的受控测试；未开放网页申请调度锁，未改变日常调度策略。长段、跨机调度和分发尚未验收。
