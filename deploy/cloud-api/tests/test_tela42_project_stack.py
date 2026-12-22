"""Offline: ordinary project → FastAPI → SQL wallet/queue → simulated GPU → real FFmpeg.

Uses the same in-process wire and private GPU stub as test_tela42_stack, but
the project routes, on-disk snapshots and final narration are the real ones.
No MCP submission, external model call, credentials or network are required.
"""
import base64
import cmath
from decimal import Decimal
import hashlib
import io
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

import test_tela42_stack as stack
from app.cloud_video_worker import H3Queue
from app.models import WalletLedger
from backend.app import agent_cloud_h3, cloud_video, h3_prompt_agent as pe
from backend.app import video_export, video_generation as vg, video_studio as studio
from backend.app.cloud_client import CloudAuthSession, CloudConfig
from agent_h3_fixtures import PROMPT
from test_agent_h3_media import card, movie, voice


class ProjectStack(unittest.TestCase):
    wire = stack.Stack.wire

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            movie(Path(tmp), size=(640, 384), seconds=4)
            cls.mp4 = (Path(tmp) / 'raw.mp4').read_bytes()

    def setUp(self):
        self.api = stack.server.TelaTests()
        self.api.setUp()
        self.addCleanup(self.api.tearDown)
        os.environ.update(CLOUD_VIDEO_TELA42_RESOLUTIONS='640x384', OCV_T_CLOUD_H3_ENABLED='0')
        self.node = stack.Native(self.mp4)
        self.queue = H3Queue(self.node, self.api.sessions)
        self.orders, self.drop_http = [], False
        self.base = 'https://isolated.invalid/api/v1'
        session = CloudAuthSession(self.api.headers['Authorization'].split()[1],
                                   '', time.time() + 3600, {'id': 'member'})
        store = SimpleNamespace(get=lambda _: session, lock_for=lambda _: threading.RLock())
        shared = agent_cloud_h3._OneShot(9, config=CloudConfig(self.base), session_store=store)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for mock in (
                patch.object(studio, 'ROOT', self.root / 'projects'),
                patch.object(video_export, 'PROJECT_ROOT', self.root),
                patch.object(studio, 'require_user', return_value={'id': 9}),
                patch('backend.app.h3_terms.require'),
                patch.object(cloud_video, 'cloud_client_for', return_value=shared),
                patch.object(agent_cloud_h3, 'cloud_client_for', return_value=shared),
                patch.object(studio, 'project_language_scope', side_effect=AssertionError('must reuse cache')),
                patch('requests.sessions.Session.request', side_effect=AssertionError('offline only')),
                patch('requests.request', side_effect=self.wire)):
            mock.start()
            self.addCleanup(mock.stop)
        app = FastAPI()
        app.include_router(vg.router)
        self.local = TestClient(app)
        self.addCleanup(self.local.close)
        self.folder = studio.directory(9, 'a' * 32)
        self.folder.mkdir(parents=True)

    def project(self, mode):
        audio, lip = mode != 'image', mode == 'lip'
        core = card()
        (self.folder / 'core.png').write_bytes(core)
        (self.folder / 'master.wav').write_bytes(voice(3 * 48000))
        (self.folder / 'line.srt').write_text('1\n00:00:00,000 --> 00:00:02,900\nReady.\n', encoding='utf-8')
        shot = dict(id='s1', kind='video', start=0, end=3, duration=3, generation_duration=4,
                    image='core.png', image_status='completed', video_status='pending',
                    reference_audio_lipsync=lip, video_prompt='The boat turns gently.',
                    source_subtitles=[dict(text='Ready.')], h3_cache_version=2)
        effective = vg.enforce_no_auto_subtitles(shot['video_prompt'])
        if audio:
            effective = vg._prompt_with_reference_audio(effective, lipsync=lip)
            shot['reference_audio_digest'] = vg.shot_audio_digest(self.folder / 'master.wav', shot)
        if lip:
            effective += '\n【仅用于发音，不可上屏的台词】\nReady.'
        shot['h3_prompt'] = pe._validate(PROMPT.replace('A small', 'Ready. A small') if lip else PROMPT,
                                         4, reference_audio=audio, lipsync=lip)
        shot['h3_prompt_source'] = pe.source_fingerprint(
            dict(shot, video_prompt=effective), 4, reference_audio=audio, lipsync=lip,
            image_digest=hashlib.sha256(core).hexdigest())
        studio.save(self.folder, dict(
            id=self.folder.name, revision=1, status='video_review', settings=dict(ratio='16:9', name='fixture'),
            shots=[shot], logs=[], references=[], audio='master.wav', subtitles='line.srt',
            creation_parameters=dict(video_generation_backend='cloud_h3', comfyui_reference_audio=audio)))

    def generate(self):
        self.api.health()
        revision = studio.read(self.folder)['revision']
        response = self.local.post(f'/api/video-studio/{self.folder.name}/videos/generate',
                                   json=dict(revision=revision, shot_ids=['s1']))
        self.assertEqual(response.status_code, 200, response.text)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            with studio.LOCK:
                if str(self.folder) not in studio.ACTIVE:
                    record = studio.read(self.folder)
                    self.assertEqual(record['status'], 'video_review')
                    return record
            time.sleep(.025)
        self.fail('project worker did not finish')

    def check_delivery(self, record, mode):
        shot = record['shots'][0]
        self.assertEqual(shot['video_status'], 'completed', record.get('error'))
        self.assertEqual((len(self.orders), len(self.node.submitted)), (1, 1))
        frozen = shot['video_request']
        receipt = frozen['tela_receipt']
        self.assertEqual((receipt['job_id'], receipt['client_job_id']),
                         (self.orders[0]['job_id'], frozen['client_job_id']))
        self.assertEqual(receipt['settlement']['status'], 'settled')
        self.assertEqual(self.api.balance(), (Decimal('9.72'), 0, Decimal('.28')))
        with self.api.sessions() as db:
            entries = db.scalars(select(WalletLedger.entry_type)).all()
        self.assertCountEqual(entries, ['reserve_h3', 'consume_h3'])
        submitted = self.node.submitted[0]
        self.assertEqual(submitted['spec'], frozen['normalized_spec'])
        self.assertEqual(submitted['spec']['num_frames'], 107)
        self.assertIs(submitted['spec']['reference_audio_lipsync'], mode == 'lip')
        self.assertEqual('audio_b64' in submitted, mode != 'image')
        if mode != 'image':
            with wave.open(io.BytesIO(base64.b64decode(submitted['audio_b64']))) as audio:
                self.assertEqual((audio.getnchannels(), audio.getframerate(), audio.getnframes()), (1, 48000, 144000))
        self.assertEqual((self.folder / shot['video']).read_bytes(), self.mp4)

    def test_image(self):
        self.project('image')
        self.check_delivery(self.generate(), 'image')

    def test_lip_master_not_generated_tone_in_final_export(self):
        self.project('lip')
        record = self.generate()
        self.check_delivery(record, 'lip')
        with patch.object(video_export, '_size', return_value=(640, 384)):
            _, raw, subtitled = video_export._render(self.folder, record)
        self.assertTrue(subtitled.is_file())
        self.assertAlmostEqual(video_export.probe_media_duration(raw), 3, delta=.06)
        # Node fixture = 500 Hz. Project stereo master = 1 and 2 kHz.
        pcm = subprocess.run([video_export.ffmpeg_binary(), '-v', 'error', '-nostdin', '-i', str(raw),
                              '-ss', '1', '-t', '0.1', '-map', '0:a', '-ac', '1', '-ar', '48000',
                              '-f', 's16le', 'pipe:1'], capture_output=True, check=True, timeout=30).stdout
        samples = [x for (x,) in struct.iter_unpack('<h', pcm)]
        def amplitude(hz):
            return abs(sum(x * cmath.exp(-2j * cmath.pi * hz * i / 48000) for i, x in enumerate(samples)))
        self.assertGreater(min(amplitude(1000), amplitude(2000)), 20 * amplitude(500))

    def test_rhythm_recovers_after_lost_response_and_gate_rollback(self):
        self.project('rhythm')
        self.drop_http = True
        self.assertEqual(self.generate()['shots'][0]['video_status'], 'unknown')
        os.environ['CLOUD_VIDEO_TELA42_ENABLED'] = '0'
        self.check_delivery(self.generate(), 'rhythm')
