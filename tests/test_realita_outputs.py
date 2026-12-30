"""Output, legacy playback and deletion run entirely under a temporary OCV root."""
import stat
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

with patch('backend.app.config._parse_env_lines', return_value={}):
    from backend.app import realita_studio as studio


class RealitaOutputTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        use = stack.enter_context
        self.root = Path(use(tempfile.TemporaryDirectory()))
        self.home = self.root / 'workspace/.realita/7'
        self.output = self.root / 'output/数字人/7'
        use(patch.object(studio, 'OUTPUT_DIR', self.home.parent))
        use(patch.object(studio.editor, 'EDITOR_DIR', self.root / 'editor'))
        use(patch.object(studio, '_RECENT', {}))
        use(patch.object(studio, '_ACTIVE', {}))
        use(patch.object(studio.diagnostics, 'snapshot', return_value={}))
        use(patch.object(studio, '_ready', return_value=''))
        use(patch.object(studio.h3_terms, 'require'))
        use(patch.object(studio.realita_node, 'preflight', return_value={'available': True}))
        self.user = use(patch.object(studio, 'require_user', return_value={'id': 7}))
        self.engine = use(patch.object(studio.realita_c, 'run_checked', autospec=True))
        app = FastAPI()
        app.include_router(studio.router)
        self.api = use(TestClient(app, base_url='http://testserver/api/realita/'))
        self.key = 'b' * 32

    def delete(self, key, **params):
        return self.api.request('DELETE', 'jobs/' + key, json={'confirm': True} | params)

    def test_new_clip_visible_from_launcher_and_deleted_once_after_restart(self):
        def render(args, **kwargs):
            self.assertEqual(args.output.parent, self.output)
            args.output.write_bytes(b'video')
            return dict(generated=True, duration=4)

        self.engine.side_effect = render
        sources = studio.editor.user_upload_dir(7)
        params = dict(image_id='0123456789_photo.png', audio_id='0123456789_voice.wav')
        for name in params.values():
            (sources / name).write_bytes(b'source')
        response = self.api.post('jobs', json=params | dict(confirm_rights=True, exclusive_gpu=True))
        self.assertEqual(response.status_code, 200, response.text)
        key = response.json()['id']
        deadline = time.monotonic() + 4
        while studio.busy() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(studio.busy())
        url = 'jobs/' + key
        video = self.output / f'{key}.mp4'
        journal = self.home / 'diagnostics' / f'{key}.json'
        self.assertEqual(list(self.root.rglob('*.mp4')), [video])
        self.assertTrue(journal.is_file())
        for _ in range(2):
            status = self.api.get('status').json()
            self.assertIs(status['can_delete'], True)
            self.assertEqual(status['output_dir'], 'output/数字人/7')
            for job in (status['jobs'][0], self.api.get(url).json()):
                self.assertEqual(job['status'], 'completed')
                self.assertEqual(job['output_path'], f'output/数字人/7/{key}.mp4')
            self.assertEqual(self.api.get(url + '/clip').content, b'video')
            self.assertEqual(self.api.get(url + '/logs').status_code, 200)
            studio._RECENT.clear()
        self.user.return_value = {'id': 8}
        self.assertEqual(self.delete(key).status_code, 404)
        self.user.return_value = {'id': 7}
        for invalid in ({'confirm': False}, {'confirm': 1}, {'path': str(video)}):
            self.assertEqual(self.delete(key, **invalid).status_code, 422)
        self.assertTrue(video.is_file() and journal.is_file())
        self.assertEqual(self.delete(key).json(), dict(id=key, deleted=True))
        self.assertFalse(video.exists() or journal.exists())
        self.assertEqual(self.api.get('status').json()['jobs'], [])
        for path in ('', '/clip', '/diagnostics', '/logs'):
            self.assertEqual(self.api.get(url + path).status_code, 404)
        self.assertEqual(self.delete(key).status_code, 404)
        for name in params.values():
            self.assertEqual((sources / name).read_bytes(), b'source')

    def test_legacy_video_survives_restart_and_delete_never_removes_other_files(self):
        self.home.mkdir(parents=True)
        path = self.home / f'{self.key}.mp4'
        path.write_bytes(b'legacy')
        other = self.home / ('c' * 32 + '.mp4')
        other.write_bytes(b'other')
        unowned = self.home / f'{self.key}.copy.mp4'
        unowned.write_bytes(b'user')
        jobs = self.api.get('status').json()['jobs']
        self.assertEqual({job['id'] for job in jobs}, {self.key, other.stem})
        self.assertEqual(self.api.get('jobs/' + self.key + '/clip').content, b'legacy')
        self.assertEqual(self.delete(self.key).status_code, 200)
        self.assertFalse(path.exists())
        self.assertTrue(other.exists() and unowned.exists())
        self.assertEqual(self.delete(unowned.stem).status_code, 404)

    def test_active_or_canceling_jobs_are_protected_but_terminal_failures_can_be_removed(self):
        self.home.mkdir(parents=True)
        self.output.mkdir(parents=True)
        journal = studio.diagnostics.Journal(self.home, self.key, 'portrait_hd')
        record = dict(id=self.key, status='running')
        studio._RECENT[7] = {self.key: (record, journal)}
        for value in ('running', 'canceling'):
            record.update(status=value)
            self.assertEqual(self.delete(self.key).status_code, 409)
        record.update(status='canceled')
        studio._ACTIVE[self.key] = object()
        self.assertEqual(self.delete(self.key).status_code, 409)
        studio._ACTIVE.clear()
        self.assertEqual(self.delete(self.key).status_code, 200)
        self.assertNotIn(self.key, studio._RECENT[7])
        journal.update(result=('failed', 'invalid'))
        pending = self.output / f'{self.key}.pending.mp4'
        pending.write_bytes(b'partial')
        self.assertEqual(self.api.get('jobs/' + self.key + '/clip').status_code, 404)
        self.assertEqual(self.delete(self.key).status_code, 200)
        self.assertFalse(pending.exists())
        self.assertFalse((self.home / 'diagnostics' / f'{self.key}.json').exists())

    def test_locked_video_keeps_history_and_journal_for_retry(self):
        self.home.mkdir(parents=True)
        self.output.mkdir(parents=True)
        video = self.output / f'{self.key}.mp4'
        video.write_bytes(b'video')
        journal = studio.diagnostics.Journal(self.home, self.key, 'portrait_hd')
        journal.update(result=('completed', ''))
        with patch.object(Path, 'unlink', side_effect=PermissionError):
            self.assertEqual(self.delete(self.key).status_code, 409)
        self.assertTrue(video.is_file())
        self.assertEqual(self.api.get('jobs/' + self.key + '/logs').status_code, 200)
        self.assertEqual(self.delete(self.key).status_code, 200)

    def test_duplicate_or_hardlinked_clip_is_not_deleted(self):
        self.home.mkdir(parents=True)
        self.output.mkdir(parents=True)
        video = self.output / f'{self.key}.mp4'
        prior = self.home / video.name
        video.write_bytes(b'video')
        prior.write_bytes(b'manual copy')
        self.assertEqual(self.delete(self.key).status_code, 409)
        self.assertEqual(prior.read_bytes(), b'manual copy')
        self.assertEqual(video.read_bytes(), b'video')
        prior.unlink()
        try:
            prior.hardlink_to(video)
        except OSError:
            self.skipTest('no hardlink support')
        studio._RECENT[7] = {self.key: (dict(id=self.key, status='completed'), None)}
        self.assertEqual(self.api.get('jobs/' + self.key + '/clip').status_code, 404)
        self.assertEqual(self.delete(self.key).status_code, 409)
        self.assertTrue(prior.exists() and video.exists())

    def test_reparse_point_is_not_followed_for_playback_or_deletion(self):
        self.output.mkdir(parents=True)
        video = self.output / f'{self.key}.mp4'
        video.write_bytes(b'foreign')
        studio._RECENT[7] = {self.key: (dict(id=self.key, status='completed'), None)}
        original = Path.lstat
        for blocked in (self.output.parent, self.output, video):
            def reparse(path):
                info = original(path)
                if path == blocked:
                    return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return info

            with patch.object(Path, 'lstat', reparse):
                self.assertEqual(self.api.get('jobs/' + self.key + '/clip').status_code, 404)
                self.assertEqual(self.delete(self.key).status_code, 409)
            self.assertEqual(video.read_bytes(), b'foreign')
