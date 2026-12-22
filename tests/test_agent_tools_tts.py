"""Standalone TTS tool. No GPU, cloud or credits are used.

The real splitting, Qwen request/download code and cluster job code run; only the network layer
(requests / cloud client) and the local model process are faked."""
import asyncio
import io
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import wave

import requests
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient

from backend.app import agent_tools as tools
from backend.app import qwen_tts


def pcm_wav(samples, rate=24000):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(samples)
    return buffer.getvalue()


def tone(seconds=0.6, rate=24000) -> bytes:
    return pcm_wav(b''.join(struct.pack('<h', int(8000 * math.sin(i / 8))) for i in range(int(seconds * rate))), rate)


def write_wav(path: Path, seconds: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(tone(seconds))


def fake_local_synthesis(work: Path):
    chunks = json.loads((work / 'chunks.json').read_text(encoding='utf-8'))
    rows = []
    for index, text in enumerate(chunks, 1):
        name = f'seg_{index:03d}.wav'
        write_wav(work / 'segments' / name, 0.5)
        rows.append({'filename': name, 'text': text})
    (work / 'segments' / 'manifest.json').write_text(json.dumps({'segments': rows}, ensure_ascii=False), encoding='utf-8')


class Response:
    def __init__(self, status=200, payload=None, content=b''):
        self.status_code, self.payload, self.content = status, payload, content
        self.text = json.dumps(payload or {})

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def iter_content(self, chunk_size=1):
        yield self.content


class FakeQwen:
    """Counts synthesis POSTs; GET failures are scripted per call."""
    def __init__(self, post_script=(), get_script=(), long=False):
        self.posts, self.gets, self.long = 0, 0, long
        self.post_script, self.get_script = list(post_script), list(get_script)

    def post(self, url, **kwargs):
        self.posts += 1
        step = self.post_script.pop(0) if self.post_script else 'ok'
        if step == 'read_timeout':
            raise requests.ReadTimeout('read timed out')
        if step == 'unreachable':
            raise requests.ConnectionError('NewConnectionError: Failed to establish a new connection')
        if step == '429':
            return Response(429, {'code': 'Throttling', 'message': 'slow down'})
        if step in {'502', '504'}:
            return Response(int(step), {'code': 'Gateway', 'message': 'upstream'})
        if step == 'empty':
            return Response(200, {'output': {'audio': {}}, 'request_id': 'r1'})
        if step == 'refused':
            return Response(200, {'code': 'DataInspectionFailed', 'message': 'refused'})
        if step == 'ok_envelope':
            return Response(200, {'code': '200', 'message': 'OK', 'output': {}})
        if step == 'refused_empty_audio':
            return Response(200, {'code': 'DataInspectionFailed', 'message': 'refused', 'output': {'audio': {}}})
        return Response(200, {'output': {'audio': {'url': 'https://audio.invalid/a.wav'}}})

    def get(self, url, **kwargs):
        self.gets += 1
        step = self.get_script.pop(0) if self.get_script else 'ok'
        if step == 'timeout':
            raise requests.ReadTimeout('download timed out https://audio.invalid/a.wav?signature=secret')
        if step == 'expired':
            return Response(403)
        if isinstance(step, bytes):
            return Response(200, content=step)
        if step == 'partial':
            whole = tone(2.0)
            return Response(200, content=whole[:len(whole) // 5])  # the process died mid-download
        return Response(200, content=tone(2.0 if self.long else 0.6))


class FakeCloud:
    """Cloud API double: idempotent on the key like the deployed service."""
    def __init__(self, fail_first_get=False, lose_create_response=False, final_status='completed', cancel_answer='cancelled',
                 queue_full_first=False, refuse_first='', unreachable_first=False, list_fails=False,
                 account='acct-A'):
        self.creates, self.keys, self.jobs, self.cancels, self.lists = 0, [], {}, 0, 0
        self.queue_full_first = queue_full_first
        self.refuse_first, self.unreachable_first, self.list_fails = refuse_first, unreachable_first, list_fails
        self.hold_create = None  # threading.Event: keeps a create request in flight
        self.final_status, self.cancel_answer = final_status, cancel_answer
        self.fail_first_get, self.lose_create_response = fail_first_get, lose_create_response
        self.config = type('C', (), {'configured': True, 'base_url': 'https://cluster.invalid/api/v1',
                                    'max_wait_seconds': 30, 'poll_interval': 0.01})()
        signed_in = type('Session', (), {'user': {'id': account, 'email': f'{account}@example.com'}})()
        self.sessions = type('S', (), {'get': lambda self, user: signed_in})()

    def create_job(self, payload, *, idempotency_key):
        self.keys.append(idempotency_key)
        from backend.app.cloud_client import CloudApiError
        if self.queue_full_first:
            self.queue_full_first = False
            raise CloudApiError('Queue quota exceeded', status_code=429)
        if self.refuse_first:
            message, self.refuse_first = self.refuse_first, ''
            raise CloudApiError(message, status_code=429)
        if self.unreachable_first:  # the request never reached the cluster
            self.unreachable_first = False
            raise requests.ConnectionError('connection refused before sending')
        if self.hold_create is not None:
            self.hold_create.wait(5)
        if idempotency_key not in self.jobs:
            self.creates += 1
            self.jobs[idempotency_key] = {'job_id': 'J1', 'status': 'queued', 'chunks': len(payload['chunks'])}
        if self.lose_create_response:
            self.lose_create_response = False
            raise requests.ReadTimeout('create response lost')
        return dict(self.jobs[idempotency_key])

    def list_jobs(self, *, page=1, page_size=20, status=None):
        self.lists += 1
        if self.list_fails:
            raise requests.ConnectionError('cluster unreachable')
        rows = [{'job_id': job['job_id'], 'client_job_id': key, 'status': 'queued'} for key, job in self.jobs.items()]
        return {'items': rows[(page - 1) * page_size: page * page_size], 'page': page, 'page_size': page_size,
                'total': len(rows)}

    def get_job(self, job_id):
        if self.fail_first_get:
            self.fail_first_get = False
            raise RuntimeError('network down while polling')
        total = next(iter(self.jobs.values()))['chunks']
        if self.final_status == 'running':
            return {'job_id': job_id, 'status': 'running', 'progress': 30}
        if self.final_status != 'completed':
            return {'job_id': job_id, 'status': self.final_status, 'error': {'message': self.final_status}}
        return {'job_id': job_id, 'status': 'completed', 'progress': 100,
                'result': {'chunks': [{'index': i, 'audio_url': f'/a/{i}'} for i in range(total)]}}

    def download_to(self, url, destination, **kwargs):
        destination.write_bytes(tone())

    def cancel_job(self, job_id):
        from backend.app.cloud_client import CloudApiError
        self.cancels += 1
        if self.cancel_answer == 'error':
            raise CloudApiError('cancel not delivered', status_code=503)
        if self.cancel_answer == 'cancelled':
            self.final_status = 'cancelled'
        return {'job_id': job_id, 'status': self.cancel_answer}


class PureTests(unittest.TestCase):
    def test_qwen_onset_only_trims_whole_leading_zero_frames_and_keeps_pauses(self):
        from module1_agent_director import _normalize_qwen_audio

        with tempfile.TemporaryDirectory() as directory:
            src, out = Path(directory) / 'raw.wav', Path(directory) / 'processed.wav'
            for lead_ms, first in ((0, 1), (10, -1), (300, 64), (1040, 256)):
                with self.subTest(lead_ms=lead_ms, first=first):
                    # 45 ms weak burst, 250 ms pause, 480 ms strong burst, 420 ms tail.
                    # 256 has a zero low byte and must not be counted as a silent frame.
                    rest = (struct.pack('<hh', first, -first) * (45 * 12) + bytes(250 * 48)
                            + struct.pack('<hh', 6000, -6000) * (480 * 12) + bytes(420 * 48))
                    src.write_bytes(pcm_wav(bytes(lead_ms * 48) + rest))
                    _normalize_qwen_audio(src, out, preserve_onset=True)
                    with wave.open(str(out), 'rb') as result:
                        self.assertEqual(result.getparams()[:3], (1, 2, 24000))
                        self.assertEqual(result.readframes(result.getnframes()), bytes(min(lead_ms, 30) * 48) + rest)

    def test_qwen_legacy_default_keeps_original_ffmpeg_filter(self):
        from module1_agent_director import _normalize_qwen_audio

        with tempfile.TemporaryDirectory() as directory:
            src, out = Path(directory) / 'raw.wav', Path(directory) / 'processed.wav'
            src.write_bytes(tone())
            with patch('module1_agent_director.subprocess.run', wraps=subprocess.run) as run:
                _normalize_qwen_audio(src, out)
            args = run.call_args.args[0]
            self.assertEqual(args[args.index('-af') + 1],
                             'silenceremove=start_periods=1:start_duration=0.10:start_threshold=-45dB:stop_periods=0')

    def test_progress_write_failure_keeps_monitoring_local_child(self):
        with patch.object(tools.subprocess, 'Popen') as popen, \
                patch.object(tools, 'write_state', side_effect=[PermissionError('locked'), None]) as write:
            proc = popen.return_value
            proc.stdout = ['[DRAMA3] 本地配音 1/2 完成', '[DRAMA3] 本地配音 2/2 完成']
            proc.returncode = 0
            tools._run_local(['test'], {'folder': Path('unused'), 'total_chunks': 2})
            self.assertEqual([call.kwargs['done_chunks'] for call in write.call_args_list], [1, 2])
            proc.wait.assert_called_once_with()

    def test_reports_only_completed_chunks_from_director(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tools.subprocess, 'Popen') as popen:
            proc = popen.return_value
            proc.stdout = ['[DRAMA3] 本地配音 1/3 完成', '[TTS_PROGRESS] 配音进度 2/3：原文第 2 句已生成',
                           '[DRAMA3] 本地配音 1/3 完成', '[DRAMA3] 本地配音 3/4 完成']
            proc.returncode = 0
            tools._run_local(['test'], {'folder': Path(tmp), 'total_chunks': 3})
            state = tools.read_state(Path(tmp))
            self.assertEqual(state['done_chunks'], 2)
            self.assertGreater(state['last_chunk_at'], 0)

    def test_split_sentences(self):
        self.assertEqual(tools.split_sentences('第一句。第二句！\n第三句？好。'), ['第一句。', '第二句！', '第三句？好。'])
        self.assertEqual(tools.split_sentences('……'), [])

    def test_assemble_timings_include_pauses(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            write_wav(root / 'a.wav', 1.0)
            write_wav(root / 'b.wav', 2.0)
            timings = tools.assemble([root / 'a.wav', root / 'b.wav'], root / 'out.wav', 0.5)
            self.assertEqual(timings, [{'start': 0.0, 'end': 1.0}, {'start': 1.5, 'end': 3.5}])

    def test_qwen_long_sentence_is_split_by_bytes_and_maps_back(self):
        sentence = '这是一个很长的句子，' * 20 + '结束。'   # 203 characters, about 609 bytes
        chunks, positions = tools.plan_chunks([sentence, '短句。'], 'qwen')
        self.assertTrue(all(len(c.encode('utf-8')) <= tools.QWEN_MAX_BYTES for c in chunks))
        self.assertEqual(''.join(chunks[p] for p in positions[1]), sentence)
        self.assertEqual(positions[2], [len(chunks) - 1])
        hard = '无标点' * 120
        self.assertEqual(''.join(tools.split_within(hard, 540, lambda v: len(v.encode('utf-8')))), hard)

    def test_cluster_plan_needs_no_local_model_and_respects_20_chunks(self):
        with patch('backend.app.tts_segmentation.build_indextts25_token_counter', side_effect=OSError('no vocab')):
            chunks, _ = tools.plan_chunks([f'第{i}句。' for i in range(20)], 'cluster')
            self.assertEqual(len(chunks), 20)
            with self.assertRaisesRegex(ValueError, '最多 20 段'):
                tools.plan_chunks([f'第{i}句。' for i in range(21)], 'cluster')
            long = '很长，' * 400                       # 1200 characters in one sentence
            chunks, positions = tools.plan_chunks([long], 'cluster')
            self.assertEqual(len(chunks), 2)
            self.assertEqual(positions[1], [0, 1])
            self.assertTrue(all(len(c) <= 1000 for c in chunks))


class QwenAdapterTests(unittest.TestCase):
    def run_qwen(self, fake):
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict('os.environ', {'DASHSCOPE_API_KEY': 'k'}), \
                patch.object(qwen_tts.requests, 'post', fake.post), patch.object(qwen_tts.requests, 'get', fake.get):
            qwen_tts.synthesize_to_file(text='你好。', destination=Path(folder) / 'a.wav')

    def test_download_retry_never_resynthesizes(self):
        fake = FakeQwen(get_script=['timeout', 'timeout'])
        self.run_qwen(fake)
        self.assertEqual((fake.posts, fake.gets), (1, 3))

    def test_timeout_after_send_is_not_resent(self):
        fake = FakeQwen(post_script=['read_timeout'])
        with self.assertRaisesRegex(qwen_tts.QwenTtsError, '没有自动重发'):
            self.run_qwen(fake)
        self.assertEqual(fake.posts, 1)

    def test_gateway_errors_are_unknown_and_not_resent(self):
        for code in ('502', '504'):
            with self.subTest(code=code):
                fake = FakeQwen(post_script=[code])
                with self.assertRaises(qwen_tts.QwenTtsUnknown):
                    self.run_qwen(fake)
                self.assertEqual(fake.posts, 1)

    def test_expired_link_is_reported_without_the_link(self):
        fake = FakeQwen(get_script=['expired'])
        with self.assertRaises(qwen_tts.QwenTtsDownloadError) as caught:
            self.run_qwen(fake)
        self.assertTrue(caught.exception.expired)
        self.assertNotIn('audio.invalid', str(caught.exception))
        self.assertEqual(fake.posts, 1)

    def test_success_without_audio_is_unknown_but_refusal_is_not(self):
        fake = FakeQwen(post_script=['empty'])
        with self.assertRaises(qwen_tts.QwenTtsUnknown):
            self.run_qwen(fake)
        fake = FakeQwen(post_script=['refused'])
        with self.assertRaises(qwen_tts.QwenTtsError) as caught:
            self.run_qwen(fake)
        self.assertNotIsInstance(caught.exception, qwen_tts.QwenTtsUnknown)

    def test_known_refusal_with_empty_audio_is_a_refusal(self):
        fake = FakeQwen(post_script=['refused_empty_audio'])
        with self.assertRaises(qwen_tts.QwenTtsError) as caught:
            self.run_qwen(fake)
        self.assertNotIsInstance(caught.exception, qwen_tts.QwenTtsUnknown)

    def test_success_code_envelope_without_audio_is_unknown(self):
        fake = FakeQwen(post_script=['ok_envelope'])
        with self.assertRaises(qwen_tts.QwenTtsUnknown):
            self.run_qwen(fake)
        self.assertEqual(fake.posts, 1)

    def gzip_response(self, body: bytes, *, truncate=False, encoding='gzip'):
        import gzip as gz
        import urllib3
        payload = gz.compress(body) if encoding == 'gzip' else body
        sent = payload[:len(payload) // 2] if truncate else payload
        raw = urllib3.HTTPResponse(body=io.BytesIO(sent), headers={'Content-Encoding': encoding,
                                   'Content-Length': str(len(payload))}, status=200, preload_content=False,
                                   decode_content=True)
        response = requests.Response()
        response.raw, response.status_code = raw, 200
        response.headers = requests.structures.CaseInsensitiveDict(raw.headers)
        return response

    def test_complete_gzip_download_is_accepted(self):
        whole = tone(2.0)
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(qwen_tts.requests, 'get', side_effect=lambda *a, **k: self.gzip_response(whole)):
            target = Path(folder) / 'a.wav'
            qwen_tts.fetch_audio({'url': 'https://audio.invalid/a.wav'}, target)
            self.assertEqual(target.read_bytes(), whole)

    def test_truncated_identity_download_is_rejected(self):
        whole = tone(2.0)
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(qwen_tts.requests, 'get',
                             side_effect=lambda *a, **k: self.gzip_response(whole, truncate=True, encoding='identity')):
            with self.assertRaises(qwen_tts.QwenTtsDownloadError):
                qwen_tts.fetch_audio({'url': 'https://audio.invalid/a.wav'}, Path(folder) / 'a.wav')

    def test_truncated_download_never_appears_under_the_final_name(self):
        fake = FakeQwen(get_script=['partial', 'partial', 'partial'])
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict('os.environ', {'DASHSCOPE_API_KEY': 'k'}), \
                patch.object(qwen_tts.requests, 'post', fake.post), patch.object(qwen_tts.requests, 'get', fake.get):
            target = Path(folder) / 'a.wav'
            with self.assertRaises(qwen_tts.QwenTtsDownloadError):
                qwen_tts.synthesize_to_file(text='你好。', destination=target)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_not_connected_and_throttled_are_retried(self):
        fake = FakeQwen(post_script=['unreachable', '429'])
        self.run_qwen(fake)
        self.assertEqual(fake.posts, 3)


class ApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.user = 7
        for target, attr, value in ((tools, 'WORK_ROOT', self.root / 'agent_work'),
                                    (tools, 'require_user', lambda request: {'id': self.user})):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        tools._ACTIVE.clear()
        app = FastAPI()
        app.include_router(tools.router)
        self.client = TestClient(app)

    def post(self, **body):
        return self.client.post('/api/agent/tools/tts', json=body)

    def wait(self, task_id):
        for _ in range(400):
            state = self.client.get(f'/api/agent/tools/tts/{task_id}').json()
            if state['status'] not in {'queued', 'running'}:
                return state
            time.sleep(0.05)
        self.fail('task did not finish')

    def folder(self, task_id):
        return self.root / 'agent_work' / '7' / 'tools' / 'tts' / task_id

    # ---- local engines
    def test_waiting_and_busy_report_real_slot(self):
        busy, release = threading.Event(), threading.Event()

        def run(command, task):
            busy.set()
            release.wait(5)
            fake_local_synthesis(Path(command[command.index('--chunks-json') + 1]).parent)

        args = dict(engine='drama3', text='本机配音。', drama3_reference_text='参考原话。')
        with patch.object(tools, '_precheck'), patch.object(tools, '_run_local', side_effect=run):
            first = self.post(**args).json()['task_id']
            self.assertTrue(busy.wait(3))
            second = self.post(**args).json()['task_id']
            try:
                for _ in range(40):
                    state = tools._live_state(self.user, second)[1]
                    if state.get('queue_position'):
                        break
                    time.sleep(.02)
                self.assertEqual((state['phase'], state['queue_position'], state['gpu_task_id']),
                                 ('waiting_gpu', 1, first))
                current = tools._live_state(self.user, first)[1]
                self.assertEqual((current['resource'], current['phase'], current['done_chunks']),
                                 ('local_gpu', 'synthesizing', 0))
            finally:
                release.set()
                self.wait(first)
                self.wait(second)

    def test_original_and_emotion_takes_with_context_and_optional_music(self):
        from backend.app import editor
        url = '/api/agent/tools/tts/audition'
        commands = []
        def run(command, task):
            commands.append(command)
            work = Path(command[command.index('--chunks-json') + 1]).parent
            fake_local_synthesis(work)
            if len(commands) == 2:
                write_wav(work / 'segments' / 'seg_001.wav', .8)

        with patch.object(tools, '_precheck'), patch.object(tools, '_run_local', side_effect=run):
            first = self.post(engine='indextts25', text='第一句。第二句。第三句。', tts_voice_id='voice_02.wav').json()['task_id']
            original = self.wait(first)['result']
            saved = Path(original['file']).read_bytes()
            for invalid in ([{'index': 2, 'emotion_weight': .4}],
                            [{'index': 1, 'emotion': 'calm', 'text': '换词。'}],
                            [{'index': 1, 'emotion': 'happy'}, {'index': 2}],
                            [{'index': 2, 'emotion': 'unknown'}]):
                self.assertEqual(self.resume(first, retake_sentences=invalid).status_code, 422)
            second = self.resume(first, retake_sentences=[
                {'index': 2, 'emotion': 'happy', 'emotion_weight': .4}]).json()['task_id']
            alternative = self.wait(second)['result']
            self.assertEqual(alternative['duration_delta'], .3)
            self.assertEqual(commands[1][commands[1].index('--tts-emotion') + 1:], ['happy', '--tts-emotion-weight', '0.4'])
            self.assertIn('voice_02.wav', commands[1])
            third = self.resume(first, retake_sentences=[{'index': 2}]).json()['task_id']
            self.wait(third)
            changed = self.resume(first, retake_sentences=[{'index': 2, 'text': '换一句。'}]).json()['task_id']
            self.wait(changed)
            body = dict(task_id=first, candidates=[second, third], index=2)
            def listen(**kwargs):
                return self.client.post(url, json={**body, **kwargs})
            response = listen()
            self.assertEqual(response.status_code, 200, response.content[:200])
            self.assertEqual(response.headers['content-type'], 'audio/wav')
            with wave.open(io.BytesIO(response.content)) as audio:
                self.assertEqual(audio.getnframes(), int(7.8 * 24000))
            for bad in ({'candidates': [changed]}, {'candidates': [second, second]}, {'index': 3}, {'index': 0},
                        {'music_id': '../bgm.wav'}, {'candidates': [first]}):
                self.assertEqual(listen(**bad).status_code, 422)
            with patch.object(editor, 'EDITOR_DIR', self.root / 'editor'):
                write_wav(editor.user_upload_dir(7) / 'bgm.wav', 4)
                self.assertEqual(listen(music_id='bgm.wav', music_start_s=3).status_code, 422)
                mixed = listen(music_id='bgm.wav')
                self.assertEqual(mixed.status_code, 200, mixed.content[:200])
                self.assertEqual(len(mixed.content), len(response.content))
                self.assertNotEqual(mixed.content, response.content)
            self.assertEqual(len(commands), 4)
            self.assertEqual(Path(original['file']).read_bytes(), saved)
            self.user = 8
            self.assertEqual(listen().status_code, 422)

    def test_local_timeline_and_immutable_retake(self):
        batches = []

        def run(command, task):
            path = Path(command[command.index('--chunks-json') + 1])
            batches.append(json.loads(path.read_text('utf-8')))
            fake_local_synthesis(path.parent)
            if len(batches) == 2:
                write_wav(path.parent / 'segments' / 'seg_001.wav', .8)

        text = '  先看清，后判断。\r\n\n  短。接着继续。'
        with patch.object(tools, '_precheck'), patch.object(tools, '_run_local', side_effect=run):
            first = self.post(engine='drama3', text=text, drama3_reference_text='参考原话。',
                              paragraph_ids=['intro', 'chapter-1'], split_clauses=True).json()['task_id']
            state = self.wait(first)
            self.assertEqual(state['status'], 'completed', state)
            self.assertEqual((state['phase'], state['done_chunks'], state['total_chunks']), ('completed', 4, 4))
            self.assertGreater(state['last_chunk_at'], 0)
            before = state['result']
            self.assertEqual([p['paragraph_id'] for p in before['paragraphs']], ['intro', 'chapter-1'])
            for row in before['sentences']:
                for span in [row, *row['chunks']]:
                    self.assertEqual(text[span['char_start']:span['char_end']], span['text'])
            self.assertEqual(before['sentences'][0]['chunks'][1]['start'], .5)
            original = Path(before['file']).read_bytes()
            for bad in [[], [{'index': 4}], [{'index': 1}, {'index': 1}], [{'index': 1, 'text': '改变句数。分成两句。'}]]:
                self.assertEqual(self.resume(first, retake_sentences=bad).status_code, 422)
            self.assertEqual(self.resume(first, start_generation=True, retake_sentences=[{'index': 2}]).status_code, 422)
            self.assertEqual(self.resume(first, retake_sentences=[{'index': 2, 'emotion': 'calm'}]).status_code, 422)
            retake = self.resume(first, retake_sentences=[{'index': 2, 'text': '请重新说一遍。'}])
            self.assertEqual(retake.status_code, 200, retake.text)
            second = retake.json()['task_id']
            self.assertNotEqual(first, second)
            state = self.wait(second)
            self.assertEqual(state['status'], 'completed', state)
            self.assertEqual(batches[1], ['请重新说一遍。'])
            after = state['result']
            self.assertEqual(after['duration_delta'], .3)
            self.assertEqual(after['sentences'][1]['duration_delta'], .3)
            self.assertEqual(after['sentences'][2]['start_delta'], .3)
            self.assertEqual(after['sentences'][2]['paragraph_id'], 'chapter-1')
            self.assertEqual(Path(before['file']).read_bytes(), original)
            self.assertEqual([s['retaken'] for s in after['sentences']], [False, True, False])
            self.user += 1
            self.assertEqual(self.resume(first, retake_sentences=[{'index': 2}]).status_code, 404)

    def test_local_engine_end_to_end(self):
        seen = {}

        def run_local(command, task):
            seen['command'] = command
            fake_local_synthesis(Path(command[command.index('--chunks-json') + 1]).parent)
        with patch.object(tools, '_precheck'), patch.object(tools, '_run_local', side_effect=run_local), \
                patch('backend.app.tts_editor._build_regeneration_plan',
                      side_effect=lambda reading, engine: (list(reading.values()), {i: [i - 1] for i in reading}, {})):
            r = self.post(text='大家好。今天讲一个小知识！', engine='indextts25', sentence_pause=0.3).json()
            state = self.wait(r['task_id'])
        self.assertEqual(state['status'], 'completed', state)
        sentences = state['result']['sentences']
        self.assertEqual([s['text'] for s in sentences], ['大家好。', '今天讲一个小知识！'])
        self.assertAlmostEqual(sentences[1]['start'] - sentences[0]['end'], 0.3, places=2)
        self.assertFalse(state['paid'])
        self.assertEqual(self.client.get(f'/api/agent/tools/tts/{r["task_id"]}/audio').headers['content-type'], 'audio/wav')
        for _ in range(40):  # intermediate files are removed right after the final state is written
            if not (self.folder(r['task_id']) / 'work').exists():
                break
            time.sleep(0.05)
        self.assertFalse((self.folder(r['task_id']) / 'work').exists())

    def test_local_tasks_take_turns_on_the_gpu(self):
        running, peak = [0], [0]

        def run_local(command, task):
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            time.sleep(0.2)
            fake_local_synthesis(Path(command[command.index('--chunks-json') + 1]).parent)
            running[0] -= 1
        with patch.object(tools, '_precheck'), patch.object(tools, '_run_local', side_effect=run_local), \
                patch('backend.app.tts_editor._build_regeneration_plan',
                      side_effect=lambda reading, engine: (list(reading.values()), {i: [i - 1] for i in reading}, {})):
            ids = [self.post(text='一句话。', engine='indextts25').json()['task_id'] for _ in range(2)]
            states = [self.wait(i) for i in ids]
        self.assertEqual([s['status'] for s in states], ['completed', 'completed'])
        self.assertEqual(peak[0], 1)

    def test_cancel_during_merge_is_honoured(self):
        def synth(folder, user, task_id, data, chunks, task):
            files = []
            for i in range(len(chunks)):
                write_wav(folder / 'work' / f'c{i}.wav', 0.3)
                files.append(folder / 'work' / f'c{i}.wav')
            task['cancelled'] = True  # the stop arrives just after synthesis
            return files
        with patch.object(tools, '_precheck'), patch.object(tools, '_synthesize_local', side_effect=synth), \
                patch('backend.app.tts_editor._build_regeneration_plan',
                      side_effect=lambda reading, engine: (list(reading.values()), {i: [i - 1] for i in reading}, {})):
            task_id = self.post(text='一句话。', engine='indextts25').json()['task_id']
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'cancelled')
        self.assertFalse((self.folder(task_id) / 'audio.wav').exists())

    def test_kill_tree_stops_child_processes(self):
        import psutil
        script = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c","import time; time.sleep(60)"]); time.sleep(60)'
        process = subprocess.Popen([sys.executable, '-c', script])
        for _ in range(100):
            children = psutil.Process(process.pid).children(recursive=True)
            if children:
                break
            time.sleep(0.05)
        self.assertTrue(children)
        tools.kill_tree(process)
        self.assertFalse(any(c.is_running() and c.status() != psutil.STATUS_ZOMBIE for c in children))
        self.assertIsNotNone(process.poll())

    # ---- qwen
    def qwen_patches(self, fake):
        return (patch.dict('os.environ', {'DASHSCOPE_API_KEY': 'k'}),
                patch.object(qwen_tts.requests, 'post', fake.post), patch.object(qwen_tts.requests, 'get', fake.get))

    def test_qwen_reject_retired_voice_before_task_or_billing(self):
        fake = FakeQwen()
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            for voice in ('Maia', 'Vincent', 'Nofish', 'Ethan'):
                result = self.post(engine='qwen', text='测试。', qwen_voice=voice, qwen_instructions='慢一点')
                self.assertEqual(result.status_code, 422)
                self.assertIn('已下线', result.json()['detail'])
        self.assertEqual((fake.posts, fake.gets), (0, 0))

    def test_qwen_end_to_end_one_request_per_chunk(self):
        fake = FakeQwen(get_script=['timeout'])
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            r = self.post(text='大家好。今天讲一个小知识！', engine='qwen', qwen_voice='Cherry').json()
            state = self.wait(r['task_id'])
        self.assertEqual(state['status'], 'completed', state)
        self.assertTrue(state['paid'])
        self.assertEqual(fake.posts, 2)  # two sentences, the failed download was fetched again, not re-synthesized

    def test_qwen_weak_onset_survives_loudness_controls_and_final_assembly(self):
        def signal(ms, peak):
            return b''.join(struct.pack('<h', int(peak * math.cos(math.tau * i / 60))) for i in range(ms * 24))

        # -54 dBFS RMS followed by a much louder tone. Reject either a clipped
        # onset or padding with silence in place of the original weak signal.
        raw = bytes(300 * 48) + signal(180, 92) + signal(480, 5800) + bytes(420 * 48)
        fake = FakeQwen(get_script=[pcm_wav(raw)])
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            task = self.post(text='仅合成测试。', engine='qwen').json()['task_id']
            state = self.wait(task)
        self.assertEqual(state['status'], 'completed', state)
        self.assertAlmostEqual(state['result']['duration'], 1.110, delta=0.01)
        with wave.open(str(self.folder(task) / 'audio.wav'), 'rb') as audio:
            audio.setpos(60 * 24)
            weak_peak = max(abs(x[0]) for x in struct.iter_unpack('<h', audio.readframes(100 * 24)))
            audio.setpos(320 * 24)
            main_peak = max(abs(x[0]) for x in struct.iter_unpack('<h', audio.readframes(100 * 24)))
        self.assertGreater(weak_peak, 5)
        self.assertGreater(main_peak, weak_peak * 10)
        self.assertEqual((fake.posts, fake.gets), (1, 1))

    def test_qwen_digital_silence_is_not_success_and_resume_cannot_rebill(self):
        fake = FakeQwen(get_script=[pcm_wav(bytes(1200 * 48))])
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            task = self.post(text='仅合成测试。', engine='qwen').json()['task_id']
            state = self.wait(task)
            self.assertEqual(state['status'], 'failed', state)
            self.assertIn('全静音', state['error'])
            self.assertTrue((self.folder(task) / 'work/qwen/chunk_001.source.wav').is_file())
            self.client.post(f'/api/agent/tools/tts/{task}/resume', json={})
            self.assertEqual(self.wait(task)['status'], 'failed')
        self.assertEqual((fake.posts, fake.gets), (1, 1))

    def test_qwen_unknown_outcome_needs_explicit_resend(self):
        fake = FakeQwen(post_script=['ok', 'read_timeout'])
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            task_id = self.post(text='第一句。第二句。第三句。', engine='qwen').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'unknown')
            self.assertEqual(fake.posts, 2)
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'unknown')
            self.assertEqual(fake.posts, 2)  # nothing resent without consent
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={'resend_unknown': True})
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(fake.posts, 4)  # the unknown chunk once more and the third; the first is kept

    def test_qwen_download_exhausted_then_plain_resume_only_downloads(self):
        fake = FakeQwen(get_script=['timeout', 'timeout', 'timeout'])
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            task_id = self.post(text='只有一句话。', engine='qwen').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'failed')
            self.assertTrue(state['resume_available'])
            self.assertNotIn('audio.invalid', json.dumps(state, ensure_ascii=False))  # the signed link never leaks
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(fake.posts, 1)

    def test_qwen_post_processing_failure_resumes_without_network(self):
        import module1_agent_director as director
        fake = FakeQwen()
        original = director._normalize_qwen_audio
        calls = [0]

        def flaky(source, destination, **kwargs):
            self.assertIs(kwargs.get('preserve_onset'), True)
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError('ffmpeg busy')
            return original(source, destination, **kwargs)
        a, b, c = self.qwen_patches(fake)
        with a, b, c, patch.object(director, '_normalize_qwen_audio', side_effect=flaky):
            task_id = self.post(text='只有一句话。', engine='qwen').json()['task_id']
            self.assertEqual(self.wait(task_id)['status'], 'failed')
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual((fake.posts, fake.gets), (1, 1))

    def test_qwen_expired_link_needs_consent_to_pay_again(self):
        fake = FakeQwen(get_script=['expired'])
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            task_id = self.post(text='只有一句话。', engine='qwen').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'unknown')
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            self.assertEqual(self.wait(task_id)['status'], 'unknown')
            self.assertEqual(fake.posts, 1)
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={'resend_unknown': True})
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(fake.posts, 2)

    def test_qwen_success_without_audio_needs_consent(self):
        fake = FakeQwen(post_script=['empty'])
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            task_id = self.post(text='只有一句话。', engine='qwen').json()['task_id']
            self.assertEqual(self.wait(task_id)['status'], 'unknown')
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            self.assertEqual(self.wait(task_id)['status'], 'unknown')
            self.assertEqual(fake.posts, 1)
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={'resend_unknown': True})
            self.assertEqual(self.wait(task_id)['status'], 'completed')
        self.assertEqual(fake.posts, 2)

    def test_qwen_truncated_download_then_resume_gives_the_whole_sentence(self):
        fake = FakeQwen(get_script=['partial', 'partial', 'partial'], long=True)
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            task_id = self.post(text='只有一句话。', engine='qwen').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'failed')
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(fake.posts, 1)
        self.assertGreater(state['result']['duration'], 1.8)
        self.assertAlmostEqual(state['result']['sentences'][0]['end'], state['result']['duration'], places=2)

    def test_qwen_gateway_error_is_unknown(self):
        fake = FakeQwen(post_script=['504'])
        a, b, c = self.qwen_patches(fake)
        with a, b, c:
            task_id = self.post(text='只有一句话。', engine='qwen').json()['task_id']
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'unknown')
        self.assertEqual(fake.posts, 1)

    def test_qwen_without_key_is_refused_before_anything(self):
        with patch.dict('os.environ', {'DASHSCOPE_API_KEY': ''}):
            r = self.post(text='一句话。', engine='qwen')
        self.assertEqual(r.status_code, 422)
        self.assertFalse((self.root / 'agent_work').exists())

    # ---- cluster
    def cluster(self, fake):
        return patch('backend.app.cloud_client.cloud_client_for', return_value=fake)

    def test_cluster_without_local_model(self):
        fake = FakeCloud()
        with self.cluster(fake), patch('backend.app.tts_segmentation.build_indextts25_token_counter',
                                       side_effect=OSError('no vocab')):
            r = self.post(text='第一句。第二句。', engine='cluster', cluster_voice_id='v1')
            self.assertEqual(r.status_code, 200, r.text)
            state = self.wait(r.json()['task_id'])
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(fake.creates, 1)
        self.assertEqual(len(state['result']['sentences']), 2)

    def test_cluster_21_sentences_refused_before_billing(self):
        fake = FakeCloud()
        with self.cluster(fake):
            r = self.post(text=''.join(f'第{i}句话。' for i in range(21)), engine='cluster', cluster_voice_id='v1')
        self.assertEqual(r.status_code, 422)
        self.assertIn('20', r.json()['detail'])
        self.assertEqual(fake.creates, 0)

    def test_cluster_resume_after_failure_reuses_the_job(self):
        fake = FakeCloud(fail_first_get=True)
        with self.cluster(fake):
            task_id = self.post(text='第一句。第二句。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'failed')
            self.assertTrue(state['resume_available'])
            self.assertEqual(state['remote_job_id'], 'J1')
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual((fake.creates, len(fake.keys)), (1, 1))  # second run only queried the saved job

    def test_cluster_lost_create_response_resumes_with_the_same_key(self):
        fake = FakeCloud(lose_create_response=True)
        with self.cluster(fake):
            task_id = self.post(text='第一句。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(task_id)
            tools.write_state(self.folder(task_id), status='running')  # and OCV restarted
            state = self.client.get(f'/api/agent/tools/tts/{task_id}').json()
            self.assertEqual(state['status'], 'interrupted')
            self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(fake.creates, 1)
        self.assertEqual(len(set(fake.keys)), 1)  # the same idempotency key both times

    def test_cluster_ended_job_is_final(self):
        for remote in ('expired', 'failed', 'cancelled'):
            with self.subTest(remote=remote):
                fake = FakeCloud(final_status=remote)
                with self.cluster(fake):
                    task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
                    state = self.wait(task_id)
                    self.assertEqual(state['status'], 'cancelled' if remote == 'cancelled' else 'failed')
                    self.assertFalse(state['resume_available'])
                    self.assertEqual(self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={}).status_code, 409)

    def cancel_while_running(self, answer):
        fake = FakeCloud(final_status='running', cancel_answer=answer)
        with self.cluster(fake):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            for _ in range(200):
                if tools.read_state(self.folder(task_id)).get('remote_job_id'):
                    break
                time.sleep(0.02)
            self.client.post(f'/api/agent/tools/tts/{task_id}/cancel')
            state = self.wait(task_id)
            if answer != 'cancelled':
                fake.final_status = 'completed'  # the job carries on in the cloud and finishes
                self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
                state = (state, self.wait(task_id))
        return fake, state

    def test_cluster_confirmed_cancel_is_final(self):
        fake, state = self.cancel_while_running('cancelled')
        self.assertEqual((state['status'], state['resume_available']), ('cancelled', False))
        self.assertEqual(fake.cancels, 1)

    def test_cluster_unconfirmed_or_completed_cancel_keeps_the_job(self):
        for answer in ('error', 'completed', 'cancelling'):
            with self.subTest(answer=answer):
                fake, (stopped, final) = self.cancel_while_running(answer)
                self.assertEqual((stopped['status'], stopped['resume_available']), ('stopped', True))
                self.assertEqual(final['status'], 'completed', final)
                self.assertEqual(fake.creates, 1)

    def test_cluster_stopped_before_first_submission_is_final_and_free(self):
        import threading
        fake, release = FakeCloud(), threading.Event()

        def client_for(user):
            release.wait(5)  # the stop arrives before the paid create request
            return fake
        with patch('backend.app.cloud_client.cloud_client_for', side_effect=client_for):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            time.sleep(0.1)
            self.client.post(f'/api/agent/tools/tts/{task_id}/cancel')
            release.set()
            state = self.wait(task_id)
            self.assertEqual((state['status'], state['resume_available']), ('cancelled', False))
            self.assertIn('没有产生费用', state['error'])
            self.assertEqual(self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={}).status_code, 409)
        self.assertEqual(fake.creates, 0)

    def test_cluster_cancel_during_payload_building_never_sends(self):
        import threading
        from backend.app import cloud_tts
        fake, building, release = FakeCloud(), threading.Event(), threading.Event()
        original = cloud_tts.build_job_payload

        def slow_build(*args, **kwargs):
            building.set()
            release.wait(5)  # the stop arrives while the request is being prepared
            return original(*args, **kwargs)
        with self.cluster(fake), patch.object(cloud_tts, 'build_job_payload', side_effect=slow_build):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.assertTrue(building.wait(5))
            self.assertEqual(self.client.post(f'/api/agent/tools/tts/{task_id}/cancel').json()['status'], 'cancelling')
            release.set()
            state = self.wait(task_id)
        self.assertEqual((state['status'], state['resume_available']), ('cancelled', False))
        self.assertEqual((fake.creates, len(fake.keys), fake.cancels), (0, 0, 0))

    def test_cluster_queue_full_needs_consent_for_a_new_submission(self):
        fake = FakeCloud(queue_full_first=True)
        with self.cluster(fake):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual((state['status'], state['resume_kind']), ('failed', 'first_submit'))
            self.assertIn('没有扣积分', state['error'])
            r = self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
            self.assertEqual(r.status_code, 409)
            self.assertIn('第一次付费提交', r.json()['detail'])
            self.assertEqual(fake.creates, 0)
            r = self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={'start_generation': True})
            self.assertEqual(r.json()['resume_kind'], 'first_submit')
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(fake.creates, 1)
        self.assertEqual(len(set(fake.keys)), 1)  # the original request id: nothing existed under it

    def resume(self, task_id, **body):
        return self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json=body)

    def test_plain_continue_never_creates_without_a_job_id(self):
        cases = {'lost_answer': FakeCloud(lose_create_response=True),           # created, answer lost
                 'never_arrived': FakeCloud(unreachable_first=True),             # never reached the cluster
                 'queue_full': FakeCloud(refuse_first='Queue quota exceeded'),
                 'concurrent_full': FakeCloud(refuse_first='Concurrent job quota exceeded'),
                 'unreadable': FakeCloud(unreachable_first=True, list_fails=True)}
        for name, fake in cases.items():
            with self.subTest(case=name), self.cluster(fake):
                task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
                self.wait(task_id)
                before = fake.creates
                answer = self.resume(task_id)
                if answer.status_code == 200:
                    state = self.wait(task_id)
                self.assertEqual(fake.creates, before)  # a plain continue added no job
                if name == 'lost_answer':
                    self.assertEqual(state['status'], 'completed', state)  # found by its request id
                    self.assertEqual(fake.creates, 1)
                    continue
                state = self.client.get(f'/api/agent/tools/tts/{task_id}').json()
                if name in ('queue_full', 'concurrent_full'):
                    # Refused before any job existed: a plain continue is refused, nothing to look up.
                    self.assertEqual(state['resume_kind'], 'first_submit')
                    self.assertEqual(self.resume(task_id).status_code, 409)
                else:
                    # A send may have arrived: a plain continue only looks again (repeatable, read-only).
                    self.assertEqual(state['resume_kind'], 'lookup')
                    self.assertEqual(self.resume(task_id).status_code, 200)
                    self.wait(task_id)
                self.assertEqual(fake.creates, 0)
                if name == 'unreadable':
                    self.assertIn('无法确认', state['error'])
                # Only with explicit consent: re-send under the original request id.
                self.assertEqual(self.resume(task_id, start_generation=True).status_code, 200)
                fake.list_fails = False
                self.assertEqual(self.wait(task_id)['status'], 'completed')
                self.assertEqual((fake.creates, len(set(fake.keys))), (1, 1))

    def test_task_stays_on_the_cluster_account_that_sent_it(self):
        account_a = FakeCloud(lose_create_response=True, account='acct-A')
        account_b = FakeCloud(account='acct-B')
        current = {'client': account_a}
        with patch('backend.app.cloud_client.cloud_client_for', side_effect=lambda user: current['client']):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['cluster_account']['account_id'], 'acct-A')
            self.assertNotIn('access_token', json.dumps(state))
            current['client'] = account_b  # the user signs in to another cluster account
            for body in ({}, {'start_generation': True}):
                with self.subTest(body=body):
                    before = (self.folder(task_id) / 'state.json').read_text(encoding='utf-8')
                    answer = self.resume(task_id, **body)
                    self.assertEqual(answer.status_code, 409)
                    self.assertIn('切回原账号', answer.json()['detail'])
                    self.assertEqual((self.folder(task_id) / 'state.json').read_text(encoding='utf-8'), before)
            self.assertEqual((account_b.creates, account_b.lists, account_b.cancels), (0, 0, 0))
            current['client'] = account_a  # back on the original account: the lost job is found
            self.resume(task_id)
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(account_a.creates, 1)

    def test_cancel_after_restart_only_on_the_original_account(self):
        account_a, account_b = FakeCloud(fail_first_get=True, account='acct-A'), FakeCloud(account='acct-B')
        current = {'client': account_a}
        with patch('backend.app.cloud_client.cloud_client_for', side_effect=lambda user: current['client']):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(task_id)
            self.assertEqual(tools.read_state(self.folder(task_id))['remote_job_id'], 'J1')
            tools.write_state(self.folder(task_id), status='running')  # OCV restarted while the job runs
            current['client'] = account_b
            answer = self.client.post(f'/api/agent/tools/tts/{task_id}/cancel').json()
            self.assertIn('切回原账号', answer['message'])
            current['client'] = account_a
            answer = self.client.post(f'/api/agent/tools/tts/{task_id}/cancel').json()
        self.assertEqual(answer['status'], 'cancelled')
        self.assertEqual((account_a.cancels, account_b.cancels), (1, 0))

    def test_lookup_can_be_repeated_and_never_claims_no_charge(self):
        fake = FakeCloud(unreachable_first=True)
        with self.cluster(fake):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(task_id)
            for _ in range(2):  # "check again later" works and stays read-only
                self.assertEqual(self.resume(task_id).status_code, 200)
                state = self.wait(task_id)
                self.assertEqual((state['status'], state['resume_kind']), ('unknown', 'lookup'))
                self.assertNotIn('没有创建成功', state['error'])
                self.assertIn('不能据此认定没有扣积分', state['error'])
            self.assertEqual((fake.creates, fake.lists), (0, 2))
            self.assertEqual(self.resume(task_id, start_generation=True).status_code, 200)
            self.assertEqual(self.wait(task_id)['status'], 'completed')
        self.assertEqual((fake.creates, len(set(fake.keys))), (1, 1))

    def test_overlapping_confirmed_retries_cannot_corrupt_the_task(self):
        import threading
        fake = FakeCloud(refuse_first='Queue quota exceeded')
        with self.cluster(fake):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(task_id)
            fake.hold_create = threading.Event()
            fake.lose_create_response = True
            self.assertEqual(self.resume(task_id, start_generation=True).status_code, 200)
            for _ in range(200):
                if fake.creates:
                    break
                time.sleep(0.02)
            before = (self.folder(task_id) / 'state.json').read_text(encoding='utf-8')
            second = self.resume(task_id, start_generation=True)
            self.assertEqual(second.status_code, 409)
            self.assertEqual((self.folder(task_id) / 'state.json').read_text(encoding='utf-8'), before)
            fake.hold_create.set()
            state = self.wait(task_id)  # the answer of the created job is lost
            self.assertEqual(state['resume_kind'], 'lookup')
            self.resume(task_id)
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(fake.creates, 1)

    def test_resume_flags_must_match_the_task(self):
        fake = FakeCloud()
        with self.cluster(fake):
            cluster_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(cluster_id)
        tools.write_state(self.folder(cluster_id), status='failed', resume_available=True)
        fake_qwen = FakeQwen(post_script=['read_timeout'])
        a, b, c = self.qwen_patches(fake_qwen)
        with a, b, c:
            qwen_id = self.post(text='一句话。', engine='qwen').json()['task_id']
            self.wait(qwen_id)
        cluster_patch = self.cluster(fake)
        cluster_patch.start()
        self.addCleanup(cluster_patch.stop)
        for task_id, body, code in ((qwen_id, {'resend_unknown': True, 'start_generation': True}, 422),
                                    (cluster_id, {'resend_unknown': True}, 422),
                                    (qwen_id, {'start_generation': True}, 422),
                                    (cluster_id, {'start_generation': True}, 422)):  # cluster here is a plain query
            with self.subTest(task=task_id, body=body):
                before = (self.folder(task_id) / 'state.json').read_text(encoding='utf-8')
                self.assertEqual(self.resume(task_id, **body).status_code, code)
                self.assertEqual((self.folder(task_id) / 'state.json').read_text(encoding='utf-8'), before)
                self.assertNotIn((7, task_id), tools._ACTIVE)
        self.assertEqual((fake.creates, fake_qwen.posts), (1, 1))

    def test_legacy_state_with_a_remote_job_counts_as_submitted(self):
        fake = FakeCloud()
        with self.cluster(fake):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(task_id)
        folder = self.folder(task_id)
        state = tools.read_state(folder)
        for key in ('cluster_submit_started', 'cluster_submit_refused'):
            state.pop(key, None)
        state.update(status='running', remote_job_id='J1', remote_status='running')
        (folder / 'state.json').write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        state = self.client.get(f'/api/agent/tools/tts/{task_id}').json()
        self.assertEqual((state['status'], state['resume_available'], state['resume_kind']), ('interrupted', True, 'query'))

    def test_cluster_cancel_answered_failed_or_expired_is_final(self):
        for answer in ('failed', 'expired'):
            with self.subTest(answer=answer):
                fake = FakeCloud(final_status='running', cancel_answer=answer)
                with self.cluster(fake):
                    task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
                    for _ in range(200):
                        if tools.read_state(self.folder(task_id)).get('remote_job_id'):
                            break
                        time.sleep(0.02)
                    self.client.post(f'/api/agent/tools/tts/{task_id}/cancel')
                    state = self.wait(task_id)
                self.assertEqual((state['status'], state['resume_available']), ('failed', False))

    def test_cluster_restart_before_submission_is_not_resumable(self):
        fake = FakeCloud()
        with self.cluster(fake):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(task_id)
        folder = self.folder(task_id)
        tools.write_state(folder, status='running', cluster_submit_started=False, remote_job_id='', remote_status='')
        state = self.client.get(f'/api/agent/tools/tts/{task_id}').json()
        self.assertEqual((state['status'], state['resume_available']), ('interrupted', False))
        self.assertIn('没有产生费用', state['error'])

    def test_agent_default_voice_follows_the_shared_rule(self):
        with patch.dict('os.environ', {'INDEXTTS25_DEFAULT_VOICE': 'voice_03.wav'}):
            self.assertEqual(tools.default_voice(), 'voice_03.wav')
        with patch.dict('os.environ', {'INDEXTTS25_DEFAULT_VOICE': ''}):
            self.assertEqual(tools.default_voice(), 'ocv:male_baritone_narrator')

    def test_cluster_cancel_after_restart_reaches_the_cloud(self):
        fake = FakeCloud(fail_first_get=True)
        with self.cluster(fake):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(task_id)
            tools.write_state(self.folder(task_id), status='running')  # OCV restarted while the job runs
            answer = self.client.post(f'/api/agent/tools/tts/{task_id}/cancel').json()
            self.assertEqual(fake.cancels, 1)
            self.assertEqual(answer['status'], 'cancelled')
            state = self.client.get(f'/api/agent/tools/tts/{task_id}').json()
        self.assertEqual(state['status'], 'cancelled')
        self.assertFalse(state['resume_available'])

    # ---- isolation and input rules
    def test_other_users_cannot_touch_a_task(self):
        fake = FakeCloud()
        with self.cluster(fake):
            task_id = self.post(text='一句话。', engine='cluster', cluster_voice_id='v1').json()['task_id']
            self.wait(task_id)
        self.user = 8
        for method, suffix in (('get', ''), ('get', '/audio'), ('post', '/cancel'), ('post', '/resume')):
            with self.subTest(suffix=suffix):
                self.assertEqual(getattr(self.client, method)(f'/api/agent/tools/tts/{task_id}{suffix}').status_code, 404)

    def test_input_rules(self):
        self.assertEqual(self.post(text='……', engine='qwen').status_code, 422)
        self.assertEqual(self.post(text='一句。', engine='cluster').status_code, 422)  # needs a cluster voice
        self.assertEqual(self.post(text='一句。', engine='unknown').status_code, 422)
        self.assertEqual(self.post(text='这是完整的一句话。' * 100, engine='qwen').status_code, 422)
        self.assertEqual(self.post(text='一句。', engine='drama3', drama3_reference_text='长' * 600).status_code, 422)
        self.assertEqual(self.client.get('/api/agent/tools/tts/not-a-task').status_code, 400)
        self.assertEqual(self.client.get('/api/agent/tools/tts/tts_0123456789abcdef').status_code, 404)

    def test_drama3_without_reference_text_listens_to_the_voice_once(self):
        calls = []

        def transcribe(voice, cache_dir):
            calls.append(voice)
            return '这是参考音频里的原话。'

        def run_local(command, task):
            self.assertEqual(command[command.index('--drama3-reference-text') + 1], '这是参考音频里的原话。')
            fake_local_synthesis(Path(command[command.index('--chunks-json') + 1]).parent)
        with patch.object(tools, '_precheck'), patch.object(tools, '_run_local', side_effect=run_local), \
                patch('backend.app.voice_reference_text.reference_text_for', side_effect=transcribe), \
                patch('backend.app.indextts25_local.resolve_voice_reference', return_value=Path('voice.wav')), \
                patch('backend.app.tts_editor._build_regeneration_plan',
                      side_effect=lambda reading, engine: (list(reading.values()), {i: [i - 1] for i in reading}, {})):
            task_id = self.post(text='一句话。', engine='drama3').json()['task_id']
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(state['drama3_reference_text_used'], '这是参考音频里的原话。')
        self.assertEqual(len(calls), 1)

    def test_reference_text_is_cached_per_audio(self):
        from backend.app import voice_reference_text as vrt
        with tempfile.TemporaryDirectory() as folder:
            voice = Path(folder) / 'v.wav'
            voice.write_bytes(tone())
            runs = []

            def fake_run(command, **kwargs):
                runs.append(command)
                return subprocess.CompletedProcess(command, 0, stdout='log\nOCV_TEXT="大家好"\n', stderr='')
            with patch('backend.app.pipeline.resolve_asr_python', return_value=sys.executable), \
                    patch.object(vrt.subprocess, 'run', side_effect=fake_run):
                self.assertEqual(vrt.reference_text_for(voice, Path(folder) / 'cache'), '大家好')
                self.assertEqual(vrt.reference_text_for(voice, Path(folder) / 'cache'), '大家好')
        self.assertEqual(len(runs), 1)

    def test_recommended_voices_are_listed_resolvable_and_default(self):
        from backend.app.indextts25_local import load_indextts25_config, resolve_voice_reference, voice_presets
        body = self.client.get('/api/agent/tools/voices').json()['engines']['indextts25']
        names = {v['name'] for v in body['recommended']}
        self.assertTrue({'男中音解说', '气泡音男解说', '温柔女声', '可爱女声'} <= names)
        self.assertEqual(body['default'], 'ocv:male_baritone_narrator')
        self.assertEqual(tools.default_voice(), 'ocv:male_baritone_narrator')
        for voice in voice_presets()['voices']:
            path = resolve_voice_reference(load_indextts25_config(), voice['id'])
            with wave.open(str(path), 'rb') as audio:  # Drama 3 accepts 3–30 s references
                self.assertTrue(3 <= audio.getnframes() / audio.getframerate() <= 30)
        with self.assertRaises(ValueError):
            resolve_voice_reference(load_indextts25_config(), 'ocv:../../secret')

    def test_voice_discovery_checks_components_without_synthesis_or_fallback(self):
        with patch('backend.app.indextts25_local.load_indextts25_config') as index, \
             patch('backend.app.drama3_local.ready') as drama, \
             patch.object(tools, '_new_tts') as submit:
            index.return_value.ready = True
            drama.return_value = False
            engines = self.client.get('/api/agent/tools/voices').json()['engines']
            self.assertIs(engines['indextts25']['component_ready'], True)
            self.assertIs(engines['drama3']['component_ready'], False)
            index.side_effect = OSError('unreadable')
            drama.return_value = True
            engines = self.client.get('/api/agent/tools/voices').json()['engines']
            self.assertIsNone(engines['indextts25']['component_ready'])
            self.assertIs(engines['drama3']['component_ready'], True)
            self.assertNotIn('component_ready', engines['qwen'])
            submit.assert_not_called()

    def test_voices_lists_engines(self):
        body = self.client.get('/api/agent/tools/voices').json()
        self.assertEqual(set(body['engines']), set(tools.ENGINES))
        self.assertIn('voice_05.wav', body['engines']['indextts25']['voices'])
        self.assertIn('上传回执里的 id', body['upload_hint'])
        qwen = {v['id']: v for v in body['engines']['qwen']['voices']}
        self.assertIn('新闻主持男声', qwen['Neil']['description'])
        self.assertFalse(qwen['Jennifer']['supports_instructions'])
        self.assertFalse(qwen['Vincent']['supports_instructions'])
        self.assertTrue(qwen['longshu_v3.1']['supports_instructions'])
        self.assertEqual(qwen['longshu_v3.1']['model'], 'qwen-audio-3.1-tts-flash')

    def test_uploaded_voices_newest_first_paginated_and_exact_even_beyond_first_page(self):
        root = self.root / 'editor' / 'user_7' / 'uploads'
        root.mkdir(parents=True)
        ids = [f'{i:010x}_sample.wav' for i in range(53)]
        for i, name in enumerate(ids):
            path = root / name
            path.touch()
            # The smallest ids are newest; equal times must not destabilize the page boundary.
            stamp = 1700000000 - (49 if i == 50 else i)
            os.utime(path, (stamp, stamp))
        (root / 'directory.wav').mkdir()
        (root / 'music.m4a').touch()
        url = '/api/agent/tools/voices'
        with patch('backend.app.db.db_status', return_value={'ready': False}):
            first = self.client.get(url).json()['engines']['indextts25']
            page = first['uploaded_page']
            self.assertEqual((page['total'], page['offset'], page['limit']), (53, 0, 50))
            self.assertTrue(page['truncated'])
            self.assertEqual(page['next_offset'], 50)
            self.assertEqual(first['uploaded'], [item['id'] for item in page['items']])
            self.assertEqual(page['items'][0], {'id': f'upload:{ids[0]}', 'name': 'sample.wav'})
            last = self.client.get(url, params={'offset': page['next_offset']}).json()['engines']['indextts25']
            self.assertCountEqual(first['uploaded'] + last['uploaded'], ['upload:' + name for name in ids])
            self.assertFalse(last['uploaded_page']['truncated'])
            self.assertIsNone(last['uploaded_page']['next_offset'])
            for lookup in (ids[-1], 'upload:' + ids[-1]):
                result = self.client.get(url, params={'upload_id': lookup}).json()['engines']['indextts25']
                self.assertEqual(result['uploaded_page']['total'], 1)
                self.assertEqual(result['uploaded'], ['upload:' + ids[-1]])

    def test_uploaded_voice_uses_receipt_id_for_both_local_engines_and_preserves_owner(self):
        from backend.app import db, editor, indextts25_local

        project = self.root.resolve()
        workspace = project / 'workspace'
        url = '/api/agent/tools/voices'
        with patch.object(tools, 'WORK_ROOT', workspace / 'agent_work'), patch.object(tools, 'PROJECT_ROOT', project), \
             patch.object(indextts25_local, 'PROJECT_ROOT', project), patch.object(indextts25_local, 'load_indextts25_config'), \
             patch.object(editor, 'EDITOR_DIR', workspace / 'editor'), patch.object(editor, 'PROJECT_ROOT', project), \
             patch.object(editor, 'record_media_asset') as record, patch.object(db, 'db_status', return_value={'ready': True}), \
             patch.object(db, 'list_media_assets') as assets, patch('backend.app.drama3_local.ready', return_value=True), \
             patch.object(tools, '_launch') as launch:
            ids = []
            for _ in range(2):
                upload = UploadFile(io.BytesIO(b'fake'), filename=r'C:\private\参考音.mp3')
                ids.append(asyncio.run(editor.save_upload(self.user, upload))['id'])
            assets.return_value = [call.kwargs for call in record.call_args_list]
            response = self.client.get(url)
            assets.assert_called_once_with(user_id=7, role='editor_upload')
            self.assertNotIn('private', response.text)
            self.assertNotIn('user_7', response.text)
            engines = response.json()['engines']
            self.assertIn('indextts25.uploaded_page', engines['drama3']['voices'])
            self.assertCountEqual(engines['indextts25']['uploaded_page']['items'],
                                  [{'id': 'upload:' + name, 'name': '参考音.mp3'} for name in ids])
            for engine in ('indextts25', 'drama3'):
                data = tools.TtsRequest(text='测试。', engine=engine, tts_voice_id='upload:' + ids[0])
                tools._precheck(data, self.user)
            self.user = 8
            other = self.client.get(url, params={'upload_id': ids[0]}).json()['engines']['indextts25']
            self.assertEqual(other['uploaded'], [])
            self.assertEqual(other['uploaded_page']['total'], 0)
            denied = self.post(text='测试。', engine='drama3', tts_voice_id='upload:' + ids[0])
            self.assertEqual(denied.status_code, 422)
            self.assertNotIn('user_8', denied.text)
            self.assertFalse(editor.user_upload_dir(8, create=False).exists())
            launch.assert_not_called()

    def test_uploaded_voice_query_is_read_only_and_bound_in_mcp_schema(self):
        from plugins.codex_bridge.ocv_mcp.contracts import bind

        bound, _ = bind(self.client.app.openapi())
        op, schema = bound['ocv_agent_tts_voices']
        self.assertEqual((op.method, op.access), ('GET', 'read'))
        query = schema['properties']['query']['properties']
        self.assertEqual(query['offset']['minimum'], 0)
        self.assertEqual((query['limit']['default'], query['limit']['maximum']), (50, 50))
        self.assertIn('result.data.asset.id', query['upload_id']['description'])
        for invalid in ({'offset': -1}, {'limit': 0}, {'limit': 51}, {'upload_id': 'upload:'},
                        {'upload_id': '../other.wav'}, {'upload_id': r'C:\private\other.wav'},
                        {'upload_id': 'https://invalid/other.wav'}, {'upload_id': 'track.m4a'}):
            with self.subTest(invalid=invalid):
                result = self.client.get(op.path, params=invalid)
                self.assertEqual(result.status_code, 422)
                self.assertNotIn('private', result.text)
        self.assertFalse((self.root / 'editor').exists())

    def test_uploaded_voice_missing_metadata_still_lists_ids_and_skips_linked_files(self):
        root = self.root / 'editor' / 'user_7' / 'uploads'
        root.mkdir(parents=True)
        (root / '1234567890_voice.FLAC').touch()
        (root / 'linked.wav').touch()
        lstat = Path.lstat

        def fake_link(path):
            info = lstat(path)
            if path.name == 'linked.wav':
                return os.stat_result((*info[:3], 2, *info[4:]))
            return info

        with patch.object(Path, 'lstat', fake_link), patch('backend.app.db.db_status', return_value={'ready': True}), \
             patch('backend.app.db.list_media_assets', side_effect=OSError('database unavailable')):
            response = self.client.get('/api/agent/tools/voices', params={'limit': 1})
        page = response.json()['engines']['indextts25']['uploaded_page']
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['items'], [{'id': 'upload:1234567890_voice.FLAC', 'name': 'voice.FLAC'}])


if __name__ == '__main__':
    unittest.main()
