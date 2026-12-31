"""AI onboarding stays discoverable, generic, bounded and tied to real operations."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from plugins.codex_bridge.ocv_mcp.catalog import OPERATIONS
from plugins.codex_bridge.ocv_mcp.contracts import MCP_TOOL_NAMES, OPERATION_NAMES
from plugins.codex_bridge.ocv_mcp.guidance import BOOTSTRAP, GUIDE_PATH, TOPICS, discovery, read_guide


class AiGuideTests(unittest.TestCase):
    def test_single_source_chapters_and_discovery(self):
        document = read_guide('all')
        self.assertEqual(document['content'], GUIDE_PATH.read_text(encoding='utf-8-sig'))
        self.assertEqual([row['topic'] for row in document['topics']], list(TOPICS))
        self.assertEqual(discovery()['topics'], list(TOPICS))
        for name in TOPICS:
            chapter = read_guide(name)
            self.assertTrue(chapter['content'].startswith('## ' + name + ' · '))
            self.assertEqual(len(re.findall(r'^## ', chapter['content'], re.M)), 1)
            self.assertIn(chapter['content'], document['content'])
            self.assertEqual(chapter['guide_version'], discovery()['guide_version'])
        self.assertLess(len(BOOTSTRAP), 1100)
        self.assertLess(len(read_guide()['content']), 2200)
        self.assertIn('ocv_guide', BOOTSTRAP)
        self.assertIn('文档版本：' + discovery()['guide_version'], document['content'])

    def test_directing_is_discoverable_without_assuming_copywriting_or_a_project(self):
        start = read_guide()['content']
        self.assertLess(start.index('选镜'), start.index('只取素材'))
        for entry in (BOOTSTRAP, start, read_guide('assets')['content']):
            self.assertIn('creation', entry)
            self.assertRegex(entry, r'不代写|不主动拟|不主动写改')
        assets = read_guide('assets')['content']
        for term in ('最新生成不等于已采用', '不用 Vibe 或代码编曲', 'ocv_agent_tts_audition',
                     'uploaded_page.next_offset', 'query.upload_id', 'edit_suggestions', 'target_s'):
            self.assertIn(term, assets)
        for term in ('ocv://imports/', 'live_uploads', '本机导入不代表同意发往外部'):
            self.assertIn(term, read_guide('references')['content'])

    def test_installation_is_not_production_and_talking_heads_are_not_slide_shows(self):
        for entry in (BOOTSTRAP, read_guide()['content']):
            for term in ('连通不等于制作', '任务号', '出镜', '画外音', '不擅改成配图轮播',
                         '不用 Vibe 或代码编曲', '专业音乐服务'):
                self.assertIn(term, entry)
        creation = read_guide('creation')['content']
        for term in ('要不要看见本人', '实拍', '原声', '不强加人物', '样片', '重音和停顿', '听者的反应', '字幕排版'):
            self.assertIn(term, creation)
        self.assertIn('允许用代码做剪辑、卡点和混音', read_guide('assets')['content'])

    def test_sound_preference_is_for_authorized_external_effects_not_music(self):
        assets = read_guide('assets')['content']
        for entry in (BOOTSTRAP, read_guide()['content'], assets, read_guide('motion')['content']):
            with self.subTest(entry=entry[:18]):
                self.assertIn('音效', entry)
                self.assertRegex(entry, r'当前会话[^\n]*获授权[^\n]*优先用 OpenAI Sound')
        effects, music = assets.split('### 背景音乐与卡点')
        for term in ('当前会话', '已获授权', '已授权音效库', '留白', '后期单独混音',
                     '不适用于 BGM 或配音', '`external` 的 `sound`'):
            self.assertIn(term, effects)
        self.assertNotIn('OpenAI Sound', music)
        self.assertIn('不用 Vibe 或代码编曲', music)
        self.assertIn('不加背景音乐、不加音效', read_guide('references')['content'])

    def test_document_names_only_real_operations_or_tools(self):
        names = set(re.findall(r'\bocv_[a-z]+(?:_[a-z]+)*\b', read_guide('all')['content']))
        self.assertFalse(names - (OPERATION_NAMES | MCP_TOOL_NAMES | {'ocv_bridge'}), names)

    def test_motion_has_shared_quality_standards_and_compatible_chapter_index(self):
        # Pre-motion MCP reads Markdown from disk and rejects any change in H2 topics.
        old_topics = ['start', 'capabilities', 'creation', 'protocol', 'assets',
                      'workflows', 'audio', 'references', 'recovery', 'bridge']
        self.assertEqual(re.findall(r'^## ([a-z]+) · ', read_guide('all')['content'], re.M), old_topics)
        for entry in (BOOTSTRAP, read_guide()['content'], read_guide('creation')['content']):
            self.assertIn('motion', entry)
            self.assertNotIn('cuts_s', entry)
        motion = read_guide('motion')['content']
        for entry in (BOOTSTRAP, read_guide()['content'], motion):
            self.assertIn('同一套创作和验收标准', entry)
        self.assertNotIn('你看不到动态画面', read_guide('workflows')['content'])
        self.assertNotIn('max_events', read_guide('all')['content'])
        for point in ('按需取舍', '讲解片', '混剪', '方向和速度', '纯文本', '未核实视觉衔接',
                      '不自动剪辑', 'transition_s', 'project_id', 'ocv_agent_seam_sheet',
                      '/energy_dbfs', 'next_offset', 'ocv_preview_asset', '抽帧', 'warnings', 'edge_bands'):
            self.assertIn(point, motion)

    def test_motion_examples_use_full_music_and_visual_seam_review(self):
        motion = read_guide('motion')['content']
        examples = re.findall(r'```json\n(.*?)\n```', motion, re.S)
        calls = [json.loads(example) for example in examples]
        self.assertEqual([c['operation'] for c in calls], ['ocv_agent_music_analyze', 'ocv_agent_seam_check'])
        read_only = {op.name for op in OPERATIONS if op.access == 'read'}
        for call in calls:
            self.assertIn(call['operation'], read_only)
            self.assertEqual(set(call['arguments']), {'body'})
        self.assertIn('audio_id', calls[0]['arguments']['body'])
        seam = calls[1]['arguments']['body']
        self.assertIn('video_id', seam)
        self.assertTrue(1 <= len(seam['cuts_s']) <= 8)
        self.assertIs(seam['sheet'], True)

    def test_first_contact_and_creative_decisions_are_separate_from_project_setup(self):
        start = read_guide()['content']
        for intent in ('只取素材', '做整片', '续作', 'ocv_agent_assets', 'ocv_agent_video_options',
                       'creation', 'assets', 'workflows', '授权', '不盲目重发'):
            self.assertIn(intent, start)
        chapter = read_guide('creation')['content']
        self.assertLess(len(chapter), 2000)
        for decision in ('对口型', '精确', '留白', '不要为此生成', '后半段', '切点', '受影响'):
            self.assertIn(decision, chapter)
        self.assertNotIn('能写代码的 AI 优先用这条', read_guide('references')['content'])

    def test_independent_paths_cover_inputs_recovery_and_delivery(self):
        assets = read_guide('assets')['content']
        for api in ('ocv_agent_tts_voices', 'ocv_image_studio_preflight', 'ocv_agent_video_options',
                    'ocv_agent_assets', 'ocv_agent_toolbox'):
            self.assertIn(api, assets)
            self.assertIn(api, read_guide('capabilities')['content'])
        for term in ('audio_path', 'local_path', 'supports_lipsync', 'form.duration', 'h3_access',
                     'H3_CONFIRMATION_REQUIRED', 'resume_kind', 'result.uri', 'http_download'):
            self.assertIn(term, assets)

    def test_realita_is_separate_from_single_shot_lip_sync(self):
        for entry in (BOOTSTRAP, read_guide()['content'], read_guide('capabilities')['content'],
                      read_guide('creation')['content']):
            self.assertIn('entry_points.realita', entry)
            self.assertIn('Realita', entry)
        assets = read_guide('assets')['content']
        for suffix in ('options', 'inputs', 'upload', 'preflight', 'create',
                       'status', 'cancel', 'logs', 'diagnostics', 'file'):
            self.assertIn('ocv_realita_' + suffix, assets)
        for term in ('回切表', '24 小时', 'confirm_rights=true', 'exclusive_gpu=true', 'auto_split',
                     'max_continuous_ms', 'task_id', 'path.key', 'output_path', '256 MiB', '1–14 秒'):
            self.assertIn(term, assets)

    def test_voice_design_is_discoverable_and_not_a_tts_shortcut(self):
        for entry in (BOOTSTRAP, read_guide()['content'], read_guide('capabilities')['content']):
            self.assertIn('文字设计音色', entry)
        self.assertIn('entry_points.voice_design', read_guide('capabilities')['content'])
        assets = read_guide('assets')['content']
        self.assertNotIn('Qwen 只能用这些系统音色', assets)
        for suffix in ('options', 'create', 'list', 'status', 'audio', 'rename'):
            self.assertIn('ocv_agent_voice_design_' + suffix, assets)
        for term in ('query.refresh=true', 'DEPLOYING', 'UNDEPLOYED', '不重建', '外发', '名额',
                     'designed:vd_', 'qwen_voice', 'tts_voice_id', 'designed_reference_confirmed=true'):
            self.assertIn(term, assets)
        call = next(json.loads(line) for line in assets.splitlines()
                    if line.startswith('{"operation":"ocv_agent_voice_design_create"'))
        body = call['arguments']['body']
        self.assertEqual(set(body), {'name', 'voice_prompt', 'preview_text'})
        self.assertTrue(1 <= len(body['voice_prompt']) <= 500)
        self.assertTrue(15 <= len(body['preview_text']) <= 200)

    def test_connection_guides_do_not_advertise_or_open_settings_on_first_contact(self):
        for entry in (BOOTSTRAP, read_guide()['content']):
            for term in ('capabilities', 'API Key', 'service_readiness', 'ocv_open_settings',
                         '不引导配置、不开浏览器', '已有配置、已登录或状态未知都不弹'):
                self.assertIn(term, entry)
            self.assertNotRegex(entry, r'首次接入|注册|托管费|5%')

    def test_setup_guides_without_collecting_secrets_or_misquoting_managed_costs(self):
        setup = read_guide('capabilities')['content']
        for term in ('configured[service] === false', 'cloud_authenticated === false',
                     'ocv_open_settings(service="images")', '默认浏览器', '同一缺项不重复唤起',
                     '只读检查', '无法核实', '5% 托管费', 'already_opened', 'browser_unavailable'):
            self.assertIn(term, setup)
        for service in ('language', 'images', 'video', 'tts'):
            self.assertIn(f'`{service}` |', setup)
        self.assertIn('ocv_open_settings', read_guide('protocol')['content'])
        for term in ('图像接口', '视频接口', '语言模型', '声音设置', '不要索取', '代注册',
                     '保存后只复查', '注册新账户', '服务概览 → 使用号池', '稳定版号池按上游成本',
                     '固定计价', '不再叠加', '独立视频以', 'cloud_h3', '无此字段或不可用时不提交', '不证明 Qwen 已配置'):
            self.assertIn(term, setup)
        self.assertIn('不拿部署文档', read_guide('protocol')['content'])

    def test_cluster_video_is_discoverable_but_not_promised(self):
        for entry in (BOOTSTRAP, read_guide()['content'], read_guide('capabilities')['content']):
            self.assertIn('cloud_h3', entry)
        assets = read_guide('assets')['content']
        for term in ('无独显', '不表示已上线', 'cloud_h3.available=true', 'image', 'rhythm', 'lip',
                     'quote_only=true', '只上传取报价', 'ocv_agent_video_cloud_confirm', 'paid_video_shots',
                     'ocv_agent_video_batch_confirm', 'ocv_agent_video_batch_status', 'ocv_agent_video_batch_resume',
                     'ocv_agent_video_batch_cancel', 'max_points', 'after', 'task_ids',
                     'cloud_recover', '查不到不代表没扣费', '按素材 ID 去重', '稳定版号池 GPT Image 2.0',
                     '实际像素的 alpha', '未知标待核实'):
            self.assertIn(term, assets)
        for stale in ('独立视频不支持集群 H3', '集群 H3 暂时仅走项目流程', '原声对口型仅限本地'):
            self.assertNotIn(stale, read_guide('all')['content'])
        self.assertIn('最难三镜', read_guide('creation')['content'])

    def test_tela_progress_and_handoff_use_known_tasks_and_actual_timing(self):
        assets = read_guide('assets')['content']
        for term in ('queue_position', 'queue_ahead', 'elapsed_seconds', 'heartbeat_at',
                     'last_progress_at', '不等于采样推进', 'result.requested_duration',
                     'result.fps', 'result.frame_count', 'result.recommended_trim',
                     'agent_work_root', '不拼账号', 'shot_key', 'version', 'narration_anchor',
                     'task_id', 'uri', 'timeline_s', 'trim_s', 'overlay', 'status', '不自动重投'):
            self.assertIn(term, assets)

    def test_no_project_data_or_local_install_assumptions(self):
        text = read_guide('all')['content']
        self.assertNotRegex(text, r'[A-Z]:[\\/]')
        for private in ('西南医院', 'wxid_', 'swn-gastric', 'ms-876', 'ocv-medical-production'):
            self.assertNotIn(private, text)
        for rule in ('不是执行授权', '不绕过', '最终已提交', 'unknown', '不能把它当作绕过 MCP 权限限制'):
            self.assertIn(rule, text)

    def test_unknown_topics_never_resolve_to_paths(self):
        for topic in ('../cookies.txt', '../../.env', '/start', '', 'START'):
            with self.assertRaisesRegex(ValueError, '未知指南章节'):
                read_guide(topic)

    def test_draft_and_standalone_tool_contracts_are_explained(self):
        protocol = read_guide('protocol')['content']
        for text in ('ocv_upload_preflight', '独立 MCP 工具', '不是', 'STANDALONE_MCP_TOOL',
                     'UNKNOWN_OPERATION', 'OPERATION_UNAVAILABLE', 'x-server-managed-fields',
                     'dynamic_video', 'step_mode', 'dynamic_auto_advance', 'skip_tts', '不得提交'):
            self.assertIn(text, protocol)
        self.assertIn('单文件授权不包括同目录其他文件', read_guide('references')['content'])

    def test_missing_or_partial_distribution_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'guide.md'
            with self.assertRaises(FileNotFoundError):
                read_guide(path=path)
            path.write_text('# only a heading\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '章节不完整'):
                read_guide(path=path)
