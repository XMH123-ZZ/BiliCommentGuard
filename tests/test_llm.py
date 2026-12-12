"""大模型复核层测试：预设、免 Key 判定、JSON 降级、rpid 完整性、本地接口连通。"""

import json
import unittest
from unittest import mock

from bcg import llm


class PresetTest(unittest.TestCase):
    def test_known_providers(self):
        for key in ("deepseek", "openai", "ollama", "lmstudio", "llamacpp", "custom"):
            self.assertIn(key, llm.PRESETS)

    def test_unknown_falls_back_to_custom(self):
        self.assertIs(llm.preset("whatever"), llm.PRESETS["custom"])

    def test_local_providers_do_not_need_key(self):
        for key in ("ollama", "lmstudio", "llamacpp"):
            self.assertFalse(llm.needs_key(key), key)
        for key in ("deepseek", "openai"):
            self.assertTrue(llm.needs_key(key), key)

    def test_local_base_urls_point_at_localhost(self):
        for key in ("ollama", "lmstudio", "llamacpp"):
            self.assertIn("127.0.0.1", llm.preset(key)["base_url"])

    def test_label(self):
        self.assertIn("Ollama", llm.provider_label("ollama"))


class ClientReadyTest(unittest.TestCase):
    def test_cloud_without_key_not_ready(self):
        c = llm.LLMClient(api_key="", provider="deepseek")
        self.assertFalse(c.ready)

    def test_cloud_with_key_ready(self):
        c = llm.LLMClient(api_key="sk-x", provider="deepseek")
        self.assertTrue(c.ready)

    def test_local_without_key_ready(self):
        c = llm.LLMClient(api_key="", base_url="http://127.0.0.1:11434/v1",
                          model="qwen2.5:7b-instruct", provider="ollama")
        self.assertTrue(c.ready)

    def test_local_without_model_not_ready(self):
        c = llm.LLMClient(api_key="", base_url="http://127.0.0.1:11434/v1",
                          model="", provider="ollama")
        self.assertFalse(c.ready)

    def test_judge_without_ready_raises_clear_error(self):
        c = llm.LLMClient(api_key="", provider="deepseek")
        with self.assertRaises(RuntimeError) as ctx:
            c.judge([{"rpid": "1", "content": "x"}])
        self.assertIn("Key", str(ctx.exception))

    def test_headers_omit_auth_when_no_key(self):
        c = llm.LLMClient(api_key="", provider="ollama")
        self.assertNotIn("Authorization", c._headers())

    def test_headers_include_auth_with_key(self):
        c = llm.LLMClient(api_key="sk-1", provider="deepseek")
        self.assertEqual(c._headers()["Authorization"], "Bearer sk-1")


def _resp(payload, status=200):
    m = mock.Mock()
    m.status_code = status
    m.json.return_value = payload
    m.raise_for_status.return_value = None
    return m


class ChatTest(unittest.TestCase):
    def test_judge_parses_json(self):
        content = json.dumps({"judgments": [
            {"rpid": "1", "is_violation": True, "category": "广告引流", "reason": "微信号"}]})
        reply = {"choices": [{"message": {"content": content}}]}
        with mock.patch("bcg.llm.requests.post", return_value=_resp(reply)) as post:
            c = llm.LLMClient(api_key="", base_url="http://127.0.0.1:11434/v1",
                              model="m", provider="ollama")
            result = c.judge([{"rpid": "1", "content": "加微信"}])
        self.assertEqual(len(result.violations), 1)
        self.assertEqual(result.violations[0]["category"], "广告引流")
        self.assertEqual(post.call_args[0][0], "http://127.0.0.1:11434/v1/chat/completions")

    def test_missing_rpid_filled_as_safe(self):
        content = json.dumps({"judgments": []})
        reply = {"choices": [{"message": {"content": content}}]}
        with mock.patch("bcg.llm.requests.post", return_value=_resp(reply)):
            c = llm.LLMClient(api_key="", provider="ollama", base_url="http://x/v1", model="m")
            result = c.judge([{"rpid": "7", "content": "hi"}])
        self.assertEqual(result.judgments[0]["rpid"], "7")
        self.assertFalse(result.judgments[0]["is_violation"])
        self.assertIn("遗漏", result.judgments[0]["reason"])

    def test_garbage_answer_degrades_to_safe(self):
        reply = {"choices": [{"message": {"content": "抱歉，我不会"}}]}
        with mock.patch("bcg.llm.requests.post", return_value=_resp(reply)):
            c = llm.LLMClient(api_key="", provider="ollama", base_url="http://x/v1", model="m")
            result = c.judge([{"rpid": "9", "content": "hi"}])
        self.assertFalse(result.judgments[0]["is_violation"])

    def test_400_retries_without_json_mode(self):
        content = json.dumps({"judgments": [
            {"rpid": "1", "is_violation": False, "category": None, "reason": "正常"}]})
        good = _resp({"choices": [{"message": {"content": content}}]})
        bad = _resp({}, status=400)
        with mock.patch("bcg.llm.requests.post", side_effect=[bad, good]) as post:
            c = llm.LLMClient(api_key="", provider="ollama", base_url="http://x/v1", model="m")
            c.judge([{"rpid": "1", "content": "普通评论"}])
        self.assertEqual(post.call_count, 2)
        self.assertNotIn("response_format", post.call_args_list[1].kwargs["json"])

    def test_list_models(self):
        payload = {"data": [{"id": "qwen2.5:7b-instruct"}, {"id": "llama3.1:8b"}]}
        with mock.patch("bcg.llm.requests.get", return_value=_resp(payload)) as get:
            c = llm.LLMClient(api_key="", provider="ollama", base_url="http://127.0.0.1:11434/v1",
                              model="qwen2.5:7b-instruct")
            self.assertEqual(c.list_models(), ["qwen2.5:7b-instruct", "llama3.1:8b"])
        self.assertEqual(get.call_args[0][0], "http://127.0.0.1:11434/v1/models")


if __name__ == "__main__":
    unittest.main(verbosity=2)
