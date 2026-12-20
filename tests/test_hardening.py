"""Input validation, malformed catalog/config handling, and network edge cases."""
import http.client
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import sync
from test_regressions import fixture


class InputValidationTests(unittest.TestCase):
    def test_invalid_base_urls_never_start_a_request(self):
        invalid = [
            "",
            "api.example.invalid/v1",
            "ftp://example.invalid/v1",
            "file:///C:/Windows/win.ini",
            "https://",
            "https://user:password@example.invalid/v1",
            "https://example.invalid:bad/v1",
            "https://example.invalid/v1 path",
            "https://example.invalid/v1\nX-Test: 1",
        ]
        for base_url in invalid:
            with self.subTest(base_url=base_url), patch.object(sync, "_open_request") as opened:
                with self.assertRaises(sync.SyncError):
                    sync.fetch_models(base_url, "test-only", "chat")
                self.assertFalse(opened.called)

    def test_invalid_api_key_is_rejected_before_headers_are_sent(self):
        with patch.object(sync, "_open_request") as opened:
            with self.assertRaises(sync.SyncError):
                sync.fetch_models("https://example.invalid/v1", "key\nX-Test: 1", "chat")
        self.assertFalse(opened.called)
        with self.assertRaises(sync.SyncError):
            sync.build_headers("chat", "key\r\nX-Test: 1")
        with self.assertRaises(sync.SyncError):
            sync.build_headers("chat", "key-中文")

    def test_save_rejects_invalid_url_and_key_without_backup_or_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "provider.json"
            data = fixture()
            path.write_text(json.dumps(data), encoding="utf-8")
            before = path.read_bytes()
            args = dict(
                name="Fixture", base_url="https://example.invalid", api_key="test-only",
                api_type="chat", provider_id="p", models=[{"id": "a"}], path=path,
                expected_revision=sync.config_revision(data),
            )
            for change in ({"base_url": "api.example.invalid"}, {"api_key": "bad\nkey"}):
                with self.subTest(change=change), self.assertRaises(sync.SyncError):
                    sync.save_provider(**(args | change))
            self.assertEqual(before, path.read_bytes())
            self.assertEqual([], list(path.parent.glob("*.bak-*")))

    def test_test_connection_returns_reason_for_bad_url(self):
        result = sync.test_connection("api.example.invalid/v1", "test-only", "chat", "m")
        self.assertFalse(result["ok"])
        self.assertIn("http", result["reason"])


