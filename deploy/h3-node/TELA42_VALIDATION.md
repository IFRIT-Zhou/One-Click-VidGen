# Linux Tela 4+2｜部署、隔离验收与回退

本目录的 node3_agent.py 已接入双引擎路由。新协议 ocv-h3/1 固定使用 Tela 4+2，旧协议不带 reference_audio_lipsync，继续走原引擎。没有自动安装、注册或启用动作，与旧 tela832 无关。线上代码可能比仓库镜像新，必须核对基线并按差异合入，不能整份覆盖运行中的节点或 API。

## 离线测试

在 Linux 仓库副本的 deploy/h3-node 下运行（Python 3.10+、/usr/bin/ffmpeg 和 ffprobe，FFmpeg 需支持 -fps_mode），无需账号、联网、模型或 GPU：

```sh
CUDA_VISIBLE_DEVICES=-1 python3 -I -B -m unittest discover -s . -p 'test_tela42_*.py' -v
```

- Attempts 使用同一个本地私有目录记录 job_id、attempt_token、输入摘要、终态和已校验的结果元数据。用 fingerprint 绑定规范 spec、原始图片和未补尾的音频。不同尝试或不同输入报冲突。重复执行不重新生成；未知任务返回 unknown，不代表可以重投。原始输入、命令和文件路径不写入状态记录。
- run 仅供受控的执行进程使用，不可在短 RPC 持锁期间同步等待。先拿调度授权，确认音频归属、GPU 互斥、TTS 已排空、Windows 无竞争、旧队列无遗留，再启动。有任务在运行时，poll(cancel=True) 只请求取消，执行进程 run_step 检查请求后终止自己的进程组并等待回收，不按历史 PID 杀进程。仅支持不会脱离进程组或关闭继承锁的前台工具。控制进程消失时，只要子进程持锁就仍然占用；锁释放且没有持久化终态时保守失败，不按磁盘残片自动认定成功。
- reserve_gpu 只互斥使用同一状态目录的参与者。生产端还必须让 H3、TTS 切换、节点启停和恢复共同遵守，不能替代调度器的跨节点租约。已有 ComfyUI 任务应按原记录路由。丢失回执的旧任务不能换引擎补投。
- 使用 [规划器](../../docs/cluster/Tela42_20261215/tela42_plan.py) 由节点生成 argv 和环境，不接受客户端自带命令或路径。新单显式布尔 reference_audio_lipsync，旧单缺失保持旧路径。原声口型才补静音，rhythm 不补。见 [独立协议](../../docs/cluster/StandaloneH3/README.md)。
- 执行结束后，先在私有任务目录完成裁边，validate_result 检测 ≤250 MiB、原目标尺寸、24 fps、完整 17n+5 帧、起点、流结构和解码，返回实测摘要。验收通过后才交付，下载前还需核验归属、路径及文件摘要，已失效的结果只报错，不重新渲染。原声由客户端裁帧后封装。

## 部署前检查（须单独批准）

1. 先冻结新请求，检查 H3、TTS、取消中和待恢复订单，全部排空再备份。核对代码和依赖、账务与调度状态。未排空或基线变化时停止，不动生产。无需更改数据库表或向客户端分发模型。
2. 节点 /opt/ocv-h3 由 root 管理，node3_agent.py、tela42_router.py、tela42_node.py、tela42_attempt.py、tela42_result.py 与上文链接的 tela42_plan.py 同级。代码及父目录不可由渲染用户写入，使用原受限命令和调度租约。先在独立目录准备完整的 tela42/runtime（Linux 版）、tela42/models（按规划器目录，复核七份权重哈希）和 tela42/state（仅 rayworker 可读写，0700，持久化）。运行时、模型只读，路径可遍历；日志目录不可重置。完整验收后再就位，勿在安装过程中放启用标记。
3. 控制端更新 app/cloud_video_api.py、app/cloud_video_worker.py、新增 app/h3_tela_protocol.py。API 与加载队列的 GPU 调度服务需在维护窗口加载新代码；不得同时运行两份调度器。先保持新入口关闭，核对旧任务、语音服务和节点健康。原 CLOUD_VIDEO_ENABLED、账号权限及 CLOUD_VIDEO_AUDIO_ENABLED 仍生效，不为灰度扩大原权限。
4. 灰度时才创建 root 管理的普通文件 /opt/ocv-h3/tela42-enabled。检查 heartbeat.json（30 秒内）、node-health.json（45 秒内）和调度目标状态。API 仅对 CLOUD_VIDEO_TELA42_USER_IDS 中的试用账号启用 CLOUD_VIDEO_TELA42_ENABLED=1，CLOUD_VIDEO_TELA42_ALL_USERS 保持 0。CLOUD_VIDEO_TELA42_MODES、CLOUD_VIDEO_TELA42_RESOLUTIONS 用逗号分隔，缺省仅 image 和 1280x720；逐步开放已验收的规格。音频模式 rhythm 与 lip 不互相代替。灰度通过后按需设 CLOUD_VIDEO_TELA42_ALL_USERS=1，仍需满足原有账号和节点条件。只有能力查询携带 tela_protocol=ocv-h3/1 的新版客户端才接收新规格。独立客户端可用 OCV_T_CLOUD_H3_ENABLED=0 禁用新单，普通项目不使用此开关。
5. 先只读对比试用/非试用账号能力，确认旧请求和新协议可区分。询价会上传素材，真实发单会涉及计费，均应另获授权。检查回执的引擎、任务号、金额、帧数、摘要、原声、取消和恢复；只在原单上处理不明状态。
6. 回撤先关新单入口，不动旧授权。留存新代码、节点标记、状态目录和结果，待所有已提交的原单完成/取消并可取回，再通过调度器退出原生阶段、撤标记、恢复旧服务。不得在任务运行中撤引擎、删除记录或用数据库回档冲销真实流水。需继续提供新单历史查询/下载时保留兼容读路径。

## 每次部署的验收范围

本次管理员短片已验收三种视频模式、询价、结算、取回和撤回试用入口。不能据此保证长片、并发、渲染中取消或重启恢复。自建时须在自己的节点上确认 GPU 和 TTS 互斥、账号权限、计费及恢复，再按验证范围开放。服务端未就绪时保持 CLOUD_VIDEO_TELA42_ENABLED 关闭。
