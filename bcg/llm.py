"""可选的大模型复核层（OpenAI 兼容接口，云端/本地都能接）。

本模块是独立实现。下面四条是调用大模型做评论判定时踩出来的硬规矩：
1. 批量上限，控制 token 与超时；
2. 严格 JSON 输出，temperature 0.1；
3. rpid 完整性校验：模型漏掉的补为「不违规」，多出来的告警丢弃；
4. 解析失败一律降级为「不违规」——宁可漏删，绝不误删。

这里判定的是「广告 + 辱骂 / 引战」两个维度，而且只在规则没命中时才调用（省 token）。

本地模型走同一套 OpenAI 兼容协议：Ollama / LM Studio / llama.cpp / vLLM
都自带 `/v1/chat/completions`，把 Base URL 指过去就行，不需要 Key。
"""

from __future__ import annotations

import json
from typing import Any

import requests

SYSTEM_PROMPT = """你是平台评论区的违规判定助手。用户是视频 UP 主，只处理他自己视频下的评论。

# 输入
一批评论，每条是 {"rpid": "评论ID", "content": "评论正文"}

# 判定维度
1. 广告引流：出现站外联系方式（微信/QQ/Telegram/链接）、卖课卖号、刷粉刷赞、导流到其他平台、招嫖赌博诈骗话术。
2. 恶意攻击：针对 UP 主或观众的人身攻击、辱骂、地域/性别歧视、诅咒。
3. 引战刷屏：蓄意挑起对立、复制粘贴刷屏、无意义灌水。
4. 剧透/无关：与视频内容完全无关的长篇推广。

# 不算违规（务必放行）
- 单纯提问、求资源但没有提供资源
- 玩梗、口语化吐槽、对内容的负面评价
- 简短回复：第一、哈哈哈、支持、路过
- 批评 UP 主但属于正常讨论，没有人身攻击

# 输出
严格返回 JSON：
{"judgments":[{"rpid":"123","is_violation":false,"category":null,"reason":"正常讨论"},
{"rpid":"456","is_violation":true,"category":"广告引流","reason":"出现微信号"}]}

category 取值：广告引流 / 恶意攻击 / 引战刷屏 / 无关推广。不违规时为 null。
reason 不超过 20 字。输入里每条评论都必须在输出中出现，rpid 必须一致。
拿不准的判 false。只输出 JSON，不要任何其他文字。"""


# 预设的接口类型。needs_key=True 表示云端、必须填 Key；
# 本地三种都免 Key，只要服务起在本机就能用。
PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek 云端（要 Key）",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "needs_key": True,
        "hint": "最省钱省事。去 platform.deepseek.com 拿 Key，一分钱能判几千条。",
    },
    "openai": {
        "label": "OpenAI 兼容云端（要 Key）",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "needs_key": True,
        "hint": "任何 OpenAI 兼容云服务都填这里，Base URL 换成对方给的地址。",
    },
    "ollama": {
        "label": "Ollama 本地（免 Key）",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b-instruct",
        "needs_key": False,
        "hint": "先装 Ollama，再 ollama pull qwen2.5:7b-instruct；服务默认就开着。",
    },
    "lmstudio": {
        "label": "LM Studio 本地（免 Key）",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "needs_key": False,
        "hint": "LM Studio 里开 Local Server，模型名填界面里显示的那个。",
    },
    "llamacpp": {
        "label": "llama.cpp / vLLM 本地（免 Key）",
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "local-model",
        "needs_key": False,
        "hint": "llama-server -m 模型.gguf --port 8080，模型名随便填也能跑。",
    },
    "custom": {
        "label": "自定义 OpenAI 兼容接口",
        "base_url": "",
        "model": "",
        "needs_key": None,
        "hint": "自己填 Base URL（要带 /v1）和模型名；有 Key 就填，没有就留空。",
    },
}

DEFAULT_PROVIDER = "deepseek"


def preset(provider: str) -> dict[str, Any]:
    """取某个接口类型的预设，未知类型退回 custom（纯函数）。"""
    return PRESETS.get((provider or "").strip(), PRESETS["custom"])


def needs_key(provider: str) -> bool:
    return bool(preset(provider).get("needs_key"))


def provider_label(provider: str) -> str:
    return str(preset(provider).get("label") or provider)


class LLMResult:
    def __init__(self, judgments: list[dict[str, Any]]) -> None:
        self.judgments = judgments

    def map(self) -> dict[str, dict[str, Any]]:
        return {str(j.get("rpid", "")): j for j in self.judgments}

    @property
    def violations(self) -> list[dict[str, Any]]:
        return [j for j in self.judgments if j.get("is_violation")]