class PayloadParsingTests(unittest.TestCase):
    def test_extracts_context_max_output_and_image_then_deduplicates(self):
        payload = {"data": [
            {"id": "vendor/vision", "top_provider": "bad", "context_length": True,
             "max_context_length": "64000", "max_output_tokens": 2048,
             "architecture": ["bad"], "supports_image": True},
            {"id": "vendor/vision", "context_length": 999, "maxOutputTokens": 999,
             "architecture": {"input_modalities": ["image"]}},
            {"id": "vendor/vision", "max_completion_tokens": 4096},
            {"id": "bad\nid", "context_length": 1},
            {"id": "x" * 201, "context_length": 1},
            {"id": " vendor/x ", "max_output_tokens": 12},
            " vendor/y ",
            {"id": "vendor/z", "top_provider": {"context_length": 128000, "max_completion_tokens": 8192},
             "architecture": {"input_modalities": ["text", "image"]}},
        ]}
        records = sync.extract_model_records(payload)
        self.assertEqual(["vendor/vision", "vendor/x", "vendor/y", "vendor/z"],
                         [record["id"] for record in records])
        self.assertEqual(
            {"id": "vendor/vision", "contextWindow": 64000, "maxOutputTokens": 2048,
             "supportsImage": True},
            records[0],
        )
        self.assertEqual({"id": "vendor/x", "maxOutputTokens": 12}, records[1])
        self.assertEqual({"id": "vendor/y"}, records[2])
        self.assertEqual(8192, records[3]["maxOutputTokens"])
        self.assertTrue(records[3]["supportsImage"])

    def test_numeric_metadata_rejects_bool_non_finite_and_negative_values(self):
        payload = {"data": [
            {"id": "x", "context_length": float("nan"), "max_output_tokens": float("inf"),
             "top_provider": {"context_length": True, "max_completion_tokens": -1}},
            {"id": "y", "context_length": 1234.0},
        ]}
        self.assertEqual(
            [{"id": "x"}, {"id": "y", "contextWindow": 1234}],
            sync.extract_model_records(payload),
        )
        huge_digits = {"data": [{"id": "z", "context_length": "9" * 5000}]}
        self.assertEqual([{"id": "z"}], sync.extract_model_records(huge_digits))

    def test_top_level_input_modalities_are_detected(self):
        payload = {"data": [
            {"id": "LongCat-2.5", "context_window": 1048576, "max_output_tokens": 262144,
             "input_modalities": ["text", "image", "video", "audio"],
             "output_modalities": ["text"]},
            {"id": "text-only", "input_modalities": [{"type": "text"}]},
            {"id": "object-modalities", "input_modalities": [{"modality": "image"}]},
            {"id": "string-modality", "modality": "image"},
        ]}
        records = sync.extract_model_records(payload)
        self.assertTrue(records[0]["supportsImage"])
        self.assertTrue(records[0]["supportsVideo"])
        self.assertTrue(records[0]["supportsAudio"])
        self.assertNotIn("supportsImage", records[1])
        self.assertTrue(records[2]["supportsImage"])
        self.assertTrue(records[3]["supportsImage"])


class ConnectionErrorTests(unittest.TestCase):
    def test_truncated_get_response_has_friendly_error(self):
        with patch.object(sync, "_open_request", side_effect=http.client.IncompleteRead(b"x")):
            with self.assertRaisesRegex(sync.SyncError, "网络连接失败"):
                sync.http_get_json("https://example.invalid/models", {})

    def test_test_connection_prefers_actionable_fallback_error(self):
        with patch.object(sync, "_post_json", side_effect=[(404, ""), (401, "")]):
            result = sync.test_connection("https://example.invalid", "test-only", "chat", "m")
        self.assertFalse(result["ok"])
        self.assertEqual(401, result["code"])
        self.assertTrue(result["endpoint"].endswith("/v1/chat/completions"))
        self.assertIn("Key", result["reason"])

        with patch.object(sync, "_post_json", side_effect=[(404, ""), (429, "")]):
            result = sync.test_connection("https://example.invalid", "test-only", "responses", "m")
        self.assertEqual(429, result["code"])
        self.assertIn("频率", result["reason"])

    def test_post_redirect_does_not_silently_change_to_get(self):
        handler = sync.SafeRedirectHandler()
        request = urllib.request.Request(
            "https://example.invalid/v1/chat/completions", data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with self.assertRaises(sync.SyncError):
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://example.invalid/chat/completions"
            )
        with self.assertRaises(sync.SyncError):
            handler.redirect_request(
                request, None, 307, "Temporary Redirect", {},
                "https://example.invalid/chat/completions",
            )


