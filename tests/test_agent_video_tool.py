"""Standalone image-to-video tool. Providers and ComfyUI are faked: no network, GPU or credits are used.

The personal-API path runs the real module6 provider.run state machine with fake submit/query/download,
so resubmission safety is tested on the same code the project uses."""
import io
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
import wave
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
        from backend.app import image_studio
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'agent_work'
        self.user = 7
        for target, attr, value in ((video, 'WORK_ROOT', self.root),
                                    (tools, 'WORK_ROOT', self.root),
                                    (image_studio, 'ROOT', self.root.parent / 'image_studio'),
                                    (comfy, 'ROOT', self.root.parent / 'comfyui'),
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

    def test_independent_h3_needs_explicit_intent_and_new_capabilities(self):
        from agent_h3_fixtures import mock_caps
        from types import SimpleNamespace
        capable = mock_caps()
        config = SimpleNamespace(base_url='https://synthetic.invalid/api/v1')
        sessions = SimpleNamespace(get=lambda _: SimpleNamespace(user={'id':'mock'}))
        client = SimpleNamespace(config=config, sessions=sessions, video_capabilities=lambda: capable)
        with patch.dict(os.environ, OCV_T_CLOUD_H3_ENABLED='1'), \
             patch.object(video.cloud, 'cloud_client_for', return_value=client), \
             patch.object(video, '_tela_access', return_value={'accepted': True}):
            endpoint = '/api/agent/tools/video/options'
            self.assertEqual(self.create(backend='cloud_h3').status_code, 422)
            options = self.client.get(endpoint).json()['cloud_h3']
            self.assertTrue(options['available'])
            self.assertEqual(set(options['examples']), {'lip', 'rhythm', 'image'})
            capable.update(node_ready=False)
            self.assertIn('节点未就绪', self.client.get(endpoint).json()['cloud_h3']['reason'])
            capable.clear()
            capable.update(audio_supported=True)
            self.assertFalse(self.client.get(endpoint).json()['cloud_h3']['available'])
            self.assertEqual(self.create(backend='cloud_h3', mode='lip').status_code, 422)
        self.assertFalse(list(self.root.rglob('vid_*')))

    def test_rejected_inputs_leave_nothing(self):
        for form in ({'backend': 'api', 'ratio': '5:4'}, {'backend': 'api', 'duration': '4.5'},
                     {'backend': 'api', 'duration': '3'}, {'backend': ' api'},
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


class TelaVoiceTests(Base):
    def test_human_gate_distinct_from_missing_models_and_personal_api(self):
        from backend.app import local_tela
        with patch.object(comfy, '_profiles', return_value=local_tela.profiles()), \
                patch.object(local_tela, 'inventory', return_value=([], [])), \
                patch.object(video, '_api_config', return_value=dict(CONFIG)), \
                patch('backend.app.h3_terms.status') as terms:
            for accepted, blocked, code in [(False, False, 'H3_CONFIRMATION_REQUIRED'),
                                            (False, True, 'H3_REGION_BLOCKED'), (True, False, 'H3_ACCEPTED')]:
                terms.return_value = dict(accepted=accepted, blocked=blocked, binding='private')
                data = self.client.get('/api/agent/tools/video/options').json()
                self.assertEqual(data['h3_access']['code'], code)
                self.assertEqual(data['h3_access']['needs_confirmation'], not (accepted or blocked))
                self.assertNotIn('private', str(data))
                self.assertTrue(data['api']['available'])
                for preset in data['comfyui']['presets']:
                    self.assertTrue(preset['installed'])
                    self.assertEqual(preset['available'], accepted)
                    if not blocked and not accepted:
                        self.assertIn('AI 助手 → MiniMax H3 使用条件', preset['reason'])

    def submit(self, voice, **overrides):
        from test_h3_prompt_authority import INLINE
        return self.client.post('/api/agent/tools/video',
            files={'file': ('image.png', png(), 'image/png'),
                   'reference_audio': ('voice.wav', voice, 'audio/wav')},
            data={'backend': 'comfyui', 'profile_id': 'ocv-h3-tela-42', 'resolution': '480p',
                  'prompt': INLINE, **overrides})

    @staticmethod
    def voice(seconds):
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as w:
            w.setparams((1, 2, 24000, 0, 'NONE', ''))
            w.writeframes(b'\x00\x00' * int(seconds * 24000))
        return buf.getvalue()

    def test_bad_voice_or_channel_never_launches(self):
        with patch.object(video, '_launch') as launch:
            for voice, form in [(b'broken', {}), (b'', {}), (self.voice(0.9), {}),
                                (self.voice(14.01), {}), (self.voice(2), {'duration': 3}),
                                (self.voice(2), {'backend': 'api'}), (self.voice(2), {'profile_id': 'external'}),
                                (self.voice(2), {'prompt': 'just talk'})]:
                response = self.submit(voice, **form)
                self.assertEqual(response.status_code, 422, response.text)
            launch.assert_not_called()
        self.assertFalse(list(self.root.rglob('vid_*')))

    def test_supported_recordings_and_missing_or_short_track(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for ext in ('wav', 'mp3', 'flac', 'ogg', 'm4a', 'aac'):
                with self.subTest(ext=ext):
                    source = folder / ('test.' + ext)
                    subprocess.run([ffmpeg_binary(), '-v', 'error', '-f', 'lavfi', '-i',
                                    'sine=frequency=440:duration=1.5', str(source)],
                                   stdin=subprocess.DEVNULL, check=True)
                    self.assertAlmostEqual(video._prepare_voice(folder, source.read_bytes()), 1.5, delta=.06)
                    (folder / 'narration.wav').unlink()
            raw = folder / 'clip.mp4'
            for content in (FakeProvider.clip, FakeProvider.mov):
                raw.write_bytes(content)
                with self.assertRaisesRegex(ValueError, '对口型成片'):
                    video._probe(raw, voice_duration=1.0)

    def test_tela_lipsync_both_recipes_keep_original_voice_and_trim_padding(self):
        from backend.app import managed_comfyui_worker as worker
        from backend.app.agent_shot_kit import _probe
        real_run = worker._run
        observed = []

        def run(argv, env, work, stop, timeout):
            if argv[-1] != 'raw.mp4':
                return real_run(argv, env, work, stop, timeout)
            observed.append((argv, (work / 'prompt.txt').read_text('utf-8')))
            with wave.open(str(work / 'voice.wav'), 'rb') as padded:
                self.assertGreater(padded.getnframes() / padded.getframerate(), 1.23)
            # Only replace GPU inference: a longer synthetic clip with a loud
            # tone that must NOT survive the real FFmpeg delivery step.
            subprocess.run([ffmpeg_binary(), '-v', 'error', '-f', 'lavfi', '-i',
                            'color=c=blue:s=1280x960:d=2:r=24', '-f', 'lavfi', '-i',
                            'sine=frequency=440:duration=2', '-preset', 'ultrafast', 'raw.mp4'],
                           cwd=work, check=True, stdin=subprocess.DEVNULL)

        with patch('backend.app.h3_terms.require'), patch('backend.app.local_tela.require_ready'), \
             patch.object(worker, 'require_ready'), patch.object(worker, '_run', side_effect=run), \
             patch('backend.app.managed_comfyui.standalone_gpu_lease'):
            for recipe in ('42', '63'):
                response = self.submit(self.voice(1.23), profile_id='ocv-h3-tela-' + recipe)
                self.assertEqual(response.status_code, 200, response.text)
                state = self.wait(response.json()['task_id'])
                self.assertEqual(state['status'], 'completed', state)
                self.assertFalse(state['paid'])
                self.assertTrue(state['lipsync'])
                argv, prompt = observed[-1]
                self.assertIn('voice.wav', argv)
                self.assertIn('lip-sync to <Audio 1>', prompt)
                self.assertIn('Silent generated soundtrack', prompt)
                self.assertIn('00:00-00:02', prompt)
                self.assertEqual(state['result']['voice_duration'], 1.23)
                batch = self.client.get('/api/agent/tools/video/assets/list',
                                        params={'ids': state['task_id']}).json()['items'][0]
                self.assertEqual(batch['result']['audio_source'], 'original')
                self.assertEqual(batch['result']['recommended_trim'], {'start': 0, 'end': 1.23})
                clip = Path(state['result']['file'])
                streams = _probe(clip)['streams']
                self.assertEqual([s['codec_type'] for s in streams], ['video', 'audio'])
                self.assertAlmostEqual(float(streams[0]['duration']), 1.23, delta=1/24)
                self.assertAlmostEqual(float(streams[1]['duration']), 1.23, delta=.002)
                pcm = subprocess.check_output([ffmpeg_binary(), '-v', 'error', '-i', str(clip),
                                               '-map', '0:a', '-f', 's16le', '-'], stdin=subprocess.DEVNULL)
                self.assertTrue(pcm)
                self.assertFalse(any(pcm), 'model-generated tone leaked into silent narration')


class TelaQueueTests(Base):
    def setUp(self):
        super().setUp()
        for stub in (patch('backend.app.h3_terms.require'), patch('backend.app.local_tela.require_ready'),
                     patch.dict(os.environ, OCV_AGENT_TELA_QUEUE_LIMIT='20')):
            stub.start()
            self.addCleanup(stub.stop)
        self.release = threading.Event()
        self.entered = threading.Event()
        self.order = []
        self.observed_overlap = False
        self.gate = threading.Lock()

    def enqueue(self, index):
        from test_h3_prompt_authority import INLINE
        return self.create(backend='comfyui', profile_id='ocv-h3-tela-' + ('42' if index % 2 else '63'),
                           prompt=INLINE, duration='2')

    def current(self, task_id):
        return self.client.get(f'/api/agent/tools/video/{task_id}').json()

    def stop(self, task_id):
        return self.client.post(f'/api/agent/tools/video/{task_id}/cancel')

    def render(self, user, profile_id, **kw):
        if not self.gate.acquire(blocking=False):
            self.observed_overlap = True
            raise RuntimeError('concurrent render')
        try:
            self.order.append(kw['output_path'].parent.name)
            now = time.time()
            kw['tela_progress'](phase='sampling', heartbeat_at=now, last_progress_at=now - 2, progress='采样')
            self.entered.set()
            if not self.release.wait(15):
                raise RuntimeError('test timeout')
            if kw['should_stop']():
                raise comfy.ComfyUIStopped('stopped during sampling')
            kw['output_path'].write_bytes(FakeProvider.clip)
        finally:
            self.gate.release()

    def test_fifo_cancel_append_two_recipes_and_live_inventory(self):
        with patch.object(comfy, 'run_video_profile', side_effect=self.render):
            ids = []
            try:
                ids.append(self.enqueue(0).json()['task_id'])
                self.assertTrue(self.entered.wait(3))
                ids.extend(self.enqueue(i).json()['task_id'] for i in range(1, 10))
                states = [self.current(i) for i in ids]
                self.assertEqual([s['status'] for s in states], ['running'] + 9 * ['queued'])
                self.assertEqual([s['queue_position'] for s in states], list(range(10)))
                self.assertEqual(states[0]['phase'], 'sampling')
                self.assertGreater(states[0]['heartbeat_at'], states[0]['last_progress_at'])
                with video._LOCK:
                    self.assertEqual(video._tela_capacity(), dict(
                        running=1, waiting=9, waiting_limit=20, concurrency=1, available_slots=11))
                self.assertEqual(self.stop(ids[4]).json()['status'], 'cancelled')
                self.assertEqual(self.current(ids[5])['queue_position'], 4)
                ids.append(self.enqueue(10).json()['task_id'])
                self.assertEqual(self.current(ids[-1])['queue_ahead'], 9)
                batch = self.client.get('/api/agent/tools/video/assets/list', params={'ids': ','.join(ids)}).json()
                self.assertEqual(batch['items'][0]['phase'], 'sampling')
                self.assertEqual(batch['items'][4]['status'], 'cancelled')
                self.assertEqual(batch['items'][9]['queue_position'], 8)
                self.assertEqual(self.order, ids[:1])
            finally:
                self.release.set()
                if ids:
                    self.wait(ids[-1])
        self.assertFalse(self.observed_overlap)
        self.assertEqual(self.order, ids[:4] + ids[5:])
        self.assertNotIn('queue_position', self.current(ids[4]))
        self.assertTrue(all(self.current(i)['status'] == 'completed' for i in self.order))
        clip = self.client.get('/api/agent/tools/video/assets/list', params={'ids': ids[0]}).json()['items'][0]
        self.assertEqual(clip['input']['runtime'], 'tela')
        self.assertEqual(clip['result']['requested_duration'], 2)
        self.assertEqual(clip['result']['fps'], 25)
        self.assertEqual(clip['result']['frame_count'], 25)
        self.assertEqual(clip['result']['recommended_trim'], {'start': 0, 'end': 1})

    def test_cancel_running_keeps_slot_until_stopped_and_appends_in_order(self):
        with patch.object(comfy, 'run_video_profile', side_effect=self.render), \
                patch.object(comfy, 'cancel_prompt') as cancel_external:
            ids = [self.enqueue(0).json()['task_id']]
            try:
                self.assertTrue(self.entered.wait(3))
                ids.append(self.enqueue(1).json()['task_id'])
                self.assertEqual(self.stop(ids[0]).json()['status'], 'cancelling')
                self.assertTrue(self.current(ids[0])['cancel_requested'])
                ids.extend(self.enqueue(i).json()['task_id'] for i in (2, 3))
                self.assertEqual([self.current(i)['queue_position'] for i in ids], [0, 1, 2, 3])
                self.assertEqual(self.order, ids[:1])
            finally:
                self.release.set()
                self.wait(ids[-1])
            cancel_external.assert_not_called()
        self.assertFalse(self.observed_overlap)
        self.assertEqual(self.order, ids)
        self.assertEqual([self.current(i)['status'] for i in ids], ['cancelled'] + 3 * ['completed'])

    def test_actual_stream_clock_and_trim_do_not_guess_frames(self):
        raw = {'avg_frame_rate': '24/1', 'duration': '6.583333', 'nb_frames': '158'}
        self.assertEqual(video._clip_timing(raw, 6.584, 6), {
            'fps': 24, 'frame_count': 158, 'requested_duration': 6,
            'recommended_trim': {'start': 0, 'end': 6}})
        missing = video._clip_timing({'avg_frame_rate': '0/0', 'nb_frames': 'N/A'}, 1, 5)
        self.assertIsNone(missing['frame_count'])
        self.assertIsNone(missing['fps'])
        ticks = {'duration_ts': '48', 'time_base': '1/24'}
        self.assertEqual(video._clip_timing(ticks, 5, 4, has_audio=True)['recommended_trim']['end'], 2)
        self.assertIsNone(video._clip_timing({}, 5, 4, has_audio=True)['recommended_trim'])

    def test_atomic_last_slot_separate_from_external_and_account_isolated(self):
        with patch.dict(os.environ, OCV_AGENT_TELA_QUEUE_LIMIT='1'), \
                patch.object(comfy, 'run_video_profile', side_effect=self.render):
            first = self.enqueue(0).json()['task_id']
            last = first
            try:
                self.assertTrue(self.entered.wait(3))
                with ThreadPoolExecutor(max_workers=4) as pool:
                    responses = list(pool.map(self.enqueue, range(1, 5)))
                self.assertEqual(sorted(r.status_code for r in responses), [200, 422, 422, 422])
                last = next(r.json()['task_id'] for r in responses if r.status_code == 200)
                self.assertTrue(all('未创建任务' in r.json()['detail'] for r in responses if r.status_code == 422))
                self.assertEqual(len(list(self.root.rglob('vid_*'))), 2)
                self.user = 8
                self.assertEqual(self.stop(last).status_code, 404)
                self.user = 7
                # The normal external workflow cap is independent in both directions.
                with video._LOCK:
                    for i in range(video.COMFY_ACTIVE_PER_USER):
                        video._ACTIVE[(7, str(i))] = {'backend': 'comfyui'}
                    self.assertEqual(video._tela_capacity()['waiting'], 1)
                with patch.object(comfy, 'video_profile', return_value={
                        'id': 'external', 'mappings': {'image': {'node_id': 'x', 'input_name': 'image'}}}):
                    rejected = self.create(backend='comfyui', profile_id='external')
                    self.assertIn('外接工作流已有 3 条', rejected.json()['detail'])
                self.assertEqual(self.stop(last).json()['status'], 'cancelled')
                last = self.enqueue(6).json()['task_id']
            finally:
                self.user = 7
                self.release.set()
                self.wait(last)
                with video._LOCK:
                    for i in range(video.COMFY_ACTIVE_PER_USER):
                        video._ACTIVE.pop((7, str(i)), None)
        self.assertEqual(self.order, [first, last])

    def test_restart_does_not_publish_a_running_phase_or_requeue(self):
        task_id = 'vid_' + 'a' * 16
        folder = video._folder(7, task_id)
        folder.mkdir(parents=True)
        for phase in ('queued', 'sampling'):
            video._write(folder, task_id=task_id, backend='comfyui', runtime='tela', phase=phase,
                         status='queued' if phase == 'queued' else 'running', created_at=time.time())
            with patch.object(video, '_launch') as launch:
                state = self.current(task_id)
                self.assertEqual((state['status'], state['phase']), ('interrupted', 'interrupted'))
                self.assertFalse(state['resume_available'])
                self.assertEqual(self.client.post(f'/api/agent/tools/video/{task_id}/resume').status_code, 409)
                launch.assert_not_called()
        video._write(folder, created_at='damaged')
        batch = self.client.get('/api/agent/tools/video/assets/list', params={'ids': task_id})
        self.assertEqual(batch.json()['missing_ids'], [task_id])

    def test_waiting_for_shared_gpu_is_not_running_or_cancelled_globally(self):
        from backend.app import managed_comfyui as gpu, managed_comfyui_worker as worker
        with patch.object(worker, 'require_ready'), patch.object(worker, '_run') as model, \
                patch.object(comfy, 'cancel_prompt') as cancel_external, gpu.standalone_gpu_lease():
            task_id = self.enqueue(0).json()['task_id']
            for _ in range(150):
                state = self.current(task_id)
                if state.get('last_progress_at'):
                    break
                time.sleep(.02)
            self.assertEqual((state['status'], state['phase'], state['queue_position']), ('queued', 'waiting_gpu', 1))
            self.assertTrue(state['heartbeat_at'])
            self.assertEqual(self.stop(task_id).json()['status'], 'cancelling')
            self.assertEqual(self.wait(task_id)['status'], 'cancelled')
            cancel_external.assert_not_called()
            model.assert_not_called()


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
