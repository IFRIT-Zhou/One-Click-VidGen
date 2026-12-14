# 给何允｜OCV 集群 H3 → 原生 Tela 4+2 · 2026-12-15

**目标：只换节点推理，保留现有账号、报价、GPU 调度、任务号、取消和取片语义。** 集群仅一档。Windows 本地已试片；本包是 Linux 对接参考，不是已部署的节点，也不是一键上线脚本。未接触线上环境。核对基线：本地 origin/main 的 b9540d8（已有参考音频链路），合并时以线上实际版本为准。

**请忽略旧实验稿 TELA832.md、ocv_tela832.py 和 tela832-verified 开关**：那是 Pika + LCM + 832，仍依赖 ComfyUI 排队。不要把实验版 node3_agent.py 整份覆盖线上。最终选用 LightX2V + Euler，常用画幅首采 672×384，不用 Pika、旧 aiwood 工作流或额外 ComfyUI 进程。

## 1. 拿到包先做什么

1. 隔离节点准备 **Linux** Tela（本地验证版本 0.5.20，ABI v5），确认驱动、CUDA、动态库、bin、assets 下的 qwen2-tokenizer 与 H3/Qwen3VL scales；另需 ffmpeg（libx264、apad）和 ffprobe。不要拷 Windows DLL。生产使用与分发前核对该版本 LICENSE、THIRD_PARTY_NOTICES 和各权重许可。
2. 建一个干净的模型根，默认 `/models`，可按节点实际挂载修改；按下表保留目录。旧盘中同散列的文件可以只读复用。不要把非裁剪的 Ref2VA 或 FastVideo 权重改名顶替。
3. 在包目录运行 `python3 tela42_plan.py`，只打印 1664×936、10 秒、seed 42 的参数，不加载模型。按实际绝对路径在模型根中执行 `sha256sum -c /path/to/SHA256SUMS`（七项全过）。包内不含二进制、权重、凭证或用户素材。

| 相对模型路径 | 字节 |
|---|---:|
| `diffusion_models/minimaxH3/minimax_h3_ref2va_pruned_int8_convrot.safetensors` | 20970379616 |
| `text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors` | 27141342152 |
| `loras/minimax-h3/minimax_h3_fl2v_lightx2v_turbo_4step_v0.1_comfy.safetensors` | 1956171984 |
| `latent_upscale_models/minimax_h3_latent_upscaler_3d_bf16.safetensors` | 690592992 |
| `vae/minimax_h3_audio_vae_fp32.safetensors` | 605254808 |
| `vae/minimax_h3_video_vae_fp16.safetensors` | 5207808496 |
| `vae/minimax_h3_video_vae_int8_convrot.safetensors` | 2811065184 |

## 2. 执行器接入（只在调度器已分配 GPU 的任务内）

- 对照位置：deploy/cloud-api/app/cloud_video_api.py 的 normalize_spec，cloud_video_worker.py 的音频转发，deploy/h3-node/node3_agent.py 的 dispatch、poll、cancel 与健康检查。标准化 spec 中已有 prompt、width、height、fps、num_frames、duration_seconds、seed；可选 reference_audio_asset_id。节点不再调 LLM，客户端已做 H3 转换；转换失败不送生成，不把原始中文提示词当作降级方案。
- 每次尝试用独立空目录，写入校验后的 `input.png`、UTF-8 `prompt.txt`（内容为 spec["prompt"]，不当路径或 shell 指令解释）。声明参考音频就必须有该任务的 `input.wav`，保留现有授权、归属、2 MiB、48 kHz / mono / PCM16 和时长检查。先验证再补静音，不要把补长 WAV 往 API 上传。
- **有 WAV 不等于对口型。** 本地有 reference_audio_lipsync；当前云端 spec 只有音频资产 ID，另有只跟节奏的用法。建议在客户端→API→报价快照→worker→节点显式透传布尔值，核对请求签名、幂等和缓存；旧请求无标记保持原样。未贯通前把 lipsync 传 False，仍传原 WAV，仅不补尾。不要按提示词猜测，也不要给所有带音频的镜头补尾。

