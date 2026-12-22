"""Offline bridge test: real MCP, pinned CloudClient, FastAPI, SQL and CPU delivery.

Run from the checkout with both application dependencies available. Only HTTP
transport and GPU computation are substituted. No service URL is contacted.
"""
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import requests

import test_h3_tela_api as server
from app.cloud_video_worker import H3Queue, WorkerUnsafeState

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_agent_cloud_h3_e2e as bridge
from backend.app.cloud_client import CloudClient, CloudConfig, CloudAuthSession


class Native(server.Node):
    """Emulate only the private GPU RPC; don't accept a single legacy action."""
    def __init__(self, mp4):
        super().__init__()
        self.data = mp4
        self.drop_rpc = False
        self.damaged = self.lost_file = False
        self.installed = True

    def call(self, action, **kw):
        if action == "status":
            return dict(busy=False, tela42_installed=self.installed, tela42_ready=self.installed)
        if kw.get("engine") != "tela":
            raise AssertionError("legacy engine used")
        result = super().call(action, **kw)
        if action == "submit" and self.drop_rpc:
            self.drop_rpc = False
            raise TimeoutError("accepted without reply")
        if action == "result" and self.damaged:
            result["metadata"]["num_frames"] -= 1
        if action == "result" and self.lost_file:
            return dict(status="failed", engine="tela", error_code="RESULT_VALIDATION_FAILED",
                        job_id=kw["job_id"], attempt_token=kw["attempt_token"])
        return result


class Stack(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bridge.CloudFlow.setUpClass()
        cls.addClassCleanup(bridge.CloudFlow.doClassCleanups)

    def setUp(self):
        self.api = server.TelaTests()
        self.api.setUp()
        self.addCleanup(self.api.tearDown)
        os.environ["CLOUD_VIDEO_TELA42_RESOLUTIONS"] = "640x384"
        self.flow = bridge.CloudFlow()
        self.addCleanup(self.flow.doCleanups)
        self.flow.setUp()
        self.node = Native(self.flow.mp4)
        self.queue = H3Queue(self.node, self.api.sessions)
        self.drop_http = False
        self.orders = []
        session = CloudAuthSession(self.api.headers["Authorization"].split()[1],
                                   "", time.time() + 3600, {"id": "member"})
        store = SimpleNamespace(get=lambda _: session, lock_for=lambda _: threading.RLock())
        self.base = "https://isolated.invalid/api/v1"
        pinned = CloudClient(9, config=CloudConfig(self.base, poll_interval=.01), session_store=store)
        for mock in (patch.object(bridge.cloud, "cloud_client_for", return_value=pinned),
                     patch("requests.request", side_effect=self.wire)):
            mock.start()
            self.addCleanup(mock.stop)

    def wire(self, method, url, **kw):
        self.assertTrue(url.startswith(self.base + "/"))
        self.assertIs(kw["allow_redirects"], False)
        path = url[len(self.base):]
        response = requests.Response()
        if path == "/account/summary":
            response.status_code = 200
            response._content = json.dumps({"credits": {"available": str(self.api.balance()[0])}}).encode()
        else:
            params = {k: v for k, v in kw.items() if k in ("headers", "params", "data", "files", "json")}
            reply = self.api.client.request(method, "/api/v1" + path, **params)
            response.status_code = reply.status_code
            response._content = reply.content
            if path == "/cloud/video/jobs" and method == "POST":
                self.assertEqual(reply.status_code, 201, reply.text)
                self.orders.append(reply.json())
                if self.node.drop_rpc or self.node.damaged:
                    with self.assertRaises(WorkerUnsafeState):
                        self.queue.run_one()
                else:
                    self.assertTrue(self.queue.run_one())
                if self.drop_http:
                    response.status_code = 502
                    response._content = b"{}"
        response._content_consumed = True
        return response

    def test_three_modes(self):
        for index, mode in enumerate(("image", "lip", "rhythm"), 1):
            with self.subTest(mode=mode):
                self.api.health()
                task = self.flow.send(self.flow.order(self.flow.args(mode), key="full_" + mode))
                state = self.flow.wait(task)
                self.assertEqual(state["status"], "completed", state)
                self.assertEqual(state["billing"]["status"], "settled")
                self.assertEqual(state["result"]["frame_count"], 96 if mode == "lip" else 107)
                request = self.node.submitted[-1]
                self.assertIs(request["spec"]["reference_audio_lipsync"], mode == "lip")
                self.assertEqual("audio_b64" in request, mode != "image")
                self.assertEqual(len(self.orders), index)
                self.assertEqual(self.api.balance()[2], index * Decimal(".28"))

    def test_both_receipts_lost_and_recover_after_gate_closes(self):
        self.node.drop_rpc = self.drop_http = True
        task = self.flow.send(self.flow.order())
        self.assertEqual(self.flow.wait(task)["status"], "unknown")
        self.assertEqual(self.api.balance()[1:], (Decimal(".28"), 0))
        os.environ["CLOUD_VIDEO_TELA42_ENABLED"] = "0"
        H3Queue(self.node, self.api.sessions).run_one()
        self.flow.follow(task)
        finished = self.flow.wait(task)
        self.assertEqual(finished["status"], "completed", finished)
        self.assertEqual((len(self.orders), len(self.node.submitted)), (1, 1))
        self.assertEqual(self.api.balance()[1:], (0, Decimal(".28")))

    def test_old_node_never_receives_native_work(self):
        self.node.installed = False
        task = self.flow.send(self.flow.order())
        state = self.flow.wait(task)
        self.assertEqual(state["status"], "failed", state)
        self.assertEqual(self.node.submitted, [])
        self.assertEqual(self.api.balance(), (10, 0, 0))
        self.assertEqual(state["billing"]["status"], "released")

    def test_confirmed_missing_artifact_releases_once_and_unblocks_queue(self):
        self.node.lost_file = True
        state = self.flow.wait(self.flow.send(self.flow.order()))
        self.assertEqual(state["status"], "failed", state)
        self.assertEqual(state["billing"]["status"], "released")
        self.assertEqual(self.api.balance(), (10, 0, 0))
        self.assertFalse(self.queue.has_pending())
        self.assertEqual(len(self.node.submitted), 1)
