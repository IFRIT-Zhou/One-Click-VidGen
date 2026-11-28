import tempfile
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from backend.app import image_studio as studio


class ImageQueueTests(unittest.TestCase):
    def setUp(self):
        studio.ACTIVE.clear();studio.QUEUED.clear();studio.RUNNING_LANES.clear()

    def test_bounded_parallel_queue_and_drain(self):
        workers=[]
        class Thread:
            def __init__(self,target,**kwargs):self.target=target
            def start(self):workers.append(self.target)
        with tempfile.TemporaryDirectory() as tmp,patch.object(studio.threading,'Thread',Thread),patch('module4_video_render._poster_worker_count',return_value=2),patch.object(studio,'execute') as execute:
            rows=[]
            for i in range(3):
                path=Path(tmp)/str(i);path.mkdir();row={'id':str(i)};rows.append(row)
                studio.enqueue(1,path,row,{'endpoint':'a','api_key':'key'})
            self.assertEqual([r['status'] for r in rows],['running','running','queued'])
            self.assertEqual(len(workers),2)
            workers.pop(0)()
            self.assertEqual(rows[2]['status'],'running')
            self.assertEqual(len(studio.ACTIVE),2)
            for worker in list(workers):worker()
            self.assertFalse(studio.ACTIVE)
            self.assertEqual(execute.call_count,3)

    def test_distinct_outlets_and_cancel_only_waiting(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(studio.threading.Thread,'start'),patch('module4_video_render._poster_worker_count',return_value=1),patch.object(studio,'require_user',return_value={'id':1}):
            rows=[]
            for i,endpoint in enumerate(['a','a','b']):
                path=Path(tmp)/str(i);path.mkdir();row={'id':str(i)};rows.append(row)
                studio.enqueue(1,path,row,{'endpoint':endpoint,'api_key':'key'})
            self.assertEqual([r['status'] for r in rows],['running','queued','running'])
            studio.cancel_queued('1',None)
            self.assertEqual(rows[1]['status'],'cancelled')
            self.assertNotIn((1,'1'),studio.ACTIVE)
            with self.assertRaises(Exception):studio.cancel_queued('0',None)

    def test_multiple_keys_are_used_and_total_limit_is_respected(self):
        configs = [dict(endpoint='a', api_key='key'+str(i)) for i in range(3)]
        config = dict(configs[0], _studio_configs=configs)
        workers = []
        class Thread:
            def __init__(self, target, **kwargs): self.target = target
            def start(self): workers.append(self.target)
        for total_limit in (2, 3):
            studio.ACTIVE.clear(); studio.QUEUED.clear(); studio.RUNNING_LANES.clear(); workers.clear()
            with tempfile.TemporaryDirectory() as tmp, patch.object(studio.threading, 'Thread', Thread), patch('module4_video_render._poster_worker_count', side_effect=lambda items, count: min(len(items), total_limit)), patch.object(studio, 'execute') as execute:
                rows = []
                for i in range(6):
                    path = Path(tmp)/str(i); path.mkdir(); row = {'id':str(i)}; rows.append(row)
                    studio.enqueue(1, path, row, config)
                self.assertEqual(sum(r['status']=='running' for r in rows), total_limit)
                self.assertTrue(all(count <= 1 for count in studio.RUNNING_LANES.values()))
                self.assertEqual(len({r['credential_fingerprint'] for r in rows}), 3)
                while workers:
                    workers.pop(0)()
                    self.assertLessEqual(sum(studio.RUNNING_LANES.values()), total_limit)
                self.assertEqual(execute.call_count, 6)
                self.assertFalse(studio.ACTIVE)

    def test_recovery_pins_original_key_and_rejects_removed_key(self):
        configs = [dict(endpoint='a', api_key='first'), dict(endpoint='a', api_key='second')]
        with tempfile.TemporaryDirectory() as tmp, patch.object(studio, 'ROOT', Path(tmp)), patch.object(studio, 'config_for', return_value=(dict(configs[0], _studio_configs=configs), None)), patch.object(studio, 'enqueue') as enqueue:
            path = studio.folder(1, 'abc'); path.mkdir(parents=True)
            row = dict(id='abc', prompt='test', status='awaiting_result', remote_task_id='original', resolution='2k', credential_fingerprint=hashlib.sha256(b'second').hexdigest())
            (path/'record.json').write_text(json.dumps(row), encoding='utf-8')
            studio.resume_existing(1, 'abc', query_only=True)
            self.assertEqual(enqueue.call_args.args[3]['api_key'], 'second')
            enqueue.reset_mock()
            configs.pop()
            with self.assertRaises(Exception) as caught:
                studio.resume_existing(1, 'abc', query_only=True)
            self.assertEqual(caught.exception.status_code, 409)
            enqueue.assert_not_called()

    def tearDown(self):
        studio.ACTIVE.clear();studio.QUEUED.clear();studio.RUNNING_LANES.clear()
