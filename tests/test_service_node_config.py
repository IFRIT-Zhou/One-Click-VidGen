"""Offline node round trips; do not load project secrets, start a server or submit tasks."""
import json
import os
import unittest
from unittest.mock import patch

from backend.app import config

with patch.object(config, 'load_project_env'), patch.dict(os.environ, {}, clear=True):
    from backend.app.runninghub_workflow_video import aiwood_workflow_preset
    from backend.app.service_node_config import NodeConfig, activation_values, allows_keyless, current_config


def node(kind='language', **changes):
    return NodeConfig.model_validate(dict(kind=kind, name='测试', base_url='https://api.example.test/v1/',
                                          model='org/model-v2:8b') | changes)


class ServiceNodeConfigTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def activate(self, config, keys):
        values = activation_values(config, keys)
        self.assertTrue(all(isinstance(v, str) and len(v.splitlines()) <= 1 for v in values.values()))
        os.environ.update(values)
        saved = current_config(config.kind)
        self.assertEqual(saved.pop('api_keys'), keys)
        self.assertEqual(activation_values(NodeConfig.model_validate(saved), keys), values)
        return values

    def test_language_private_credentials_and_options(self):
        opts = node(id='1234567890abcdef', thinking='disabled', reasoning_compat=False, reply_timeout=360)
        values = self.activate(opts, ['fixture-one'])
        self.assertEqual(values, dict(LANGUAGE_PROVIDER='custom', CUSTOM_LLM_THINKING_MODE='disabled',
                                      CUSTOM_LLM_API_BASE='https://api.example.test/v1', CUSTOM_LLM_MODEL=opts.model,
                                      CUSTOM_LLM_REASONING_COMPAT='0', CUSTOM_LLM_REPLY_TIMEOUT='360',
                                      CUSTOM_LLM_API_KEY='fixture-one'))
        os.environ['LANGUAGE_PROVIDER'] = 'gemini_official'
        self.assertIsNone(current_config('language'))
        os.environ['LANGUAGE_PROVIDER'] = 'custom'
        os.environ['CUSTOM_LLM_REPLY_TIMEOUT'] = 'bad-value'
        self.assertEqual(current_config('language')['reply_timeout'], 120)

    def test_local_language_always_clears_remote_key(self):
        self.activate(node(), ['fixture-one'])
        for host in ('localhost', '127.0.0.1', '[::1]'):
            local = node(base_url=f'http://{host}:8080/v1')
            self.assertTrue(allows_keyless(local))
            self.activate(local, [])
            self.assertEqual(os.environ['CUSTOM_LLM_API_KEY'], '')
        for target in (node(base_url='http://localhost.example.test'), node(base_url='http://192.168.1.2'),
                       node('video', base_url='http://127.0.0.1')):
            self.assertFalse(allows_keyless(target))
            with self.assertRaises(ValueError):
                activation_values(target, [])

    def test_replace_full_video_pool_without_other_accounts(self):
        os.environ['RUNNINGHUB_API_KEY'] = 'fixture-image'
        self.assertIsNone(current_config('video'))
        os.environ['VIDEO_API_KEY'] = 'fixture-orphan'
        self.assertIsNone(current_config('video'))
        video = node('video', concurrency_mode='manual', per_key_concurrency=2, total_concurrency=5)
        values = self.activate(video, ['fixture-a', 'fixture-b', 'fixture-c'])
        self.assertEqual(values['VIDEO_API_KEYS'], 'fixture-b,fixture-c')
        self.assertEqual(values['VIDEO_TOTAL_CONCURRENCY'], '5')
        self.activate(video, ['fixture-d'])
        self.assertEqual(os.environ['VIDEO_API_KEYS'], '')
        self.assertEqual(os.environ['RUNNINGHUB_API_KEY'], 'fixture-image')
        os.environ.update(VIDEO_API_KEYS='fixture-d;fixture-e,fixture-e', VIDEO_PER_KEY_CONCURRENCY='99')
        active = current_config('video')
        self.assertEqual(active['api_keys'], ['fixture-d', 'fixture-e'])
        self.assertEqual(active['per_key_concurrency'], 8)

    def test_workflow_and_ark_protocol_switch(self):
        preset = aiwood_workflow_preset()
        rh = node('video', protocol='runninghub_workflow', workflow=preset, base_url='https://www.runninghub.ai')
        values = self.activate(rh, ['fixture-rh'])
        self.assertEqual(values['VIDEO_SUBMIT_PATH'], '/openapi/v2/run/workflow/' + preset['workflow_id'])
        self.assertEqual(json.loads(values['VIDEO_RH_WORKFLOW']), preset)
        ark = node('video', protocol='ark', base_url='https://ark.cn-beijing.volces.com',
                   model='doubao-seedance-2-0-260128', resolution='1080p')
        values = self.activate(ark, ['fixture-ark'])
        self.assertEqual(values['VIDEO_PER_KEY_CONCURRENCY'], '3')
        self.assertEqual(values['VIDEO_QUERY_PATH'], '/api/v3/contents/generations/tasks')
        self.assertFalse(json.loads(values['VIDEO_RH_WORKFLOW'])['workflow_id'])
        restored = self.activate(node('video', workflow=preset), ['fixture-async'])
        self.assertFalse(json.loads(restored['VIDEO_RH_WORKFLOW'])['workflow_id'])
        self.assertNotIn('fixture-ark', os.environ['VIDEO_API_KEY'])

    def test_reject_untrusted_values_without_echoing_keys(self):
        for changes in (dict(name=' '), dict(id='../../bad'), dict(id='x' * 16), dict(api_keys=['fixture-hidden']),
                        dict(base_url='javascript:foo'), dict(base_url='https://fixture-hidden@example.test'),
                        dict(base_url='https://example.test:99999'), dict(base_url='https://example.test?fixture-hidden'),
                        dict(model='\nABC=yes'), dict(model='name\u2028BAD=1'), dict(model='../a'), dict(reply_timeout=601),
                        dict(submit_path='//example.test'), dict(upload_path='/%2fother'), dict(query_path='/%2e%2e/key')):
            with self.assertRaises(ValueError) as raised:
                node(**changes)
            self.assertNotIn('fixture-hidden', str(raised.exception))
        for keys in ([' ', 'x'], [''], ['fixture-hidden\nBAD=1'], ['fixture-hidden\u2028BAD=1'],
                     ['fixture-hidden;bad'], ['a,a'], ['a', 'a'], ['x'] * 11, 'fixture-hidden', [1]):
            with self.assertRaises(ValueError) as raised:
                activation_values(node('video'), keys)
            self.assertNotIn('fixture-hidden', str(raised.exception))
        with self.assertRaises(ValueError):
            activation_values(node(), ['a', 'b'])

    def test_bad_protocol_configuration(self):
        for changes in (dict(protocol='ark'), dict(protocol='runninghub_workflow'), dict(resolution='1080p'),
                        dict(protocol='ark', model='seedance-fast', resolution='1080p',
                             base_url='https://ark.cn-beijing.volces.com'), dict(protocol='unknown')):
            with self.assertRaises(ValueError):
                node('video', **changes)
        for field, value in [('api_key', 'fixture-hidden'), ('password', 'fixture-hidden'),
                             ('value', 'Bearer fixture-hidden'), ('value', 'sk-fixture-hidden')]:
            preset = aiwood_workflow_preset()
            preset['overrides'].append(dict(node_id='1', field=field, value=value))
            with self.assertRaises(ValueError) as raised:
                node('video', protocol='runninghub_workflow', workflow=preset)
            self.assertNotIn('fixture-hidden', str(raised.exception))
        os.environ.update(VIDEO_API_KEY='test', VIDEO_API_BASE_URL='https://example.test',
                          VIDEO_PROTOCOL='runninghub_workflow', VIDEO_RH_WORKFLOW='{')
        self.assertIsNone(current_config('video'))

    def test_revalidation_and_request_subclass(self):
        class Request(NodeConfig):
            api_keys: list[str]

        request = Request.model_validate(node().model_dump() | {'api_keys': ['ignored']})
        self.assertNotIn('ignored', activation_values(request, ['actual']).values())
        request.base_url = 'file:///local'
        with self.assertRaises(ValueError):
            activation_values(request, ['ignored'])
