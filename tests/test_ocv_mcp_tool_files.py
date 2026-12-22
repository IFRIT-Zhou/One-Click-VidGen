"""MCP file boundaries for the standalone tools. Run with runtime/ocv_mcp Python; no OCV needed.

- uploads from OCV's AI work folder are trusted only inside the signed-in user's own folder;
- downloads larger than the 8 MB inline preview can be fetched in full over HTTP, own assets only."""
from pathlib import Path
import hashlib
import json
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/codex_bridge'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from starlette.testclient import TestClient  # noqa: E402

from ocv_mcp.adapter import Adapter  # noqa: E402
from ocv_mcp.server import app_settings, create_http_app, create_server  # noqa: E402
from test_ocv_mcp import FakeBackend, application_schema  # noqa: E402

TOKEN = 't' * 48


class ToolFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = application_schema()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.backend = FakeBackend(self.schema)
        self.adapter = Adapter('http://127.0.0.1:8010', self.folder / 'state', transport_factory=lambda: self.backend)
        self.adapter.work_root = self.folder / 'agent_work'

    def file(self, relative, size=16):
        path = self.folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'\x89PNG' + b'0' * size)
        return path

    def test_app_folders_change_without_reconnect_and_do_not_pin_old_grants(self):
        root = self.folder.resolve()
        config = root / 'workspace/settings/ocv_mcp_endpoint.json'
        config.parent.mkdir(parents=True)
        picture = self.file('selected/frame.png').resolve()
        cli = self.file('explicit/only.png').resolve()
        adapter = Adapter(self.adapter.base_url, root / 'live', upload_files=[cli],
                          app_uploads=lambda: app_settings(root)['upload_roots'],
                          transport_factory=lambda: self.backend)
        before = adapter.status()
        self.assertTrue(before['live_uploads'])
        self.assertFalse(adapter.upload_preflight(str(picture))['allowed'])
        config.write_text(json.dumps({'upload_roots': [str(picture.parent)], 'allow_generation': True}))
        self.assertTrue(adapter.upload_preflight(str(picture))['allowed'])
        after = adapter.status()
        self.assertNotEqual(before['upload_policy_fingerprint'], after['upload_policy_fingerprint'])
        self.assertFalse(after['generation_enabled'])
        plan = adapter.prepare('ocv_upload', {'local_path': str(picture)}, 'pending_picture')
        for saved in ('{"upload_roots":[]}', '{'):
            config.write_text(saved)
            self.assertFalse(adapter.upload_preflight(str(picture))['allowed'])
            self.assertTrue(adapter.upload_preflight(str(cli))['allowed'])
            with self.assertRaisesRegex(ValueError, '授权'):
                adapter.commit(plan['plan_id'])
        self.assertFalse(self.backend.calls)
        self.assertFalse(any(row[1] == '/api/agent/activity' for row in self.backend.bookkeeping))

    def test_legacy_upload_hint_distinguishes_fixed_disconnected_and_account(self):
        path = str(self.file('soundtrack/demo.wav'))
        self.assertIn('检查旧连接', self.adapter.status()['upload_policy_reload'])
        fixed = self.adapter.upload_preflight(path)
        self.assertFalse(fixed['allowed'])
        self.assertIn('检查旧连接', fixed['next_action'])
        self.adapter.read_only = True
        self.assertIn('只读', self.adapter.upload_preflight(path)['next_action'])
        self.adapter.read_only = False
        self.backend.user = None
        self.assertIn('ocv_connection', self.adapter.upload_preflight(path)['next_action'])
        original = self.backend.call
        self.backend.call = lambda m, p, **kw: (
            {'auth_mode': 'account', 'user': {'id': 1}} if p == '/api/session' else original(m, p, **kw))
        self.adapter.app_uploads = lambda: [Path(path).parent]
        denied = self.adapter.upload_preflight(path)
        self.assertFalse(denied['allowed'])
        self.assertIn('登录方式', denied['next_action'])
        self.assertNotIn('检查旧连接', denied['next_action'])
        self.assertFalse(self.backend.calls)

    def imported(self, stem, ext='.png'):
        path = self.file('mcp/imports/1/' + stem + ext)
        data = path.read_bytes()
        path.with_suffix('.json').write_text(json.dumps({
            'name': '原素材' + ext, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
        }), encoding='utf8')
        return 'ocv://imports/' + stem, path

    def test_only_explicit_local_imports_no_listing_or_cross_login(self):
        uri, file = self.imported('d' * 32)
        self.adapter.import_root = self.folder / 'mcp/imports'
        self.assertFalse(self.adapter.upload_preflight(uri)['allowed'])  # no app settings
        self.adapter.app_uploads = lambda: [self.folder.resolve()]
        self.adapter.import_root = self.adapter.import_root.resolve()
        status = self.adapter.status()
        self.assertTrue(status['accepts_import_uri'])
        self.assertNotIn(uri, str(status))
        self.assertTrue(self.adapter.upload_preflight(uri)['allowed'])
        for bad in (str(file), uri + '.png', uri + '/../a', uri.upper()):
            self.assertFalse(self.adapter.upload_preflight(bad)['allowed'])
        self.backend.user = 2
        self.assertFalse(self.adapter.upload_preflight(uri)['allowed'])
        original = self.backend.call
        self.backend.call = lambda m, p, **kw: (
            {'auth_mode': 'account', 'user': {'id': 1}} if p == '/api/session' else original(m, p, **kw))
        self.assertFalse(self.adapter.upload_preflight(uri)['allowed'])
        self.assertFalse(self.adapter.status()['upload_roots'])

    def test_import_pair_rechecked_at_commit_without_regeneration(self):
        picture, _ = self.imported('1' * 32)
        voice, path = self.imported('2' * 32, '.wav')
        self.adapter.import_root = self.folder / 'mcp/imports'
        self.adapter.app_uploads = lambda: []
        self.adapter.allow_generation = True
        args = {'local_path': picture, 'audio_path': voice,
                'form': {'backend': 'comfyui', 'profile_id': 'ocv-h3-tela-42', 'prompt': 'h3'}}
        plan = self.adapter.prepare('ocv_agent_video_create', args, 'import_both')
        path.write_bytes(b'z' * path.stat().st_size)
        with self.assertRaisesRegex(ValueError, '副本内容已变化'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        path.with_suffix('.json').unlink()
        with self.assertRaisesRegex(ValueError, '撤销'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertTrue(self.adapter.upload_preflight(picture)['allowed'])
        self.assertFalse(self.adapter.upload_preflight(voice)['allowed'])
        self.assertFalse(self.backend.calls)
        self.assertFalse(any(row[1] == '/api/agent/activity' for row in self.backend.bookkeeping))

    def test_revoked_after_reservation_is_local_failure_not_unknown(self):
        picture, path = self.imported('3' * 32)
        self.adapter.import_root = self.folder / 'mcp/imports'
        self.adapter.app_uploads = lambda: []
        self.adapter.allow_generation = True
        args = {'local_path': picture, 'form': {'backend': 'api', 'prompt': 'test', 'duration': 5}}
        plan = self.adapter.prepare('ocv_agent_video_create', args, 'late_revoke')
        reserve = self.adapter.reserve
        def revoke(*a):
            result = reserve(*a)
            path.with_suffix('.json').unlink()
            return result
        self.adapter.reserve = revoke
        self.adapter.commit(plan['plan_id'], confirmed=True)
        for _ in range(100):
            if not self.adapter.receipt(plan['plan_id'])['adapter_request_running']:
                break
            time.sleep(.01)
        self.assertFalse(self.backend.calls)
        receipt = self.adapter.receipt(plan['plan_id'])
        self.assertEqual(receipt['status'], 'failed')
        self.assertIn('未发送文件', str(receipt))
        self.assertEqual(self.backend.bookkeeping[-1][2]['status'], 'failed')

    def test_only_the_current_users_work_folder_is_trusted(self):
        status = self.adapter.status()
        self.assertEqual(Path(status['agent_work_root']), self.adapter.work_root.resolve() / '1')
        self.assertFalse(self.adapter.work_root.exists())  # connection must not create folders
        self.assertNotIn('setup_hint', status)
        self.assertNotIn('5% 托管费', str(status))
        self.assertTrue(status['service_readiness']['configured']['images'])
        _, first_owner = self.adapter.connect()
        own = self.file('agent_work/1/tools/video/vid_x/frame.png')
        other = self.file('agent_work/2/tools/video/vid_y/frame.png')
        loose = self.file('agent_work/frame.png')
        self.assertTrue(self.adapter.upload_preflight(str(own))['allowed'])
        self.assertFalse(self.adapter.upload_preflight(str(other))['allowed'])
        self.assertFalse(self.adapter.upload_preflight(str(loose))['allowed'])
        self.backend.user = 2  # another account signs in on the same OCV
        self.assertEqual(Path(self.adapter.status()['agent_work_root']), self.adapter.work_root.resolve() / '2')
        # An in-flight worker for the previous login must not borrow this folder.
        with self.assertRaisesRegex(ValueError, '授权'):
            self.adapter.upload_file({'local_path': str(other)}, first_owner)
        self.assertTrue(self.adapter.upload_preflight(str(other))['allowed'])
        self.assertFalse(self.adapter.upload_preflight(str(own))['allowed'])


    def test_own_downloaded_asset_can_be_uploaded_again(self):
        client, owner = self.adapter.connect()
        folder = self.adapter.state.folder / 'assets' / owner
        folder.mkdir(parents=True, exist_ok=True)
        image = folder / 'studio.png'
        image.write_bytes(b'\x89PNG' + b'0' * 32)
        asset = self.adapter.state.add_asset(owner, image, 'image/png')
        self.assertEqual(self.adapter.upload_file({'local_path': asset['uri']}), image.resolve())
        self.assertTrue(self.adapter.upload_preflight(asset['uri'])['allowed'])
        self.backend.user = 2  # someone else's session cannot reuse it
        self.assertFalse(self.adapter.upload_preflight(asset['uri'])['allowed'])

    def test_standalone_asset_uri_batch_long_status_and_cross_account(self):
        outputs = {
            'tts_' + '1' * 16: 'agent_work/1/tools/tts/{}/audio.wav',
            'vid_' + '2' * 16: 'agent_work/1/tools/video/{}/clip.mp4',
            '3' * 32: 'image_studio/1/{}/result.png',
        }
        paths = {key: self.file(name.format(key)) for key, name in outputs.items()}
        original = self.backend.call

        def call(method, path, **kwargs):
            if path == '/api/agent/tools/video/assets/list':
                keys = kwargs['params']['ids'].split(',')
                return {'items': [{'task_id': key, 'status': 'completed', 'result': {'file': str(paths[key])}}
                                  for key in keys if key in paths]}
            if path.startswith('/api/agent/tools/tts/'):
                return {'task_id': path.split('/')[-1], 'status': 'completed', 'phase': 'completed',
                        'result': {'sentences': [{'text': '稿' * 500} for _ in range(55)],
                                   'file': str(next(iter(paths.values()))), 'duration': 6.784}}
            return original(method, path, **kwargs)
        self.backend.call = call
        items = self.adapter.read('ocv_agent_assets', {'query': {'ids': ','.join(paths)}})['data']['items']
        for item in items:
            self.assertEqual(self.adapter.upload_file({'local_path': item['result']['uri']}), paths[item['task_id']].resolve())
        first = items[0]
        long = self.adapter.read('ocv_agent_tts_status', {'path': {'task_id': first['task_id']}})
        self.assertEqual(long['summary']['result']['uri'], first['result']['uri'])
        self.assertEqual(long['summary']['result']['duration'], 6.784)
        self.assertEqual(long['summary']['phase'], 'completed')
        ref = first['result']['http_download']
        with TestClient(create_http_app(create_server(self.adapter), TOKEN, self.adapter)) as client:
            headers = {'Authorization': 'Bearer ' + TOKEN}
            self.assertEqual(client.get(ref, headers=headers).content, paths[first['task_id']].read_bytes())
            self.backend.user = 2
            self.assertEqual(client.get(ref, headers=headers).status_code, 404)
            self.backend.user = 1
            paths[first['task_id']] = self.file('unrelated.wav')
            self.assertEqual(client.get(ref, headers=headers).status_code, 404)

    def test_long_status_and_asset_pages_keep_queue_and_trim_information(self):
        timing = dict(duration=6.583, requested_duration=6, fps=24, frame_count=158,
                      recommended_trim={'start': 0, 'end': 6})
        queue = dict(status='queued', phase='waiting_gpu', queue_position=1, queue_ahead=0,
                     elapsed_seconds=31, heartbeat_at=101, last_progress_at=92)
        ids = ['vid_' + format(i, '016x') for i in range(50)]
        original = self.backend.call
        def call(method, path, **kwargs):
            if path == '/api/agent/tools/video/assets/list':
                rows = [{'task_id': ids[0], **queue}]
                rows.extend({'task_id': task_id, 'status': 'completed', 'input': {'text': 'x' * 600},
                             'result': dict(timing, file='clip.mp4')} for task_id in ids[1:])
                return {'items': rows, 'total': len(rows), 'missing_ids': []}
            if path.endswith(ids[0]):
                return dict(queue, task_id=ids[0], logs=['x' * 19000])
            return original(method, path, **kwargs)
        self.backend.call = call
        status = self.adapter.read('ocv_agent_video_status', {'path': {'task_id': ids[0]}})['summary']
        batch = self.adapter.read('ocv_agent_assets', {'query': {'ids': ','.join(ids), 'limit': 50}})['summary']
        for key, value in queue.items():
            self.assertEqual(status[key], value)
            self.assertEqual(batch['items'][0][key], value)
        output = batch['items'][1]['result']
        for key, value in timing.items():
            self.assertEqual(output[key], value)
        self.assertIn(ids[1], output['uri'])
        self.assertNotIn('input', batch['items'][1])
        self.assertEqual(batch['next_page']['offset'], len(batch['items']))
        page = self.adapter.result(**batch['next_page'])
        self.assertEqual(page['items'][0]['task_id'], ids[len(batch['items'])])

    def test_long_voice_list_keeps_paging_and_direct_lookup(self):
        items = [{'id': 'voice.wav', 'name': 'test.wav'}]
        page = dict(items=items, total=51, next_offset=1, truncated=True, offset=0, limit=1)
        original = self.backend.call
        def call(method, path, **kwargs):
            if path == '/api/agent/tools/voices':
                return {'engines': {'indextts25': {'uploaded_page': page}}, 'other': 'x' * 19000,
                        'upload_hint': 'query.upload_id'}
            return original(method, path, **kwargs)
        self.backend.call = call
        response = self.adapter.read('ocv_agent_tts_voices', {})
        meta = response['summary']['uploaded_page']
        self.assertEqual((meta['total'], meta['next_offset'], meta['truncated']), (51, 1, True))
        self.assertEqual(response['summary']['upload_hint'], 'query.upload_id')
        self.assertEqual(self.adapter.result(response['result_id'], meta['items_pointer'])['items'], items)

    def test_local_retake_requires_original_timing_and_valid_indices(self):
        adapter = Adapter('http://127.0.0.1:8010', self.folder / 'state', transport_factory=lambda: self.backend,
                          allow_generation=True)
        task = {'engine': 'drama3', 'status': 'completed', 'result': {'sentences': [{'index': 1}]}}
        original = self.backend.call

        def call(method, path, **kwargs):
            return task if path.startswith('/api/agent/tools/tts/') else original(method, path, **kwargs)
        self.backend.call = call
        args = {'path': {'task_id': 'tts_' + '1' * 16}, 'body': {'retake_sentences': [{'index': 1}]}}
        with self.assertRaisesRegex(ValueError, '旧任务'):
            adapter.prepare('ocv_agent_tts_resume', args, 'new_retake')
        task['result']['audio_sha256'] = 'a' * 64
        plan = adapter.prepare('ocv_agent_tts_resume', args, 'new_retake')
        self.assertEqual(plan['ai_budget']['estimate'], {})
        self.assertIn('本机补录', plan['cost'])
        for body in ({'retake_sentences': [{'index': 2}]}, {**args['body'], 'start_generation': True},
                     {'retake_sentences': [{'index': 1, 'emotion': 'calm'}]}):
            with self.assertRaises(ValueError):
                adapter.prepare('ocv_agent_tts_resume', {**args, 'body': body}, 'bad_retake')
        task['engine'] = 'cluster'
        with self.assertRaisesRegex(ValueError, '本地配音'):
            adapter.commit(plan['plan_id'], confirmed=True)
        self.assertFalse(self.backend.calls)
        self.assertFalse(self.adapter.upload_preflight('ocv://assets/' + 'f' * 32)['allowed'])


    def test_tts_resume_is_priced_from_the_task_itself(self):
        adapter = Adapter('http://127.0.0.1:8010', self.folder / 'gen', transport_factory=lambda: self.backend,
                          allow_generation=True)
        task = {'engine': 'qwen', 'resume_kind': 'continue', 'status': 'unknown', 'resume_available': True}
        original = self.backend.call

        def call(method, path, **kwargs):
            if path.startswith('/api/agent/tools/tts/'):
                return dict(task)
            return original(method, path, **kwargs)
        self.backend.call = call
        args = {'path': {'task_id': 'tts_0123456789abcdef'}, 'body': {'start_generation': True}}
        with self.assertRaisesRegex(ValueError, 'start_generation'):
            adapter.prepare('ocv_agent_tts_resume', args, 'request_wrong_engine')
        task.update(engine='cluster', resume_kind='first_submit')
        plan = adapter.prepare('ocv_agent_tts_resume', args, 'request_first_submit')
        self.assertIn('第一次付费提交', plan['cost'])
        self.assertEqual(plan['ai_budget']['estimate'], {})
        with self.assertRaisesRegex(ValueError, '不能同时'):
            adapter.prepare('ocv_agent_tts_resume', {**args, 'body': {'start_generation': True, 'resend_unknown': True}},
                            'request_both_flags')

    def big_asset(self):
        client, owner = self.adapter.connect()
        folder = self.adapter.state.folder / 'assets' / owner
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'clip.mp4'
        path.write_bytes(b'v' * (9 * 1024 * 1024))
        return self.adapter.state.add_asset(owner, path, 'video/mp4')

    def test_large_asset_full_download_over_http(self):
        asset = self.big_asset()
        self.assertEqual(asset['http_download'], f"/assets/{asset['asset_id']}")
        with self.assertRaisesRegex(ValueError, '8 MB'):
            self.adapter.asset(asset['asset_id'])
        with TestClient(create_http_app(create_server(self.adapter), TOKEN, self.adapter)) as client:
            self.assertEqual(client.get(asset['http_download']).status_code, 401)
            self.assertEqual(client.get(asset['http_download'], headers={
                'Authorization': 'Bearer ' + TOKEN, 'Origin': 'https://evil.example'}).status_code, 403)
            response = client.get(asset['http_download'], headers={'Authorization': 'Bearer ' + TOKEN})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.content), 9 * 1024 * 1024)
            self.backend.user = 2  # another OCV account cannot fetch it
            self.assertEqual(client.get(asset['http_download'],
                                        headers={'Authorization': 'Bearer ' + TOKEN}).status_code, 404)


if __name__ == '__main__':
    unittest.main()
