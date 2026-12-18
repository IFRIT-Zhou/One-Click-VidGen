# H3 节点交接：Tela 832 二采 + 高清参考图

这是新执行器的唯一预设，不是用户可选档位。只在已验收的节点接管新任务。
不修改云端价格、配额、调度、客户端分辨率或用户自己的工作流。已有作业仍按原 prompt_id 查询。

## 参数

- Tela 0.5.20、H3 ref2va INT8 ConvRot、Pika Flex 6 步、LCM、Spark 0.20 / 0.12。
- 1664×936：参考图等比适配后补边至 1664×960，832×480 四步，潜空间放大两倍，
  全分辨率两步，最后裁掉上下各 12 像素。竖屏交换宽高。按原请求交付较小规格，
  不为小规格强制跑大画布。帧数使用队列给出的 17n+5，不在节点重复截短。
- 有参考音频时以第二个独立 --ref 传入本任务 WAV；缺失即失败，不降级。
  原项目配音仍由客户端导出流程保留。失败、取消不自动换方案重投。

## 仅在隔离节点先验收

1. 保留当前镜像、适配器和 profiles-linux.json。先在隔离环境确认 Linux Tela 二进制、
   驱动/CUDA、模型授权与显存余量。Windows 4090 测试不能替代此验收，旧高速模型缓存也不够。
   容器内须有 ffmpeg（含 libx264）、ffprobe、可执行的 /opt/ocv-h3/tela/bin/tela，
   且可写 /opt/ocv-h3/output/jobs 和 /opt/ocv-h3/tela/models。按已测配置准备：

   - /models/diffusion_models/minimaxH3/minimax_h3_ref2va_pruned_int8_convrot.safetensors
   - /models/text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors
   - /models/loras/pika_h3_flex_ref2va_comfy_bf16.safetensors
   - /models/latent_upscale_models/minimax_h3_latent_upscaler_3d_bf16.safetensors
   - /models/vae/minimax_h3_video_vae_fp16.safetensors
   - /models/vae/minimax_h3_audio_vae_fp32.safetensors
   - /opt/ocv-h3/tela/models/vae/minimax_h3_video_vae_int8_convrot.safetensors

2. 将同版 node3_agent.py 放入节点根目录，ocv_tela832.py 放入
   /opt/ocv-h3/ComfyUI/custom_nodes/。ComfyUI 仅负责排队、取消和历史记录；
   确认引擎启动后 /object_info/OcvTela832 能返回此节点。不要混用未排空的旧工作流。
3. 仅在隔离副本设置 /opt/ocv-h3/tela832-verified 标记以测试新路径。验证横竖屏、低分辨率、
   14 秒、真人声参考停顿、取消后无残留进程、重复查询不新建任务、节点 149 输出及媒体校验。
   对比线上旧引擎的实际吞吐、峰值显存和失败率，勿用本机单采对照推算集群收益。
4. 正式切换须另行批准、排空队列、安装并确认组件可用，最后再给通过验收的节点设置标记。
   未设置时仍走原工作流。回退时先停止接新单并排空，再撤标记，恢复原组件后再开放。
   不要在未验收的节点设置标记；一旦启用不会因程序或权重缺失而重新发单。