class LLMClient:
    def __init__(self, api_key: str = "", base_url: str = "https://api.deepseek.com",
                 model: str = "deepseek-chat", timeout: float = 60.0,
                 batch_size: int = 30, provider: str = DEFAULT_PROVIDER) -> None:
        self.provider = (provider or DEFAULT_PROVIDER).strip()
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or "").strip().rstrip("/")
        self.model = (model or "").strip()
        self.timeout = timeout
        self.batch_size = max(1, min(batch_size, 50))

    @property
    def ready(self) -> bool:
        if not self.base_url or not self.model:
            return False
        # 本地模型不需要 Key；云端必须填
        return bool(self.api_key) if needs_key(self.provider) else True

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def list_models(self) -> list[str]:
        """列一下这个接口有哪些模型，用来确认本地服务是不是真起来了。"""
        resp = requests.get(f"{self.base_url}/models", headers=self._headers(),
                            timeout=min(self.timeout, 15))
        resp.raise_for_status()
        payload = resp.json()
        items = payload.get("data") or payload.get("models") or []
        out: list[str] = []
        for item in items:
            if isinstance(item, dict):
                name = item.get("id") or item.get("name") or item.get("model")
                if name:
                    out.append(str(name))
            elif isinstance(item, str):
                out.append(item)
        return out

    def translate_batch(self, texts: list[str], target: str) -> dict[str, str]:
        """把一批短文本翻成目标语言，返回 {原文: 译文}；翻不出来的条目直接不返回。"""
        if not texts:
            return {}
        lang = {"en": "English", "zh": "Simplified Chinese"}.get(target, target)
        sys_p = ("你是翻译。把用户给的每一条文本翻成" + lang + "，只输出 JSON："
                 '{"items":[{"i":序号,"t":"译文"}]}，条数必须和输入一致。'
                 "保留 @用户名、BV 号、数字、时间、URL、[表情] 占位符原样；"
                 "不要解释，不要合并条目。")
        payload = json.dumps({"items": [{"i": n, "t": s} for n, s in enumerate(texts)]},
                             ensure_ascii=False)
        raw = self._chat([{"role": "system", "content": sys_p},
                          {"role": "user", "content": payload}])
        data = self._extract_json(raw)
        out: dict[str, str] = {}
        for item in data.get("items") or []:
            try:
                i = int(item.get("i"))
            except (TypeError, ValueError):
                continue
            text = str(item.get("t") or "").strip()
            if 0 <= i < len(texts) and text:
                out[texts[i]] = text
        return out

    def _chat(self, messages: list[dict[str, str]], json_mode: bool = True) -> str:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": 4096,
            "stream": False,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        url = f"{self.base_url}/chat/completions"
        resp = requests.post(url, headers=self._headers(), json=body, timeout=self.timeout)
        if resp.status_code == 400 and json_mode:
            # 有些本地服务不认 response_format，去掉再来一次
            body.pop("response_format", None)
            resp = requests.post(url, headers=self._headers(), json=body, timeout=self.timeout)
        resp.raise_for_status()
        payload = resp.json()
        return payload["choices"][0]["message"]["content"]

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any]:
        text = text.strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.lstrip().startswith("json"):
                text = text.lstrip()[4:]
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("模型返回里没有 JSON 对象")
        return json.loads(text[start:end + 1])

    def judge(self, comments: list[dict[str, Any]],
              on_progress=None) -> LLMResult:
        """comments: [{"rpid": str, "content": str}]"""
        if not comments:
            return LLMResult([])
        if not self.ready:
            if needs_key(self.provider):
                raise RuntimeError(f"{provider_label(self.provider)} 需要填 API Key")
            raise RuntimeError("没有配 Base URL 或模型名")

        all_judgments: list[dict[str, Any]] = []
        total = len(comments)
        for offset in range(0, total, self.batch_size):
            chunk = comments[offset:offset + self.batch_size]
            all_judgments.extend(self._judge_batch(chunk))
            if on_progress:
                try:
                    on_progress(min(offset + self.batch_size, total), total)
                except Exception:
                    pass
        return LLMResult(all_judgments)

    def _judge_batch(self, chunk: list[dict[str, Any]]) -> list[dict[str, Any]]:
        payload = [
            {"rpid": str(c["rpid"]), "content": (c.get("content") or "")[:500]}
            for c in chunk
        ]
        try:
            raw = self._chat([
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ])
            data = self._extract_json(raw)
            judgments = list(data.get("judgments") or [])
        except Exception:
            # 降级：全部判为不违规
            return [{"rpid": str(c["rpid"]), "is_violation": False,
                     "category": None, "reason": "AI解析失败，降级放行"} for c in chunk]

        # 校验完整性
        expected = {str(c["rpid"]) for c in chunk}
        got: dict[str, dict[str, Any]] = {}
        for j in judgments:
            rpid = str(j.get("rpid", ""))
            if rpid in expected and rpid not in got:
                got[rpid] = {
                    "rpid": rpid,
                    "is_violation": bool(j.get("is_violation", False)),
                    "category": j.get("category"),
                    "reason": str(j.get("reason", ""))[:60],
                }
        for rpid in expected - set(got):
            got[rpid] = {"rpid": rpid, "is_violation": False,
                         "category": None, "reason": "AI遗漏，降级放行"}
        return list(got.values())
