import base64
import os
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app.qwen_tts import (QwenTtsDownloadError, QwenTtsError, fetch_audio,
                                  submit_synthesis, synthesize_to_file)


def stream_wav(n=145920):
    return struct.pack("<4sI8sIHHIIHH4sI", b"RIFF", 0x7FFFFFBF, b"WAVEfmt ", 16, 1, 1, 24000,
                       48000, 2, 16, b"data", 0x7FFFFF9B) + bytes(n)


class QwenTtsAdapterTest(unittest.TestCase):
    def test_downloads_directed_audio_and_fixes_only_placeholder_lengths(self) -> None:
        api_response = Mock()
        api_response.status_code = 200
        api_response.json.return_value = {
            "output": {"audio": {"url": "https://example.invalid/audio.wav"}}
        }
        api_response.raise_for_status.return_value = None
        download_response = Mock()
        download_response.raise_for_status.return_value = None
        fake_audio = stream_wav()
        download_response.status_code = 200
        download_response.headers = {"Content-Length": str(len(fake_audio))}
        download_response.iter_content.return_value = [fake_audio]

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "chunk.wav"
            with (
                patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-key", "DASHSCOPE_TTS_ENDPOINT": ""}),
                patch("backend.app.qwen_tts.requests.post", return_value=api_response) as post,
                patch("backend.app.qwen_tts.requests.get", return_value=download_response),
            ):
                synthesize_to_file(
                    text="这是一次测试。",
                    voice="xieshurou_v3.1",
                    destination=output,
                    instructions="沉稳的中年女性，语速偏慢。",
                )

            self.assertEqual(output.read_bytes()[44:], fake_audio[44:])
            self.assertEqual(int.from_bytes(output.read_bytes()[4:8], 'little'), len(fake_audio) - 8)
            with wave.open(str(output)) as audio:
                self.assertEqual(audio.getnframes(), 72960)
                self.assertEqual(audio.getframerate(), 24000)
            post.assert_called_once()
            self.assertEqual(post.call_args.args[0], "https://dashscope.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer")
            payload = post.call_args.kwargs["json"]
            self.assertEqual(payload["model"], "qwen-audio-3.1-tts-flash")
            self.assertEqual(payload["input"], {"instruction": "沉稳的中年女性，语速偏慢。", "text": "这是一次测试。",
                                                "voice": "xieshurou_v3.1", "format": "wav", "sample_rate": 24000})

    def test_retired_voice_does_not_fall_back_or_post(self):
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test"}), patch("backend.app.qwen_tts.requests.post") as post:
            for name in ("Vincent", "Ethan", "Nofish", "Maia", "Elias"):
                with self.assertRaisesRegex(QwenTtsError, "已下线"):
                    submit_synthesis(text="你好", voice=name, instructions="慢一点")
            post.assert_not_called()

    def test_select_endpoint_by_voice_and_preserve_workspace_without_direction(self):
        base = "https://example.cn-beijing.maas.aliyuncs.com/api/v1/services/"
        legacy = base + "aigc/multimodal-generation/generation"
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test", "DASHSCOPE_TTS_ENDPOINT": legacy}), \
                patch("backend.app.qwen_tts.requests.post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"output": {"audio": {"data": "ok"}}}
            submit_synthesis(text="你好", voice="Vincent")
            self.assertEqual(post.call_args.args[0], legacy)
            self.assertEqual(post.call_args.kwargs["json"], {"model": "qwen3-tts-flash",
                             "input": {"text": "你好", "voice": "Vincent", "language_type": "Chinese"}})
            submit_synthesis(text="你好", voice="longshu_v3.1")
            self.assertEqual(post.call_args.args[0], base + "audio/tts/SpeechSynthesizer")
            self.assertEqual(post.call_args.kwargs["json"]["model"], "qwen-audio-3.1-tts-flash")
            self.assertNotIn("instruction", post.call_args.kwargs["json"]["input"])

    def test_partial_or_unverifiable_stream_is_not_silently_repaired(self):
        data = stream_wav(400)
        with tempfile.TemporaryDirectory() as folder, patch("backend.app.qwen_tts.requests.get") as get:
            target = Path(folder) / "audio.wav"
            target.write_bytes(b"prior")
            for body, status, length in (
                (data[:-2], 200, len(data)),  # even a whole frame missing on the wire
                (data[:-1], 200, len(data) - 1),
                (data, 206, len(data)),
                (data, 200, None),
                (data[:40] + struct.pack("<I", 600) + data[44:], 200, len(data)),
                (data[:20] + b"\x03" + data[21:], 200, len(data)),
                (data[:4] + struct.pack("<I", 600) + data[8:], 200, len(data)),
            ):
                with self.subTest(length=length, status=status):
                    get.return_value.status_code = status
                    get.return_value.headers = {} if length is None else {"Content-Length": str(length)}
                    get.return_value.iter_content.return_value = [body]
                    with self.assertRaises(QwenTtsDownloadError):
                        fetch_audio({"url": "https://audio.invalid/input.wav"}, target, retries=1)
                    self.assertFalse(target.with_suffix(".wav.part").exists())
                    self.assertEqual(target.read_bytes(), b"prior")

    def test_inline_stream_header_repaired_but_no_extra_download(self):
        with tempfile.TemporaryDirectory() as folder, patch("backend.app.qwen_tts.requests.get") as get:
            target = Path(folder) / "audio.wav"
            fetch_audio({"data": base64.b64encode(stream_wav(400)).decode()}, target)
            with wave.open(str(target)) as audio:
                self.assertEqual(audio.getnframes(), 200)
            get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
