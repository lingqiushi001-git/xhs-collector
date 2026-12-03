import io
import json
import unittest
from copy import deepcopy
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

from xhs_collector.config import DEFAULTS
from xhs_collector.providers.asr_local import LocalASRProvider
from xhs_collector.providers.llm_openai import OpenAICompatibleProvider


class LLMTest(unittest.TestCase):
    def setUp(self):
        self.config = deepcopy(DEFAULTS)
        self.config["llm"].update(base_url="https://example.invalid/v1", model="fixture-model")
        self.key = "fixture-secret-" + "0" * 16
        self.opener = Mock()

    def test_summarization_posts_standard_json_and_masks_secret_echo(self):
        response = {"choices": [{"message": {"content": "总结\n- 要点 " + self.key}}]}
        self.opener.return_value = io.BytesIO(json.dumps(response).encode())
        with patch("xhs_collector.platform.secrets.get_secret", return_value=self.key) as secret:
            result = OpenAICompatibleProvider(self.config, opener=self.opener).summarize("本地原文")
        secret.assert_called_once_with("XHS_LLM_API_KEY", target="XHS_LLM_API_KEY")
        request = self.opener.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.invalid/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + self.key)
        payload = json.loads(request.data)
        self.assertIn("3–6", payload["messages"][0]["content"])
        self.assertEqual(payload["messages"][1]["content"], "本地原文")
        self.assertEqual((result.status, result.model, result.sent), ("ok", "fixture-model", True))
        self.assertNotIn(self.key, repr(result))

    def test_missing_key_disabled_and_missing_config_never_request(self):
        provider = OpenAICompatibleProvider(self.config, opener=self.opener)
        with patch("xhs_collector.platform.secrets.get_secret", return_value=None) as secret:
            self.assertEqual(provider.summarize("原文").reason, "LLM_AUTH_MISSING")
            secret.reset_mock()
            self.config["llm"]["model"] = ""
            self.assertEqual(provider.summarize("原文").reason, "LLM_NOT_CONFIGURED")
            self.config["capabilities"]["summary"] = "disabled"
            self.assertEqual(provider.summarize("原文").status, "disabled")
            secret.assert_not_called()
        self.opener.assert_not_called()
        self.assertEqual(LocalASRProvider().extract_video({}).reason, "PROVIDER_NOT_ENABLED_P4")

    def test_http_timeout_and_empty_response_are_fixed_and_redacted(self):
        errors = [
            (HTTPError("https://example.invalid", 429, self.key, {}, io.BytesIO(self.key.encode())),
             "LLM_HTTP_ERROR"),
            (TimeoutError(self.key), "LLM_TIMEOUT"),
            (URLError(TimeoutError(self.key)), "LLM_TIMEOUT"),
        ]
        provider = OpenAICompatibleProvider(self.config, opener=self.opener)
        with patch("xhs_collector.platform.secrets.get_secret", return_value=self.key):
            for error, expected in errors:
                with self.subTest(expected=expected):
                    self.opener.side_effect = error
                    result = provider.summarize("原文")
                    self.assertEqual(result.reason, expected)
                    self.assertTrue(result.sent)
                    self.assertNotIn(self.key, repr(result))
            self.opener.side_effect = None
            self.opener.return_value = io.BytesIO(b'{"choices":[]}')
            self.assertEqual(provider.summarize("原文").reason, "LLM_EMPTY_RESPONSE")
