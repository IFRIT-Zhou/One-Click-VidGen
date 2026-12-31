"""Reviewed production allowlist; never an arbitrary HTTP or shell proxy."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Operation:
    name: str
    method: str
    path: str
    access: str
    description: str
    transfer: str = ''


OPERATIONS = []


def group(prefix, base, rows):
    for row in rows.strip().splitlines():
        name, method, suffix, access, description, *transfer = row.split('|')
        OPERATIONS.append(Operation('ocv_' + prefix + name, method, base + suffix,
                                    access, description, *transfer))


group('', '/api', '''
runtime|GET|/runtime-state|read|读取 OCV 当前运行状态。
agent_setup|GET|/agent/setup|read|连接后只读核对首次使用情况、偏好及服务摘要。仅在 first_run 且用户要装机引导或准备整片时一次简问，允许跳过。仅查连接或单项取材不打扰。偏好不等于实际配置、登录或授权。
agent_setup_save|PUT|/agent/setup|edit|仅记录用户明确选择或跳过的初始偏好：body.status=completed/skipped，language、video、assets 见实时参数。不改实际服务、监督开关、目录权限或预算，不代登录。
agent_service_nodes|GET|/agent/service-nodes|read|查看不含密钥的语言和视频节点，query.kind 可选 language 或 video。只读，不做试调用。
agent_service_node_save|PUT|/agent/service-nodes|edit|经用户确认后预填公开节点。body.kind 为 language 或 video，编辑时带 id；核对 name、base_url、model、协议和路径，详查 Schema。不可传密钥、口令或带凭据的地址，不擅自改址沿用旧密钥。用户在工作台「接口与服务」自行填 Key。
agent_service_node_activate|POST|/agent/service-nodes/{identity}/activate|edit|切换已保存的语言或视频节点。先查 ocv_agent_service_nodes，向用户核对目标、影响并获明确确认。path.identity 为返回的 16 位十六进制节点编号。切换不代表允许外发或生成。
agent_assets|GET|/agent/tools/video/assets/list|read|续作不需要项目，按当前用户查设计音色、单项配音、图片工作室和独立视频。query.ids 以逗号分隔任务编号（最多 50，按传入顺序），或按 kind=voice_design/tts/image/video/all、offset、limit（默认 20，最多 50）翻页。include_text=true 可取输入短摘要。完成后 result 有本地文件、尺寸或时长、受控 uri 和 http_download。视频另查队位与 recommended_trim（秒）。长回执按 summary.next_page 调 ocv_result。missing_ids 不等于未提交，不自动重投。
agent_toolbox|GET|/agent/toolbox|read|本机可用的制作工具：FFmpeg/ffprobe 路径、OCV 自带 Python 及已装库（numpy、OpenCV、Pillow 等）、Node 与 Remotion、中文字体、显卡，以及 OCV 锚定动效渲染器的命令行用法。外部剪辑或叠加精确动画时用，非执行接口。
agent_music_analyze|POST|/agent/tools/music/analyze|read|背景音乐卡点：body.audio_id 用本人的 ocv_upload 回执 asset.id 或 ocv_uploads 中音频的 id。可选 start_s、duration_s（默认 60、最多 300 秒）、fps。返回选段内全部重音候选 events（相对秒数 time_s、从 0 起的 frame、相对强度 strength、频段 band）、能量曲线和可为空的 tempo。可选 target_s（0.25–600 秒）另给选段回接或跳剪建议 edit_suggestions，仅供试听；保留曲尾须选段覆盖到文件末尾（reaches_file_end=true）。长结果按 result_id 用 ocv_result 取 /edit_suggestions 或分页取 /events 和 /energy_dbfs。仅本地分析，不建项目、不计费、不改变配音和剪辑。
agent_seam_check|POST|/agent/tools/seams/check|read|切点自检。body 传本人 video_id（ocv_uploads 的视频 id）和 cuts_s（视频内切点秒数，升序 1–8 个）；或传 project_id 检查动态项目已导出的正文，不含片头片尾，省略 cuts_s 自动取前 8 个。transition_s 可选 0–5 秒，0 为硬切。只读，返回文字测量和局部疑点，不判断内容。sheet=true 时另存拼图供核对。查看 edge_bands 定位连续黑边，局部提示不自动裁切。
agent_seam_sheet|GET|/agent/tools/seams/sheets/{name}|read|下载带时间戳的接缝拼图（path.name 取 ocv_agent_seam_check 返回的 sheet）。不能直接播放视频时也可用下载回执的 asset.asset_id 调 ocv_preview_asset 看图。硬切中间一格是辅助叠图，不是视频帧。|download
video_projects|GET|/agent/video-projects|read|轻量分页列出动态视频项目（新的在前）：id、名称、状态、revision、比例、镜头数、动态镜头数、时长、是否已导出；query.search 按名称或 ID 搜索，query.offset/limit（≤100）翻页。找项目优先用它，不要用 ocv_video_list（会返回全部项目的完整数据）。
agent_budget|GET|/agent/budget|read|读取用户设定的 AI 预算：每天上限与累计上限（出图张数（总）、其中 Vibe 动效出图张数、付费动态视频镜头数、规划/改写任务数、整期制作期数），已用与剩余；null 表示不限。对 AI 通过 MCP 做的所有生成生效，不分项目。预算只能由用户在 OCV「AI 助手 → AI 预算」修改，超出时提交会被拒绝。
agent_tts_voices|GET|/agent/tools/voices|read|独立配音、补旁白前查音色与引擎要求。IndexTTS-2.5/Drama 3 看 component_ready 核对本机组件（缺字段或 null 表示未知；本机不计费；Drama 3 参考音原话可填，缺省本机听写）。本人上传音色共用 engines.indextts25.uploaded_page，按最近上传优先，query.offset/limit 翻页（默认和上限均 50）。ocv_upload 回执的 result.data.asset.id 可传 query.upload_id 精确核对，也可直接写成 tts_voice_id="upload:<id>"，勿按同名文件猜测。Qwen 个人 API 基础音色按字符、3.1 Flash 按输入输出 Token 计费，集群按号池积分计费（每开始的 200 字计一档，单价以服务端报价及结算为准，单次最多 20 块；音色另用 ocv_cloud_voices）。
agent_tts_create|POST|/agent/tools/tts|generate|单项配音：不建项目，给一段文字和音色，后台合成整段 WAV，并返回实际时长和逐句起止时间，方便放进你自己的时间线。qwen、cluster 计入 AI 预算的付费配音，本机引擎不计费。分段在受理前算好，超出限制（如集群超过 20 个合成块）直接拒绝、不收费。本地可按非空行传 paragraph_ids，split_clauses=true 可额外在逗号等处切块（影响连贯性）。用 ocv_agent_tts_status 取结果。 审核 OK 的本人设计音色：qwen_voice=designed:vd_…（Qwen 3.1 按 Token）；或 tts_voice_id=designed:vd_…（Drama 3，须获授权并确认条款，另传 designed_reference_confirmed=true，无需上传或填写原话）。
agent_voice_design_options|GET|/agent/tools/voice-design/options|read|按文字创造新音色前先查百炼配置、模型、限制、费用、外发范围与示例。不发试单；控制某一句语气用独立配音。
agent_voice_design_create|POST|/agent/tools/voice-design|generate|文字设计音色（免费，占一个百炼名额）。一次确认创建一个候选，body.name 本地显示名、voice_prompt 声音描述、preview_text 试音词。只外发描述、试音词和必要参数；保存返回的原始 WAV，不另合成、不改变默认设置。结果不明只查原任务。
agent_voice_design_list|GET|/agent/tools/voice-design/list|read|分页查询本人已保存的设计音色，按 voice_ref 选择而非同名匹配；只读本机。
agent_voice_design_status|GET|/agent/tools/voice-design/{task_id}|read|按 vd_ 任务号取设计结果、试听与复用参数。query.refresh=true 仅向原账号核对原音色审核结果，不创建；review_status=OK 且 qwen_available 才能用于 Qwen 配音。
agent_voice_design_audio|GET|/agent/tools/voice-design/{task_id}/audio|read|取回已有的原始试音 WAV；缺失时不会自动补配。|download
agent_voice_design_rename|POST|/agent/tools/voice-design/{task_id}/rename|edit|只改本人候选的本地显示名 body.name，不改变引用、声线或原有任务。
agent_tts_status|GET|/agent/tools/tts/{task_id}|read|本机配音看 phase、queue_position、gpu_task_id、resource、done_chunks/total_chunks、last_chunk_at。逐句带原文 char_start/char_end（0 起，右端不含）、chunks 时间、可选 paragraph_id。单项配音进度与结果：status（queued/running/completed/failed/cancelled/stopped/unknown/interrupted）、result{duration, file（OCV 所在电脑的路径）, bytes, sentences[{index,text,start,end}]}、error、resume_available、resume_kind。集群任务创建时绑定账号和服务地址，stopped 不代表云端已取消或未计费。
agent_tts_audio|GET|/agent/tools/tts/{task_id}/audio|read|下载单项配音的整段 WAV 到 MCP 缓存；不在同一台电脑时用回执里的 http_download（同一 Bearer 令牌）取回完整文件。|download
agent_tts_audition|POST|/agent/tools/tts/audition|read|本机短句对比试听：body.task_id 为原版，index 从1起，candidates 为从该版直接补录这句原话的1–2个不同任务号。先原版再依序播候选，间隔0.75秒；可带上下文 context_s 和本人配乐 music_id、music_start_s。每版最多24秒。只返回试听 WAV，不合成、不外发、不换定稿。|download
agent_tts_cancel|POST|/agent/tools/tts/{task_id}/cancel|edit|停止自己的单项配音：本机合成连同模型进程一起停止；集群会请求取消远端任务；Qwen 在当前一段完成后停止。
agent_tts_resume|POST|/agent/tools/tts/{task_id}/resume|generate|继续单项配音，先查状态。新版本已完成的本地配音可用 body.retake_sentences=[{"index":2}] 单句补录（从1起，可带替换 text），另存为新任务并回传时差，不与付费重试混用。集群需使用原账号和原服务地址：query 只查询原单；lookup 普通继续只查找原单，查不到不代表未扣费。仅 first_submit（未发出或明确拒单）或 lookup 查找后 cluster_lookup 非空时，可征得用户同意后传 body.start_generation=true，用原请求号投递，可能首次计费。continue 表示本机重做或 Qwen 跳过已完成段落；Qwen 结果不明时仅经用户同意才可传 body.resend_unknown=true 重做，可能重复计费。
agent_video_options|GET|/agent/tools/video/options|read|不建项目让画中人物表演或用原声讲话，先查渠道。无独显或无个人视频 Key 先看 cloud_h3 的实时模式、规格、许可、计费与外发范围；缺字段或不可用就停止说明，不改渠道。本地 Tela 和集群 H3 都要检查 h3_access，需确认时由用户在 AI 助手 → MiniMax H3 使用条件办理。另查 api（个人视频 API）与 comfyui.presets（本地 Tela / 外部工作流）的 profile_id、where、takes_image 和 supports_lipsync。tela_queue 是本机队列，available_slots 不是显卡并发数。
agent_video_create|POST|/agent/tools/video|generate|单项图生视频 / 原声对口型。顶层 local_path 传参考图（不保证锁定首帧），audio_path 传已授权音频；可用本人 ocv://assets/ 或 ocv://imports/ 引用。form 填 backend、prompt、duration。先查 ocv_agent_video_options。集群 H3 仅能力就绪时用 cloud_h3，显式 mode=image 普通不传音频 / rhythm 仅节奏 / lip 原声口型，后两者必须给音频；上传会外发。积分上限不可靠时先明确授权 quote_only=true，只传素材取报价；发单需另行确认 ocv_agent_video_cloud_confirm。个人视频 API 用 api。付费生成计 AI 预算 1 镜。本地 Tela 用 comfyui + profile_id=ocv-h3-tela-42 或 ocv-h3-tela-63，不计费；外接 ComfyUI 可能外发另收费。H3 普通和口播都需六段式提示词，见 ocv_guide 的 assets；不自动调用语言模型。口型传终稿音频，省略 duration。查 ocv_agent_video_status 取结果。|upload
agent_video_cloud_confirm|POST|/agent/tools/video/{task_id}/cloud-confirm|generate|仅用于 cloud_h3 明确上传取报价后的原任务。核对账号、素材、模式、尺寸、帧数、时长、种子、报价积分与有效期，另行授权后发单，计入付费动态视频预算 1 镜。不是查单或恢复。
agent_video_status|GET|/agent/tools/video/{task_id}|read|单项图生视频的进度与结果：status（queued/awaiting_confirmation/running/completed/failed/stopped/cancelled/unknown/interrupted）、error、resume_available。Tela 看 phase、queue_position（等待从 1 起，执行中为 0）、queue_ahead、elapsed_seconds；heartbeat_at 是存活时间，last_progress_at 是最近实际进展，均为 Unix 秒。不要凭等待时间强停、重投。result 有 file、uri、width、height、duration（成片实长）、requested_duration、fps、frame_count、recommended_trim（建议取用 start 到 end 秒）、bytes、has_audio；对口型另有 lipsync、voice_duration、audio_source=original。 集群看 mode、phase、quote 正式报价和 billing 结算；预留不是实扣，未知不是零。
agent_video_file|GET|/agent/tools/video/{task_id}/file|read|下载单项图生视频的 MP4 到 MCP 缓存；不在同一台电脑时用回执里的 http_download（同一 Bearer 令牌）取回完整文件。|download
agent_video_cancel|POST|/agent/tools/video/{task_id}/cancel|edit|停止单项图生视频。本机任务只移除或中断它自己，不影响其他任务；个人 API 已受理的远端任务不会撤销，仍可能计费。 集群只请求取消原单，待远端确认；另查结算。
agent_video_resume|POST|/agent/tools/video/{task_id}/resume|generate|继续一条中断/停止/状态不明的单项图生视频。集群 H3 的 cloud_recover 只找回原单、下载或重封，不允许 start_generation，不新增预算。个人视频 API 的 resume_kind=query：只查询并取回服务商已受理的原任务，不重新提交。resume_kind=first_submit：这条首次提交前就停了，继续就是第一次付费生成，取得用户同意后 body.start_generation=true（创建时已计入预算，不再重复计）。
agent_video_batch_confirm|POST|/agent/tools/video/batch/confirm|generate|独立集群 H3 批量发单。仅限已授权上传询价、报价有效且尚未派发的原任务。body.shots 每项给 task_id，可选 after 指定先完成的镜头；body.max_points 给总积分上限。逐镜核对素材、规格、顺序、依赖、积分及最早过期时间，得到整批付费同意才提交。计入 AI 预算相应付费镜数。派发期限以最早报价到期与确认计划准备后 10 分钟中较早者为准；过期后未发镜头须重新询价和确认。回执丢失用原 batch_id 查状态，禁止重建。
agent_video_batch_status|GET|/agent/tools/video/batch/{batch_id}|read|只查原批次进度、逐镜状态和费用。按 task_ids 用 ocv_agent_assets 批量取回素材；预留不是实扣，未知不是零。
agent_video_batch_resume|POST|/agent/tools/video/batch/{batch_id}/resume|generate|继续原集群 H3 批次，可派发已批准、仍有效且尚未提交的付费镜头，不重复计入 AI 预算。过期仅查；只查进度请用 ocv_agent_video_batch_status。
agent_video_batch_cancel|POST|/agent/tools/video/batch/{batch_id}/cancel|edit|停止原批次后续派发，已提交的镜头仍可能计费；逐镜查状态和结算。
agent_preferences|GET|/agent/preferences|read|开始制作前先读：confirm_mode（each_step 每个关键节点停下确认【默认】/ before_cost 只在收费生成前确认 / autopilot 在 AI 预算内一键直出）、note（其他习惯）。set_by_user=false 按默认 each_step。整片另看 production_supervision（默认开启，只有用户在工作台可改），开启时按 creation 指引先展示画面分工。
agent_preferences_save|PUT|/agent/preferences|edit|仅保存用户明确表达的工作方式（confirm_mode、note）。不要替用户选择或为了省事改成 autopilot。不能改整片监督开关或 AI 预算。
agent_supervision|GET|/agent/supervision|read|整片制作（含外剪）强烈建议开启监督，查开关 enabled 和已有记录 reports。仅用户能在工作台改开关，已关闭就跳过。单项取材、局部返修不要求登记。
agent_supervision_review|POST|/agent/supervision/reviews|edit|仅监督开启的整片制作：默认 more_video，普通场景优先 OCV 动态视频，原理与精确数据用 Vibe。首次批量生成前 plan 登记全稿和镜表并向用户展示分工；progress 核对变更，delivery 按真实剪辑对账。后续传原 id、最新 revision 和完整镜表。查 creation、protocol；本地记录不收费，不授权生成；缺实绩报未核验。
agent_activity|GET|/agent/activity|read|读取 AI 通过 MCP 做过的修改与生成记录，query.project 可按项目筛选。提交不代表完成，预算用量不是账单。交片分工用 ocv_agent_production_receipts。
agent_production_receipts|GET|/agent/production-receipts|read|查看「AI 助手 → AI 制作回执」。reports 是最近 5 份分工，recent 是最近 50 项制作记录，可能来自不同作品。只认 items 中 completed 的 OCV 成果；external 只是 AI 自述。无记录不能推断来源、不能重投。
agent_production_receipt_save|POST|/agent/production-receipts|edit|交片时在本机记录本次分工。body.plan_ids 填本次制作计划号，task_ids 可填复用的独立素材任务号，合计最多 50 个；external 只填自己在 OCV 外完成的环节，不填用户素材。返回回执 id，OCV 自行核对结果；不生成、不收费。
creation_options|GET|/settings|read|读取可用本地音色、情绪与创作模式；仅返回公开制作选项。
presets|GET|/parameter-presets|read|读取参数预设。
preset_get|GET|/parameter-presets/{name}|read|读取指定参数预设。
preset_save|PUT|/parameter-presets|edit|保存参数预设。
preset_delete|DELETE|/parameter-presets/{name}|delete|删除指定参数预设。
image_profiles|GET|/image-profiles|read|读取已配置的图片模型，密钥不输出。
video_model|GET|/video-model|read|读取视频 API 模型能力和参数，不输出密钥。
vibe_model|GET|/vibe-model|read|只读查看 Vibe 专用 API 模型、就绪状态与实际生成策略；模板和代码动效图像预算为0，原图分层背景预算以vibe_cloud_create的实时契约和单次授权为准，旧默认预算不自动启用。不输出密钥、不调用模型；配置请在 OCV 设置中修改。
comfyui_profiles|GET|/comfyui|read|读取可用 Tela 档位、外部 ComfyUI 工作流及连接概要，不启动或停止引擎。
language_presets|GET|/language-presets|read|读取语言模型预设，不输出密钥。
agent_presets|GET|/agent-prompt-presets|read|读取 Agent 提示词预设。
agent_preset_get|GET|/agent-prompt-presets/{name}|read|读取指定 Agent 提示词预设。
agent_preset_save|PUT|/agent-prompt-presets|edit|保存 Agent 提示词预设。
director_profiles|GET|/director-profiles|read|读取导演和内容风格预设。
subtitle_fonts|GET|/subtitle-fonts|read|读取可用字幕字体。
upload|POST|/editor/uploads|edit|上传用户授权文件，返回 asset.id；只允许配置的上传范围。|upload
uploads|GET|/editor/uploads|read|读取已上传素材。
uploaded_file|GET|/editor/uploads/{filename}|read|下载当前用户已上传的素材用于检查。|download
reference_analyze|POST|/editor/reference-analysis/{filename}|generate|调用视觉语言模型分析已上传参考图用途，可能收费。
cloud_voices|GET|/cloud/voices|read|读取集群可用音色。
cloud_voice|GET|/cloud/voices/{voice_id}|read|读取指定集群音色状态。
cloud_voice_audio|GET|/cloud/voices/{voice_id}/audio|read|下载音色参考音频。|download
cloud_voice_create|POST|/cloud/voices|generate|上传用户有权使用的参考音色，可能收费。|upload
cloud_capabilities|GET|/video-studio/cloud/capabilities|read|读取集群视频能力与限制。
cloud_quote|POST|/cloud/quote|read|查询集群报价，不提交生成。
cloud_jobs|GET|/cloud/jobs|read|读取当前用户云端任务。
cloud_job|GET|/cloud/jobs/{cloud_job_id}|read|查询云端任务进度。
cloud_cancel|POST|/cloud/jobs/{cloud_job_id}/cancel|edit|请求取消云端任务；以返回状态为准，不保证上游立即停止。
''')

group('job_', '/api/jobs', '''
preflight|POST|/preflight|read|检查新任务参数和依赖，不开始生成。
create|POST||generate|创建并启动图文或动态任务，可能收费；推荐 step_mode=true 分阶段审核。
list|GET||read|列出当前用户图文和配音任务。
get|GET|/{job_id}|read|读取任务阶段、参数、错误与成果。
cancel|POST|/{job_id}/cancel|edit|请求停止任务；回执不代表上游已停止。
delete|DELETE|/{job_id}|delete|删除指定任务，需明确确认。
resume|POST|/{job_id}/resume|generate|恢复指定任务，可能继续付费生成。默认不传 confirm_legacy_image_cost。遇到旧版号池原单警告（428），须先核实原单，用户明确同意可能重复扣积分后才能传 query.confirm_legacy_image_cost=true。
advance|POST|/{job_id}/step-workflow/advance|generate|确认并推进图文/动态阶段；先审核当前成果，可能生成素材。
subtitles|GET|/{job_id}/step-workflow/subtitles|read|读取最终字幕和时间轴。
subtitles_save|POST|/{job_id}/step-workflow/subtitles|edit|保存阶段字幕，沿用原生同步逻辑。
retry_tts|POST|/{job_id}/retry-tts|generate|重试配音阶段，可能收费。
logs|GET|/{job_id}/logs|read|读取日志，核对实际模型渠道、进度与错误。
assets|GET|/{job_id}/assets|read|读取任务素材清单。
artifact|GET|/{job_id}/artifacts/{filename}|read|下载指定成片、字幕等成果到 MCP 缓存。|download
subtitle_video|GET|/{job_id}/subtitle-rendered-video|read|下载字幕成片。|download
subtitle_render|POST|/{job_id}/subtitle-render|generate|按字幕样式与 BGM 渲染字幕视频。
''')

group('tts_', '/api/jobs/{job_id}/tts-editor', '''
get|GET||read|读取逐句配音、显示字幕、朗读文本和编辑版本；两种文本不能混用。
status|GET|/status|read|查询配音编辑和重配进度。
cancel|POST|/cancel|edit|仅停止指定 task_id 的配音编辑，保留正式配音；不停止整期制作。取消请求不等于上游已停止，请继续查状态。
audio|GET|/audio/{index}|read|下载指定句最新音频用于试听。|download
pending_audio|GET|/pending-audio/{index}|read|试听保留但尚未采用的新配音。|download
adopt_estimated|POST|/adopt-estimated|edit|采用保留音频及估算对齐；先说明对齐风险。
regenerate|POST|/regenerate|generate|重配选中句；tts_text_overrides 修正朗读，字幕只按显式 subtitle_text_overrides 修改。
pause|POST|/pause|edit|保存句末额外停顿。
rebuild|POST|/rebuild-audio|edit|复用已有配音重新合成，不调用 TTS；仅同步明确指定的字幕修改。
subtitle_only|POST|/subtitle-only|edit|仅保存显示字幕，保留朗读、音频及其时长。
undo|POST|/undo|edit|撤销配音编辑，按原生规则恢复时间轴。
token_count|POST|/token-count|read|检查朗读文本 token 数，不生成。
suggest_boundaries|POST|/suggest-boundaries|generate|调用断句模型给出建议，不直接重配；可能收费。
resegment|POST|/resegment|generate|调整或新增交界并局部重配；sync_text=true，文字修改同步字幕、文案和时间轴。
''')

group('job_', '/api/jobs/{job_id}/step-workflow', '''
subtitles_preview|POST|/subtitles/preview|read|仅文字校对预检：提交 updates 查看差异，可提供定稿 reference_text 和领域 terms；不修改时间、音频或调用模型。
''')

group('visual_', '/api/jobs/{job_id}/visual-editor', '''
get|GET||read|读取图文画面、字幕分组和编辑状态。
status|GET|/status|read|查询图文重绘和渲染状态。
redraw|POST|/{macro_id}/redraw|generate|按提示词与参考图重绘单张画面，可能收费。
replace|POST|/{macro_id}/upload|edit|用授权本地图片替换画面。|upload
undo|POST|/{macro_id}/undo|edit|恢复上一版画面。
reset_prompt|POST|/{macro_id}/reset-prompt|edit|恢复初始提示词。
commit|POST|/{macro_id}/commit-baseline|edit|保存该画面和提示词为确认版本。
commit_all|POST|/commit-all-baselines|edit|确认全部图文画面。
timing|POST|/{macro_id}/timing|edit|按字幕单位扩展或收缩画面范围。
timing_reset|POST|/timing/reset|edit|恢复画面时序。
timing_commit|POST|/timing/commit|edit|确认当前画面时序。
timing_history|POST|/timing/history|edit|恢复指定时序历史。
remove|POST|/{macro_id}/timing/remove|delete|移除画面并按原生规则合并字幕归属。
insert|POST|/timing/insert|edit|在字幕交界插入画面。
subtitles|POST|/subtitles|edit|保存图文字幕修改。
subtitle_split|POST|/subtitles/split|edit|按有效时间边界拆分字幕。
subtitle_history|POST|/subtitles/history|edit|恢复字幕历史。
boundary_preview|POST|/subtitles/boundary-preview|read|获取字幕交界试听信息，不修改时间轴。
boundary|POST|/subtitles/boundary|edit|调整字幕时间交界。
subtitle_hide|POST|/subtitles/hide|edit|隐藏或合并字幕显示，保留音频。
subtitle_restore|POST|/subtitles/restore-hidden|edit|恢复隐藏字幕。
audio|GET|/audio|read|下载最新完整配音。|download
render|POST|/render|generate|按现有图片、最终配音、字幕和 BGM 渲染图文成片，不重绘图片。
cancel|POST|/cancel|edit|请求停止图文重新渲染。
''')
group('visual_', '/api', '''
projects|GET|/visual-editor/projects|read|列出可编辑图文项目。
image|GET|/jobs/{job_id}/visual-images/{filename}|read|读取图文画面用于审核。|download
scene_assets|GET|/jobs/{job_id}/scene-assets|read|读取图文场景参考资产。
scene_image|GET|/jobs/{job_id}/scene-reference/{macro_id}|read|读取图文画面的场景参考图。|download
reference_image|GET|/jobs/{job_id}/reference-material/{macro_id}/{index}|read|读取图文画面绑定的单张参考素材。|download
bgm|GET|/jobs/{job_id}/visual-bgm/{filename}|read|下载当前图文任务的背景音乐用于试听。|download
''')

group('video_', '/api/video-studio', '''
list|GET||read|列出动态项目的完整数据（可能非常大）；只需要找项目时改用 ocv_video_projects。
create|POST||edit|从字幕创建动态草案，不自动生成。
sources|GET|/sources|read|列出可导入的配音来源。
from_project|POST|/from-project|edit|从既有配音任务创建动态项目。
by_audio|GET|/by-audio-task/{job_id}|read|按配音任务查询动态项目。
get|GET|/{identity}|read|读取动态项目、镜头、最终字幕、任务状态和 revision。
wait|GET|/{identity}/wait|read|等待本项目发生变化再返回（最多 55 秒，query.timeout 默认 45），只返回变化的镜头、项目状态与新日志；首次不带 since 立即返回当前状态和 cursor，之后把 cursor 作为 query.since 传回。query.ids 逗号分隔只盯指定镜头。等待出图、视频、导出时用它代替反复轮询；timed_out=true 表示期间没有变化，可直接再次调用。
shot_status|GET|/{identity}/shot-status|read|轻量读取各镜状态（几 KB）：类型、出图/视频状态、排队、采用方式、需复核标记、简短错误与本项目渠道；ids 逗号分隔只查指定镜头，since_revision 与当前 revision 相同时只返回 unchanged=true。轮询进度、确认影响范围优先用它，不必读取整个项目。
edit|PUT|/{identity}|edit|保存完整镜头方案；局部修改优先使用 bridge_patch_apply。
settings|POST|/{identity}/settings|edit|保存本项目设置，不改全局默认。
image_route|POST|/{identity}/image-route|edit|切换本项目图片渠道，之后重试使用新渠道。
language_route|POST|/{identity}/language-route|edit|切换本项目规划语言模型渠道。
sync_audio|POST|/{identity}/sync-audio|edit|同步最终配音字幕时间轴；保留素材并标记受影响镜头。
confirm_audio_timing|POST|/{identity}/shots/{shot_id}/confirm-audio-timing|edit|审核后确认受配音变更影响的画面。
audio|GET|/{identity}/audio|read|下载当前项目完整配音。|download
structure|POST|/{identity}/structure|edit|沿字幕边界拆合、插入或调整分镜。
auto_split|POST|/{identity}/shots/{shot_id}/auto-split|generate|用 Agent 1C 自动拆分，可包含相邻镜头；不出图/视频，可能调用付费语言模型。
structure_undo|POST|/{identity}/structure/undo|edit|恢复拆分前结构与保留素材。
design_confirm|POST|/{identity}/design/confirm|edit|检查并确认指定镜头的完整设计，清除拆分或字幕变更后的待确认状态；使用最新 revision，保留已有素材，不启动生成。
review|POST|/{identity}/review|generate|审核提交分镜方案，可能开始核心图生成；先核对方案。
images_generate|POST|/{identity}/images/generate|generate|生成核心分镜图，可能收费。
images_stop|POST|/{identity}/images/stop|edit|请求停止核心图生成，上游任务可能仍运行。
scene_generate|POST|/{identity}/scene-references/generate|generate|生成所需场景参考图，可能收费。
image|GET|/{identity}/images/{shot_id}|read|读取核心分镜图。|download
layer_pack_create|POST|/{identity}/shots/{shot_id}/layer-packs|edit|把当前图的矩形或椭圆选区按原像素裁成透明图层，同时生成已去除选区的底板，返回 pack_id 和各 asset_id。只产生本地衍生素材，无模型调用，不覆盖镜头。
layer_pack_file|GET|/{identity}/layer-packs/{pack_id}/{asset_id}|read|按提取清单下载指定透明 PNG 图层或干净底板到 MCP 缓存；不传磁盘路径。|download
vibe_preview_latest|GET|/{identity}/shots/{shot_id}/vibe-preview/latest|read|查本镜当前仍有效的最近一次 Vibe 动效预览及方案，不自动生成。
vibe_recommendations|GET|/{identity}/vibe-recommendations|read|按镜头意图和最终字幕给出静态、图层动效、视频模型三种本地建议。不改动项目，不调用模型。
vibe_intent|POST|/{identity}/shots/{shot_id}/vibe-intent|edit|明确授权后设置或取消本镜的 Vibe 预留：enabled=true 避免普通视频批量生成重复提交本镜；false 取消预留。只写制作意图，不设计、不出片、不收费。返回更新后的项目。
vibe_design|POST|/{identity}/shots/{shot_id}/vibe-design|generate|根据现有画面和字幕自动设计图层及入场。本地模式无模型费用；模型模式必须另行同意相应内容外发及可能收费。产出 preview_request，不替换镜头。
vibe_cloud_create|POST|/{identity}/shots/{shot_id}/vibe-cloud-jobs|generate|明确授权本镜资料外发及费用后，使用独立 Vibe API 设计并在本机渲染。template_mode 默认 shotcraft（已验证模板），semantic 保留旧代码动效，二者max_image_requests必须为0；layered为原图分层，图像请求预算须显式指定0–4次，背景编辑沿用本项目图像模型。默认 advanced_subject_separation=false，稳定保留主体于底板；仅用户明确选择进阶主体分离时传true，允许本地RMBG等独立取材。复用旧任务素材仍使用本次新策略，不继承旧代码或验收；继续原任务保持原策略。实际可用模式与字段以实时契约为准。可先读取vibe_image_route核对渠道，将image_route_key绑定到确认；confirm_new_image_task仅在明确同意旧任务可能仍计费时使用。只产生预览，不自动采用、重试或切换渠道。
vibe_image_route|GET|/{identity}/shots/{shot_id}/vibe-image-route|read|只读核对本镜Vibe背景提取将使用的本项目图像模型渠道、模型、清晰度及配置指纹；不出图、不调用DS、不修改项目。准备layered且授权1次背景提取前，使用返回的key作为image_route_key绑定确认，并核对旧任务提示；不自动重发旧任务。
vibe_cloud_latest|GET|/{identity}/shots/{shot_id}/vibe-cloud-job/latest|read|只读查询本镜最近一次云端动效任务、调用用量与有效预览；submitted 不等于完成，查询不重试或自动采用。
vibe_cloud_continue_review|POST|/{identity}/shots/{shot_id}/vibe-cloud-jobs/{task_id}/continue-review|generate|用户明确授权后，从同一未完成任务已保存的素材、代码和预览继续由模型检查与返工，不从头制作、不新增出图、不自动采用。先读latest确认can_continue_review、已用调用数与预算；expected_model_calls填写该已用数量，expected_model_limit填写当时max_model_calls，additional_model_calls为明确追加授权（0表示仅用原剩余次数，累计上限50），同一意图始终复用request_id。预览先用当前校验器本地复核，独立交付审核不能继承旧结论。
vibe_cloud_continue_steps|POST|/{identity}/shots/{shot_id}/vibe-cloud-jobs/{task_id}/continue-steps|generate|仅在用户明确要求继续且latest.can_continue_steps=true时，从空响应前保存的同一任务步骤继续由DS决定下一步；尚无清单、底图或预览也可使用。不从头制作、不重放旧工具、不自动采用或重试。先读latest，将expected_model_calls/expected_model_limit与expected_image_requests/expected_image_limit绑定当时用量和原授权；additional_model_calls默认意图为0，只有用户明确追加才增加，累计上限50。同一次提交或网络重发复用request_id。confirm_remaining_images默认明确填false，禁止新增图片且本任务后续不能恢复图片授权；仅latest.continue_steps_images_allowed=true且用户单独确认时填true，最多使用原剩余图片额度、保持原渠道，不增加额度。不覆盖正式镜头。
vibe_cloud_stop|POST|/{identity}/shots/{shot_id}/vibe-cloud-jobs/{task_id}/stop|edit|仅请求停止指定镜头指定云端动效任务，不再发起新调用；已提交的远端请求可能仍运行或计费，保留已有素材，不停止其他任务。
vibe_adopt|POST|/{identity}/shots/{shot_id}/vibe-adopt|edit|得到用户明确确认后，采用当前核对过的无声 Vibe 片段参与正式导出；保留项目配音与原镜头历史。
vibe_undo|POST|/{identity}/shots/{shot_id}/vibe-undo|edit|用户明确确认后撤回指定的当前 Vibe 采用，恢复前一个正式镜头。
agent_kit|POST|/{identity}/shots/{shot_id}/agent-kit|read|生成本镜「AI 制作包」并返回 kit.json：核心分镜图原图、本镜配音切片 WAV、字幕及其在本镜内的起止时间、目标分辨率/帧率/时长、画面意图与提示词、前后镜衔接画面、制作要求和上传方法。文件放在本机专用工作文件夹（files.folder），只写该文件夹，不改项目。自己做动效（代码动画、Remotion、FFmpeg 等）时先调用它。
agent_clean_background|POST|/{identity}/shots/{shot_id}/agent-kit/clean-background|generate|用本项目图像模型从核心分镜图里“定点删除”你要用动画重建的元素（文字、按钮、箭头、图标、图表等），并按周围原背景补全，得到干净底图 inputs/clean_background.png（锚定渲染器会自动使用）。body：remove（每项 description、归一化 box [左,上,右,下]、文字项写 text）、keep（必须留在底图的人物/插画主体）、notes、confirm_cost=true（征得用户同意，1 次出图，计入 AI 预算的出图与 Vibe 动效出图）。异步执行，用 ocv_video_agent_clean_background_status 查结果。要让元素动起来、底下又不是纯色时，用它代替本地抹除。
agent_clean_background_status|GET|/{identity}/shots/{shot_id}/agent-kit/clean-background|read|查询本镜干净背景的生成状态（queued/running/completed/failed/stopped）与文件路径。
self_check|POST|/{identity}/self-check|read|自检报告（本地测量，不调用模型、不花钱、不改项目）：每个动态镜头抽帧拼成带时间标注的图（frames 默认 3，可设 1–12），并检查片段缺失、比例、分辨率、导出时会被放慢、黑屏、画面冻结；整片检查（不填 shot_ids）另查字幕显示过短/读速过快/过长，以及已导出成片的时长与黑屏。只给测量结果与证据，不给修改建议。后台运行，用 ocv_video_self_check_status 取报告；配音读错与语感请用户试听，不在报告内。
self_check_status|GET|/{identity}/self-check|read|查询自检进度与报告（status 为 running/completed/failed）。报告按镜头列出 issues（level=error/warning/info、message、时间点）与片段来源 source（vibe/agent 动效动画后停在完整画面，静止只记 info）和 sheet 拼图名。
self_check_sheet|GET|/{identity}/self-check/sheets/{name}|read|下载某镜的抽帧拼图（JPEG，图上标有片段内时间）到 MCP 缓存，再用 ocv_preview_asset 查看。name 取报告里的 sheet。|download
agent_clip_upload|POST|/{identity}/shots/{shot_id}/agent-clip|edit|把你自己做好的动态片段放进本镜：local_path 填制作包 output/ 里的 MP4（该文件夹无需另行授权），form 填 revision、agent（你的名字）、method（一句话做法）。OCV 先验收时长、比例、黑屏、画面冻结，不合格返回原因且项目不变；通过后放入镜头（静态镜头会转为动态），原片进入历史，可在「成片采用」切回。|upload
vibe_anchored_info|GET|/{identity}/shots/{shot_id}/vibe-anchored-info|read|只读查看锚定原图动效「完整动效」将使用的本项目语言渠道与图像渠道（含 image_route.key），不调用模型。
vibe_anchored_create|POST|/{identity}/shots/{shot_id}/vibe-anchored-jobs|generate|锚定原图动效：直接用本镜已确认的分镜图做动效，开头 1–2 秒内逐步搭好画面，柱状条生长、数字滚动、曲线描出，随旁白高亮正在讲的内容，末帧与原图逐像素一致，本机渲染。mode="full" 调用 1 次本项目语言模型 + 1 次本项目图像模型提取干净背景（可能计费），需用户同意后传 confirm_cost=true，可传 vibe_anchored_info 的 image_route.key 作 image_route_key；mode="camera" 仅镜头，画面不变，只有镜头运动（默认缓慢推近），不调用任何模型、不收费，适合插画/照片类画面。camera 可选：still 镜头固定（完整动效默认，扁平海报最合适）、push 缓慢推近（仅镜头默认）、follow 跟随旁白看向讲到的内容（动得较多，只在用户想要时用）。只生成预览，不替换正式镜头；同镜与云端 Vibe 任务互斥。
vibe_anchored_latest|GET|/{identity}/shots/{shot_id}/vibe-anchored-job/latest|read|查询本镜最近一次锚定原图动效任务：status、stage、progress、message、usage，完成后 preview 含 preview_id。等待时配合 ocv_video_wait 或隔 15–30 秒查询，不要重复创建。
vibe_anchored_stop|POST|/{identity}/shots/{shot_id}/vibe-anchored-jobs/{task_id}/stop|edit|停止本镜指定的锚定原图动效任务；已提交的背景出图可能仍计费，结果留在图片工作室。
vibe_preview_create|POST|/{identity}/shots/{shot_id}/vibe-previews|generate|把本镜的 OCV 图层包按已保存字幕和动作方案在本机渲染为单镜预览；返回带配音和无声版。不外发、不调用计费模型、不替换正式镜头。
vibe_preview_file|GET|/{identity}/vibe-previews/{preview_id}/{asset_id}|read|用生成时返回的 preview_id 下载本机产物。asset_id 选 proof（关键帧拼图 JPEG）、preview（带原配音 MP4）或 silent（无声 MP4）。|download
reference_upload|POST|/{identity}/redraw-references|edit|上传额外分镜参考图。|upload
reference_image|GET|/{identity}/redraw-references/{reference_id}|read|读取新增的动态分镜参考图。|download
reference_remove|DELETE|/{identity}/redraw-references/{reference_id}|delete|移除指定参考图，不绕过真实引用校验。
reference_clear|DELETE|/{identity}/redraw-references|delete|清除新增参考图，需确认范围。
redraw|POST|/{identity}/images/{shot_id}/redraw|generate|重绘指定核心图，可能收费。
image_replace|POST|/{identity}/images/{shot_id}/upload|edit|用授权图片替换核心图。|upload
image_undo|POST|/{identity}/images/{shot_id}/undo|edit|恢复上一版核心图。
reset_prompt|POST|/{identity}/images/{shot_id}/reset-prompt|edit|恢复初始提示词。
motion|POST|/{identity}/shots/{shot_id}/motion|edit|切换动静类型或修改动态方案。
refresh_prompts|POST|/{identity}/shots/{shot_id}/refresh-prompts|generate|按当前字幕重新规划单镜提示词，可能收费。
presenter|POST|/{identity}/shots/{shot_id}/presenter|generate|核对实际核心图并设置本镜对口型；可能调用语言模型，不生成视频。enabled=false关闭。
reopen|POST|/{identity}/shots/{shot_id}/reopen|edit|打开单镜返修。
images_confirm|POST|/{identity}/images/confirm|edit|用户审图后确认核心图并进入动态制作。
plan|POST|/{identity}/plan|generate|按最终配音文案时间轴重新规划画面，可能收费。
stop|POST|/{identity}/stop|edit|请求停止当前规划。
options_shot|PUT|/{identity}/shots/{shot_id}/generation-options|edit|保存单镜渠道、工作流、尺寸和生成参数。
options_all|PUT|/{identity}/generation-options|edit|批量应用动态镜头参数，不自动生成。
generate|POST|/{identity}/videos/generate|generate|提交动态视频生成，可能收费。
queue_resume|POST|/{identity}/videos/queue/resume|generate|恢复动态队列，可能收费。
queue_cancel|POST|/{identity}/videos/{shot_id}/cancel-queue|edit|取消指定镜头排队。
generation_stop|POST|/{identity}/videos/stop|edit|请求停止动态生成；查询原生状态确认停止结果。
clip|GET|/{identity}/videos/{shot_id}|read|下载当前镜头视频用于预览。|download
history_clip|GET|/{identity}/videos/{shot_id}/history/{index}|read|下载历史镜头视频。|download
history_adopt|POST|/{identity}/videos/{shot_id}/history/{index}/adopt|edit|采用历史视频版本。
history_delete|DELETE|/{identity}/videos/{shot_id}/history/{index}|delete|删除指定视频历史版本。
clip_replace|POST|/{identity}/videos/{shot_id}/upload|edit|用授权本地视频替换镜头。|upload
layout_preview|POST|/{identity}/layout-preview|read|获取字幕布局预览。|download
export|POST|/{identity}/export|generate|按最终时间轴合成现有素材，裁切或减速，不重新生成动态镜头。
export_file|GET|/{identity}/export/{variant}|read|下载 raw 或 subtitles 成片。|download
storyboard_preview_plan|GET|/{identity}/storyboard-preview/plan|read|读取分镜预览动作说明、图片就绪情况与预览任务；不使用 H3 扩写。
storyboard_preview|POST|/{identity}/storyboard-preview|generate|使用核心图和最终配音本地合成带动静标记及动作说明的预览；不调用生成模型，不改变正式制作进度。
storyboard_preview_file|GET|/{identity}/storyboard-preview/file|read|下载最近成功的分镜预览 MP4。|download
''')

group('bridge_', '/api/codex-bridge', '''
info|GET|/info|read|查询旧制作桥能力和版本。
ai_guide|GET|/ai-guide|read|读取与 MCP 共用的 AI 制作说明，按 topic 获取；优先使用本地 ocv_guide，实时契约仍用 ocv_describe。
drafts|GET|/drafts|read|列出制作桥草稿。
draft|GET|/drafts/{identity}|read|读取指定草稿。
draft_save|PUT|/drafts|edit|填写或修改初始草稿。
draft_archive|PUT|/drafts/{identity}/archive|edit|归档或恢复草稿。
audio_tasks|GET|/audio-tasks|read|读取可交接配音任务。
audio_readiness|GET|/audio-tasks/{job_id}/readiness|read|只读预检正式配音能否交接，返回 can_import 与 blocked_reason；不会生成或修改配音。
from_audio|POST|/from-audio|edit|从用户已确认配音导入制作桥。
pack|GET|/projects/{identity}/pack|read|读取紧凑规划包：最终字幕、参考素材、版本、direction（表达模式、视频通道、讲解员）与 limits（本项目动态镜头时长上限 max_video_seconds、参考图上限）。自己写分镜前先读。
schema|GET|/schema|read|读取自己写分镜所需的契约：完整方案 plan 与局部返修 shot_patch 的 JSON Schema、motion_plan_schema（分阶段方案字段说明）、示例与规则说明。写方案前读一次即可。
shot|GET|/projects/{identity}/shots/{shot_id}|read|只读取单镜资料，减少上下文。
references|GET|/projects/{identity}/shots/{shot_id}/references-preview|read|核查实际附图顺序、素材身份和提示词图号。
reference_image|GET|/projects/{identity}/references/{reference_id}|read|读取绑定参考图用于审核。|download
shot_image|GET|/projects/{identity}/shots/{shot_id}/image|read|读取单镜当前图片用于审核。|download
scene_image|GET|/projects/{identity}/scene-assets/{scene_id}/image|read|读取指定场景参考图。|download
uploaded_image|GET|/projects/{identity}/uploads/{upload_id}|read|读取项目暂存图片。|download
upload|POST|/projects/{identity}/uploads|edit|上传局部返修图片，返回稳定素材身份。|upload
validate|POST|/projects/{identity}/validate|read|预检完整分镜导入，不写入。不通过时一次返回全部问题 problems=[{shot_id, field, rule, message}]，按镜头逐条修改后再验。
apply|POST|/projects/{identity}/apply|edit|导入完整分镜方案，不生成素材。
patch_validate|POST|/projects/{identity}/patch-validate|read|预检局部返修及素材映射；不通过时一次返回全部问题 problems=[{shot_id, field, rule, message}]。
patch_apply|POST|/projects/{identity}/patch-apply|edit|原子提交局部提示词、参考绑定与图片替换，备份并回读验证。保存不等于确认；若返回 design_review_required，检查新字幕对应的整镜设计后调用 ocv_video_design_confirm。
scenes|GET|/projects/{identity}/scene-assets|read|读取场景参考资产。
scene_validate|POST|/projects/{identity}/scene-validate|read|预检场景替换/解绑/恢复影响，取得确认令牌。
scene_apply|POST|/projects/{identity}/scene-apply|edit|提交已确认场景修改，不绕过原生确认令牌。
image_validate|POST|/projects/{identity}/image-validate|read|在 image_review 阶段预检单张重绘，返回实际素材身份、顺序、有效提示词及渠道；首次生图用 video_images_generate。
images_preflight|GET|/projects/{identity}/images-preflight|read|首次生图的只读预检：当前阶段、模型渠道、待生图数量和逐镜参考；不提交生成或收费。
image_apply|POST|/projects/{identity}/image-apply|generate|提交已确认单张图片生成，可能收费。
batch_validate|POST|/projects/{identity}/image-batch-validate|read|在 image_review 阶段预检批量重绘；其他阶段返回明确下一步，不应盲目等待重试。
batch_apply|POST|/projects/{identity}/image-batch-apply|generate|提交已确认图片批次，可能收费。
image_settings|GET|/projects/{identity}/generation-settings|read|读取项目实际图片渠道和参数。
image_settings_save|PATCH|/projects/{identity}/generation-settings|edit|修改本项目图片生成参数。
batch_control|POST|/projects/{identity}/image-batch-control|edit|暂停图片批次或取消未提交任务，不伪称上游已停止。
image_status|GET|/projects/{identity}/image-status|read|读取图片批次与单张任务状态。
''')

group('image_studio_', '/api/image-studio', '''
options|GET|/options|read|不建项目，独立出图、参考重绘或取透明 PNG。查 available、supports_references、supports_transparency 和 example；自定义渠道保留返回的 profile_id，透明图需支持透明并设 transparent_background=true。按 billing 区分个人 API 和号池积分，配置可用不代表已核价，不拿号池报价估算个人 API。
preflight|POST|/preflight|read|用创建图片的同一份 body 只读检查渠道、配置和参考素材，不提交、不收费。正式生成仍需预检、确认和预算检查。
list|GET||read|读取图片工作室任务。
create|POST||generate|先查 ocv_image_studio_options 拿示例，prepare 校验路由和参考图，确认渠道与预算后再提交。非透明原画用户指定优先；已授权且满足需求时优先推荐稳定版号池 GPT Image 2.0，不擅自切换。创建图片工作室生成任务，可能收费。
layer_matte|POST|/layer-matte|generate|仅已有项目图层包可用，不能直接传任意图片。按指定主体用 OCV 智纽 Image 2.5（需明确 method=apizn，1K） 辅助分割；会上传指定图层的裁图，可能收费，需同意外发。用模型提供的蒙版保留源图颜色，不改正式镜头。
layer_plate_refine|POST|/layer-plate-refine|generate|用 OCV 智纽 Image 2.5（需明确 method=apizn，1K） 修补本地图层包的底板；会上传整张去除选区后的底板，可能收费，需单独同意外发。不替换正式镜头。
resume|POST|/{identity}/resume|generate|恢复图片工作室任务，可能收费。
cancel|POST|/{identity}/cancel-queue|edit|取消图片工作室排队任务。
file|GET|/{identity}/files/{name}|read|下载工作室生成图片。|download
''')

group('editor_', '/api/editor/jobs', '''
create|POST||generate|用已上传视频、配音和字幕进行裁剪、混音与字幕合成，不调用生成模型。
list|GET||read|列出素材合成任务。
get|GET|/{job_id}|read|读取素材合成进度与日志。
assets|GET|/{job_id}/assets|read|读取素材合成任务成果清单。
artifact|GET|/{job_id}/artifacts/{filename}|read|下载素材合成结果。|download
''')

group('realita_', '/api/realita', '''
options|GET|/status|read|本地 Realita 数字人工作室：长口播、主持人出镜、唱歌优先。查看组件 ready、gpu.available、busy、显存、可选尺寸 sizes / single_sizes、提示词 prompt_presets、分段限制和最近任务 jobs。不建项目，不调用普通 H3 单镜或集群。
inputs|GET|/inputs|read|列出本账号数字人专用素材库，按 kind=image/audio 取完整 id；last 是上次预检选择，不代表本次授权。已有素材无需重复上传。
upload|POST|/inputs|edit|将一份已授权角色图或原声存入本机数字人素材库，相同内容复用。顶层 local_path，回执 result.data.asset.id。图片最多 30 MiB，音频最多 100 MiB；大音频可先放入工作室素材库。|upload
preflight|POST|/preflight|edit|预检并记住本次数字人素材，不启动模型。body.image_id、audio_id 来自数字人素材库，确认有权使用才传 confirm_rights=true。按毫秒传 start_ms、duration_ms；可选 auto_split 和 size_id。核对时长、段数、帧数与输出尺寸。
create|POST|/jobs|generate|本机 Realita 数字人，非普通单镜对口型。复用 24 小时内成功预检的素材、选段、尺寸和分段方式。经用户确认素材权利和显卡独占后提交，按回执 task_id 查 ocv_realita_status，不重复生成。
status|GET|/jobs/{key}|read|用数字人任务完整 id 读取进度、错误、Seed 和结果。仅 completed 表示完成；output_path 为本机成片相对位置，可用 ocv_realita_file 取回。
logs|GET|/jobs/{key}/logs|read|查看本机数字人任务脱敏日志和阶段，不重新生成。
file|GET|/jobs/{key}/clip|read|取回已完成的数字人 MP4 到 MCP 缓存，超过 256 MiB 在 OCV 本机按 output_path 取原件。|download
diagnostics|GET|/jobs/{key}/diagnostics|read|按需获取已结束任务的脱敏诊断 ZIP 到本机缓存，含设备与环境信息。分享前需用户确认，不自动上传。|download
cancel|POST|/jobs/{key}/cancel|edit|只取消指定的本机数字人任务，按完整 id 核对后再操作。随后查 ocv_realita_status，canceling 并非已取消。
''')
