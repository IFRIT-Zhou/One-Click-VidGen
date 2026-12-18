"""Offline fixtures: only artifacts bound to the submitted job count."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from backend.app import auth, editor, image_layer_packs, pipeline, video_export, video_studio
from backend.app.agent_project_evidence import completed_export


class ExportEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ref = 'a' * 12
        self.start = int(time.time()) - 20
        self.job = dict(id=self.ref, status='completed', user_id=7, created_at=self.start + 1,
                        updated_at=self.start + 10)
        for ctx in (patch.object(auth, 'require_user', return_value={'id': 7}),
                    patch.object(image_layer_packs, 'require_user', return_value={'id': 7}),
                    patch.object(video_studio, 'ROOT', self.root / 'studio'),
                    patch.object(video_export, 'PROJECT_ROOT', self.root),
                    patch.object(pipeline, 'JOBS_DIR', self.root / 'jobs'),
                    patch.object(editor, 'EDITOR_DIR', self.root / 'editor')):
            ctx.start()
            self.addCleanup(ctx.stop)

    def write_output(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fixture')
        os.utime(path, (self.start + 5, self.start + 5))

    def test_dynamic_requires_owned_export_of_exact_revision_and_no_recovery(self):
        ref = 'b' * 32
        record = video_studio.ROOT / '7' / ref / 'record.json'
        record.parent.mkdir(parents=True)
        folder = self.root / 'output' / 'sample_动态视频'
        raw, sub = folder / '最终视频_纯净版.mp4', folder / '最终视频_字幕版.mp4'
        self.write_output(raw)
        self.write_output(sub)
        payload = dict(id=ref, revision=9, status='completed', updated_at=self.start + 10,
                       settings={'name': 'sample'}, export=dict(directory=str(folder), raw=str(raw), subtitles=str(sub)))
        record.write_text(json.dumps(payload), encoding='utf-8')

        def check(revision=8, user=7):
            return completed_export(None, user, 'ocv_video_export', ref, revision, self.start)

        with patch.object(video_studio, 'read') as recovering_read:
            self.assertTrue(check())
            self.assertFalse(check(revision=None))
            self.assertFalse(check(revision=7))
            self.assertFalse(check(user=8))
            os.utime(raw, (self.start - 1, self.start - 1))
            self.assertFalse(check())
            self.write_output(raw)
            sub.write_bytes(b'')
            self.assertFalse(check())
            recovering_read.assert_not_called()

    def test_editor_rejects_wrong_owner_missing_and_replaced_files(self):
        job = editor.EditJob(**self.job, artifacts={'video': f'/api/editor/jobs/{self.ref}/artifacts/edited_video.mp4'})
        target = editor.EDITOR_DIR / 'user_7' / 'renders' / self.ref / 'edited_video.mp4'
        args = (None, 7, 'ocv_editor_create', self.ref, None, self.start)
        with patch.object(editor.edit_store, 'get', return_value=job):
            self.assertFalse(completed_export(*args))
            self.assertFalse(editor.EDITOR_DIR.exists())
            self.write_output(target)
            self.assertTrue(completed_export(*args))
            job.user_id = 8
            self.assertFalse(completed_export(*args))
            job.user_id = 7
            os.utime(target, (self.start + 12, self.start + 12))
            self.assertFalse(completed_export(*args))

    def test_full_job_requires_completed_original_video_not_an_audio_or_rerender(self):
        job = pipeline.Job(**self.job, step='completed', artifacts={'audio': 'audio.wav'})
        target = pipeline.JOBS_DIR / self.ref / 'artifacts' / 'final_raw_presentation.mp4'
        self.write_output(target)
        args = (None, 7, 'ocv_job_create', self.ref, None, self.start)
        with patch.object(pipeline.store, 'get', return_value=job):
            self.assertFalse(completed_export(*args))
            job.artifacts['video_raw'] = f'/api/jobs/{self.ref}/artifacts/{target.name}'
            self.assertTrue(completed_export(*args))
            self.assertFalse(completed_export(*args[:-1], self.start + 2))
            job.status = 'running'
            self.assertFalse(completed_export(*args))
            job.status = 'completed'
            job.artifacts['video_raw'] += '?v=456'
            self.assertFalse(completed_export(*args))
