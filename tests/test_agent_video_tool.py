"""Standalone image-to-video tool. Providers and ComfyUI are faked: no network, GPU or credits are used.

The personal-API path runs the real module6 provider.run state machine with fake submit/query/download,
so resubmission safety is tested on the same code the project uses."""
import io
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from backend.app import agent_tools as tools
from backend.app import agent_video_tool as video
from backend.app import comfyui_bridge as comfy
from backend.app.pipeline import ffmpeg_binary
from module6_dynamic_video import RunningHubVideoProvider

CONFIG = {'base_url': 'https://example.invalid', 'submit_path': '/submit', 'query_path': '/query',
          'upload_path': '/upload', 'api_key': 'test-key', 'protocol': 'async_task', 'resolution': '720p'}


def png(width=1024, height=768):
    buffer = io.BytesIO()
    Image.new('RGB', (width, height), (40, 90, 160)).save(buffer, 'PNG')
    return buffer.getvalue()


class FakeProvider(RunningHubVideoProvider):
    """Real run() state machine; only the network calls are replaced."""
    clip: bytes = b''
    gif: bytes = b''
    webm: bytes = b''
    mov: bytes = b''

    def __init__(self, script):
        super().__init__('test-key', base_url='https://example.invalid', submit_path='/submit',
                         query_path='/query', upload_path='/upload')
        self.script, self.submits = script, 0

    def submit(self, request, *, should_stop=None, before_submit=None):
        before_submit()
        self.submits += 1
        return {'task_id': 'T1', 'status': 'SUBMITTED'}

    def query(self, task_id):
        step = self.script.pop(0) if self.script else 'done'
        if step == 'lost':
            raise requests.ConnectionError('network down')
        return {'status': 'SUCCESS', 'result_url': 'https://example.invalid/clip.mp4', 'raw': {}}

    def download(self, url, output, *, should_stop=None):
        output.write_bytes(self.clip)
        return output


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'clip.mp4'
            subprocess.run([ffmpeg_binary(), '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=320x240:d=1',
                            '-pix_fmt', 'yuv420p', str(target)], check=True, stdin=subprocess.DEVNULL)
            FakeProvider.clip = target.read_bytes()
            gif = Path(folder) / 'anim.gif'
            subprocess.run([ffmpeg_binary(), '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=160x120:d=1:r=10',
                            str(gif)], check=True, stdin=subprocess.DEVNULL)
            FakeProvider.gif = gif.read_bytes()
            sound = ['-f', 'lavfi', '-i', 'color=c=green:s=320x240:d=2', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2']
            webm, mov = Path(folder) / 'a.webm', Path(folder) / 'a.mov'
            subprocess.run([ffmpeg_binary(), '-v', 'error', *sound, '-c:v', 'libvpx', '-c:a', 'libopus', '-shortest',
                            str(webm)], check=True, stdin=subprocess.DEVNULL)
            subprocess.run([ffmpeg_binary(), '-v', 'error', *sound, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                            '-shortest', '-f', 'mov', str(mov)], check=True, stdin=subprocess.DEVNULL)
            FakeProvider.webm, FakeProvider.mov = webm.read_bytes(), mov.read_bytes()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'agent_work'
        self.user = 7
        for target, attr, value in ((video, 'WORK_ROOT', self.root),
                                    (tools, 'require_user', lambda request: {'id': self.user})):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        video._ACTIVE.clear()
        app = FastAPI()
        app.include_router(video.router)
        self.client = TestClient(app)

    def create(self, **form):
        return self.client.post('/api/agent/tools/video', files={'file': ('frame.png', png(), 'image/png')},
                                data={'prompt': '镜头缓慢推近，细胞分裂', 'duration': '5', **form})

    def wait(self, task_id):
        for _ in range(200):
            state = self.client.get(f'/api/agent/tools/video/{task_id}').json()
            if state['status'] not in {'queued', 'running'}:
                return state
            time.sleep(0.05)
        self.fail('task did not finish')


class ApiBackendTests(Base):
    def setUp(self):
        super().setUp()
        p = patch.object(video, '_api_config', lambda snapshot=None: dict(CONFIG))
        p.start()
        self.addCleanup(p.stop)

    def test_end_to_end_without_project(self):
        provider = FakeProvider([])
        with patch.object(video, '_api_provider', return_value=provider):
            r = self.create(backend='api')
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()['ratio'], '4:3')  # auto from the 1024×768 frame
            state = self.wait(r.json()['task_id'])
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual((state['result']['width'], state['result']['height']), (320, 240))
        self.assertTrue(state['paid'])
        self.assertEqual(provider.submits, 1)
        self.assertEqual(self.client.get(f"/api/agent/tools/video/{r.json()['task_id']}/file").status_code, 200)
        saved = json.loads((self.root / '7/tools/video' / r.json()['task_id'] / 'request.json').read_text('utf-8'))
        self.assertNotIn('test-key', json.dumps(saved))  # only a fingerprint of the key is stored

    def test_lost_query_then_resume_never_resubmits(self):
        provider = FakeProvider(['lost'])
        with patch.object(video, '_api_provider', return_value=provider):
            task_id = self.create(backend='api').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'unknown')
            self.assertTrue(state['resume_available'])
            self.assertEqual(self.client.post(f'/api/agent/tools/video/{task_id}/resume').status_code, 200)
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(provider.submits, 1)

    def test_restart_reports_interrupted_and_resumable(self):
        provider = FakeProvider(['lost'])
        with patch.object(video, '_api_provider', return_value=provider):
            task_id = self.create(backend='api').json()['task_id']
            self.wait(task_id)
        folder = self.root / '7/tools/video' / task_id
        video._write(folder, status='running')  # as if OCV died while polling
        state = self.client.get(f'/api/agent/tools/video/{task_id}').json()
        self.assertEqual(state['status'], 'interrupted')
        self.assertTrue(state['resume_available'])
        self.assertIn('不会重新付费提交', state['error'])

    def test_lost_submission_is_frozen(self):
        provider = FakeProvider([])

        def lost(request, *, should_stop=None, before_submit=None):
            before_submit()
            provider.submits += 1
            raise requests.ConnectionError('response lost')
        provider.submit = lost
        with patch.object(video, '_api_provider', return_value=provider):
            task_id = self.create(backend='api').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'unknown')
            self.assertFalse(state['resume_available'])
            self.assertEqual(self.client.post(f'/api/agent/tools/video/{task_id}/resume').status_code, 409)
        self.assertEqual(provider.submits, 1)

    def test_stopped_before_first_submission_needs_consent_to_start(self):
        from module6_dynamic_video import DynamicVideoStopped
        provider = FakeProvider([])
        original = provider.submit
        calls = [0]

        def submit(request, *, should_stop=None, before_submit=None):
            calls[0] += 1
            if calls[0] == 1:
                raise DynamicVideoStopped('stopped before sending')
            return original(request, should_stop=should_stop, before_submit=before_submit)
        provider.submit = submit
        with patch.object(video, '_api_provider', return_value=provider):
            task_id = self.create(backend='api').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual((state['status'], state['resume_kind']), ('stopped', 'first_submit'))
            self.assertEqual(self.client.post(f'/api/agent/tools/video/{task_id}/resume', json={}).status_code, 409)
            r = self.client.post(f'/api/agent/tools/video/{task_id}/resume', json={'start_generation': True})
            self.assertIn('首次付费生成', r.json()['message'])
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(provider.submits, 1)

    def test_rejected_inputs_leave_nothing(self):
        for form in ({'backend': 'api', 'ratio': '5:4'}, {'backend': 'api', 'duration': '4.5'},
                     {'backend': 'api', 'duration': '3'}, {'backend': 'cloud_h3'}, {'backend': ' api'},
                     {'backend': 'API'}):
            with self.subTest(form=form):
                self.assertEqual(self.create(**form).status_code, 422)
        self.assertFalse(any((self.root / '7/tools/video').glob('vid_*')) if (self.root / '7/tools/video').exists() else False)

    def test_other_users_cannot_see_or_cancel(self):
        with patch.object(video, '_api_provider', return_value=FakeProvider([])):
            task_id = self.create(backend='api').json()['task_id']
            self.wait(task_id)
        self.user = 8
        for method, suffix in (('get', ''), ('get', '/file'), ('post', '/cancel'), ('post', '/resume')):
            with self.subTest(suffix=suffix):
                self.assertEqual(getattr(self.client, method)(f'/api/agent/tools/video/{task_id}{suffix}').status_code, 404)


