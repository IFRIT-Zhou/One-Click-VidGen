"""Exercise the actual upload -> submit -> poll -> download loop without a network."""
import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from PIL import Image

import module4_video_render as visual


def response(data, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = data if isinstance(data, bytes) else json.dumps(data).encode()
    result._content_consumed = True
    return result


class CloudImageReceiptTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.checkpoint = self.root / 'jobs' / 'job1' / 'story_plan'
        self.assets = self.root / 'visual' / 'assets'
        self.assets.mkdir(parents=True)
        stack.enter_context(patch.dict(os.environ, {
            'VISUAL_CHECKPOINT_DIR': str(self.checkpoint), 'VOICE_OVER_VIDEO_JOB_ID': 'job1',
            'RUNNINGHUB_SUBMIT_MAX_ATTEMPTS': '4', 'USER_REFERENCE_IMAGE_PATHS_JSON': '[]',
        }))
        stack.enter_context(patch.object(visual, 'PROJECT_ROOT', self.root))
        stack.enter_context(patch.object(visual, 'ASSETS_DIR', self.assets))
        stack.enter_context(patch.object(visual, '_REFERENCE_IMAGE_URLS', {}))
        stack.enter_context(patch.object(visual, '_retry_delay_seconds', return_value=0))
        stack.enter_context(patch.object(visual, '_request_with_cloud_refresh', side_effect=self.request))
        self.account = SimpleNamespace(user={'id': 'account-one'})
        client = Mock(user_id=7)
        client.sessions.get.return_value = self.account
        stack.enter_context(patch('backend.app.cloud_client.cloud_client_for_image', return_value=client))
        self.base = 'https://pool.test/api/v1'
        self.config = dict(cloud_pool='1', cloud_user_id='7', cloud_base_url=self.base,
                           api_key='secret-token', ratio='9:16', resolution='1k', method='running',
                           endpoint=self.base + '/image-pool/generate', query_url=self.base + '/image-pool/query',
                           upload_url=self.base + '/image-pool/media/upload')
        self.refs = [self.root / 'actor.png', self.root / 'scene.png']
        for ref in self.refs:
            ref.write_bytes(ref.name.encode())
        self.macro = dict(macro_scene_id='poster_001', image_prompt='private storyboard',
                          reference_image_paths=list(map(str, self.refs)), reference_binding_version=1)
        self.uploads, self.submits, self.queries, self.downloads = [], [], [], []
        self.orders = {}
        self.download_status = 400
        buffer = io.BytesIO()
        Image.new('RGB', (16, 9)).save(buffer, format='PNG')
        self.image = buffer.getvalue()
        self.query_status = 200
        self.result = None
        self.lose_ack = False

    def request(self, session, method, url, **kwargs):
        if url == self.config['upload_url']:
            self.uploads.append(kwargs['files']['file'][1])
            return response({'data': {'media_id': f'asset_{len(self.uploads)}'}})
        if url == self.config['endpoint']:
            payload = kwargs['json']
            self.submits.append(payload)
            task, original = self.orders.setdefault(payload['clientJobId'], (f'img_{len(self.orders)}', payload))
            self.assertEqual(original, payload, 'same key with different upstream media would cause HTTP 409')
            if self.lose_ack:
                raise visual.image_control.ImageWaitTimeout('lost ACK')
            return response({'data': {'taskId': task}})
        if url == self.config['query_url']:
            task = kwargs['json']['taskId']
            self.queries.append(task)
            if self.result:
                return response({'code': 0, 'data': self.result})
            return response({'data': {'status': 'SUCCESS', 'taskId': task,
                             'imageUrl': self.base + '/image-pool/results/' + task}}, self.query_status)
        self.assertEqual(method, 'GET')
        self.downloads.append(url)
        return response(self.image, self.download_status)

    def render(self, **updates):
        return visual._render_poster_with_retry({**self.macro, **updates},
                                                visual.RunningHubAccountPool([self.config]))

    def blocked(self, **updates):
        with self.assertRaisesRegex(visual.CloudImagePaused, '下载失败'):
            self.render(**updates)

    def test_four_posters_two_refs_eight_restarts_then_download_originals(self):
        for attempt in range(9):
            visual._REFERENCE_IMAGE_URLS.clear()
            os.environ['VOICE_OVER_VIDEO_RESUME'] = str(int(attempt > 0))
            if attempt == 8:
                self.download_status = 200
            for index in range(4):
                slot = f'poster_{index:03}'
                if attempt < 8:
                    self.blocked(macro_scene_id=slot)
                else:
                    self.assertEqual(self.render(macro_scene_id=slot).read_bytes(), self.image)
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.submits), 4)
        self.assertEqual(self.queries, ['img_0', 'img_1', 'img_2', 'img_3'] * 9)
        self.assertEqual(len(self.downloads), 36)
        receipts = list((self.checkpoint / 'image_orders').glob('*.json'))
        self.assertEqual(len(receipts), 4)
        for path in receipts:
            data = path.read_text(encoding='utf-8')
            for sensitive in ('secret-token', 'private storyboard', 'https:', 'account-one', 'actor.png'):
                self.assertNotIn(sensitive, data)

    def test_lost_ack_reuses_original_ordered_media_and_key(self):
        self.lose_ack = True
        with self.assertRaises(visual.image_control.ImageWaitTimeout):
            self.render()
        visual._REFERENCE_IMAGE_URLS.clear()
        self.lose_ack = False
        self.config['api_key'] = 'rotated'
        self.blocked()
        self.assertEqual(self.submits[0], self.submits[1])
        self.assertEqual(len(self.orders), 1)
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(self.queries, ['img_0'])

    def test_apizn_failure_does_not_inherit_runninghub_new_job_retries(self):
        from backend.app.cloud_image_channel import configure_channel
        self.config = configure_channel(self.config, 'apizn')
        self.result = {'status': 'FAILED', 'errorCode': 'APIZN_UPSTREAM_REJECTED', 'taskId': 'img_0'}
        with self.assertRaisesRegex(RuntimeError, '未自动重试'):
            self.render()
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(self.submits[0]['provider'], 'apizn')
        self.assertEqual(self.submits[0]['size'], '720x1280')
        self.assertEqual(len(self.orders), 1)

    def test_apizn_extra_references_rejected_before_any_upload(self):
        from backend.app.cloud_image_channel import configure_channel
        self.config = configure_channel(self.config, 'apizn')
        with self.assertRaisesRegex(ValueError, '4 张'):
            self.render(reference_image_paths=[str(self.refs[0])] * 5)
        self.assertFalse(self.uploads or self.submits)

    def test_storyboard_moderation_uses_original_order_and_never_auto_rewrites(self):
        pool = visual.RunningHubAccountPool([self.config], per_key_concurrency=1)
        for code in ('IMAGE_GENERATION_FAILED', 0, '0', None, '', '1501'):
            self.result = {
                'status': 'FAILED', 'taskId': 'img_0', 'errorCode': code,
                'message': 'RunningHub 图片生成失败（上游错误码：1501），请联系管理员排查。',
            }
            with self.subTest(code=code), \
                 patch.object(visual, '_rewrite_prompt_after_moderation') as rewrite, \
                 self.assertRaises(visual.RunningHubModerationError) as failed:
                visual._render_poster_attempts(self.macro, pool)
            self.assertTrue(failed.exception.confirmed_terminal)
            self.assertEqual(failed.exception.error_code, 1501)
            self.assertIn('参考图', str(failed.exception))
            self.assertFalse(pool._active_leases)
            rewrite.assert_not_called()
        self.assertEqual(self.queries, ['img_0'] * 6)
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(len(self.uploads), 2)

    def test_rescue_edit_changes_order_once_then_downloads_under_the_new_identity(self):
        from backend.app import poster_rescue
        self.result = {'status': 'FAILED', 'taskId': 'img_0', 'errorCode': 0,
                       'message': 'RunningHub 图片生成失败（上游错误码：1501）'}
        with self.assertRaises(visual.RunningHubModerationError):
            self.render()
        poster_rescue.record_failure(self.checkpoint, self.macro, moderation=True)
        root = self.checkpoint.parent
        row, = poster_rescue.items(root)
        poster_rescue.decide(root, row['part'], row['id'], row['revision'], prompt='new landscape', keep=[])
        self.assertEqual(len(self.submits), 1)
        self.result = None
        self.blocked()  # New order finished; losing the download must not resubmit it.
        self.download_status = 200
        self.assertTrue(self.render().is_file())
        self.assertEqual(len(self.submits), 2)
        self.assertNotEqual(self.submits[0]['clientJobId'], self.submits[1]['clientJobId'])
        self.assertEqual(self.submits[1]['prompt'], 'new landscape')
        self.assertNotIn('imageUrls', self.submits[1])
        self.assertEqual(self.queries, ['img_0', 'img_1', 'img_1'])

    def test_parent_success_does_not_hide_upstream_error_or_turn_arbitrary_digits_into_codes(self):
        for data in ({'errorCode': 1501}, {'message': '上游错误码: 1501'},
                     {'errorMessage': '{"errorCode":"1501"}'}):
            result = dict(errorCode='0', message='success', data=data)
            self.assertEqual(visual._runninghub_result_error_code(result), 1501)
        self.assertIsNone(visual._runninghub_result_error_code({'message': 'task:1501'}))
        self.assertEqual(visual._runninghub_result_error_code({'message': '上游错误码：15012'}), 15012)
        with self.assertRaises(visual.RunningHubModerationError) as rejected:
            visual._handle_runninghub_submit_error({'code': 0, 'message': '上游错误码：1501'})
        self.assertFalse(rejected.exception.confirmed_terminal)

    def test_moderation_message_is_not_evidence_of_a_matching_terminal_order(self):
        pool = visual.RunningHubAccountPool([self.config])
        with patch.object(visual, '_submit_poster', side_effect=visual.RunningHubModerationError('审核提示')) as submit, \
             self.assertRaisesRegex(visual.CloudImagePaused, '无法确认原单状态'):
            visual._render_poster_attempts(self.macro, pool)
        self.assertEqual(submit.call_count, 1)
        self.assertFalse(pool._active_leases)
        for updates in ({'taskId': 'other'}, {'taskId': ''}, {'errorCode': 'IMAGE_POLL_TIMEOUT'}):
            self.result = {'status': 'FAILED', 'taskId': 'img_0', 'message': '上游错误码：1501', **updates}
            with self.subTest(updates=updates), self.assertRaises(visual.CloudImagePaused):
                visual._render_poster_attempts(self.macro, visual.RunningHubAccountPool([self.config]))
        self.assertEqual(len(self.submits), 1)

    def test_retry_exhaustion_keeps_terminal_certainty_for_per_shot_repair(self):
        for terminal in (True, False):
            error = visual.RunningHubResultRetryableError(
                'workflow failed', confirmed_terminal=terminal, status='FAILED' if terminal else 'UNKNOWN',
                error_code=7301, error_message='workflow failed',
            )
            pool = visual.RunningHubAccountPool([self.config])
            with self.subTest(terminal=terminal), \
                 patch.dict(os.environ, {'RUNNINGHUB_RESULT_MAX_RETRIES': '1'}), \
                 patch.object(visual, '_wait_for_poster', side_effect=error) as wait, \
                 self.assertRaises(visual.RunningHubResultRetryableError) as failed:
                visual._render_poster_attempts(self.macro, pool)
            self.assertEqual(wait.call_count, 2)
            self.assertEqual(failed.exception.confirmed_terminal, terminal)
            self.assertEqual(failed.exception.error_code, 7301)
            self.assertFalse(pool._active_leases)

    def test_new_paths_reuse_but_order_bytes_prompt_and_channel_matter(self):
        self.blocked()
        moved = self.root / 'renamed.png'
        moved.write_bytes(self.refs[0].read_bytes())
        self.blocked(reference_image_paths=[str(moved), str(self.refs[1])])
        self.blocked(reference_image_paths=list(reversed(self.macro['reference_image_paths'])))
        self.refs[0].write_bytes(b'new actor')
        self.blocked()
        self.assertEqual(self.uploads[-1], b'new actor')
        self.blocked(image_prompt='new instructions')
        self.config.update(method='apizn', ratio='1:1', size='1024x1024')
        self.blocked()
        self.blocked()
        self.config.update(ratio='3:2', size='1536x1024')
        self.blocked()
        self.assertEqual(len(self.submits), 6)
        self.assertEqual(len(self.orders), 6)

    def test_ambiguous_query_and_changed_account_never_create_another_order(self):
        for status in (404, 400, 403, 409):
            self.query_status = status
            with self.assertRaisesRegex(visual.CloudImagePaused, '未重新提交'):
                self.render()
        for code in ('ICAN_OUTCOME_UNKNOWN', 'IMAGE_POLL_TIMEOUT', 'ICAN_RESULT_DOWNLOAD_FAILED',
                     'APIZN_OUTCOME_UNKNOWN', 'APIZN_RESULT_DOWNLOAD_FAILED'):
            self.result = {'status': 'FAILED', 'errorCode': code, 'taskId': 'img_0'}
            with self.assertRaisesRegex(visual.CloudImagePaused, '未重新提交'):
                self.render()
        self.account.user['id'] = 'other-account'
        with self.assertRaisesRegex(visual.CloudImagePaused, '原账号'):
            self.render()
        self.assertEqual(len(self.queries), 9)
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(len(self.uploads), 2)

    def test_damaged_receipt_is_not_a_cache_miss(self):
        self.blocked()
        path = next((self.checkpoint / 'image_orders').glob('*.json'))
        path.write_bytes(b'{')
        with self.assertRaisesRegex(visual.CloudImagePaused, '原单记录'):
            self.render()
        self.assertEqual(len(self.submits), 1)

    def test_no_reference_and_long_parts_are_isolated(self):
        for part in ('story_plan.part_001', 'story_plan.part_002', 'story_plan.part_001'):
            os.environ['VISUAL_CHECKPOINT_DIR'] = str(self.checkpoint.with_name(part))
            self.blocked(reference_image_paths=[])
        self.assertEqual(self.queries, ['img_0', 'img_1', 'img_0'])
        self.assertEqual(len(self.submits), 2)
        self.assertFalse(self.uploads)

    def test_two_workers_one_submit(self):
        start = threading.Barrier(2)
        def worker():
            start.wait(timeout=5)
            self.blocked()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [executor.submit(worker) for _ in range(2)]
            for result in results:
                result.result(timeout=10)
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(self.queries, ['img_0', 'img_0'])

    def test_video_temp_output_changes_but_manual_redraw_is_independent(self):
        path = self.root / 'workspace' / 'video_studio' / '1' / 'project' / 'assets'
        path.mkdir(parents=True)
        for filename in ('first.jpg', 'second.jpg'):
            self.blocked(_output_path=str(path / filename), _cloud_slot='video:project:slot')
        for filename in ('redraw1.jpg', 'redraw2.jpg'):
            self.blocked(_output_path=str(path / filename))
        self.assertEqual(len(self.submits), 3)
        self.assertEqual(self.queries, ['img_0', 'img_0', 'img_1', 'img_2'])

    def test_video_project_reopens_with_reference_snapshot_and_original_task(self):
        from backend.app import video_studio as studio
        project = self.root / 'workspace' / 'video_studio' / '7' / 'test-project'
        project.mkdir(parents=True)
        (project / 'actor.png').write_bytes(self.image)
        record = dict(id=project.name, revision=1, status='image_review', logs=[], settings={},
                      references=[dict(id='portrait', file='actor.png', label='图2')],
                      shots=[dict(id='s1', image_prompt='图2的主角在海边', image_status='pending',
                                  reference_ids=['portrait'])])
        sync_worker = SimpleNamespace(Event=threading.Event, Thread=lambda target, **kw: SimpleNamespace(start=target))
        with patch.object(studio, 'threading', sync_worker), patch.object(studio, '_prepare_scene_assets'), \
             patch.object(studio, '_image_language_scope', side_effect=lambda *args: ExitStack()), \
             patch.object(visual, 'shared_runninghub_account_pool',
                          side_effect=lambda configs, **kw: visual.RunningHubAccountPool(configs)):
            studio._start_storyboard_images(project, record, [self.config])
            resumed = studio.read(project)
            self.assertIn('下载失败', resumed['error'])
            self.assertTrue(resumed['shots'][0]['pending_image_order'])
            visual._REFERENCE_IMAGE_URLS.clear()
            self.download_status = 200
            studio._start_storyboard_images(project, resumed, [self.config])
            shot = studio.read(project)['shots'][0]
            self.assertEqual(shot['image_status'], 'completed', shot.get('image_error'))
            self.assertNotIn('pending_image_order', shot)
            self.assertEqual(len(shot['image_reference_snapshot']['references']), 1)
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(self.queries, ['img_0', 'img_0'])

    def test_bad_file_and_wrong_task_are_not_completed_or_reordered(self):
        self.download_status = 200
        image = self.image
        self.image = b'<html>gateway error</html>'
        with self.assertRaisesRegex(visual.CloudImagePaused, '不完整'):
            self.render()
        self.assertFalse(list(self.assets.iterdir()))
        self.image = image
        self.result = {'taskId': 'another', 'status': 'FAILED'}
        with self.assertRaisesRegex(visual.CloudImagePaused, '未重新提交'):
            self.render()
        self.result = None
        self.assertEqual(self.render().read_bytes(), image)
        self.assertEqual(len(self.submits), 1)

    def test_confirmed_failure_retry_receipt_survives_restart(self):
        self.result = {'taskId': 'img_0', 'status': 'FAILED', 'errorCode': 'IMAGE_GENERATION_FAILED'}
        def switch_result(*args):
            self.result = None
        with patch.object(visual.image_control, 'wait', side_effect=switch_result):
            self.blocked()
        self.assertTrue(self.submits[-1]['clientJobId'].endswith('-retry-1'))
        visual._REFERENCE_IMAGE_URLS.clear()
        self.blocked()
        self.assertEqual(self.queries, ['img_0', 'img_1', 'img_1'])
        self.assertEqual(len(self.submits), 2)

    def test_ambiguous_submit_cannot_trigger_new_prompt_and_key(self):
        def ambiguous(session, method, url, **kwargs):
            if url == self.config['endpoint']:
                self.submits.append(kwargs['json'])
                return response({'message': '内容审核服务异常'}, 500)
            return self.request(session, method, url, **kwargs)
        with patch.object(visual, '_request_with_cloud_refresh', side_effect=ambiguous):
            with self.assertRaisesRegex(visual.CloudImagePaused, '停止自动改写'):
                self.render()
        self.assertEqual(len(self.submits), 1)
        self.blocked()
        self.assertEqual(self.submits[0], self.submits[1])

    def test_partial_pool_batch_never_installs_neighbor_as_a_completed_asset(self):
        mapping = [{'macro_scene_id': 'one'}, {'macro_scene_id': 'two'}]
        with patch.object(visual, '_poster_worker_count', return_value=1), \
             patch.object(visual, '_render_poster_with_retry', side_effect=[Path('done.jpg'), OSError('disk full')]), \
             patch.object(visual, '_record_partial_poster_success') as save, \
             patch.object(visual.shutil, 'copy2') as copy, \
             patch.dict(os.environ, {'RUNNINGHUB_ALLOW_NEIGHBOR_FALLBACK': '1'}):
            with self.assertRaisesRegex(RuntimeError, 'disk full'):
                visual.render_posters_concurrently(mapping, [self.config])
        save.assert_called_once()
        copy.assert_not_called()

    def test_simultaneous_failed_queries_only_advance_one_generation(self):
        context = visual._cloud_order_context(self.macro)
        other = dict(context)
        retry = dict(status='FAILED', error_code=None, error_message='confirmed')
        self.assertEqual(visual._advance_cloud_retry_generation(context, **retry), 1)
        with self.assertRaises(visual.CloudImagePaused):
            visual._advance_cloud_retry_generation(other, **retry)
        self.assertEqual(visual._hydrate_cloud_retry_context(other)['_cloud_retry_generation'], 1)

    def test_401_replay_cannot_use_another_cloud_account(self):
        from backend.app.cloud_client import CloudClient, CloudConfig, CloudApiError
        client = CloudClient(7, session_store=Mock(), config=CloudConfig(base_url=self.base))
        sessions = [SimpleNamespace(user={'id': actor}, access_token=actor) for actor in ('a', 'b')]
        with patch.object(client, '_ensure_access_token', side_effect=sessions), \
             patch.object(client, '_refresh_access_token'), patch('requests.request', return_value=response({}, 401)) as send:
            with self.assertRaisesRegex(CloudApiError, '切回原账号'):
                client._send('POST', '/image-pool/generate', expected_account_id='a')
        self.assertEqual(send.call_count, 1)

    def test_subprocess_error_reaches_job_instead_of_exit_code(self):
        from backend.app.pipeline import Job, run_command
        store = Mock()
        store.is_cancelled.return_value = False
        process = Mock(stdout=['backend.app.cloud_image_receipts.CloudImagePaused: 原单已保留，未重新提交\n'])
        process.wait.return_value = 1
        with patch('backend.app.pipeline.subprocess.Popen', return_value=process), \
             patch('backend.app.subtitle_layout.presentation_env', return_value={}):
            with self.assertRaisesRegex(RuntimeError, '原单已保留，未重新提交'):
                run_command(Job(id='test', step='visual'), store, ['python'], '模块 4 在线海报与页面生成')

    def test_old_untracked_order_requires_separate_confirmation(self):
        from backend.app import main
        from backend.app.pipeline import Job
        from fastapi import HTTPException
        job = Job(id='legacy', step='visual', status='failed', user_id=7,
                  request={'use_cloud_image_pool': True})
        line = '[11:00:00] 海报任务已提交: poster_001 (1/4) [云端号池] (img_old)'
        job.logs = [line, '[11:00:02] poster_001 下载网络异常，稍后重试: HTTPError']
        with patch.object(main, 'require_user', return_value={'id': 7}), patch.object(main, 'store') as store:
            store.get.return_value = job
            with self.assertRaises(HTTPException) as err:
                main.resume_job('legacy', Mock())
            self.assertEqual(err.exception.status_code, 428)
            self.assertIn('再次扣积分', err.exception.detail)
            store.resume.assert_not_called()
            main.resume_job('legacy', Mock(), confirm_legacy_image_cost=True)
            store.resume.assert_called_once_with(job)
            for logs in ([line, '海报已生成: poster_001_aa33.jpg'], [line + ' [原单已保存]'], []):
                store.resume.reset_mock()
                job.logs = logs
                main.resume_job('legacy', Mock())
                store.resume.assert_called_once_with(job)
