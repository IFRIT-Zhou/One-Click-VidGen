"""Offline verification of the one-shot DashScope voice design transport."""

import base64
import io
import os
import struct
import unittest
import wave
from unittest.mock import patch

import requests

from backend.app import qwen_voice_design as design


PROMPT = "中年男声，气息足，略带笑意。"
PREVIEW = "这车才八万多，划算。那辆你别看它要十五万，人家那个底盘调校，那是豪车级别的。"
VOICE = "qwen-audio-3.1-tts-flash-vd-ocv742-fake"
KEY = "fake-private-test-value"
WORKSPACE = "https://llm-example.cn-beijing.maas.aliyuncs.com"


def wav_bytes(rate=24000, frames=12000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setparams((1, 2, rate, frames, "NONE", "not compressed"))
        writer.writeframes(b"\x10\x01" * frames)
    return buf.getvalue()


def b64(data):
    return base64.b64encode(data).decode("ascii")


class VoiceDesignTransportTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, DASHSCOPE_API_KEY=KEY, DASHSCOPE_TTS_ENDPOINT="")
        env.start()
        self.addCleanup(env.stop)
        http = patch.object(design.requests, "post")
        self.post = http.start()
        self.addCleanup(http.stop)
        self.reply = self.post.return_value
        self.reply.status_code = 200

    def create(self, **overrides):
        args = dict(voice_prompt=PROMPT, preview_text=PREVIEW, prefix="ocv742", language="zh")
        return design.create(design.connection(), **{**args, **overrides})

    def test_create_one_post_exact_payload_and_original_untrimmed_audio(self):
        raw = wav_bytes()
        self.reply.json.return_value = {"request_id": "reply-1", "output": {
            "voice_id": VOICE, "target_model": design.TARGET_MODEL,
            "preview_audio": {"data": b64(raw), "response_format": "wav", "sample_rate": 24000},
        }}
        result = self.create()
        self.assertEqual(result, dict(voice_id=VOICE, target_model=design.TARGET_MODEL,
                                      request_id="reply-1", preview_data=b64(raw)))
        self.assertEqual(design.validate_preview(result["preview_data"]), (raw, 0.5))
        self.post.assert_called_once()
        args, options = self.post.call_args
        self.assertEqual(args, ("https://dashscope.aliyuncs.com/api/v1/services/audio/tts/customization",))
        self.assertFalse(options["allow_redirects"])
        self.assertEqual(options["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(options["json"], {
            "model": "voice-enrollment", "input": {
                "action": "create_voice", "target_model": "qwen-audio-3.1-tts-flash",
                "prefix": "ocv742", "voice_prompt": PROMPT, "preview_text": PREVIEW, "language_hints": ["zh"],
            }, "parameters": {"sample_rate": 24000, "response_format": "wav"},
        })

    def test_scope_binds_key_and_workspace_not_endpoint_path(self):
        conn = design.connection()
        self.assertNotIn(KEY, repr(conn))
        self.assertNotIn(KEY, conn.scope)
        self.assertEqual(conn.region, "北京")
        for endpoint in (design.DEFAULT_ENDPOINT, "https://DASHSCOPE.aliyuncs.com:443/", conn.tts_endpoint):
            os.environ["DASHSCOPE_TTS_ENDPOINT"] = endpoint
            self.assertEqual(design.connection().scope, conn.scope)
        os.environ["DASHSCOPE_TTS_ENDPOINT"] = WORKSPACE + design.LEGACY_PATH
        workspace = design.connection()
        self.assertEqual(workspace.tts_endpoint, WORKSPACE + design.AUDIO_PATH)
        self.assertNotEqual(workspace.scope, conn.scope)
        self.reply.json.return_value = {"output": {"voice_id": VOICE}}
        self.create(language="en", voice_prompt="Warm, smiling", preview_text="Take a look at this car.")
        self.assertEqual(self.post.call_args.args[0], WORKSPACE + "/api/v1/services/audio/tts/customization")
        self.assertEqual(self.post.call_args.kwargs["json"]["input"]["language_hints"], ["en"])
        os.environ["DASHSCOPE_API_KEY"] = "another-key"
        self.assertNotEqual(design.connection().scope, workspace.scope)

    def test_invalid_connections_rejected_before_http(self):
        for endpoint in (
            "http://dashscope.aliyuncs.com", "https://dashscope.aliyuncs.com.example.org",
            "https://dashscope.aliyuncs.com@external.invalid", "https://a@dashscope.aliyuncs.com",
            "https://dashscope.aliyuncs.com:9443", "https://dashscope.aliyuncs.com/?secret=" + KEY,
            "https://dashscope.aliyuncs.com/bad", "https://dashscope-intl.aliyuncs.com",
            "https://a.b.cn-beijing.maas.aliyuncs.com", "https://x.cn-shanghai.maas.aliyuncs.com",
            "https://[invalid", "https://dashscope.aliyuncs.com\\@a.invalid", WORKSPACE + "#fragment",
        ):
            os.environ["DASHSCOPE_TTS_ENDPOINT"] = endpoint
            with self.subTest(endpoint=endpoint), self.assertRaises(design.VoiceDesignError) as exc:
                self.create()
            self.assertNotIn(KEY, str(exc.exception))
        os.environ["DASHSCOPE_TTS_ENDPOINT"] = ""
        for key in ("", " ", "bad\nkey"):
            os.environ["DASHSCOPE_API_KEY"] = key
            with self.assertRaises(design.VoiceDesignError):
                self.create()
        self.post.assert_not_called()

    def test_invalid_text_prefix_and_language_do_not_send(self):
        design.validate_text("中" * 500, "a" * 200)
        design.validate_text("A", "中" * 15)
        for params in (
            {"voice_prompt": ""}, {"voice_prompt": "中" * 501}, {"voice_prompt": "русский"},
            {"preview_text": "a" * 14}, {"preview_text": "a" * 201}, {"preview_text": " " * 16},
            {"preview_text": PREVIEW + "\0"}, {"voice_prompt": None}, {"language": "fr"},
            {"prefix": ""}, {"prefix": "x" * 11}, {"prefix": "测试"}, {"prefix": "ab-c"},
        ):
            with self.subTest(params=params), self.assertRaises(design.VoiceDesignError):
                self.create(**params)
        self.post.assert_not_called()

    def test_id_survives_corrupt_preview_or_unexpected_target(self):
        for preview in (None, {}, 42, {"data": "!bad"}, {"data": b64(wav_bytes()), "sample_rate": 16000}):
            self.reply.json.return_value = {"output": {"voice_id": VOICE, "preview_audio": preview}}
            result = self.create()
            self.assertEqual(result["voice_id"], VOICE)
            self.assertEqual(result["target_model"], design.TARGET_MODEL)
            with self.assertRaises(design.VoiceDesignError):
                design.validate_preview(result["preview_data"])
        self.reply.json.return_value = {"output": {"voice_id": VOICE, "target_model": "unexpected-model"}}
        result = self.create()
        self.assertEqual(result["voice_id"], VOICE)
        self.assertEqual(result["target_model"], "unexpected-model")
        self.assertEqual(self.post.call_count, 6)

    def test_bad_wav_header_framing_and_truncation(self):
        raw = wav_bytes()
        for chunk in (
            b"", b"RIFF", b"not wav", raw[:-1], raw + b"\0", wav_bytes(rate=16000), wav_bytes(frames=0),
            raw[:40] + struct.pack("<I", len(raw)) + raw[44:],
            raw[:40] + struct.pack("<I", len(raw) - 45) + raw[44:],
            raw[:20] + b"\x03\x00" + raw[22:],
        ):
            with self.assertRaises(design.VoiceDesignError):
                design.validate_preview(b64(chunk))
        for value in (None, 200, "坏", "!abc!", b64(raw) + "\n"):
            with self.assertRaises(design.VoiceDesignError):
                design.validate_preview(value)

    def test_uncertain_create_never_retries_and_sanitizes_errors(self):
        for status, result in ((200, None), (200, {}), (200, {"output": {}}), (302, {}), (408, {}),
                               (409, {}), (500, {}), (503, {})):
            self.reply.status_code = status
            self.reply.json.return_value = result
            with self.assertRaises(design.VoiceDesignUnknown):
                self.create()
            self.post.assert_called_once()
            self.post.reset_mock()
        self.reply.status_code = 200
        self.reply.json.side_effect = ValueError(KEY)
        with self.assertRaises(design.VoiceDesignUnknown) as exc:
            self.create()
        self.assertNotIn(KEY, str(exc.exception))
        self.post.assert_called_once()
        for error in (requests.Timeout(KEY), requests.ConnectionError(KEY)):
            self.post.reset_mock()
            self.post.side_effect = error
            with self.assertRaises(design.VoiceDesignUnknown) as exc:
                self.create()
            self.assertNotIn(KEY, str(exc.exception))
            self.post.assert_called_once()

    def test_clear_rejection_does_not_echo_body(self):
        self.reply.status_code = 403
        self.reply.json.return_value = {"message": KEY + PROMPT}
        with self.assertRaises(design.VoiceDesignError) as exc:
            self.create()
        self.assertNotIsInstance(exc.exception, design.VoiceDesignUnknown)
        self.assertIn("403", str(exc.exception))
        self.assertNotIn(KEY, str(exc.exception))
        self.post.assert_called_once()

    def test_query_requires_matching_id_model_and_known_status(self):
        output = {"voice_id": VOICE, "target_model": design.TARGET_MODEL, "status": "OK"}
        for status in ("DEPLOYING", "OK", "UNDEPLOYED"):
            self.reply.json.return_value = {"output": {**output, "status": status}}
            self.assertEqual(design.query(design.connection(), VOICE), status)
            self.assertEqual(self.post.call_args.kwargs["json"], {
                "model": "voice-enrollment", "input": {"action": "query_voice", "voice_id": VOICE},
            })
        for invalid in ({"voice_id": "other"}, {"target_model": "other"}, {"status": "FAILED"}):
            self.reply.json.return_value = {"output": {**output, **invalid}}
            with self.assertRaises(design.VoiceDesignError):
                design.query(design.connection(), VOICE)
        self.post.side_effect = requests.Timeout(KEY)
        with self.assertRaises(design.VoiceDesignError) as exc:
            design.query(design.connection(), VOICE)
        self.assertNotIsInstance(exc.exception, design.VoiceDesignUnknown)
        self.assertNotIn(KEY, str(exc.exception))
        self.assertEqual(self.post.call_count, 7)