class ComfyBackendTests(Base):
    def test_tela_requires_conversion_before_launch(self):
        from backend.app import local_tela
        from test_h3_prompt_authority import INLINE
        with patch.object(comfy, 'video_profile', return_value=local_tela.profiles()[0]), \
             patch.object(local_tela, 'require_ready'), patch.object(video, '_launch') as launch:
            response = self.create(backend='comfyui', profile_id=local_tela.DEFAULT)
            self.assertEqual(response.status_code, 422)
            self.assertIn('H3 六段式', response.text)
            launch.assert_not_called()
            with patch('backend.app.h3_terms.status', return_value={'blocked': False, 'accepted': False}):
                self.assertEqual(self.create(backend='comfyui', profile_id=local_tela.DEFAULT,
                                             prompt=INLINE, duration='2').status_code, 428)
                launch.assert_not_called()
            with patch('backend.app.h3_terms.status', return_value={'blocked': False, 'accepted': True}):
                self.assertEqual(self.create(backend='comfyui', profile_id=local_tela.DEFAULT,
                                             prompt=INLINE, duration='2').status_code, 200)
            launch.assert_called_once()

    def setUp(self):
        super().setUp()
        p = patch.object(comfy, 'video_profile', lambda user, pid: {
            'id': pid, 'kind': 'video', 'resolution_preset': '720p',
            'mappings': {} if pid == 'text-only' else {'image': {'node_id': '3', 'input_name': 'image'}}})
        p.start()
        self.addCleanup(p.stop)

    def test_runs_without_global_interrupt_and_keeps_ratio(self):
        seen = {}

        def run(user, profile_id, **kwargs):
            seen.update(kwargs, user=user, profile_id=profile_id)
            kwargs['on_submitted']('P1')
            kwargs['output_path'].write_bytes(FakeProvider.clip)
        with patch.object(comfy, 'run_video_profile', side_effect=run):
            r = self.create(backend='comfyui', profile_id='wan', ratio='5:4', duration='3.5')
            self.assertEqual(r.status_code, 200, r.text)
            state = self.wait(r.json()['task_id'])
        self.assertEqual(state['status'], 'completed', state)
        self.assertFalse(state['paid'])
        self.assertEqual(state['prompt_id'], 'P1')
        self.assertIs(seen['interrupt_on_stop'], False)
        self.assertEqual((seen['ratio'], seen['duration'], seen['resolution']), ('5:4', 3.5, '720p'))

    def test_resume_after_restart_checks_comfy_first(self):
        with patch.object(comfy, 'run_video_profile', side_effect=lambda user, pid, **k: k['on_submitted']('P9')
                          or (_ for _ in ()).throw(RuntimeError('boom'))):
            task_id = self.create(backend='comfyui', profile_id='wan').json()['task_id']
            self.wait(task_id)
        video._write(self.root / '7/tools/video' / task_id, status='running')
        self.assertEqual(self.client.get(f'/api/agent/tools/video/{task_id}').json()['status'], 'interrupted')
        with patch.object(comfy, 'video_task_state', return_value='missing'), \
                patch.object(comfy, 'run_video_profile') as run:
            self.client.post(f'/api/agent/tools/video/{task_id}/resume')
            state = self.wait(task_id)
        run.assert_not_called()
        self.assertEqual(state['status'], 'failed')
        self.assertIn('不计费', state['error'])

    def test_needs_profile_with_image_input(self):
        self.assertEqual(self.create(backend='comfyui').status_code, 422)
        r = self.create(backend='comfyui', profile_id='text-only')
        self.assertEqual(r.status_code, 422)
        self.assertIn('没有图片输入', r.json()['detail'])

    def run_with_output(self, data):
        with patch.object(comfy, 'run_video_profile',
                          side_effect=lambda user, pid, **k: k['on_submitted']('P1') or k['output_path'].write_bytes(data)):
            return self.wait(self.create(backend='comfyui', profile_id='wan').json()['task_id'])

    def test_image_output_is_never_delivered_as_video(self):
        state = self.run_with_output(png())
        self.assertEqual(state['status'], 'failed')
        self.assertIn('不是有效视频', state['error'])

    def test_animated_gif_is_delivered_as_real_mp4(self):
        state = self.run_with_output(FakeProvider.gif)
        self.assertEqual(state['status'], 'completed', state)
        self.assertIn('mp4', state['result']['container'])

    def test_webm_and_mov_become_real_mp4_with_sound(self):
        for name in ('webm', 'mov'):
            with self.subTest(source=name):
                state = self.run_with_output(getattr(FakeProvider, name))
                self.assertEqual(state['status'], 'completed', state)
                result = state['result']
                self.assertIn(result['brand'].lower(), video.MP4_BRANDS)
                self.assertTrue(result['has_audio'])
                self.assertGreater(result['duration'], 1.5)

    def test_stop_during_upload_cancels_exactly_this_prompt_once_numbered(self):
        def run(user, pid, **kwargs):
            video._ACTIVE[(7, kwargs['output_path'].parent.name)]['cancelled'] = True  # stop arrives mid-upload
            kwargs['on_submitted']('P1')
            raise comfy.ComfyUIStopped('stopped')
        with patch.object(comfy, 'run_video_profile', side_effect=run), \
                patch.object(comfy, 'cancel_prompt', return_value='removed') as cancel:
            state = self.wait(self.create(backend='comfyui', profile_id='wan').json()['task_id'])
        cancel.assert_called_once_with(7, 'wan', 'P1')
        self.assertEqual(state['status'], 'cancelled')
        self.assertIn('已确认', state['error'])


