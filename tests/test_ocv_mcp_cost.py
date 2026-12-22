"""MCP 费用说明按本项目渠道区分。Run with runtime/ocv_mcp Python；不连接 OCV。"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/codex_bridge'))
from ocv_mcp.adapter import Adapter, ApiError, clean, budget_identity, budget_scope, estimate_units, operation_cost, project_cost, UNPRICED  # noqa: E402
from ocv_mcp.catalog import OPERATIONS  # noqa: E402

OPS = {op.name: op for op in OPERATIONS}
STATUS = {'routes': {'image': 'personal', 'image_profile': 'RH个人图像', 'language': 'pool', 'video_default': 'api'},
          'shots': [{'id': 'a', 'kind': 'video', 'video_status': 'pending', 'video_backend': 'comfyui'},
                    {'id': 'b', 'kind': 'video', 'video_status': 'failed', 'video_backend': 'cloud_h3'},
                    {'id': 'c', 'kind': 'video', 'video_status': 'completed', 'video_backend': 'api'},
                    {'id': 'd', 'kind': 'static'}]}


class Client:
    def __init__(self, payload=None, error=None):
        self.payload, self.error, self.paths = payload, error, []

    def call(self, method, path, **kwargs):
        self.paths.append((method, path))
        if self.error:
            raise self.error
        return self.payload


class CostTests(unittest.TestCase):
    def test_legacy_image_risk_requires_a_separate_warning(self):
        op = OPS['ocv_job_resume']
        for args in ({}, {'query': {'confirm_legacy_image_cost': False}}):
            self.assertNotIn('重复扣积分', operation_cost(op, args))
        text = operation_cost(op, {'query': {'confirm_legacy_image_cost': True}})
        self.assertIn('重复扣积分', text)
        self.assertIn('明确同意', text)

    def test_catalog_has_shot_status(self):
        op = OPS['ocv_video_shot_status']
        self.assertEqual((op.method, op.path, op.access), ('GET', '/api/video-studio/{identity}/shot-status', 'read'))

    def test_image_routes(self):
        text = project_cost(OPS['ocv_video_images_generate'], {}, STATUS)
        self.assertIn('你自己的图像 API（RH个人图像）', text)
        self.assertIn('不知道单价', text)
        pool = project_cost(OPS['ocv_video_redraw'], {}, {'routes': {'image': 'pool', 'image_method': 'ican'}})
        self.assertIn('号池出图（ICAN）', pool)
        self.assertIn('提交分镜审核后会开始生成核心图', project_cost(OPS['ocv_video_review'], {}, STATUS))
        self.assertIn('尚未选择出图渠道', project_cost(OPS['ocv_video_scene_generate'], {}, {'routes': {'image': 'unset'}}))

    def test_language_and_video_routes(self):
        self.assertIn('号池语言模型', project_cost(OPS['ocv_video_plan'], {}, STATUS))
        text = project_cost(OPS['ocv_video_generate'], {'body': {}}, STATUS)
        self.assertIn('1 镜按预设使用本地 Tela 或外部 ComfyUI', text)
        self.assertIn('外接工作流可能外发', text)
        self.assertIn('1 镜用集群 H3', text)
        self.assertNotIn('视频 API', text)  # completed shot c is not resubmitted
        chosen = project_cost(OPS['ocv_video_generate'], {'body': {'shot_ids': ['c']}}, STATUS)
        self.assertIn('1 镜用你自己的视频 API', chosen)
        forced = project_cost(OPS['ocv_video_generate'], {'body': {'shot_ids': ['a', 'b'], 'options': {'backend': 'api'}}}, STATUS)
        self.assertIn('2 镜用你自己的视频 API', forced)

    def test_fallbacks(self):
        self.assertIn('本机修改', operation_cost(OPS['ocv_video_structure'], {}))
        self.assertIn('不产生费用', operation_cost(OPS['ocv_video_export'], {}))
        self.assertEqual(operation_cost(OPS['ocv_job_retry_tts'], {}), UNPRICED)
        self.assertIsNone(project_cost(OPS['ocv_video_structure'], {}, STATUS))

    def test_adapter_reads_shot_status_and_degrades(self):
        adapter = Adapter.__new__(Adapter)
        client = Client(STATUS)
        args = {'path': {'identity': 'p1'}, 'body': {}}
        self.assertIn('你自己的图像 API', adapter.cost(client, OPS['ocv_video_images_generate'], args))
        self.assertEqual(client.paths, [('GET', '/api/video-studio/p1/shot-status')])
        old = Client(error=RuntimeError('404'))
        self.assertEqual(adapter.cost(old, OPS['ocv_video_images_generate'], args), UNPRICED)
        quiet = Client(STATUS)
        adapter.cost(quiet, OPS['ocv_video_structure'], args)
        self.assertEqual(quiet.paths, [])


class BudgetTests(unittest.TestCase):
    def test_estimates(self):
        status = {**STATUS, 'shots': STATUS['shots'] + [{'id': 'e', 'kind': 'static', 'image_status': 'failed'}],
                  'scene_assets': {'pending': 2}}
        units, _, shots = estimate_units(OPS['ocv_video_images_generate'], {}, status)
        self.assertEqual(shots, ['a', 'b', 'c', 'd', 'e'])  # STATUS rows carry no image_status, so all count
        self.assertEqual(units['image_requests'], sum(1 for r in status['shots'] if r.get('image_status') != 'completed'))
        self.assertEqual(estimate_units(OPS['ocv_video_scene_generate'], {}, status)[0], {'image_requests': 2})
        self.assertEqual(estimate_units(OPS['ocv_video_generate'], {'body': {}}, STATUS)[0], {'paid_video_shots': 1})
        self.assertEqual(estimate_units(OPS['ocv_video_plan'], {}, STATUS)[0], {'language_tasks': 1})
        self.assertEqual(estimate_units(OPS['ocv_bridge_batch_apply'], {'body': {'items': [{'shot_id': 'a'}, {'shot_id': 'b'}]}}, STATUS)[0],
                         {'image_requests': 2})
        self.assertEqual(estimate_units(OPS['ocv_video_structure'], {}, STATUS)[0], {})

    def test_wait_cursor_survives_redaction(self):
        # A field named "token" is redacted as a credential; the wait cursor must not be.
        self.assertEqual(clean({'cursor': 'eyJoIjp7fX0', 'changed': []})['cursor'], 'eyJoIjp7fX0')
        self.assertIn('cursor', OPS['ocv_video_wait'].description)

    def test_identity_scope(self):
        self.assertEqual(budget_identity(OPS['ocv_video_redraw'], {'path': {'identity': 'p'}}), 'p')
        self.assertIsNone(budget_identity(OPS['ocv_video_get'], {'path': {'identity': 'p'}}))
        self.assertIsNone(budget_identity(OPS['ocv_image_studio_create'], {}))
        self.assertEqual(budget_scope(OPS['ocv_image_studio_resume'], {'path': {'identity': 'img1'}}), ('img1', 'image_studio'))
        self.assertEqual(budget_scope(OPS['ocv_job_create'], {}), ('', ''))
        self.assertEqual(budget_scope(OPS['ocv_visual_redraw'], {'path': {'job_id': 'j1', 'macro_id': 'm'}}), ('j1', 'job'))

    def test_non_project_estimates(self):
        self.assertEqual(estimate_units(OPS['ocv_job_create'], {}, None)[0], {'full_jobs': 1})
        self.assertEqual(estimate_units(OPS['ocv_image_studio_create'], {}, None)[0], {'image_requests': 1})
        self.assertEqual(estimate_units(OPS['ocv_visual_redraw'], {}, None)[0], {'image_requests': 1})

    def test_vibe_image_estimates(self):
        create = estimate_units(OPS['ocv_video_vibe_cloud_create'], {'path': {'shot_id': 's'}, 'body': {'max_image_requests': 2}}, None)[0]
        self.assertEqual(create, {'language_tasks': 1, 'image_requests': 2, 'vibe_image_requests': 2})
        steps = estimate_units(OPS['ocv_video_vibe_cloud_continue_steps'], {'body': {'confirm_remaining_images': True,
                               'expected_image_requests': 1, 'expected_image_limit': 3}}, None)[0]
        self.assertEqual(steps, {'language_tasks': 1, 'image_requests': 2, 'vibe_image_requests': 2})
        no_images = estimate_units(OPS['ocv_video_vibe_cloud_continue_steps'], {'body': {'confirm_remaining_images': False}}, None)[0]
        self.assertEqual(no_images, {'language_tasks': 1})

    def test_anchored_vibe(self):
        op = OPS['ocv_video_vibe_anchored_create']
        self.assertEqual((op.method, op.access), ('POST', 'generate'))
        args = {'path': {'identity': 'p', 'shot_id': 's'}}
        self.assertEqual(estimate_units(op, {**args, 'body': {'mode': 'camera'}}, None)[0], {})
        self.assertEqual(estimate_units(op, {**args, 'body': {'mode': 'full', 'confirm_cost': True}}, None)[0],
                         {'language_tasks': 1, 'image_requests': 1, 'vibe_image_requests': 1})
        self.assertIn('不产生费用', operation_cost(op, {'body': {'mode': 'camera'}}))
        self.assertIn('可能计费', operation_cost(op, {'body': {}}))
        for name in ('ocv_video_vibe_anchored_info', 'ocv_video_vibe_anchored_latest'):
            self.assertEqual(OPS[name].access, 'read')

    def test_global_reserve_for_image_studio_and_edits(self):
        adapter = Adapter.__new__(Adapter)
        sent = []

        class Recording(Client):
            def call(self, method, path, **kwargs):
                sent.append((path, kwargs.get('json')))
                return {'entry_id': 'x' * 32}
        entry, error = adapter.reserve(Recording(), OPS['ocv_image_studio_create'], {'body': {'prompt': 'p'}}, 'plan')
        self.assertEqual((entry, error), ('x' * 32, None))
        self.assertEqual(sent[0][0], '/api/agent/activity')
        self.assertEqual(sent[0][1]['units'], {'image_requests': 1})

        class Old(Client):
            def call(self, method, path, **kwargs):
                raise ApiError(404, 'Not Found')
        # Plain edits still work on an older OCV without the budget; paid operations do not.
        self.assertEqual(adapter.reserve(Old(), OPS['ocv_video_structure'], {'path': {'identity': 'p'}}, 'plan'), (None, None))
        self.assertEqual(adapter.reserve(Old(), OPS['ocv_image_studio_create'], {}, 'plan')[1]['code'], 'AGENT_BUDGET_UNAVAILABLE')
        self.assertIsNone(adapter.reserve(Old(), OPS['ocv_video_get'], {}, 'plan')[1])

    def test_reserve_rejects_and_fails_closed(self):
        adapter = Adapter.__new__(Adapter)
        detail = {'code': 'AGENT_BUDGET_EXCEEDED', 'message': '超出'}

        class Rejecting(Client):
            def call(self, method, path, **kwargs):
                if path == '/api/agent/activity':
                    raise ApiError(409, detail)
                return STATUS
        args = {'path': {'identity': 'p1', 'shot_id': 'a'}, 'body': {}}
        self.assertEqual(adapter.reserve(Rejecting(), OPS['ocv_video_redraw'], args, 'plan'), (None, detail))

        class Old(Client):
            def call(self, method, path, **kwargs):
                raise ApiError(404, 'Not Found')
        entry, error = adapter.reserve(Old(), OPS['ocv_video_redraw'], args, 'plan')
        self.assertIsNone(entry)
        self.assertEqual(error['code'], 'AGENT_BUDGET_UNAVAILABLE')


class AgentVideoToolCostTests(unittest.TestCase):
    def test_studio_cost_uses_preflight_provider_and_does_not_invent_prices(self):
        op = OPS['ocv_image_studio_create']
        adapter = Adapter.__new__(Adapter)
        for method, label in [('running', '稳定版'), ('ican', 'ICAN')]:
            route = {'image_route': {'provider': 'pool', 'method': method}}
            cost = adapter.cost(Client(), op, {}, guard=route)
            self.assertIn(label, cost)
            self.assertIn('号池积分', cost)
            self.assertNotIn('元', cost)
            self.assertNotIn('5%', cost)
        personal = operation_cost(op, {'body': {'provider': 'custom'}})
        self.assertIn('服务商计费', personal)
        self.assertIn('不知道单价', personal)

    def test_tela_recipes_and_external_presets_do_not_share_a_price_note(self):
        op = OPS['ocv_agent_video_create']
        for label, profiles in [('4+2', ['ocv-h3-tela-42', 'ocv-h3-managed-v1']),
                                ('6+3', ['ocv-h3-tela-63', 'ocv-h3-aiwood-v1'])]:
            for profile in profiles:
                form = {'backend': 'comfyui', 'profile_id': profile}
                cost = operation_cost(op, {'form': form})
                self.assertIn(label, cost)
                self.assertIn('不外发', cost)
                self.assertNotIn('ComfyUI', cost)
                self.assertNotIn('对口型', cost)
                self.assertIn('原配音', operation_cost(op, {'form': form, 'audio_path': 'a.wav'}))
                self.assertIn('付费请求', operation_cost(op, {'form': dict(form, backend='api')}))
        external = operation_cost(op, {'form': {'backend': 'comfyui', 'profile_id': 'external'}})
        self.assertIn('外部 ComfyUI', external)
        self.assertIn('另计', external)
        self.assertNotIn('不外发', external)

    def test_personal_api_counts_one_paid_shot_and_local_is_free(self):
        op = OPS['ocv_agent_video_create']
        self.assertEqual(op.transfer, 'upload')
        units, _, _ = estimate_units(op, {'form': {'backend': 'api'}}, None)
        self.assertEqual(units, {'paid_video_shots': 1})
        self.assertEqual(estimate_units(op, {'form': {'backend': 'comfyui'}}, None)[0], {})
        self.assertIn('服务商计费', operation_cost(op, {'form': {'backend': 'api'}}))
        self.assertIn('OCV 不收费', operation_cost(op, {'form': {'backend': 'comfyui'}}))

    def test_resume_never_adds_budget(self):
        op = OPS['ocv_agent_video_resume']
        self.assertEqual(estimate_units(op, {'path': {'task_id': 'vid_0123456789abcdef'}}, None)[0], {})
        self.assertIn('不重新提交', operation_cost(op, {}))
        first = {'path': {'task_id': 'vid_0123456789abcdef'}, 'body': {'start_generation': True}}
        self.assertEqual(estimate_units(op, first, None)[0], {})  # reserved once at creation
        self.assertIn('第一次付费生成', operation_cost(op, first))

    def test_unknown_video_backend_is_refused(self):
        op = OPS['ocv_agent_video_create']
        for backend in (' api', 'API', 'cloud_H3', None):
            with self.subTest(backend=backend):
                with self.assertRaises(ValueError):
                    estimate_units(op, {'form': {'backend': backend}}, None)
        self.assertIn('外部 ComfyUI', operation_cost(op, {'form': {'backend': 'comfyui'}}))

    def test_cloud_h3_uses_explicit_intent_and_separates_quote_from_generation(self):
        op = OPS['ocv_agent_video_create']
        with self.assertRaisesRegex(ValueError, 'mode'):
            estimate_units(op, {'form': {'backend': 'cloud_h3'}}, None)
        form = {'backend': 'cloud_h3', 'mode': 'image', 'duration': 4}
        args = {'form': form}
        self.assertEqual(estimate_units(op, args, None)[0], {'paid_video_shots': 1})
        self.assertIn('上限未知', operation_cost(op, args))
        self.assertNotIn('本地 Tela', operation_cost(op, args))
        form['quote_only'] = True
        self.assertEqual(estimate_units(op, args, None)[0], {})
        self.assertIn('不建单', operation_cost(op, args))
        self.assertEqual(estimate_units(OPS['ocv_agent_video_cloud_confirm'], {}, None)[0],
                         {'paid_video_shots': 1})
        task = dict(backend='cloud_h3', runtime='tela', resume_kind='cloud_recover')
        op = OPS['ocv_agent_video_resume']
        self.assertIn('不重新提交', operation_cost(op, {}, task=task))
        self.assertEqual(estimate_units(op, {}, task)[0], {})
        with self.assertRaisesRegex(ValueError, '不能付费'):
            operation_cost(op, {'body': {'start_generation': True}}, task=task)

    def test_explicit_null_body_is_accepted(self):
        for name in ('ocv_agent_video_resume', 'ocv_agent_tts_resume'):
            with self.subTest(name=name):
                op = OPS[name]
                args = {'path': {'task_id': 'x'}, 'body': None}
                self.assertEqual(estimate_units(op, args, None)[0], {})
                self.assertTrue(operation_cost(op, args))

    def test_qwen_pricing_follows_voice_even_without_direction(self):
        op = OPS['ocv_agent_tts_create']
        for voice, label in [('Vincent', '按字符'), ('longshu_v3.1', '输入和输出 Token')]:
            arguments = {'body': {'engine': 'qwen', 'qwen_voice': voice}}
            self.assertIn(label, operation_cost(op, arguments))
            self.assertEqual(estimate_units(op, arguments, None)[0], {'paid_tts_requests': 1})

    def test_tts_resume_costs_follow_the_real_task(self):
        op = OPS['ocv_agent_tts_resume']
        qwen = {'engine': 'qwen', 'resume_kind': 'continue'}
        cluster_first = {'engine': 'cluster', 'resume_kind': 'first_submit'}
        cluster_query = {'engine': 'cluster', 'resume_kind': 'query'}
        cluster_lookup = {'engine': 'cluster', 'resume_kind': 'lookup'}
        plain, resend, start = {'body': {}}, {'body': {'resend_unknown': True}}, {'body': {'start_generation': True}}
        # Normal single paths: wording, budget and action agree.
        self.assertEqual(estimate_units(op, resend, qwen)[0], {'paid_tts_requests': 1})
        self.assertIn('Qwen 段落', operation_cost(op, resend, task=qwen))
        self.assertEqual(estimate_units(op, start, cluster_first)[0], {})  # reserved once at creation
        self.assertIn('第一次付费提交', operation_cost(op, start, task=cluster_first))
        self.assertIn('不新建付费任务', operation_cost(op, plain, task=cluster_query))
        self.assertIn('找不到也不会新建', operation_cost(op, plain, task=cluster_lookup))
        self.assertEqual(estimate_units(op, plain, qwen)[0], {})
        self.assertNotIn('付费提交', operation_cost(op, plain, task=qwen))
        # Both flags, a flag for the wrong engine, or a plain continue that would be a first charge: refused.
        both = {'body': {'resend_unknown': True, 'start_generation': True}}
        for args, task in ((both, qwen), (both, cluster_first), (resend, cluster_first), (start, qwen),
                           (start, cluster_query), (plain, cluster_first), (resend, None), (start, None)):
            with self.subTest(args=args, task=task):
                with self.assertRaises(ValueError):
                    estimate_units(op, args, task)
                with self.assertRaises(ValueError):
                    operation_cost(op, args, task=task)
        # After a read-only lookup found nothing, re-sending is allowed (with consent); before it, not.
        looked = {'engine': 'cluster', 'resume_kind': 'lookup', 'cluster_lookup': 'absent'}
        self.assertIn('第一次付费提交', operation_cost(op, start, task=looked))
        self.assertIn('查不到不代表没有扣费', operation_cost(op, plain, task=looked))
        with self.assertRaises(ValueError):
            operation_cost(op, start, task=cluster_lookup)
        self.assertIn('每开始的 200 字', operation_cost(OPS['ocv_agent_tts_create'], {'body': {'engine': 'cluster'}}))

if __name__ == '__main__':
    unittest.main()
