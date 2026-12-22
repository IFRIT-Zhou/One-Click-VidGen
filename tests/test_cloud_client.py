import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app.cloud_client import (
    CloudApiError,
    CloudAuthSession,
    CloudClient,
    CloudConfig,
    CloudSessionStore,
    DEFAULT_CLOUD_API_BASE_URL,
    load_cloud_config,
)


def json_response(payload, status_code=200):
    response = Mock()
    response.status_code = status_code
    response.json.return_value = payload
    response.text = ""
    return response


class CloudClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = CloudSessionStore()
        self.client = CloudClient(
            7,
            config=CloudConfig(base_url="https://cluster.example/api/v1"),
            session_store=self.store,
        )

    def test_official_cloud_gateway_is_used_when_environment_is_empty(self) -> None:
        with patch.dict("os.environ", {"CLOUD_API_BASE_URL": ""}):
            config = load_cloud_config()

        self.assertTrue(config.configured)
        self.assertEqual(config.base_url, DEFAULT_CLOUD_API_BASE_URL)

    def test_cloud_gateway_can_still_be_overridden(self) -> None:
        with patch.dict("os.environ", {"CLOUD_API_BASE_URL": "https://cluster.example/api/v1/"}):
            config = load_cloud_config()

        self.assertEqual(config.base_url, "https://cluster.example/api/v1")

    @patch.dict("os.environ", {"REQUESTS_CA_BUNDLE": "", "CURL_CA_BUNDLE": ""})
    def test_missing_ca_has_actionable_login_and_registration_error(self) -> None:
        error = OSError("Could not find a suitable TLS CA certificate bundle, invalid path: private-path")
        for action in (self.client.register, self.client.login):
            with self.subTest(action=action), patch("backend.app.cloud_client.requests.request", side_effect=error) as send:
                with self.assertRaises(CloudApiError) as caught:
                    action("user@example.com", "password")
                self.assertEqual(caught.exception.code, "CLOUD_CA_BUNDLE_MISSING")
                self.assertIn("运行环境体检", str(caught.exception))
                self.assertNotIn("private-path", str(caught.exception))
                send.assert_called_once()

    def test_custom_ca_error_identifies_setting_without_disclosing_it(self) -> None:
        with patch.dict("os.environ", {"REQUESTS_CA_BUNDLE": "private-path"}), patch(
            "backend.app.cloud_client.requests.request",
            side_effect=OSError("Could not find a suitable TLS CA certificate bundle, invalid path: private-path"),
        ):
            with self.assertRaises(CloudApiError) as caught:
                self.client.login("user@example.com", "password")
        self.assertIn("REQUESTS_CA_BUNDLE", str(caught.exception))
        self.assertNotIn("private-path", str(caught.exception))

    def test_unrelated_os_error_is_not_a_certificate_problem(self) -> None:
        with patch("backend.app.cloud_client.requests.request", side_effect=OSError("disk")):
            with self.assertRaisesRegex(OSError, "disk"):
                self.client.login("user@example.com", "password")

    def test_login_keeps_tokens_out_of_public_snapshot(self) -> None:
        response = json_response({
            "access_token": "access-secret",
            "refresh_token": "refresh-secret",
            "expires_in": 900,
            "user": {"id": "usr_7", "email": "user@example.com"},
        })
        with patch("backend.app.cloud_client.requests.request", return_value=response) as request:
            snapshot = self.client.login("user@example.com", "password")

        self.assertTrue(snapshot["authenticated"])
        self.assertEqual(snapshot["user"]["id"], "usr_7")
        self.assertNotIn("access_token", snapshot)
        self.assertNotIn("refresh_token", snapshot)
        self.assertEqual(self.store.get(7).refresh_token, "refresh-secret")
        self.assertEqual(request.call_args.args[1], "https://cluster.example/api/v1/auth/login")

    def test_expired_access_token_refreshes_before_account_request(self) -> None:
        self.store.set(7, CloudAuthSession("old-access", "old-refresh", time.time() - 1, {"id": "usr_7"}))
        refresh = json_response({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 900,
        })
        account = json_response({"credits": {"available": 100}, "quota": {}})
        with patch("backend.app.cloud_client.requests.request", side_effect=[refresh, account]) as request:
            payload = self.client.account_summary()

        self.assertEqual(payload["credits"]["available"], 100)
        first_call, second_call = request.call_args_list
        self.assertNotIn("Authorization", first_call.kwargs["headers"])
        self.assertEqual(second_call.kwargs["headers"]["Authorization"], "Bearer new-access")
        self.assertEqual(self.store.get(7).refresh_token, "new-refresh")

    def test_video_capabilities_negotiates_tela_but_preserves_legacy_response(self):
        self.store.set(7, CloudAuthSession("access", "refresh", time.time() + 900, {}))
        for payload in ({"enabled": True}, {"enabled": True, "engine": "tela", "protocol": "ocv-h3/1"}):
            with patch("backend.app.cloud_client.requests.request", return_value=json_response(payload)) as request:
                self.assertEqual(self.client.video_capabilities(), payload)
                request.assert_called_once()
                self.assertEqual(request.call_args.args, ("GET", "https://cluster.example/api/v1/cloud/video/capabilities"))
                self.assertEqual(request.call_args.kwargs["params"], {"tela_protocol": "ocv-h3/1"})

    def test_cluster_health_does_not_require_login(self) -> None:
        responses = [
            json_response({"ok": False, "control_api": True, "ray_error": "timed out"}),
            json_response({"ok": False, "control_api": True, "ray_error": "timed out"}),
            json_response({"ok": True, "control_api": True, "ray": {"ok": True}}),
        ]
        with patch("backend.app.cloud_client.time.sleep") as sleep, patch(
            "backend.app.cloud_client.requests.request", side_effect=responses
        ) as request:
            payload = self.client.cluster_health()

        self.assertTrue(payload["ok"])
        self.assertEqual(request.call_count, 3)
        self.assertEqual(sleep.call_args_list[0].args, (1.0,))
        self.assertEqual(sleep.call_args_list[1].args, (2.0,))
        self.assertNotIn("Authorization", request.call_args_list[0].kwargs["headers"])
        self.assertEqual(request.call_args_list[0].args[1], "https://cluster.example/api/v1/health")

    def test_cold_gpu_with_healthy_scheduler_does_not_retry_probe(self):
        response=json_response({'ok':False,'control_api':True,'ray_error':'timed out',
            'tts_admission':{'accepting':True,'on_demand':True,'scheduler_ready':True,'queue_ready':True}})
        with patch('backend.app.cloud_client.requests.request',return_value=response) as request:
            payload=self.client.cluster_health()
        self.assertFalse(payload['ok']);self.assertEqual(request.call_count,1)

    def test_cluster_health_returns_persistent_non_transient_failure_without_retry(self) -> None:
        response = json_response({"ok": False, "control_api": True, "ray_error": "GPU service stopped"})
        with patch("backend.app.cloud_client.requests.request", return_value=response) as request:
            payload = self.client.cluster_health()

        self.assertFalse(payload["ok"])
        self.assertEqual(request.call_count, 1)

    def test_idempotent_request_retries_gateway_408(self) -> None:
        self.store.set(7, CloudAuthSession("access", "refresh", time.time() + 900, {}))
        first = json_response({"detail": "timeout"}, status_code=408)
        second = json_response({"ok": True})
        config = CloudConfig(
            base_url="https://cluster.example/api/v1",
            retry_count=1,
            retry_delay=0.001,
        )
        client = CloudClient(7, config=config, session_store=self.store)
        with patch("backend.app.cloud_client.time.sleep"), patch(
            "backend.app.cloud_client.requests.request", side_effect=[first, second]
        ) as request:
            result = client.create_job(
                {"client_job_id": "job-408"}, idempotency_key="job-408"
            )

        self.assertTrue(result["ok"])
        self.assertEqual(request.call_count, 2)

    def test_download_rejects_cross_origin_url_without_leaking_token(self) -> None:
        self.store.set(7, CloudAuthSession("access", "refresh", time.time() + 900, {}))
        with tempfile.TemporaryDirectory() as directory, patch("backend.app.cloud_client.requests.request") as request:
            with self.assertRaises(CloudApiError):
                self.client.download_to("https://attacker.invalid/audio.wav", Path(directory) / "audio.wav")
        request.assert_not_called()

    def test_voice_list_queries_cluster_supported_presets(self) -> None:
        self.store.set(7, CloudAuthSession("access", "refresh", time.time() + 900, {}))
        response = json_response({
            "items": [{"id": "voice_01.wav", "type": "preset", "status": "active"}],
            "capabilities": {"preset": True, "upload": False},
        })
        with patch("backend.app.cloud_client.requests.request", return_value=response) as request:
            payload = self.client.list_voices(voice_type="preset")

        self.assertEqual(payload["items"][0]["id"], "voice_01.wav")
        self.assertFalse(payload["capabilities"]["upload"])
        self.assertEqual(request.call_args.args[1], "https://cluster.example/api/v1/cloud/voices")
        self.assertEqual(request.call_args.kwargs["params"]["type"], "preset")

    def test_voice_audio_is_streamed_from_authenticated_same_origin_endpoint(self) -> None:
        self.store.set(7, CloudAuthSession("access", "refresh", time.time() + 900, {}))
        response = json_response(None)
        response.headers = {"Content-Type": "audio/wav", "Content-Length": "478050"}
        with patch("backend.app.cloud_client.requests.request", return_value=response) as request:
            streamed = self.client.stream_voice_audio("voice_01.wav")

        self.assertIs(streamed, response)
        self.assertEqual(
            request.call_args.args[1],
            "https://cluster.example/api/v1/cloud/voices/voice_01.wav/audio",
        )
        self.assertTrue(request.call_args.kwargs["stream"])
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer access")

    def test_recharge_products_and_order_use_authenticated_cloud_session(self) -> None:
        self.store.set(7, CloudAuthSession("access", "refresh", time.time() + 900, {}))
        products = json_response({
            "items": [{"product_id": "credits_20", "amount_fen": 2000, "credits": 20}],
            "test_product_enabled": False,
        })
        order = json_response({
            "order_id": "ord_1",
            "status": "pending",
            "amount_fen": 2000,
            "credits": 20,
            "payment": {"provider": "alipay", "payment_url": "https://openapi.alipay.com/gateway.do"},
        }, status_code=201)
        with patch("backend.app.cloud_client.requests.request", side_effect=[products, order]) as request:
            catalog = self.client.list_recharge_products()
            created = self.client.create_recharge_order(
                {"product_id": "credits_20", "payment_provider": "alipay"},
                idempotency_key="client-order-1",
            )

        self.assertEqual(catalog["items"][0]["amount_fen"], 2000)
        self.assertEqual(created["payment"]["provider"], "alipay")
        product_call, order_call = request.call_args_list
        self.assertEqual(product_call.args[1], "https://cluster.example/api/v1/recharge/products")
        self.assertEqual(order_call.args[1], "https://cluster.example/api/v1/recharge/orders")
        self.assertEqual(order_call.kwargs["headers"]["Idempotency-Key"], "client-order-1")
        self.assertEqual(order_call.kwargs["headers"]["Authorization"], "Bearer access")

    def test_alipay_order_rejects_untrusted_checkout_url(self) -> None:
        self.store.set(7, CloudAuthSession("access", "refresh", time.time() + 900, {}))
        response = json_response({
            "order_id": "ord_bad",
            "status": "pending",
            "payment": {"provider": "alipay", "payment_url": "https://attacker.invalid/pay"},
        }, status_code=201)
        with patch("backend.app.cloud_client.requests.request", return_value=response):
            with self.assertRaisesRegex(CloudApiError, "收银台地址不受信任"):
                self.client.create_recharge_order(
                    {"product_id": "credits_100", "payment_provider": "alipay"},
                    idempotency_key="client-order-bad",
                )


if __name__ == "__main__":
    unittest.main()