class CancelPromptTests(unittest.TestCase):
    def run_cancel(self, running, pending):
        posts = []
        with patch.object(comfy, '_prompt_connection', return_value={**comfy.DEFAULT_CONNECTION, 'base_url': 'http://127.0.0.1:1'}), \
                patch.object(comfy, '_queued_prompt_ids', return_value=(set(running), set(pending))), \
                patch.object(comfy.requests, 'post', side_effect=lambda url, **k: posts.append((url, k.get('json'))) or
                             type('R', (), {'raise_for_status': lambda self: None})()):
            outcome = comfy.cancel_prompt(7, 'wan', 'P1')
        return outcome, posts

    def test_pending_is_removed_from_queue_only(self):
        outcome, posts = self.run_cancel(['OTHER'], ['P1'])
        self.assertEqual(outcome, 'removed')
        self.assertEqual(posts, [('http://127.0.0.1:1/queue', {'delete': ['P1']})])

    def test_running_is_interrupted_by_id(self):
        outcome, posts = self.run_cancel(['P1'], [])
        self.assertEqual(outcome, 'interrupted')
        self.assertEqual(posts[0][1], {'prompt_id': 'P1'})

    def test_another_running_job_is_never_touched(self):
        outcome, posts = self.run_cancel(['OTHER'], [])
        self.assertEqual((outcome, posts), ('finished', []))


