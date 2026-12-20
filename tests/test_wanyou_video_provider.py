import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests

from backend.app import agent_video_tool, video_generation, video_model_config
from backend.app.wanyou_video_provider import (
    FALLBACK_WANYOU_VIDEO_MODELS,
    WanYouVideoProvider,
    fetch_wanyou_video_models,
)
from module6_dynamic_video import (
    DynamicVideoTaskFailed,
    DynamicVideoTaskUnknown,
    VideoGenerationRequest,
)


class WanYouVideoProviderTests(unittest.TestCase):
    def _make_provider(
        self,
        body,
        *,
        status: int = 200,
        model: str = "seedance2.5-720s",
        base_url: str = "https://lxmone.xyz",
        submit_path: str = "/v1/videos",
        query_path: str = "/v1/videos",
        api_key: str = "sk-secret-wanyou-1234",
    ):
        session = Mock()
        response = Mock(status_code=status, ok=status < 400)
        response.json.return_value = body
        session.post.return_value = response
        session.get.return_value = response
        provider = WanYouVideoProvider(
            api_key,
            base_url=base_url,
            submit_path=submit_path,
            query_path=query_path,
            upload_path="/v1/videos",
            model=model,
            session=session,
        )
        return provider, session

    def test_seedance25_native_assets_submit_and_auto_tag(self):
        provider, session = self._make_provider({"id": "vid_sd25_001"}, model="seedance2.5-720s")
        with tempfile.TemporaryDirectory() as root:
            image = Path(root) / "frame.png"
            image.write_bytes(b"fake-png-bytes")
            request = VideoGenerationRequest(
                "slow dolly push toward character",
                (image,),
                Path(root) / "out.mp4",
                10,
                "9:16",
                "720p",
            )
            before = Mock()
            res = provider.submit(request, before_submit=before)
            self.assertEqual(res["task_id"], "vid_sd25_001")
            before.assert_called_once()

            called_url = session.post.call_args.args[0]
            self.assertEqual(called_url, "https://lxmone.xyz/v1/videos")
            payload = session.post.call_args.kwargs["json"]
            self.assertEqual(payload["model"], "seedance2.5-720s")
            self.assertEqual(payload["duration"], 10)
            self.assertEqual(payload["size"], "9:16")
            self.assertIn("@image1", payload["prompt"])
            self.assertEqual(
                payload["assets"],
                [{"category": "image", "data_base64": base64.b64encode(b"fake-png-bytes").decode("ascii")}],
            )
            self.assertEqual(provider.identity["protocol"], "wanyou")
            self.assertEqual(provider.identity["model"], "seedance2.5-720s")

    def test_empty_images_rejected_before_before_submit(self):
        provider, session = self._make_provider({"id": "never"}, model="seedance2.5-720s")
        with tempfile.TemporaryDirectory() as root:
            request = VideoGenerationRequest(
                "prompt without image",
                (),
                Path(root) / "out.mp4",
                5,
                "16:9",
                "720p",
            )
            before = Mock()
            with self.assertRaises((ValueError, DynamicVideoTaskFailed)):
                provider.submit(request, before_submit=before)
            before.assert_not_called()
            session.post.assert_not_called()

    def test_standard_protocol_a_submission_and_trailing_v1_normalization(self):
        provider, session = self._make_provider(
            {"id": "vid_wan30_99"},
            model="wan3.0-video",
            base_url="https://lxmone.xyz/v1/",
        )
        with tempfile.TemporaryDirectory() as root:
            image = Path(root) / "shot.jpg"
            image.write_bytes(b"jpg-bytes")
            request = VideoGenerationRequest(
                "rain falls across neon street",
                (image,),
                Path(root) / "out.mp4",
                8,
                "16:9",
                "1080p",
                seed=42,
                generate_audio=True,
            )
            result = provider.submit(request)
            self.assertEqual(result["task_id"], "vid_wan30_99")
            self.assertEqual(session.post.call_args.args[0], "https://lxmone.xyz/v1/videos")
            payload = session.post.call_args.kwargs["json"]
            self.assertEqual(payload["model"], "wan3.0-video")
            self.assertEqual(payload["duration"], 8)
            self.assertEqual(payload["seconds"], "8")
            self.assertEqual(payload["aspect_ratio"], "16:9")
            self.assertEqual(payload["resolution"], "1080p")
            self.assertTrue(payload["generate_audio"])
            self.assertEqual(payload["seed"], 42)
            self.assertTrue(payload["reference_images"][0].startswith("data:image/jpeg;base64,"))

    def test_protocol_b_routes_to_videos_generations(self):
        for model_id in ("seedance-2-5-hc", "minimax-h3-b"):
            provider, session = self._make_provider({"data": {"task_id": "vid_b_1"}}, model=model_id)
            with tempfile.TemporaryDirectory() as root:
                image = Path(root) / "ref.png"
                image.write_bytes(b"png")
                request = VideoGenerationRequest(
                    "cinematic tracking shot",
                    (image,),
                    Path(root) / "out.mp4",
                    6,
                    "16:9",
                    "720p",
                )
                result = provider.submit(request)
                self.assertEqual(result["task_id"], "vid_b_1")
                self.assertEqual(session.post.call_args.args[0], "https://lxmone.xyz/v1/videos/generations")

    def test_submit_redacts_api_key_on_4xx_and_5xx(self):
        secret = "sk-very-secret-key-999"
        with tempfile.TemporaryDirectory() as root:
            image = Path(root) / "ref.png"
            image.write_bytes(b"png")
            request = VideoGenerationRequest("p", (image,), Path(root) / "out.mp4", 5, "16:9", "720p")

            provider400, _ = self._make_provider(
                {"error": {"message": f"invalid key {secret}"}},
                status=400,
                api_key=secret,
            )
            with self.assertRaises(DynamicVideoTaskFailed) as ctx400:
                provider400.submit(request)
            self.assertNotIn(secret, str(ctx400.exception))
            self.assertIn("[redacted]", str(ctx400.exception))

            provider502, _ = self._make_provider(
                {"message": f"upstream timeout for {secret}"},
                status=502,
                api_key=secret,
            )
            with self.assertRaises(DynamicVideoTaskUnknown) as ctx502:
                provider502.submit(request)
            self.assertNotIn(secret, str(ctx502.exception))
            self.assertIn("[redacted]", str(ctx502.exception))

    def test_query_statuses_nested_urls_and_content_fallback(self):
        provider, session = self._make_provider({"status": "queued"})
        self.assertEqual(provider.query("vid_1")["status"], "QUEUED")
        self.assertEqual(session.get.call_args.args[0], "https://lxmone.xyz/v1/videos/vid_1")

        session.get.return_value.json.return_value = {"status": "in_progress"}
        self.assertEqual(provider.query("vid_1")["status"], "RUNNING")

        session.get.return_value.json.return_value = {
            "status": "completed",
            "content": {"video_url": "https://cdn.example.com/clip.mp4"},
        }
        completed = provider.query("vid_1")
        self.assertEqual(completed["status"], "SUCCESS")
        self.assertEqual(completed["result_url"], "https://cdn.example.com/clip.mp4")

        session.get.return_value.json.return_value = {"status": "completed"}
        fallback = provider.query("vid_2")
        self.assertEqual(fallback["status"], "SUCCESS")
        self.assertEqual(fallback["result_url"], "https://lxmone.xyz/v1/videos/vid_2/content")

        session.get.return_value.json.return_value = {
            "status": "failed",
            "error": {"message": "safety filter triggered"},
        }
        failed = provider.query("vid_3")
        self.assertEqual(failed["status"], "FAILED")
        self.assertEqual(failed["raw"]["errorMessage"], "safety filter triggered")

    def test_download_attaches_auth_only_for_same_origin_content_and_retries_proxy(self):
        provider, session = self._make_provider({}, api_key="sk-download-secret")
        with tempfile.TemporaryDirectory() as root:
            out_path = Path(root) / "clip.mp4"
            stream_resp = MagicMock()
            stream_resp.__enter__.return_value = stream_resp
            stream_resp.__exit__.return_value = False
            stream_resp.iter_content.return_value = [b"fake-mp4"]
            session.get.return_value = stream_resp

            with patch("backend.app.wanyou_video_provider.validate_video_file") as mock_validate:
                provider.download("https://lxmone.xyz/v1/videos/vid_2/content", out_path)
                mock_validate.assert_called_once()
                self.assertEqual(
                    session.get.call_args.kwargs["headers"],
                    {"Authorization": "Bearer sk-download-secret"},
                )

            # Third-party CDN URL must delegate to base download (no Authorization header!)
            with patch(
                "backend.app.wanyou_video_provider.RunningHubVideoProvider.download",
                side_effect=[requests.exceptions.ProxyError("proxy 502"), out_path],
            ) as base_download, patch("backend.app.wanyou_video_provider.requests.Session") as factory:
                direct = factory.return_value.__enter__.return_value
                res = provider.download("https://cdn.thirdparty.example/signed/out.mp4", out_path)
                self.assertEqual(res, out_path)
                self.assertFalse(direct.trust_env)
                self.assertEqual(base_download.call_count, 2)
                session.post.assert_not_called()

            # Even a third-party URL ending with /content must NOT receive our Bearer key
            self.assertFalse(provider._needs_same_origin_auth("https://evil.example/v1/videos/x/content"))
            self.assertTrue(provider._needs_same_origin_auth("https://lxmone.xyz/v1/videos/x/content"))

    def test_fetch_wanyou_video_models_parses_catalog_and_falls_back(self):
        session = Mock()
        resp = Mock(ok=True)
        resp.json.return_value = {
            "data": {
                "models": [
                    {"name": "seedance2.5-720s", "purpose": "video", "available": True},
                    {"name": "wan3.0-video", "purpose": "video", "available": True},
                    {"name": "retired-video", "purpose": "video", "available": False},
                    {"name": "gpt-image-2", "purpose": "image", "available": True},
                ]
            }
        }
        session.get.return_value = resp
        models = fetch_wanyou_video_models("https://lxmone.xyz/v1", session=session)
        self.assertEqual(models, ["seedance2.5-720s", "wan3.0-video"])
        self.assertEqual(
            session.get.call_args.args[0],
            "https://lxmone.xyz/api/v1/docs/model-catalog",
        )

        failing_session = Mock()
        failing_session.get.side_effect = requests.ConnectionError("offline")
        self.assertEqual(
            fetch_wanyou_video_models("https://lxmone.xyz", session=failing_session),
            list(FALLBACK_WANYOU_VIDEO_MODELS),
        )

    def test_config_roundtrip_1080p_and_agent_provider_dispatch(self):
        req_model = video_model_config.VideoModelRequest(
            protocol="wanyou",
            model="seedance2.5-720s",
            base_url="https://lxmone.xyz",
            submit_path="/v1/videos",
            query_path="/v1/videos",
            upload_path="/v1/videos",
            api_key="sk-test-1234",
            resolution="1080p",
        )
        self.assertEqual(req_model.per_key_concurrency, 3)

        env_store = {
            "VIDEO_PROTOCOL": "wanyou",
            "VIDEO_MODEL": "wan3.0-video",
            "VIDEO_API_BASE_URL": "https://lxmone.xyz",
            "VIDEO_SUBMIT_PATH": "/v1/videos",
            "VIDEO_QUERY_PATH": "/v1/videos",
            "VIDEO_UPLOAD_PATH": "/v1/videos",
            "VIDEO_API_KEY": "sk-test-1234",
            "VIDEO_RESOLUTION": "1080p",
        }
        with patch.object(video_model_config, "_values", return_value=env_store):
            cfg = video_model_config.load_config()
        self.assertEqual(cfg["protocol"], "wanyou")
        self.assertEqual(cfg["model"], "wan3.0-video")
        self.assertEqual(cfg["model_label"], "wan3.0-video")
        self.assertEqual(cfg["per_key_concurrency"], 3)

        with patch.object(video_generation, "load_config", return_value=cfg):
            opts = video_generation._resolve_generation_options(
                {}, {"video_generation_options": {"backend": "api", "resolution": "1080p"}}, 1
            )
            self.assertEqual(opts["resolution"], "1080p")

        saved = {
            "protocol": "wanyou",
            "model": "wan3.0-video",
            "base_url": "https://lxmone.xyz",
            "submit_path": "/v1/videos",
            "query_path": "/v1/videos",
            "upload_path": "/v1/videos",
        }
        provider = agent_video_tool._api_provider(cfg, saved)
        self.assertIsInstance(provider, WanYouVideoProvider)
        self.assertEqual(provider.model, "wan3.0-video")


if __name__ == "__main__":
    unittest.main()
