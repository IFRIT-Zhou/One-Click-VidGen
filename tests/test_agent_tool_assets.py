"""Standalone tools inventory, isolated from OCV projects and generation services."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.app import agent_tools as tts, agent_video_tool as video, image_studio as studio


class AssetListTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for p in (patch.object(tts, 'require_user', return_value={'id': 7}),
                  patch.object(video, 'WORK_ROOT', self.root / 'agent_work'),
                  patch.object(tts, 'WORK_ROOT', self.root / 'agent_work'),
                  patch.object(studio, 'ROOT', self.root / 'image_studio')):
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.include_router(video.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.voice = 'tts_' + 'a' * 16
        self.clip = 'vid_' + 'b' * 16
        self.image = 'c' * 32
        self.endpoint = '/api/agent/tools/video/assets/list'
        for task, folder, name, created in (
            (self.voice, tts._folder(7, self.voice), 'audio.wav', 4),
            (self.clip, video._folder(7, self.clip), 'clip.mp4', 1)
        ):
            folder.mkdir(parents=True)
            (folder / name).write_bytes(b'content')
            (folder / 'request.json').write_text(json.dumps({
                'api': {'base_url': 'private', 'account_fingerprint': 'private'},
                'drama3_reference_text': 'private', 'text': 'original', 'prompt': 'motion'}))
            tts.write_state(folder, task_id=task, created_at=created, status='completed',
                            cluster_account={'email': 'private'}, result={
                                'duration': 3.4, 'file': 'fakepath', 'sentences': [{'text': 'private'}]})
        self.picture = studio.folder(7, self.image)
        self.picture.mkdir(parents=True)
        studio.save(self.picture, dict(id=self.image, status='completed', created_at=2, width=640,
                                      height=480, prompt='picture', remote_task_id='private'))
        (self.picture / 'result.png').write_bytes(b'png')

    def listing(self, **params):
        response = self.client.get(self.endpoint, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('private', response.text)
        self.assertNotIn('fakepath', response.text)
        return response.json()

    def test_newest_tasks_are_paginated_with_local_results_and_download_hints(self):
        body = self.listing(limit=2)
        self.assertEqual(body['total'], 3)
        voice, image = body['items']
        self.assertEqual([voice['task_id'], image['task_id']], [self.voice, self.image])
        self.assertNotIn('preview', voice['input'])
        self.assertEqual(voice['result']['file'], str(tts._folder(7, self.voice) / 'audio.wav'))
        self.assertEqual(voice['result']['duration'], 3.4)
        self.assertEqual(voice['result']['download']['operation'], 'ocv_agent_tts_audio')
        self.assertEqual((image['result']['width'], image['result']['height']), (640, 480))
        self.assertEqual(image['result']['download'], {'operation': 'ocv_image_studio_file',
                         'arguments': {'path': {'identity': self.image, 'name': 'result.png'}}})
        clip, = self.listing(offset=2)['items']
        self.assertEqual(clip['result']['download']['operation'], 'ocv_agent_video_file')
        self.assertEqual(self.listing(kind='image')['items'], [image])

    def test_batches_retain_order_and_cannot_read_another_user_or_unknown_task(self):
        other = 'tts_' + 'e' * 16
        folder = tts._folder(8, other)
        folder.mkdir(parents=True)
        tts.write_state(folder, task_id=other, status='completed', created_at=1)
        (folder / 'audio.wav').write_bytes(b'private')
        body = self.listing(ids=', '.join([self.clip, other, self.image, self.voice]), include_text=True)
        self.assertEqual(body['missing_ids'], [other])
        self.assertEqual([i['input']['preview'] for i in body['items']], ['motion', 'picture', 'original'])
        for params in ({'ids': '../8/' + other}, {'ids': 'result.png'}, {'limit': 51}, {'offset': -1}):
            self.assertEqual(self.client.get(self.endpoint, params=params).status_code, 422)

    def test_missing_or_unfinished_results_not_returned(self):
        (self.picture / 'result.png').unlink()
        tts.write_state(video._folder(7, self.clip), status='failed')
        for item in self.listing(ids=self.image + ',' + self.clip)['items']:
            self.assertIsNone(item['result'])

    def test_redirected_output_not_served(self):
        real_resolve = Path.resolve
        output = self.picture / 'result.png'

        def resolve(path, *args, **kwargs):
            if path == output:  # Simulate a file symlink without requiring Windows admin rights.
                return studio.ROOT / '8' / self.image / 'result.png'
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, 'resolve', resolve):
            item, = self.listing(ids=self.image)['items']
            self.assertIsNone(item['result'])


if __name__ == '__main__':
    unittest.main()
