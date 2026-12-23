import unittest
from unittest.mock import patch, MagicMock
from pydantic import ValidationError
from backend.app.cloud_image_channel import configure_channel, generation_payload, REGULAR_SIZES
from backend.app.image_studio import ImageRequest, config_for
from backend.app.main import GenerateRequest
from backend.app.video_studio import _image_configs


class ImageChannelTests(unittest.TestCase):
    def test_apizn_only_accepts_the_selected_1k_canvas(self):
        base = dict(cloud_pool='1', cloud_base_url='https://pool.invalid/api/v1')
        for size in ('2560x1440', '3840x2160', '2048x1152'):
            with self.assertRaises(ValueError):
                configure_channel(base, 'apizn', size)
        with self.assertRaisesRegex(ValueError, '1K'):
            configure_channel(dict(base, resolution='2k'), 'apizn')
        with self.assertRaisesRegex(ValueError, '画幅'):
            configure_channel(dict(base, ratio='9:16'), 'apizn', '1280x720')
        request = GenerateRequest(use_cloud_image_pool=True, method='apizn', video_orientation='portrait',
                                  tts_voice_id='voice_05.wav')
        self.assertEqual((request.image_resolution, request.size), ('1k', '720x1280'))
        with self.assertRaisesRegex(ValidationError, '1K'):
            GenerateRequest(use_cloud_image_pool=True, method='apizn', image_resolution='4k', tts_voice_id='voice_05.wav')

    def test_retired_routes_must_not_upload_or_generate(self):
        with self.assertRaisesRegex(ValueError, '停用'):
            configure_channel({}, 'ican')
        with self.assertRaisesRegex(ValueError, '停用'):
            generation_payload({}, dict(method='ican', cloud_pool='1'))
        with patch('backend.app.cloud_client.cloud_client_for') as client, self.assertRaisesRegex(ValueError, '停用'):
            _image_configs(dict(creation_parameters=dict(use_cloud_image_pool=True, method='ican')), user_id=1)
        client.assert_not_called()

    def test_apizn_status_cannot_fall_back_to_stable(self):
        from backend.app.cloud_client import CloudClient, CloudApiError
        client = MagicMock()
        client._json_request.return_value = {'code': 0, 'data': {'available': False}}
        with self.assertRaisesRegex(CloudApiError, '智纽'):
            CloudClient.image_pool_status(client, 'apizn')
        client._json_request.assert_called_once_with('POST', '/image-pool/account-status?provider=apizn', json={})
        with self.assertRaisesRegex(CloudApiError, '停用'):
            CloudClient.image_pool_status(client, 'ican')
        self.assertEqual(client._json_request.call_count, 1)
        client._json_request.return_value['data']['available'] = True
        self.assertTrue(CloudClient.image_pool_status(client, 'apizn')['data']['available'])

    def test_apizn_reference_upload_failure_never_falls_back_to_data_uri(self):
        import tempfile
        from pathlib import Path
        import module4_video_render as visual
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'reference.png'
            path.write_bytes(b'fake image')
            response = MagicMock(ok=False)
            response.json.return_value = {'error': 'upload failed'}
            config = configure_channel(dict(api_key='test', cloud_pool='1', cloud_base_url='https://example'), 'apizn')
            with patch.object(visual, '_request_with_cloud_refresh', return_value=response):
                with self.assertRaises(visual.RunningHubReferenceUploadError):
                    visual._reference_image_url(config, str(path))

    def test_edit_existing_project_preserves_channel_and_size(self):
        import tempfile
        from pathlib import Path
        from backend.app import video_studio as studio
        with tempfile.TemporaryDirectory() as directory:
            record = dict(id='test', revision=1, status='draft', settings={'name':'test', 'ratio':'9:16'}, logs=[], shots=[], creation_parameters={})
            data = studio.ProjectSettingsEdit(revision=1, name='test', parameters={
                'method':'apizn', 'size':'720x1280', 'use_cloud_image_pool':True})
            with patch.object(studio, 'require_user', return_value={'id':1}), \
                 patch.object(studio, 'directory', return_value=Path(directory)), \
                 patch.object(studio, 'read', return_value=record), patch.object(studio, 'save'):
                studio.edit_project_settings('test', data, MagicMock())
            self.assertEqual(record['creation_parameters']['method'], 'apizn')
            self.assertEqual(record['creation_parameters']['size'], '720x1280')
            self.assertTrue(record['creation_parameters']['use_cloud_image_pool'])

    def test_shared_pool_does_not_reuse_another_channel_or_size(self):
        from module4_video_render import shared_runninghub_account_pool
        base = dict(api_key='test', endpoint='https://example/generate', cloud_pool='1',
                    cloud_base_url='https://example')
        configs = [configure_channel(base, 'running'), configure_channel(base, 'apizn'),
                   configure_channel(base, 'apizn', '720x1280')]
        pools = [shared_runninghub_account_pool([config], namespace='channel-test') for config in configs]
        self.assertEqual(len({id(pool) for pool in pools}), 3)

    def test_all_regular_sizes_and_default(self):
        base = dict(cloud_pool='1', cloud_base_url='https://pool.example/api/v1')
        for size in REGULAR_SIZES:
            self.assertEqual(ImageRequest(prompt='tree', method='apizn', size=size).size, size)
            config = configure_channel(base, 'apizn', size)
            payload = generation_payload(dict(prompt='tree', aspectRatio='2:1', resolution='4k',
                imageUrls=['reference'], clientJobId='stable-task-123'), config)
            self.assertEqual(payload['size'], size)
            self.assertEqual(payload['method'], 'apizn')
            self.assertEqual(payload['model'], 'gpt-image-2.5')
            self.assertNotIn('aspectRatio', payload)
            self.assertNotIn('resolution', payload)
            self.assertEqual(payload['clientJobId'], 'stable-task-123')
            self.assertEqual(payload['imageUrls'], ['reference'])
            self.assertTrue(config['upload_url'].endswith('?provider=apizn'))
        self.assertEqual(configure_channel(base, 'apizn')['size'], '1280x720')

    def test_running_and_custom_preserve_original_parameters(self):
        payload = dict(prompt='tree', aspectRatio='9:16', resolution='2k')
        self.assertEqual(generation_payload(payload, {}), payload)
        actual = generation_payload(payload, dict(cloud_pool='1'))
        self.assertEqual(actual, {**payload, 'method':'running', 'provider':'runninghub'})

    def test_invalid_sizes_rejected_at_local_boundary(self):
        for size in ['3072x2560', '2560x2560', '4096x4096', 'bogus']:
            with self.assertRaises(ValidationError):
                ImageRequest(prompt='tree', method='apizn', size=size)
        self.assertEqual(ImageRequest(prompt='tree').size, '1280x720')
        self.assertEqual(GenerateRequest.model_fields['size'].default, '1280x720')

    def test_studio_and_video_configs_preserve_selected_size(self):
        client = MagicMock()
        client.image_pool_runtime.return_value = dict(base_url='https://pool.example/api/v1',
                                                     access_token='token', refresh_token='refresh')
        with patch('backend.app.cloud_client.cloud_client_for', return_value=client):
            config, _ = config_for(1, ImageRequest(prompt='tree', provider='pool', method='apizn', size='720x1280'))
            configs = _image_configs(dict(settings={'ratio':'9:16'}, creation_parameters=dict(use_cloud_image_pool=True,
                method='apizn',size='720x1280')), user_id=1)
        for item in [config, configs[0]]:
            self.assertEqual(item['size'], '720x1280')
            self.assertEqual(item['method'], 'apizn')
