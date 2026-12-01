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
        self.assertIn('1 镜用本机 ComfyUI', text)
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


if __name__ == '__main__':
    unittest.main()
