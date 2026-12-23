import json
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
import requests
from backend.app import image_studio as studio


class ImageStudioTests(unittest.TestCase):
    def test_legacy_ican_query_only_and_no_automatic_resubmit(self):
        client = MagicMock()
        client.image_pool_runtime.return_value = dict(base_url='https://pool.invalid/api/v1',
            access_token='test', refresh_token='test-refresh')
        with tempfile.TemporaryDirectory() as directory, patch.object(studio, 'ROOT', Path(directory)), \
                patch('backend.app.cloud_client.cloud_client_for', return_value=client), \
                patch.object(studio, 'enqueue') as enqueue:
            path = studio.folder(1, 'abcdef')
            path.mkdir(parents=True)
            record = dict(id='abcdef', provider='pool', method='ican', size='2560x1440', ratio='16:9',
                          status='paused', prompt='原提示词', resolution='2560x1440', references=['old.png'])
            studio.save(path, record)
            with self.assertRaises(studio.HTTPException) as denied:
                studio.resume_existing(1, 'abcdef')
            self.assertEqual(denied.exception.status_code, 409)
            enqueue.assert_not_called()
            client.image_pool_runtime.assert_not_called()
            studio.save(path, dict(record, remote_task_id='original-order'))
            studio.resume_existing(1, 'abcdef')
            args = enqueue.call_args.args
            self.assertEqual(args[3]['method'], 'ican')
            self.assertEqual(args[3]['size'], '2560x1440')
            query = MagicMock()
            query.json.return_value = {'status':'FAILED', 'errorCode':'ICAN_OUTCOME_UNKNOWN'}
            with patch('module4_video_render._request_with_cloud_refresh', return_value=query) as transport:
                studio.execute(*args)
            self.assertEqual(transport.call_count, 1)
            self.assertEqual(transport.call_args.args[2], 'https://pool.invalid/api/v1/image-pool/query')
            self.assertEqual(transport.call_args.kwargs['json'], {'taskId':'original-order'})
            self.assertIn('ICAN_OUTCOME_UNKNOWN', args[2]['message'])
            self.assertNotIn('None', args[2]['message'])

    def test_remote_queue_timeout_remains_recoverable_without_resubmission(self):
        with patch.object(studio.image_control,'wait',side_effect=studio.image_control.ImageWaitTimeout('300 秒等待超时')):
            session,record=self.run_case(results=[{'taskId':'remote1'},{'status':'QUEUED'}])
        self.assertEqual(record['status'],'awaiting_result')
        self.assertEqual(record['remote_status'],'QUEUED')
        self.assertEqual(record['remote_task_id'],'remote1')
        self.assertIn('继续查询原任务',record['message'])
        self.assertEqual(session.request.call_count,2)

    def test_recovery_transport_only_queries_original_id_and_downloads(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)
            record=dict(id='abc123',prompt='原提示词',references=['missing-reference.png'],ratio='16:9',
                        resolution='2k',status='running',remote_task_id='original-task')
            buffer=io.BytesIO();Image.new('RGB',(32,16)).save(buffer,format='PNG')
            query=MagicMock();query.json.return_value={'status':'SUCCESS','imageUrl':'https://example.com/image.png'}
            download=MagicMock();download.content=buffer.getvalue()
            session=MagicMock();session.__enter__.return_value=session;session.request.side_effect=[query,download]
            with patch.object(studio.requests,'Session',return_value=session):
                studio.execute(1,path,record,dict(endpoint='https://example.com/generate',query_url='https://example.com/query',api_key='test'))
            self.assertEqual(record['status'],'completed',record)
            self.assertEqual(session.request.call_count,2)
            self.assertEqual(session.request.call_args_list[0].kwargs['json'],{'taskId':'original-task'})
            self.assertFalse(any('prompt' in c.kwargs.get('json',{}) for c in session.request.call_args_list))

    def test_query_only_recovery_rejects_missing_remote_id_before_config(self):
        with tempfile.TemporaryDirectory() as directory,patch.object(studio,'ROOT',Path(directory)),patch.object(studio,'config_for') as config:
            path=studio.folder(1,'abc123');path.mkdir(parents=True)
            studio.save(path,{'id':'abc123','status':'failed'})
            with self.assertRaises(studio.HTTPException):studio.resume_existing(1,'abc123',query_only=True)
            config.assert_not_called()

    def test_additional_aspect_ratios_are_accepted(self):
        for ratio in ('3:4', '3:2', '21:9'):
            with self.subTest(ratio=ratio):
                request = studio.ImageRequest(prompt='比例测试', ratio=ratio)
                self.assertEqual(request.ratio, ratio)

    def run_case(self, side_effect=None, results=None):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)
            record=dict(id='abc123',prompt='只提交我的原话',references=[],ratio='2:1',resolution='2k',status='running')
            session=MagicMock()
            session.__enter__.return_value=session
            from PIL import Image
            buffer=io.BytesIO()
            Image.new('RGB',(32,16)).save(buffer,format='PNG')
            download=MagicMock()
            download.content=buffer.getvalue()
            if side_effect:
                session.request.side_effect=side_effect
            else:
                responses=[]
                for result in results:
                    response=MagicMock()
                    response.json.return_value=result
                    responses.append(response)
                if results and str(results[-1].get('status','')).upper() == 'SUCCESS':
                    responses.append(download)
                session.request.side_effect=responses
            # Queue worker owns ACTIVE lifecycle; this test exercises transport only.
            with patch.object(studio.requests,'Session',return_value=session):
                studio.execute(1,path,record,dict(endpoint='https://example.com/generate',query_url='https://example.com/query',api_key='secret',refresh_token='refresh',cloud_base_url='https://example.com',cloud_pool='1'))
            stored=json.loads((path/'record.json').read_text(encoding='utf-8'))
            self.assertNotIn('secret',json.dumps(stored))
            return session,stored

    def test_submit_timeout_never_resubmits(self):
        session,record=self.run_case(side_effect=requests.Timeout('timeout'))
        self.assertEqual(session.request.call_count,1)
        self.assertEqual(record['status'],'failed')
        self.assertIn('尚未确认',record['message'])

    def test_terminal_failure_preserves_error_and_original_prompt(self):
        session,record=self.run_case(results=[{'taskId':'remote1'},{'status':'FAILED','errorCode':1501,'errorMessage':'blocked'}])
        self.assertEqual(session.request.call_count,2)
        payload=session.request.call_args_list[0].kwargs['json']
        self.assertEqual(payload['prompt'],'只提交我的原话')
        self.assertEqual(payload['clientJobId'],'image-studio-abc123')
        self.assertEqual(record['remote_task_id'],'remote1')
        self.assertIn('FAILED',record['message'])

    def test_paths_are_user_scoped_and_reject_traversal(self):
        self.assertNotEqual(studio.folder(1,'abc'),studio.folder(2,'abc'))
        with self.assertRaises(Exception):
            studio.folder(1,'../abc')

    def test_success_records_actual_dimensions(self):
        session,record=self.run_case(results=[{'taskId':'remote1'},{'status':'SUCCESS','results':[{'url':'https://example.com/image.png'}]}])
        self.assertEqual(record['status'],'completed')
        self.assertEqual((record['width'],record['height']),(32,16))
        self.assertEqual(session.request.call_count,3)

    def test_pool_runtime_keeps_refresh_token(self):
        client=MagicMock()
        client.image_pool_runtime.return_value={
            'base_url':'https://pool.example/api/v1',
            'access_token':'access-token',
            'refresh_token':'refresh-token',
        }
        with patch('backend.app.cloud_client.cloud_client_for',return_value=client):
            config, returned=studio.config_for(1,studio.ImageRequest(prompt='test',provider='pool'))
        self.assertIs(returned,client)
        self.assertEqual(config['refresh_token'],'refresh-token')
        self.assertEqual(config['endpoint'],'https://pool.example/api/v1/image-pool/generate')
        self.assertEqual(config['upload_url'],'https://pool.example/api/v1/image-pool/media/upload')

    def test_pool_references_are_uploaded_before_single_generation_submission(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'ref_1.png').write_bytes(b'first-reference')
            (path / 'ref_2.png').write_bytes(b'second-reference')
            record = dict(
                id='with-refs', prompt='按参考图生成', references=['ref_1.png', 'ref_2.png'],
                ratio='9:16', resolution='4k', status='running',
            )
            session = MagicMock()
            session.__enter__.return_value = session
            upload_one = MagicMock(status_code=200)
            upload_one.json.return_value = {'data': {'download_url': 'https://pool.example/media/one'}}
            upload_two = MagicMock(status_code=200)
            upload_two.json.return_value = {'data': {'download_url': 'https://pool.example/media/two'}}
            submit = MagicMock(status_code=200)
            submit.json.return_value = {'data': {'taskId': 'remote-with-refs'}}
            query = MagicMock(status_code=200)
            query.json.return_value = {
                'data': {'status': 'SUCCESS', 'imageUrl': 'https://pool.example/result.png'},
            }
            from PIL import Image
            buffer = io.BytesIO()
            Image.new('RGB', (18, 32)).save(buffer, format='PNG')
            download = MagicMock(status_code=200, content=buffer.getvalue())
            session.request.side_effect = [upload_one, upload_two, submit, query, download]
            studio.ACTIVE.add(1)
            config = dict(
                endpoint='https://pool.example/image-pool/generate',
                query_url='https://pool.example/image-pool/query',
                upload_url='https://pool.example/image-pool/media/upload',
                api_key='access', refresh_token='refresh',
                cloud_base_url='https://pool.example', cloud_pool='1',
            )
            client = MagicMock()
            with patch.object(studio.requests, 'Session', return_value=session):
                studio.execute(1, path, record, config, client)

            stored = json.loads((path / 'record.json').read_text(encoding='utf-8'))
            self.assertEqual(stored['status'], 'completed', stored.get('message'))
            self.assertEqual(session.request.call_count, 5)
            submitted = session.request.call_args_list[2].kwargs['json']
            self.assertEqual(submitted['imageUrls'], [
                'https://pool.example/media/one', 'https://pool.example/media/two',
            ])
            self.assertEqual(submitted['clientJobId'], 'image-studio-with-refs')
            self.assertEqual(sum('prompt' in (call.kwargs.get('json') or {}) for call in session.request.call_args_list), 1)

    def test_pool_reference_upload_failure_does_not_submit_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'ref_1.png').write_bytes(b'reference')
            record = dict(
                id='upload-fails', prompt='按参考图生成', references=['ref_1.png'],
                ratio='2:1', resolution='2k', status='running',
            )
            session = MagicMock()
            session.__enter__.return_value = session
            rejected = MagicMock(status_code=422)
            rejected.raise_for_status.side_effect = requests.HTTPError('422 upload rejected', response=rejected)
            rejected.json.return_value = {'error': {'message': '文件格式无效'}}
            session.request.return_value = rejected
            studio.ACTIVE.add(1)
            config = dict(
                endpoint='https://pool.example/image-pool/generate',
                query_url='https://pool.example/image-pool/query',
                upload_url='https://pool.example/image-pool/media/upload',
                api_key='access', refresh_token='refresh',
                cloud_base_url='https://pool.example', cloud_pool='1',
            )
            with patch.object(studio.requests, 'Session', return_value=session):
                studio.execute(1, path, record, config, MagicMock())

            stored = json.loads((path / 'record.json').read_text(encoding='utf-8'))
            self.assertEqual(stored['status'], 'failed')
            self.assertIn('出图任务尚未提交', stored['message'])
            self.assertEqual(session.request.call_count, 1)

    def test_pool_query_401_refreshes_and_keeps_original_submission(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)
            record=dict(id='retry-safe',prompt='仅提交一次',references=[],ratio='2:1',resolution='2k',status='running')
            session=MagicMock()
            session.__enter__.return_value=session
            submit=MagicMock(status_code=200); submit.json.return_value={'taskId':'remote1'}
            expired=MagicMock(status_code=401); expired.close=MagicMock()
            query=MagicMock(status_code=200); query.json.return_value={'status':'SUCCESS','results':[{'url':'https://example.com/image.png'}]}
            from PIL import Image
            buffer=io.BytesIO(); Image.new('RGB',(32,16)).save(buffer,format='PNG')
            download=MagicMock(status_code=200); download.content=buffer.getvalue()
            session.request.side_effect=[submit,expired,query,download]
            refreshed=MagicMock(status_code=200); refreshed.json.return_value={'access_token':'new-access','refresh_token':'new-refresh','expires_in':900}
            client=MagicMock()
            studio.ACTIVE.add(1)
            config=dict(endpoint='https://example.com/generate',query_url='https://example.com/query',api_key='old-access',refresh_token='old-refresh',cloud_base_url='https://example.com',cloud_pool='1')
            with patch.object(studio.requests,'Session',return_value=session), patch('module4_video_render.requests.post',return_value=refreshed):
                studio.execute(1,path,record,config,client)
            self.assertEqual(record['status'],'completed',record.get('message'))
            self.assertEqual(session.request.call_count,4)
            self.assertEqual(session.request.call_args_list[0].kwargs['json']['clientJobId'],'image-studio-retry-safe')
            self.assertEqual(sum(1 for call in session.request.call_args_list if call.kwargs.get('json',{}).get('prompt') == '仅提交一次'),1)
            self.assertEqual(config['api_key'],'new-access')
            client.adopt_image_pool_runtime.assert_called_once()
