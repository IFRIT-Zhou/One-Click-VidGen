"""Personal RH studio presets: local credentials and synthetic image bytes only."""
import io
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image
from backend.app import image_profiles, image_studio as studio


ORIGIN = 'https://www.runninghub.ai'
MODEL = '/openapi/v2/rhart-image-g-2.5-official-token/sunburst'


class SunburstStudioTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.profile = dict(id='my-rh', name='RH', model_id='old-model', protocol='async_task',
                            base_url=ORIGIN, text_endpoint='/{model}/text-to-image',
                            reference_endpoint='/{model}/image-to-image', query_endpoint='/old/query',
                            api_keys=['test-only-key'], resolutions=['1k','2k'], reference_images=True)
        self.stack.enter_context(patch.object(image_profiles, 'profile_by_id', return_value=self.profile))
        self.stack.enter_context(patch('backend.app.config._parse_env_lines', return_value={}))
        self.stack.enter_context(patch.object(studio, 'ROOT', self.root))
        self.stack.enter_context(patch.object(studio, 'require_user', return_value={'id':1}))
        self.queue = self.stack.enter_context(patch.object(studio, 'enqueue'))

    def submit(self, **changes):
        args = dict(prompt='透明图标', profile_id='my-rh', rh_model='sunburst_2_5',
                    transparent_background=True, resolution='2k', ratio='1:1')
        response = studio.create(studio.ImageRequest(**{**args, **changes}), None)
        self.assertEqual(response['id'], self.queue.call_args.args[2]['id'])
        return self.queue.call_args.args

    @staticmethod
    def png(opaque=False):
        out = io.BytesIO()
        image = Image.new('RGBA', (4, 2), (20, 100, 160, 255))
        if not opaque:
            image.putpixel((0, 0), (0, 0, 0, 0))
            image.putpixel((2, 0), (20, 100, 160, 95))
        image.save(out, 'PNG')
        return out.getvalue()

    @staticmethod
    def reply(**body):
        response = MagicMock(status_code=200)
        response.json.return_value = body
        return response

    def process(self, args, raw, *, recovering=False, usage=None):
        session = MagicMock()
        session.__enter__.return_value = session
        responses = [] if recovering else [self.reply(taskId='task-1', status='QUEUED')]
        responses += [self.reply(status='SUCCESS', usage=usage, results=[{'url':'https://cdn.example/result.png', 'outputType':'png'}]),
                      MagicMock(status_code=200, content=raw)]
        session.request.side_effect = responses
        with patch.object(studio.requests, 'Session', return_value=session):
            studio.execute(*args)
        return session.request.call_args_list

    def test_text_submission_and_real_alpha_survive_download(self):
        args = self.submit()
        _, path, record, *_ = args
        calls = self.process(args, self.png())
        self.assertEqual(record['status'], 'completed', record['message'])
        self.assertEqual([c.args[1] for c in calls], [ORIGIN+MODEL+'/text-to-image', ORIGIN+'/openapi/v2/query', 'https://cdn.example/result.png'])
        body = calls[0].kwargs['json']
        self.assertEqual((body['prompt'], body['background'], body['outputFormat'], body['resolution'], body['aspectRatio']),
                         ('透明图标', 'transparent', 'png', '2k', '1:1'))
        self.assertNotIn('model', body)
        self.assertNotIn('imageUrls', body)
        self.assertEqual(calls[0].kwargs['headers']['Authorization'], 'Bearer test-only-key')
        self.assertNotIn('Authorization', calls[-1].kwargs.get('headers', {}))
        self.assertNotIn('test-only-key', (path/'record.json').read_text(encoding='utf-8'))
        with Image.open(path/'result.png') as result:
            self.assertEqual((result.format, result.mode), ('PNG', 'RGBA'))
            self.assertEqual((result.getpixel((0,0))[3], result.getpixel((2,0))[3]), (0,95))

    def test_reference_uses_edit_and_retains_reference_alpha(self):
        source = self.root/'input.png'
        source.write_bytes(self.png())
        with patch.object(studio, 'upload_path', return_value=source):
            args = self.submit(references=['asset-id'])
        calls = self.process(args, self.png())
        self.assertEqual(args[2]['status'], 'completed', args[2]['message'])
        self.assertEqual(calls[0].args[1], ORIGIN+MODEL+'/edit')
        import base64
        self.assertEqual(calls[0].kwargs['json']['imageUrls'], ['data:image/png;base64,'+base64.b64encode(source.read_bytes()).decode()])

    def test_opaque_png_not_presented_as_transparent_and_no_resubmit(self):
        args = self.submit()
        calls = self.process(args, self.png(opaque=True))
        self.assertEqual(args[2]['status'], 'failed', args[2])
        self.assertIn('透明', args[2]['message'])
        self.assertFalse((args[1]/'result.png').exists())
        self.assertEqual(sum('prompt' in c.kwargs.get('json', {}) for c in calls), 1)
        self.assertEqual(args[2]['remote_task_id'], 'task-1')

    def test_resume_queries_only_and_preserves_transparency_requirement(self):
        _, path, record, *_ = self.submit()
        record.update(status='awaiting_result', remote_task_id='task-1')
        studio.save(path, record)
        self.queue.reset_mock()
        studio.resume_existing(1, record['id'], query_only=True)
        args = self.queue.call_args.args
        calls = self.process(args, self.png(opaque=True), recovering=True)
        self.assertEqual(calls[0].args[1], ORIGIN+'/openapi/v2/query')
        self.assertEqual(calls[0].kwargs['json'], {'taskId':'task-1'})
        self.assertEqual(len(calls), 2)
        self.assertEqual(args[2]['status'], 'failed')
        self.assertIn('透明', args[2]['message'])

    def test_foreign_profile_cannot_supply_its_key(self):
        self.profile['base_url'] = 'https://proxy.example'
        with self.assertRaises((studio.HTTPException, ValueError)):
            self.submit()
        self.queue.assert_not_called()

    def test_missing_profile_and_cloud_pool_rejected_before_accessing_keys(self):
        with patch('module4_video_render._provider_configs') as fallback, patch('backend.app.cloud_client.cloud_client_for') as pool:
            for changes in (dict(profile_id=None), dict(provider='pool'), dict(method='apizn')):
                with self.subTest(changes=changes), self.assertRaises(studio.HTTPException):
                    self.submit(**changes)
            fallback.assert_not_called()
            pool.assert_not_called()
            self.queue.assert_not_called()

    def test_opaque_output_is_allowed_if_transparency_was_not_requested(self):
        args = self.submit(transparent_background=False)
        calls = self.process(args, self.png(opaque=True))
        self.assertEqual(calls[0].kwargs['json']['background'], 'auto')
        self.assertEqual(args[2]['status'], 'completed', args[2]['message'])

    def test_existing_model_and_channels_unchanged_without_opt_in(self):
        record = studio.create(studio.ImageRequest(prompt='普通海报', profile_id='my-rh'), None)
        config = self.queue.call_args.args[3]
        self.assertEqual(config['endpoint'], ORIGIN+'/old-model/text-to-image')
        self.assertEqual(config['query_url'], ORIGIN+'/old/query')
        self.assertEqual(config['model'], 'old-model')
        self.assertEqual(record.get('transparent_background', False), False)

    def test_flare_uses_compact_exact_ratio_not_saved_4k(self):
        for ratio in ('2:1','16:9','3:2','1:1','3:4','2:3','9:16','21:9'):
            with self.subTest(ratio=ratio):
                args = self.submit(rh_model='flare_2_6', ratio=ratio, resolution='4k')
                calls = self.process(args, self.png(), usage={'thirdPartyConsumeMoney':'0.015',
                    'consumeMoney':0, 'consumeCoins':None, 'other':'not stored'})
                self.assertEqual(args[2]['status'], 'completed', args[2]['message'])
                self.assertEqual(args[2]['rh_usage'], {'thirdPartyConsumeMoney':'0.015','consumeMoney':'0'})
                body = calls[0].kwargs['json']
                self.assertEqual(body, dict(prompt='透明图标', size=args[2]['rh_size'],
                    complexity='low', quality='low', outputFormat='png', background='transparent'))
                self.assertEqual(calls[0].args[1], ORIGIN+'/openapi/v2/rhart-image-g-2.6-official-token/flare/text-to-image')
                self.assertEqual(calls[1].kwargs['json'], {'taskId':'task-1'})
                w,h = map(int, body['size'].split('x'))
                rw,rh = map(int, ratio.split(':'))
                self.assertTrue(655360 <= w*h < 1000000)
                self.assertEqual((w%16,h%16,w*rh-h*rw), (0,0,0))

    def test_flare_edit_keeps_input_alpha_and_never_escalates_or_reposts(self):
        source = self.root/'input.png'
        source.write_bytes(self.png())
        with patch.object(studio, 'upload_path', return_value=source):
            args = self.submit(rh_model='flare_2_6', references=['input'])
        calls = self.process(args, self.png(opaque=True))
        self.assertEqual(calls[0].args[1], ORIGIN+'/openapi/v2/rhart-image-g-2.6-official-token/flare/edit')
        self.assertTrue(calls[0].kwargs['json']['imageUrls'][0].startswith('data:image/png;base64,'))
        self.assertEqual(calls[0].kwargs['json']['quality'], 'low')
        self.assertEqual(len(calls), 3)
        self.assertEqual(args[2]['status'], 'failed')
        self.assertNotIn('rh_usage', args[2])
        self.assertFalse((args[1]/'result.png').exists())
        self.queue.reset_mock()
        studio.resume_existing(1, args[2]['id'], query_only=True)
        recovery = self.queue.call_args.args
        calls = self.process(recovery, self.png(), recovering=True)
        self.assertEqual(calls[0].kwargs['json'], {'taskId':'task-1'})
        self.assertEqual(len(calls), 2)
        self.assertEqual(recovery[2]['rh_model'], 'flare_2_6')
        self.assertEqual(recovery[2]['status'], 'completed')

    def test_flare_blocks_non_rh_profile_before_enqueue(self):
        self.profile['base_url'] = 'https://other.example'
        with self.assertRaises(studio.HTTPException):
            self.submit(rh_model='flare_2_6')
        self.queue.assert_not_called()


if __name__ == '__main__':
    unittest.main()
