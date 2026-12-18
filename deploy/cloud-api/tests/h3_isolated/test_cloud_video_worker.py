import base64
import hashlib
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import test_cloud_video_api as fixture
from sqlalchemy.orm import Session, sessionmaker

spec = importlib.util.spec_from_file_location("h3test.cloud_video_worker", Path(__file__).parents[2] / "app/cloud_video_worker.py")
worker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = worker
spec.loader.exec_module(worker)


class Node:
    def __init__(self):
        self.calls = []
        self.state = "succeeded"
        self.busy = False
        self.fail_submit = False
        self.bad_artifact = False

    def call(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if action == "status":
            return {"busy": self.busy}
        if action == "submit":
            if self.fail_submit:
                raise TimeoutError("secret upstream raw trace")
            return {"prompt_id": "fixed-prompt-id"}
        if action == "poll":
            return {"status": self.state, "timings": {"inference_seconds": 2, "prompt": "secret"}}
        if action == "cancel":
            self.busy = False
            if self.state == "running":
                self.state = "cancelled"
            return {"status": self.state}
        if action == "result":
            data = b"\0\0\0\x18ftypisom\0\0\0\0"
            return {"data_b64": base64.b64encode(data).decode(), "bytes": len(data), "sha256": "bad" if self.bad_artifact else hashlib.sha256(data).hexdigest()}
        raise AssertionError(action)


class WorkerTests(fixture.ApiTests):
    # Inherit fixtures/helpers only; API tests below also run in this suite.
    def queue(self, node):
        return worker.H3Queue(node, sessionmaker(fixture.engine, expire_on_commit=False), sleep=lambda _: None)

    def test_worker_submits_the_quoted_audio_bytes(self):
        with patch.dict(fixture.os.environ, {'CLOUD_VIDEO_AUDIO_ENABLED': '1'}):
            audio, wav = self.narration()
            quote = self.quote(reference_audio_asset_id=audio.json()['asset_id']).json()
            job = fixture.client.post(fixture.PREFIX + '/jobs', headers=self.headers, json={'quote_id': quote['quote_id']})
        self.assertEqual(job.status_code, 201, job.text)
        node = Node()
        self.assertTrue(self.queue(node).run_one())
        submit = next(args for action, args in node.calls if action == 'submit')
        self.assertEqual(base64.b64decode(submit['audio_b64']), wav)

    def test_worker_success_frozen_attempt(self):
        job, _ = self.job()
        node = Node()
        queue = self.queue(node)
        self.assertTrue(queue.has_pending())
        self.assertTrue(queue.run_one())
        self.assertFalse(queue.has_pending())
        with Session(fixture.engine) as db:
            record = db.get(fixture.api.CloudVideoJob, job["job_id"])
            self.assertEqual(record.status, "succeeded")
            self.assertEqual(record.remote_prompt_id, "fixed-prompt-id")
            self.assertEqual(record.timings, {"inference_seconds": 2.0})
            submit = next(args for action, args in node.calls if action == "submit")
            self.assertEqual(record.attempt_token, submit["attempt_token"])
            self.assertTrue(fixture.api.storage_path(record.result_path).is_file())

    def test_voice_is_forwarded_only_to_verified_node(self):
        import wave, io, os
        from unittest.mock import patch
        buf=io.BytesIO()
        with wave.open(buf,'wb') as wav:
            wav.setparams((1,2,48000,0,'NONE','not compressed'))
            wav.writeframes(bytes(96000))
        with patch.dict(os.environ,CLOUD_VIDEO_REFERENCE_AUDIO_ENABLED='1'):
            asset=fixture.client.post(fixture.PREFIX+'/assets',headers=self.headers,data={'kind':'audio'},files={'file':('x.wav',buf.getvalue(),'audio/wav')}).json()['asset_id']
            for verified in (False,True):
                quote=self.quote(reference_audio_asset_id=asset).json()
                job=fixture.client.post(fixture.PREFIX+'/jobs',headers=self.headers,json={'quote_id':quote['quote_id']}).json()
                node=Node()
                call=node.call
                node.call=lambda action,**kw: ({'busy':False,'reference_audio_v1':verified} if action=='status' else call(action,**kw))
                self.assertTrue(self.queue(node).run_one())
                submits=[k for a,k in node.calls if a=='submit']
                self.assertEqual(len(submits),int(verified))
                if verified:
                    self.assertEqual(base64.b64decode(submits[0]['audio_b64']),buf.getvalue())
                else:
                    self.assertEqual(fixture.client.get(fixture.PREFIX+'/jobs/'+job['job_id'],headers=self.headers).json()['status'],'failed')

    def test_worker_passes_client_duration_and_frames_to_node_unchanged(self):
        quote=self.quote(duration_seconds=14).json()
        job=fixture.client.post(fixture.PREFIX+'/jobs',headers=self.headers,json={'quote_id':quote['quote_id']})
        self.assertEqual(job.status_code,201,job.text)
        node=Node()
        self.assertTrue(self.queue(node).run_one())
        submitted=[kwargs['spec'] for action,kwargs in node.calls if action=='submit']
        self.assertEqual(submitted,[quote['spec']])
        self.assertEqual(submitted[0]['duration_seconds'],14)
        self.assertGreaterEqual(submitted[0]['num_frames'],14*24)

    def test_ambiguous_submit_recovers_without_resubmit(self):
        job, _ = self.job()
        node = Node()
        node.fail_submit = True
        queue = self.queue(node)
        with self.assertRaises(worker.WorkerUnsafeState):
            queue.run_one()
        with Session(fixture.engine) as db:
            record = db.get(fixture.api.CloudVideoJob, job["job_id"])
            self.assertEqual(record.status, "running")
            token = record.attempt_token
        node.fail_submit = False
        self.assertTrue(self.queue(node).run_one())
        self.assertEqual(sum(action == "submit" for action, _ in node.calls), 1)
        with Session(fixture.engine) as db:
            self.assertEqual(db.get(fixture.api.CloudVideoJob, job["job_id"]).attempt_token, token)

    def test_unknown_never_resubmitted(self):
        job, _ = self.job()
        node = Node()
        node.fail_submit = True
        queue = self.queue(node)
        with self.assertRaises(worker.WorkerUnsafeState):
            queue.run_one()
        node.state = "unknown"
        node.fail_submit = False
        self.assertTrue(self.queue(node).run_one())
        with Session(fixture.engine) as db:
            record = db.get(fixture.api.CloudVideoJob, job["job_id"])
            self.assertEqual(record.status, "failed")
            self.assertEqual(record.error_code, "EXECUTION_OUTCOME_UNKNOWN")
        self.assertEqual(sum(action == "submit" for action, _ in node.calls), 1)

    def test_busy_prevents_terminal_and_gpu_release(self):
        job, _ = self.job()
        node = Node()
        node.busy = True
        with self.assertRaises(worker.WorkerUnsafeState):
            self.queue(node).run_one()
        with Session(fixture.engine) as db:
            self.assertEqual(db.get(fixture.api.CloudVideoJob, job["job_id"]).status, "running")

    def test_cancellation_wins_success_race(self):
        job, _ = self.job()
        node = Node()
        original = node.call
        def rpc(action, **kwargs):
            if action == "result":
                with Session(fixture.engine) as db:
                    db.get(fixture.api.CloudVideoJob, job["job_id"]).status = "cancelling"
                    db.commit()
            return original(action, **kwargs)
        node.call = rpc
        self.queue(node).run_one()
        with Session(fixture.engine) as db:
            record = db.get(fixture.api.CloudVideoJob, job["job_id"])
            self.assertEqual(record.status, "cancelled")
            self.assertIsNone(record.result_path)

    def test_fencing_blocks_stale_worker(self):
        job, _ = self.job()
        queue = self.queue(Node())
        handle = queue._claim()
        with Session(fixture.engine) as db:
            db.get(fixture.api.CloudVideoJob, job["job_id"]).attempt_token = "new-owner-token"
            db.commit()
        with self.assertRaises(worker.WorkerUnsafeState):
            queue._heartbeat(handle)

    def test_node_failure_reason_is_allowlisted_without_raw_error_leak(self):
        for code in ('WORKER_RESTARTED','untrusted-token-error'):
            with self.subTest(code=code):
                job,_=self.job()
                node=Node();original=node.call
                def rpc(action,**kwargs):
                    if action=='poll':return {'status':'failed','error_code':code,'error_message':'private-secret'}
                    return original(action,**kwargs)
                node.call=rpc
                self.queue(node).run_one()
                with Session(fixture.engine) as db:
                    record=db.get(fixture.api.CloudVideoJob,job['job_id'])
                    self.assertEqual(record.error_code,code if code in worker.NODE_ERRORS else 'GENERATION_FAILED')
                    self.assertNotIn('private-secret',record.error_message)
                    db.delete(record);db.commit()
                self.assertFalse(any(action=='cancel' for action,_ in node.calls))
                self.assertEqual(sum(action=='submit' for action,_ in node.calls),1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
