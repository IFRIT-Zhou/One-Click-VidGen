"""Offline AI onboarding tests: the settings snapshot is local, read-only and secret-free."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.app import cloud_client, config, image_profiles, local_access, ocv_mcp_endpoint as ep, video_model_config


class ServiceReadinessTests(unittest.TestCase):
    url = '/api/ocv-mcp-endpoint/service-readiness'

    def stub(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.env = Path(temp.name) / '.env'
        self.profiles = Path(temp.name) / 'image_profiles.json'
        self.stub(patch.dict(os.environ, clear=True))
        for module in (config, image_profiles, video_model_config):
            self.stub(patch.object(module, 'ENV_PATH', self.env))
        self.stub(patch.object(image_profiles, 'PROFILE_PATH', self.profiles))
        self.stub(patch.object(local_access, 'local_auth_enabled', return_value=True))
        self.local = self.stub(patch.object(ep, 'local_auth_enabled', return_value=True))
        self.user = self.stub(patch.object(ep, 'require_user', return_value={'id': 7}))
        self.cloud = self.stub(patch.object(cloud_client, 'cloud_client_for'))
        self.snapshot = self.cloud.return_value.session_snapshot
        self.snapshot.return_value = {'authenticated': False}
        self.app = FastAPI()
        self.app.middleware('http')(local_access.local_request_boundary)
        self.app.include_router(ep.router)
        self.client = TestClient(self.app, base_url='http://127.0.0.1', client=('127.0.0.1', 1234))
        self.addCleanup(self.client.close)

    def check(self, *, cloud=False, language=False, images=False, video=False, tts=False):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get('cache-control'), 'no-store')
        self.assertEqual(response.json(), {
            'cloud_authenticated': cloud,
            'configured': dict(language=language, images=images, video=video, tts=tts),
        })

    def test_empty_then_cloud_sign_in_and_sign_out_rechecked_for_current_user(self):
        self.check()
        self.snapshot.return_value = {'authenticated': True, 'user': {'email': 'secret'}, 'base_url': 'private'}
        self.check(cloud=True)
        self.cloud.assert_called_with(7)
        self.user.return_value = {'id': 9}
        self.snapshot.return_value = {'authenticated': False}
        self.check()
        self.cloud.assert_called_with(9)
        self.assertFalse(self.env.exists())
        self.assertFalse(self.profiles.exists())

    def test_inactive_provider_and_saved_profile_without_exposing_identity(self):
        self.profiles.write_text(json.dumps({'profiles': [
            {'id': 'other', 'base_url': 'https://image.example', 'model_id': 'private'}
        ]}), encoding='utf-8')
        self.env.write_text('LANGUAGE_PROVIDER=gemini_official\nDEEPSEEK_API_KEY=private\n'
                            'OCV_IMAGE_PROFILE_KEYS_OTHER=private\nVIDEO_API_BASE_URL=https://video.example\n'
                            'VIDEO_API_KEYS=first,second\nDASHSCOPE_API_KEY=secret\n', encoding='utf-8')
        self.check(language=True, images=True, video=True, tts=True)

    def test_keyless_custom_language_and_legacy_image_do_not_imply_video_consent(self):
        os.environ.update(CUSTOM_LLM_API_BASE='http://127.0.0.1:5000/v1', CUSTOM_LLM_MODEL='local',
                          RUNNINGHUB_API_KEY_2='private', RUNNINGHUB_BASE_URL='https://www.runninghub.ai')
        self.check(language=True, images=True)
        os.environ.update(DASHSCOPE_API_KEY='   ', VIDEO_API_KEY='private', VIDEO_API_BASE_URL='https://video.example')
        self.check(language=True, images=True, video=True)

    def test_bad_settings_or_session_are_unknown_and_do_not_expose_errors(self):
        self.snapshot.side_effect = ValueError('secret')
        self.profiles.write_text('[invalid', encoding='utf-8')
        os.environ.update(OCV_IMAGE_PROFILE_KEYS_OTHER='private', VIDEO_API_BASE_URL='invalid', GOOGLE_API_KEY='key')
        self.check(cloud=None, language=True, images=None, video=None)
        with patch.object(config, '_parse_env_lines', side_effect=OSError('secret')):
            self.check(cloud=None, language=None, images=None, video=None, tts=None)

    def test_requires_local_authenticated_workbench(self):
        self.assertEqual(self.client.get(self.url, headers={'origin': 'https://other.example'}).status_code, 403)
        remote = TestClient(self.app, base_url='http://127.0.0.1', client=('192.168.1.4', 1234))
        self.addCleanup(remote.close)
        self.assertEqual(remote.get(self.url).status_code, 403)
        self.local.return_value = False
        self.assertEqual(self.client.get(self.url).status_code, 409)
        self.user.side_effect = HTTPException(401, '请先登录')
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.cloud.assert_not_called()


if __name__ == '__main__':
    unittest.main()