class ComfyBridgeTests(unittest.TestCase):
    def test_every_upload_gets_its_own_remote_name(self):
        sent = []

        def post(url, files=None, data=None, timeout=None):
            name = files['image'][0]
            sent.append((name, data['overwrite']))
            return type('R', (), {'raise_for_status': lambda self: None, 'json': lambda self: {'name': name}})()
        with tempfile.TemporaryDirectory() as folder, patch.object(comfy.requests, 'post', side_effect=post):
            source = Path(folder) / 'input.jpg'
            source.write_bytes(b'jpg')
            names = [comfy._upload_reference({**comfy.DEFAULT_CONNECTION, 'base_url': 'http://127.0.0.1:1'}, source)
                     for _ in range(2)]
        self.assertNotEqual(names[0], names[1])
        self.assertTrue(all(name.endswith('input.jpg') and name != 'input.jpg' for name in names))
        self.assertEqual({flag for _, flag in sent}, {'false'})

    def test_finished_without_any_output_fails_at_once(self):
        done = {'status': {'status_str': 'success', 'completed': True, 'messages': []}, 'outputs': {}}
        with patch.object(comfy, 'video_profile', return_value={}), \
                patch.object(comfy, '_connection', return_value={}), \
                patch.object(comfy, '_history_payload', return_value={'P1': done}), \
                patch.object(comfy.time, 'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, '没有输出视频'):
                comfy.run_video_profile(1, 'profile', prompt='', image_path=Path('unused.jpg'), duration=5,
                                        ratio='16:9', output_path=Path('unused.mp4'), existing_prompt_id='P1')
        sleep.assert_not_called()

    def test_video_output_preferred_over_preview_image(self):
        history = {'outputs': {'9': {'images': [{'filename': 'preview.png'}]},
                               '12': {'gifs': [{'filename': 'clip_00001.mp4', 'subfolder': 'video'}]}}}
        self.assertEqual(comfy._find_output_file(history, '', video_only=True)['filename'], 'clip_00001.mp4')
        self.assertEqual(comfy._find_output_file(history, '9', video_only=True)['filename'], 'clip_00001.mp4')
        self.assertIsNone(comfy._find_output_file({'outputs': {'9': {'images': [{'filename': 'p.png'}]}}}, '',
                                                  video_only=True))


class RatioTests(unittest.TestCase):
    def test_nearest_ratio(self):
        self.assertEqual(video.nearest_ratio(1920, 1080), '16:9')
        self.assertEqual(video.nearest_ratio(1080, 1350), '3:4')
        self.assertEqual(video.nearest_ratio(1000, 1000), '1:1')


if __name__ == '__main__':
    unittest.main()
