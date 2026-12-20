"""Capability probing: real request shapes, tri-state results, and embedded samples."""
import base64
import io
import json
from pathlib import Path
import struct
import sys
import unittest
import wave
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import capabilities
import sync


def reply(text):
    return 200, json.dumps({"choices": [{"message": {"content": text}}]}, ensure_ascii=False)


def fake_longcat(url, headers, payload, timeout):
    part = payload["messages"][0]["content"][1]
    kind = part["type"]
    if kind == "image_url":
        return reply("red")
    if kind in {"input_audio", "audio_url"}:
        return 400, json.dumps({"error": {"message": "Unsupported audio."}})
    if kind == "video_url":
        if part["video_url"]["url"].startswith("data:"):
            return 400, json.dumps({"error": {"message": "Base64 encoded video is not supported"}})
        return reply("YES")
    raise AssertionError("unexpected content type: " + str(kind))


class SampleTests(unittest.TestCase):
    def test_image_sample_is_valid_png(self):
        raw = capabilities.make_test_image()
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual((128, 128), struct.unpack(">II", raw[16:24]))
        self.assertTrue(capabilities._image_data_uri().startswith("data:image/png;base64,"))

    def test_audio_sample_is_valid_tone_wav(self):
        raw = capabilities.make_test_audio()
        with wave.open(io.BytesIO(raw), "rb") as stream:
            self.assertEqual(1, stream.getnchannels())
            self.assertEqual(16000, stream.getframerate())
            self.assertEqual(2, stream.getsampwidth())
            self.assertEqual(12000, stream.getnframes())

    def test_video_sample_asset_is_valid_mp4(self):
        self.assertTrue((ROOT / "assets" / "probe_sample.mp4").is_file())
        raw = capabilities._video_data_uri()
        self.assertIsNotNone(raw)
        self.assertTrue(raw.startswith("data:video/mp4;base64,"))
        video = base64.b64decode(raw.split(",", 1)[1])
        self.assertGreater(len(video), 1000)
        self.assertIn(b"ftyp", video[:64])


class ProbeLogicTests(unittest.TestCase):
    def test_confirms_image_and_video_but_rejects_audio(self):
        with patch.object(sync, "_post_json", side_effect=fake_longcat) as post:
            result = capabilities.probe_model_capabilities(
                "https://example.invalid/v1", "test-only", "chat", "LongCat-2.5"
            )
        outcomes = result["results"]
        self.assertIs(True, outcomes["image"]["supported"])
        self.assertIs(False, outcomes["audio"]["supported"])
        self.assertIs(True, outcomes["video"]["supported"])
        self.assertIn("Unsupported audio", outcomes["audio"]["reason"])
        # image×1 + audio(input_audio,audio_url)×2 + video(data,remote)×2
        self.assertEqual(5, post.call_count)
        self.assertNotIn("test-only", json.dumps(result, ensure_ascii=False))

    def test_unconfirmed_answer_is_unknown_not_false(self):
        def fake(url, headers, payload, timeout):
            part = payload["messages"][0]["content"][1]
            if part["type"] == "image_url":
                return reply("blue")
            if part["type"] in {"input_audio", "audio_url"}:
                return 400, json.dumps({"error": {"message": "Unsupported audio."}})
            return reply("NO")

        with patch.object(sync, "_post_json", side_effect=fake):
            result = capabilities.probe_model_capabilities(
                "https://example.invalid/v1", "test-only", "chat", "m"
            )
        self.assertIsNone(result["results"]["image"]["supported"])
        self.assertIsNone(result["results"]["video"]["supported"])
        self.assertIs(False, result["results"]["audio"]["supported"])

    def test_auth_error_remains_unknown(self):
        body = json.dumps({"error": {"message": "invalid key"}})
        with patch.object(sync, "_post_json", return_value=(401, body)):
            result = capabilities.probe_model_capabilities(
                "https://example.invalid/v1", "test-only", "chat", "m"
            )
        for outcome in result["results"].values():
            self.assertIsNone(outcome["supported"])
            self.assertIn("401", outcome["reason"])

    def test_non_chat_format_skips_requests(self):
        with patch.object(sync, "_post_json") as post:
            result = capabilities.probe_model_capabilities(
                "https://example.invalid", "test-only", "responses", "m"
            )
        self.assertFalse(post.called)
        self.assertTrue(all(v["supported"] is None for v in result["results"].values()))
        self.assertIn("仅支持 Chat Completions", result["results"]["image"]["reason"])

    def test_endpoint_fallback_after_404(self):
        def fake(url, headers, payload, timeout):
            if url.endswith("/v1/chat/completions"):
                return fake_longcat(url, headers, payload, timeout)
            return 404, ""

        with patch.object(sync, "_post_json", side_effect=fake) as post:
            result = capabilities.probe_model_capabilities(
                "https://example.invalid", "test-only", "chat", "m"
            )
        self.assertIs(True, result["results"]["image"]["supported"])
        self.assertTrue(result["results"]["image"]["endpoint"].endswith("/v1/chat/completions"))
        self.assertGreaterEqual(post.call_count, 5)

    def test_summary_lists_supported_rejected_unknown(self):
        result = {"results": {
            "image": {"supported": True},
            "audio": {"supported": False},
            "video": {"supported": None},
        }}
        summary = capabilities.summarize_probe(result)
        self.assertIn("实测支持 图片", summary)
        self.assertIn("接口拒绝 音频", summary)
        self.assertIn("未能确认 视频", summary)


if __name__ == "__main__":
    unittest.main()