class ConfigSafetyTests(unittest.TestCase):
    def check_rejected(self, mutate, model, expected="结构异常"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "provider.json"
            data = fixture()
            mutate(data)
            path.write_text(json.dumps(data), encoding="utf-8")
            before = path.read_bytes()
            with self.assertRaisesRegex(sync.SyncError, expected):
                sync.save_provider(
                    name="Fixture", base_url="https://example.invalid", api_key="test-only",
                    api_type="chat", provider_id="p", models=[model], path=path,
                    expected_revision=sync.config_revision(data),
                )
            self.assertEqual(before, path.read_bytes())
            self.assertEqual([], list(path.parent.glob("*.bak-*")))

    def test_malformed_model_config_is_rejected_cleanly(self):
        def mutate(data):
            data["config"]["modelConfigRules"]["providerModelRules"][0]["config"] = []
        self.check_rejected(mutate, {"id": "a"})

    def test_malformed_properties_and_option_specs_are_rejected_cleanly(self):
        for key in ("properties", "optionSpecs"):
            with self.subTest(key=key):
                def mutate(data, field=key):
                    data["config"]["modelConfigRules"]["providerModelRules"][0]["config"][field] = "bad"
                self.check_rejected(mutate, {"id": "a"})

    def test_malformed_input_format_is_rejected_when_extras_are_written(self):
        def mutate(data):
            cfg = data["config"]["modelConfigRules"]["providerModelRules"][0]["config"]
            cfg.setdefault("properties", {})["inputFormat"] = []
        self.check_rejected(
            mutate, {"id": "a", "extrasChanged": True, "extras": {"image": True}}
        )

    def test_bool_context_and_non_numeric_max_are_rejected(self):
        self.check_rejected(lambda data: None, {"id": "a", "contextWindow": True}, "上下文")
        self.check_rejected(
            lambda data: None, {"id": "b", "maxChanged": True, "maxOutputTokens": "abc"}, "最大输出"
        )

    def test_supports_video_is_written_to_input_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "provider.json"
            data = fixture()
            path.write_text(json.dumps(data), encoding="utf-8")
            sync.save_provider(
                name="Fixture", base_url="https://example.invalid", api_key="test-only",
                api_type="chat", provider_id="p", path=path,
                expected_revision=sync.config_revision(data),
                models=[{"id": "a", "supportsVideo": True, "supportsAudio": True}],
            )
            rule = sync.model_rules(sync.load_config(path))[0]
        self.assertTrue(rule["config"]["properties"]["inputFormat"]["supportsVideo"])
        self.assertTrue(rule["config"]["properties"]["inputFormat"]["supportsAudio"])

    def test_probe_results_do_not_wipe_unprobed_capabilities(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "provider.json"
            data = fixture()
            cfg = data["config"]["modelConfigRules"]["providerModelRules"][0]["config"]
            cfg["properties"] = {
                "inputFormat": {"supportsPdf": True},
                "supportsJsonSchemaOutput": True,
            }
            path.write_text(json.dumps(data), encoding="utf-8")
            sync.save_provider(
                name="Fixture", base_url="https://example.invalid", api_key="test-only",
                api_type="chat", provider_id="p", path=path,
                expected_revision=sync.config_revision(data),
                models=[{"id": "a", "probedCapabilities": {
                    "image": True, "video": False, "audio": False,
                }}],
            )
            props = sync.model_rules(sync.load_config(path))[0]["config"]["properties"]
        self.assertEqual(
            {"supportsPdf": True, "supportsImage": True,
             "supportsVideo": False, "supportsAudio": False},
            props["inputFormat"],
        )
        self.assertTrue(props["supportsJsonSchemaOutput"])

    def test_non_object_rule_items_are_rejected_on_read(self):
        provider_data = fixture()
        provider_data["config"]["providerConfigRules"]["providerRules"].append("bad")
        with self.assertRaisesRegex(sync.SyncError, "非对象项"):
            sync.provider_rules(provider_data)
        model_data = fixture()
        model_data["config"]["modelConfigRules"]["providerModelRules"].append("bad")
        with self.assertRaisesRegex(sync.SyncError, "非对象项"):
            sync.model_rules(model_data)

    def test_summary_tolerates_malformed_nested_provider_fields(self):
        data = fixture()
        cfg = data["config"]["providerConfigRules"]["providerRules"][0]["config"]
        cfg["api"] = []
        cfg["access"] = "bad"
        cfg["personalModelIds"] = "not-a-list"
        summary = sync.list_provider_summaries(data, include_key=True)[0]
        self.assertIsNone(summary["baseUrl"])
        self.assertEqual("(empty)", summary["keyMasked"])
        self.assertEqual([], summary["models"])


if __name__ == "__main__":
    unittest.main()