```python
from tela42_plan import build

# 以下为接入示意；work、run_checked、env、cancelled 由节点实现提供。
plan = build(spec, has_voice=(work / "input.wav").is_file(),
             lipsync=spec.get("reference_audio_lipsync", False),
             models="/models", tela="/opt/ocv-h3/tela/bin/tela")
child_env = {k: v for k, v in env.items() if not k.startswith("TELA_")}
child_env.update(plan["env"])
child_env["TELA_CACHE"] = str((work / "cache").resolve())
for argv in plan["steps"]:
    run_checked(argv, cwd=work, env=child_env, cancelled=cancelled)  # 不经 shell
```

内附 build 只生成 argv，不启服务、不写盘、不接管队列。使用节点自己的受控子进程执行器，设超时、取消时清理进程树并等待退出；按顺序执行，非零立即终止。不得并发共用 cwd、缓存、输入或输出。日志不打印用户提示词、音频或令牌。

## 3. 与本地完全对齐的关键参数

- 单档 4+2；Ref2VA pruned INT8 ConvRot，Qwen3VL INT8，视频编码 FP16。LightX2V 4step LoRA **0.65:fold**，Euler、shift 12/3、CFG 1、Spark on / topk 0.20 / warmup 0.12。七个 knots 在脚本中写死，不用默认步数替代。
- 参考图走高清 --ref，不强制首帧；按目标尺寸等比适配，画布向上对齐 32。1664×936 → 1664×960，首段 672×384 四步，latent upscaler 至 1664×960 两步，再中心裁回 1664×936。竖屏反向。小尺寸按脚本计算，不能把所有请求输出成 1664×936。
- 24 fps、17n+5，使用队列已有 num_frames，校验而不重复取整；10 秒 → 243 帧，14 秒 → 345 帧。按原请求报价，不为补齐帧数或静音增加费用。
- 有旁白用独立第二个 --ref，仍用 --audio generate。只在明确对口型时对临时副本执行 `aresample=48000,apad=whole_len=帧数×2000`（实际参数用整数）。例如 9.08 秒原声、10 秒请求：补到 486000 样本，即 10.125 秒。不要拉伸、不要重复喂音频、不要改项目时间轴；客户端仍以原配音合成。只能改善，不能承诺逐字同步。

## 4. 上线前最容易漏的部分

1. **不要只替换提交命令。** 旧节点用 /queue、/system_stats、/prompt、/history 和输出节点 149。原生 Tela 没有这些接口。保留外部 job_id / attempt_token 和状态契约，在内部持久化执行器版本、尝试标识、运行状态与结果路径。提交前先落盘；相同任务再次到达只查原单。重启后核对进程归属、结果与状态，不确定就待核实，不能自动重投。存量 ComfyUI 单留在原执行器查询/收尾。
2. ready 由二进制、模型、GPU 所有权及实测决定；busy 包括启动、渲染、后处理和回收。保留 TTS 互斥、Windows 占用检查、调度器租约及参考音频验收门槛。取消只能针对同一尝试，进程退出前不释放 GPU；失败不跨引擎重试。
3. result.mp4 先 ffprobe 查视频流、尺寸、24 fps、帧数和时长，必要时完整解码；不能用音轨时长代替视频。可用 `ffprobe -v error -select_streams v:0 -count_frames -show_entries stream=width,height,avg_frame_rate,nb_read_frames,duration -of json result.mp4`。通过后原子交付，再报 succeeded；残片、单张预览图、旧任务输出不可交付。
4. 验收顺序：无音频横屏 → 竖屏、低分辨率 → 带两次停顿的口播及纯节奏 → 14 秒 345 帧 → 重复提交/查单、排队和采样中取消、故障恢复、TTS 换占。对同源图、seed、已转换提示词记录 GPU 型号、峰值显存、各阶段耗时、文字数字和嘴型。先隔离验收，再经授权单节点灰度。失败时停止该节点新单，排空或核清在途任务，恢复旧镜像、路由和配置；不要将已经接单的任务直接改派。
5. 回传：Linux 构建号、驱动/CUDA、模型校验结果、上述用例与耗时、异常和回退结果。Windows 本地只验证了配方与样片；脚本离线比对 9 种尺寸 × 5 种时长 × 3 种音频策略，另有 6 个异常输入拒绝测试。未验证 Linux 运行、吞吐、集群计费与调度。生产切换由何允决定并另行确认。
