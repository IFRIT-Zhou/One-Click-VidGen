"""MCP 费用说明按本项目渠道区分。Run with runtime/ocv_mcp Python；不连接 OCV。"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/codex_bridge'))
from ocv_mcp.adapter import Adapter, operation_cost, project_cost, UNPRICED  # noqa: E402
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


if __name__ == '__main__':
    unittest.main()
