"""Offline tests for optional setup and the non-secret service node operations."""
from tempfile import TemporaryDirectory
from unittest import TestCase

from plugins.codex_bridge.ocv_mcp.adapter import Adapter
from plugins.codex_bridge.ocv_mcp.contracts import bind
from plugins.codex_bridge.ocv_mcp.guidance import BOOTSTRAP, read_guide


class OnboardingGuideTests(TestCase):
    def test_setup_and_nodes_require_matching_routes_and_permissions(self):
        paths = {
            '/api/agent/setup': {'get': {}, 'put': {}},
            '/api/agent/service-nodes': {'get': {}, 'put': {}, 'delete': {}},
            '/api/agent/service-nodes/{identity}/activate': {'post': {'parameters': [
                {'in': 'path', 'name': 'identity', 'required': True, 'schema': {'type': 'string'}}
            ]}},
        }
        with TemporaryDirectory() as state:
            adapter = Adapter('http://localhost', state, allow_generation=False)
            adapter.bound, _ = bind({'paths': paths})
            entries = adapter._entry_points()
            self.assertEqual(entries['setup'], {'check': 'ocv_agent_setup', 'save': 'ocv_agent_setup_save'})
            self.assertEqual(entries['service_nodes'], {
                'check': 'ocv_agent_service_nodes', 'save': 'ocv_agent_service_node_save',
                'activate': 'ocv_agent_service_node_activate',
            })
            self.assertEqual(len(adapter.bound), 5)
            for actions in entries.values():
                for action, operation in actions.items():
                    self.assertEqual(adapter.bound[operation][0].access, 'read' if action == 'check' else 'edit')
            adapter.read_only = True
            self.assertEqual(adapter._entry_points(), {
                'setup': {'check': 'ocv_agent_setup'}, 'service_nodes': {'check': 'ocv_agent_service_nodes'},
            })
            adapter.read_only = False
            adapter.bound.pop('ocv_agent_service_node_activate')
            self.assertNotIn('activate', adapter._entry_points()['service_nodes'])
            adapter.bound.pop('ocv_agent_service_nodes')
            self.assertNotIn('service_nodes', adapter._entry_points())
            adapter.bound.clear()
            self.assertEqual(adapter._entry_points(), {})

    def test_setup_is_skippable_and_not_a_credential_or_permission_grant(self):
        for entry in (BOOTSTRAP, read_guide()['content']):
            self.assertIn('ocv_agent_setup', entry)
            self.assertIn('可跳过', entry)
        guide = read_guide('capabilities')['content']
        for term in ('first_run=true', '一次简问', '仅用工具箱', 'skipped', 'user_choices',
                     'ocv_agent_setup_save', 'ocv_agent_service_nodes', 'ocv_agent_service_node_save',
                     'ocv_agent_service_node_activate', '只有用户本人', '不代登录',
                     '不擅改已有节点地址或迁移旧密钥', '不能通过 MCP', '不发单试通'):
            self.assertIn(term, guide)
