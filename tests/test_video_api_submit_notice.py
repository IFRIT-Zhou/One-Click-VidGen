"""Offline checks: readable messages must not change the paid submission state machine."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import requests

from module6_dynamic_video import (
    DynamicVideoTaskFailed, DynamicVideoTaskUnknown, RunningHubVideoProvider,
    VideoGenerationRequest,
)


class SubmitNoticeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        image = root / 'frame.png'
        image.write_bytes(b'test')
        self.req = VideoGenerationRequest('test', (image,), root / 'out.mp4', 10, '16:9')
        self.path = root / 'task.json'
        self.session = Mock()
        self.provider = RunningHubVideoProvider('dummy-key', session=self.session)
        self.provider.upload_image = Mock(return_value='https://example.invalid/frame.png')

    def test_explicit_refusal_explains_video_account_and_preserves_terminal_state(self):
        response = self.session.post.return_value
        response.status_code = 200
        response.json.return_value = {'errorCode': 1014, 'errorMessage': 'APIKEY_USER_NOT_FOUND'}
        for _ in range(2):
            with self.assertRaisesRegex(DynamicVideoTaskFailed, '视频接口.*APIKEY_USER_NOT_FOUND'):
                self.provider.run(self.req, self.path)
        self.assertTrue(json.loads(self.path.read_text(encoding='utf-8'))['terminal'])
        self.session.post.assert_called_once()

    def test_timeout_does_not_trigger_another_post_or_expose_response_text(self):
        self.session.post.side_effect = requests.ReadTimeout('private-marker')
        with self.assertRaisesRegex(DynamicVideoTaskUnknown, '超时') as error:
            self.provider.run(self.req, self.path)
        self.assertNotIn('private-marker', str(error.exception))
        saved = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(saved['status'], 'UNKNOWN')
        self.assertNotIn('task_id', saved)
        with self.assertRaises(DynamicVideoTaskUnknown):
            self.provider.run(self.req, self.path)
        self.session.post.assert_called_once()

    def test_reference_preparation_failed_before_paid_post(self):
        self.provider.upload_image.side_effect = requests.ConnectionError('private-marker')
        for _ in range(2):
            with self.assertRaisesRegex(DynamicVideoTaskFailed, '未发起付费生成'):
                self.provider.run(self.req, self.path)
        self.session.post.assert_not_called()
        saved = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertIs(saved['paid_submission_started'], False)
        self.assertTrue(saved['terminal'])

    def test_ambiguous_response_is_not_relabelled_as_a_key_refusal(self):
        response = self.session.post.return_value
        response.status_code = 503
        response.json.return_value = {'errorCode': 1014, 'errorMessage': 'APIKEY_USER_NOT_FOUND'}
        with self.assertRaisesRegex(DynamicVideoTaskUnknown, '任务编号') as error:
            self.provider.run(self.req, self.path)
        self.assertNotIn('未识别当前视频 API Key', str(error.exception))
        self.session.post.assert_called_once()
