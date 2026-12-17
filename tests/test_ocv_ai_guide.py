"""AI onboarding stays discoverable, generic, bounded and tied to real operations."""
import re
import tempfile
import unittest
from pathlib import Path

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

    def test_document_names_only_real_operations_or_tools(self):
        names = set(re.findall(r'\bocv_[a-z]+(?:_[a-z]+)*\b', read_guide('all')['content']))
        self.assertFalse(names - (OPERATION_NAMES | MCP_TOOL_NAMES | {'ocv_bridge'}), names)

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
                     '固定计价', '不再叠加', '独立视频不支持集群 H3', '不证明 Qwen 已配置'):
            self.assertIn(term, setup)
        self.assertIn('不拿部署文档', read_guide('protocol')['content'])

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
