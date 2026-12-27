"""Supervision is discoverable on compatible connections, never an MCP setting."""
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from plugins.codex_bridge.ocv_mcp.adapter import Adapter
from plugins.codex_bridge.ocv_mcp.contracts import bind
from plugins.codex_bridge.ocv_mcp.guidance import BOOTSTRAP, read_guide


class SupervisionGuideTests(TestCase):
    def test_film_hint_tracks_current_setting_and_skips_standalone_assets(self):
        client = Mock()
        with TemporaryDirectory() as state:
            adapter = Adapter('http://localhost', state, allow_generation=False)
            adapter.bound = dict.fromkeys(['ocv_agent_supervision', 'ocv_agent_preferences'])
            for op in ('ocv_image_studio_create', 'ocv_agent_tts_create',
                       'ocv_agent_video_create', 'ocv_agent_production_receipt_save'):
                self.assertEqual(adapter._film_hint(client, op, {}), {})
            client.call.assert_not_called()
            client.call.return_value = {'production_supervision': True}
            hint = adapter._film_hint(client, 'ocv_job_create', {})['supervision_note']
            for text in ('plan', '优先 OCV 动态视频', 'Vibe', '不等于生成授权'):
                self.assertIn(text, hint)
            receipt = {'body': {'external': ['editing', 'export']}}
            self.assertIn('delivery', adapter._film_hint(
                client, 'ocv_agent_production_receipt_save', receipt)['supervision_note'])
            client.call.return_value = {'production_supervision': False}
            self.assertEqual(adapter._film_hint(client, 'ocv_job_create', {}), {})
            self.assertEqual(adapter._film_hint(client, 'ocv_video_export', {}), {})

    def test_discovery_obeys_live_routes_and_write_access(self):
        path = '/api/agent/supervision'
        paths = {path: {'get': {}, 'put': {}}, path + '/reviews': {'post': {}}}
        check, review = 'ocv_agent_supervision', 'ocv_agent_supervision_review'
        with TemporaryDirectory() as state:
            adapter = Adapter('http://localhost', state, allow_generation=False)
            adapter.bound, _ = bind({'paths': paths})
            self.assertEqual(set(adapter.bound), {check, review})  # no PUT setting
            self.assertEqual(adapter.bound[check][0].access, 'read')
            self.assertEqual(adapter.bound[review][0].access, 'edit')
            self.assertEqual(adapter._entry_points()['supervision'], {'check': check, 'review': review})
            adapter.read_only = True
            self.assertEqual(adapter._entry_points()['supervision'], {'check': check})
            adapter.read_only = False
            adapter.bound.pop(review)
            self.assertEqual(adapter._entry_points()['supervision'], {'check': check})
            adapter.bound.clear()
            self.assertNotIn('supervision', adapter._entry_points())

    def test_whole_film_guidance_reaches_external_editors_without_creating_quotas(self):
        for entry in (BOOTSTRAP, read_guide()['content'], read_guide('creation')['content']):
            for field in ('整片', '外剪', 'production_supervision', '强烈建议开启', '优先 OCV 动态视频', 'Vibe'):
                self.assertIn(field, entry)
        creation = read_guide('creation')['content']
        self.assertNotIn('心里记一行', creation)
        for field in ('plan', 'progress', 'delivery', '未核验', '局部返修', '不设统一比例'):
            self.assertIn(field, creation)
        protocol = read_guide('protocol')['content']
        for field in ('ocv_agent_supervision_review', 'revision', 'source_start', 'source_end',
                      'approved=true', '不能自动拦截', '不能用 `ocv_agent_preferences_save` 改'):
            self.assertIn(field, protocol)
