"""Ordinary project H3, not the separate OCV-T endpoint. No GPU or network."""
import copy
import hashlib
from contextlib import ExitStack
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from backend.app import agent_cloud_h3, agent_h3_media, cloud_video as cloud
from backend.app import h3_prompt_agent, video_generation as vg
from backend.app.cloud_client import CloudApiError
from agent_h3_fixtures import AUDIO, IMAGE, PROMPT, mock_caps, mock_job, mock_quote
from test_agent_h3_media import card, movie, voice


class ProjectTelaTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        (self.root / 'core.png').write_bytes(card())
        self.record = dict(id='project', revision=1, status='video_review', logs=[], references=[],
                           settings={'ratio': '16:9'}, creation_parameters={'video_generation_backend': 'cloud_h3'},
                           shots=[dict(id='s1', kind='video', video_prompt='motion', duration=2.3,
                                       generation_duration=4, image_status='completed', image='core.png',
                                       video_status='pending', video_generation_options={'resolution': 'custom',
                                                                              'width': 640, 'height': 384})])
        client = self.client = Mock()
        self.owner = {'id': 'original'}
        client.sessions.get.side_effect = lambda _: SimpleNamespace(user=self.owner)
        client.config = SimpleNamespace(base_url='https://example.invalid/api/v1', max_wait_seconds=5)
        client.video_capabilities.return_value = mock_caps()
        client.video_job.side_effect = CloudApiError('missing', status_code=404)
        client.video_asset.side_effect = lambda path, kind: dict(
            asset_id=IMAGE if kind == 'image' else AUDIO, kind=kind, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        client.video_quote.side_effect = mock_quote
        client.account_summary.return_value = {'credits': {'available': '100'}}
        client.create_video_job.side_effect = self.reply
        for module in (cloud, agent_cloud_h3):
            stack.enter_context(patch.object(module, 'cloud_client_for', return_value=client))
        stack.enter_context(patch.object(cloud.studio, 'directory', return_value=self.root))
        stack.enter_context(patch.object(cloud.studio, 'read', side_effect=lambda _: copy.deepcopy(self.record)))
        stack.enter_context(patch.object(cloud.studio, 'save', side_effect=self.save))
        stack.enter_context(patch.object(cloud.time, 'sleep'))
        stack.enter_context(patch('backend.app.h3_terms.require'))
        stack.enter_context(patch.object(vg, '_inputs', return_value=(self.root / 'core.png',)))
        self.pe = stack.enter_context(patch.object(vg, '_prepare_h3', return_value=(PROMPT, 'fixture', True)))

    def save(self, _, value):
        self.record = copy.deepcopy(value)

    @property
    def shot(self):
        return self.record['shots'][0]

    @property
    def frozen(self):
        return self.shot['video_request']

    def reply(self, qid, cid, status='failed', digest=None):
        assert self.frozen['quote_id'] == qid and self.frozen['client_job_id'] == cid
        assert self.shot['video_execution_started']
        return mock_job(mock_quote(self.frozen['spec']), cid, status=status, sha256=digest)

    def run_cloud(self):
        with patch.object(cloud.threading, 'Thread') as worker:
            cloud.generate_cloud('project', vg.GenerateClips(revision=self.record['revision'], shot_ids=['s1']), 1)
        cloud._worker(*worker.call_args.kwargs['args'])

    def test_partial_declared_capability_or_price_cannot_select_legacy_engine(self):
        caps = mock_caps()
        for key in ('protocol', 'recipe', 'engine', 'workflow_revision', 'modes', 'pricing', 'node_ready'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                cloud.workflow({k: v for k, v in caps.items() if k != key})

    def test_mode_gate_before_prompt_or_upload(self):
        self.client.video_capabilities.return_value['modes'] = ['image']
        self.record['creation_parameters']['comfyui_reference_audio'] = True
        with self.assertRaises(HTTPException):
            self.run_cloud()
        self.pe.assert_not_called()
        self.client.video_asset.assert_not_called()

    def test_incomplete_prompt_never_uploaded(self):
        self.pe.return_value = ('not a normalized H3 prompt', 'fixture', True)
        self.run_cloud()
        self.assertTrue(self.shot['video_not_submitted'])
        self.client.video_asset.assert_not_called()
        self.client.create_video_job.assert_not_called()

    def test_explicit_false_without_reference_and_failed_receipt(self):
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'failed', self.record['error'])
        self.assertIs(self.frozen['spec']['reference_audio_lipsync'], False)
        self.assertNotIn('reference_audio_asset_id', self.frozen['spec'])
        self.assertEqual(self.frozen['tela_receipt']['settlement']['status'], 'released')
        self.client.create_video_job.assert_called_once()

    def audio_case(self, lip):
        self.record['creation_parameters']['comfyui_reference_audio'] = True
        self.record['audio'] = 'narration.wav'
        (self.root / 'narration.wav').write_bytes(voice(3 * 48000))
        self.shot['reference_audio_lipsync'] = lip
        converted = h3_prompt_agent._validate(PROMPT, 4, reference_audio=True, lipsync=lip)
        self.pe.return_value = (converted, 'fixture', True)
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'failed', self.record['error'])
        spec = self.frozen['spec']
        self.assertEqual(spec['reference_audio_asset_id'], AUDIO)
        self.assertIs(spec['reference_audio_lipsync'], lip)
        self.assertEqual(spec['duration_seconds'], 4)
        self.assertEqual('mouth movement of the visible speaker.' in spec['prompt'], lip)
        self.assertEqual(h3_prompt_agent._AUDIO_TIMING_DIRECTION in spec['prompt'], not lip)
        self.assertEqual(self.shot['h3_prompt'], converted)

    @unittest.skipUnless(shutil.which(agent_h3_media.ffmpeg_binary()), 'FFmpeg required')
    def test_lip_uses_explicit_flag_with_shorter_original_voice(self):
        self.audio_case(True)

    @unittest.skipUnless(shutil.which(agent_h3_media.ffmpeg_binary()), 'FFmpeg required')
    def test_rhythm_is_not_lip_and_keeps_original_cache(self):
        self.audio_case(False)

    def test_quote_mode_drift_stops_before_create(self):
        def changed(spec):
            row = mock_quote(spec)
            row['spec']['reference_audio_lipsync'] = 0
            return row
        self.client.video_quote.side_effect = changed
        self.run_cloud()
        self.client.video_quote.assert_called_once()
        self.client.create_video_job.assert_not_called()
        self.assertTrue(self.shot['video_not_submitted'])

    def test_balance_rechecked_even_when_quote_shows_credit(self):
        self.client.account_summary.return_value['credits']['available'] = '0'
        self.run_cloud()
        self.client.video_quote.assert_called_once()
        self.client.create_video_job.assert_not_called()
        self.assertTrue(self.shot['video_not_submitted'])

    def test_unsent_frozen_order_cannot_fall_back_on_rollback(self):
        self.client.video_quote.side_effect = CloudApiError('offline')
        self.run_cloud()
        cid = self.frozen['client_job_id']
        self.client.video_capabilities.return_value = dict(enabled=True, workflow_revision='h3-fast-linux-v1')
        self.run_cloud()
        self.assertEqual(self.frozen['client_job_id'], cid)
        self.pe.assert_called_once()
        self.client.video_quote.assert_called_once()
        self.client.create_video_job.assert_not_called()

    def test_ordinary_legacy_job_stays_legacy_even_when_tela_becomes_available(self):
        self.shot.update(video_status='unknown', video_backend='cloud_h3', video_task_id='old',
                         video='clip.mp4', video_execution_started=True, video_terminal=False,
                         video_request=dict(backend='cloud_h3', client_job_id='old-cid',
                                            workflow_revision='h3-fast-linux-v1', width=640, height=384,
                                            reference_audio_lipsync=True))
        self.client.video_job.side_effect = None
        self.client.video_job.return_value = dict(job_id='old', status='failed', error='old-failure')
        self.run_cloud()
        self.client.video_job.assert_called_once_with('old')
        self.assertEqual(self.shot['video_error'], 'old-failure')
        self.client.create_video_job.assert_not_called()

    def test_uncertain_create_404_cannot_submit_twice_after_recovery(self):
        self.client.create_video_job.side_effect = CloudApiError('timeout', status_code=409)
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'unknown')
        cid = self.frozen['client_job_id']
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'unknown')
        self.client.video_job.assert_called_with(cid, by_client=True)
        self.client.create_video_job.assert_called_once()
        self.client.video_quote.assert_called_once()
        self.pe.assert_called_once()

    def test_recovery_requires_original_cluster_account(self):
        self.client.create_video_job.side_effect = CloudApiError('timeout')
        self.run_cloud()
        self.owner['id'] = 'other'
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'unknown')
        self.client.video_job.assert_called_once()
        self.client.create_video_job.assert_called_once()

    def test_account_change_before_payment_blocks_create(self):
        def switch():
            self.owner['id'] = 'other'
            return {'credits': {'available': '100'}}
        self.client.account_summary.side_effect = switch
        self.run_cloud()
        self.assertTrue(self.shot['video_not_submitted'])
        self.client.create_video_job.assert_not_called()

    def test_admission_outage_permits_lookup_but_never_new_dispatch(self):
        self.client.video_capabilities.side_effect = CloudApiError('unavailable', status_code=503)
        with self.assertRaises(HTTPException) as exc:
            self.run_cloud()
        self.assertEqual(exc.exception.status_code, 503)
        self.shot.update(video_status='unknown', video_backend='cloud_h3', video_execution_started=True,
                         video_request=dict(backend='cloud_h3', client_job_id='old-cid', quote_id='old-quote',
                                            width=640, height=384, duration=4))
        self.run_cloud()
        self.client.video_job.assert_called_once_with('old-cid', by_client=True)
        self.client.create_video_job.assert_not_called()
        self.client.video_quote.assert_not_called()

    def test_frozen_tela_order_recoverable_during_capabilities_outage(self):
        self.client.create_video_job.side_effect = CloudApiError('timeout')
        self.run_cloud()
        self.client.video_capabilities.side_effect = CloudApiError('unavailable', status_code=503)
        self.client.video_job.side_effect = None
        self.client.video_job.return_value = self.reply(self.frozen['quote_id'], self.frozen['client_job_id'])
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'failed', self.record['error'])
        self.assertEqual(self.frozen['tela_receipt']['settlement']['status'], 'released')
        self.client.create_video_job.assert_called_once()

    def test_explicit_nonbillable_rejection_does_not_claim_unknown(self):
        self.client.create_video_job.side_effect = CloudApiError(
            'busy', status_code=429, code='QUEUE_FULL', details=dict(job_created=False, charged=False))
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'failed')
        self.assertTrue(self.shot['video_not_submitted'])
        self.assertFalse(self.shot['video_resume_available'])

    def test_result_revision_mismatch_does_not_download_or_replace_original_order(self):
        def drift(qid, cid):
            row = self.reply(qid, cid, 'succeeded')
            row['result']['workflow_revision'] = 'other-version'
            return row
        self.client.create_video_job.side_effect = drift
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'unknown')
        self.assertFalse(self.shot.get('video_task_id'))
        self.client.download_to.assert_not_called()

    def test_cancellation_validates_response_and_keeps_original_id(self):
        def create(qid, cid):
            cloud.studio.CANCEL_EVENTS[str(self.root)].set()
            return self.reply(qid, cid, 'queued')
        def cancel(_):
            row = self.reply(self.frozen['quote_id'], self.frozen['client_job_id'], 'cancelled')
            row['job_id'] = 'h3job_' + 'e' * 32
            return row
        self.client.create_video_job.side_effect = create
        self.client.cancel_video_job.side_effect = cancel
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'unknown')
        self.assertEqual(self.shot['video_task_id'], 'h3job_' + 'd' * 32)
        self.client.cancel_video_job.assert_called_once_with(self.shot['video_task_id'])

    @unittest.skipUnless(shutil.which(agent_h3_media.ffmpeg_binary()) and shutil.which(agent_h3_media.ffprobe_binary()),
                         'FFmpeg and FFprobe required')
    def test_recover_by_client_id_after_rollback_only_validated_raw_can_publish(self):
        movie(self.root, size=(640, 384), seconds=4)
        raw = self.root / 'raw.mp4'
        self.client.create_video_job.side_effect = CloudApiError('timeout')
        self.run_cloud()
        self.client.video_capabilities.return_value = {'enabled': False}
        self.client.video_job.side_effect = None
        row = self.reply(self.frozen['quote_id'], self.frozen['client_job_id'], 'succeeded')
        self.client.video_job.return_value = row
        def download(endpoint, target, max_bytes):
            self.assertEqual(max_bytes, agent_h3_media.MAX_RAW_BYTES)
            self.assertEqual(endpoint, '/cloud/video/jobs/' + row['job_id'] + '/result')
            shutil.copyfile(raw, target)
        self.client.download_to.side_effect = download
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'unknown')
        self.assertFalse((self.root / self.shot['video']).exists())
        row['result']['sha256'] = hashlib.sha256(raw.read_bytes()).hexdigest()
        self.run_cloud()
        self.assertEqual(self.shot['video_status'], 'completed', self.record['error'])
        self.assertEqual((self.root / self.shot['video']).read_bytes(), raw.read_bytes())
        self.assertEqual(self.frozen['tela_receipt']['settlement']['status'], 'settled')
        self.client.create_video_job.assert_called_once()
        self.client.video_quote.assert_called_once()
        self.pe.assert_called_once()
