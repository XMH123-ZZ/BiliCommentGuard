"""请求签名。

部分接口要求带签名参数（w_rid + wts）。
实现：会话接口返回的两个图片地址里各取 32 位文件名，
拼接后按固定 64 位置表重排、截取前 32 位得到 mixin key，
再把参数按字典序序列化并过滤 "!'()*" 后拼上 mixin key 做 md5。
"""

from __future__ import annotations

import hashlib
import time
import urllib.parse
from typing import Any

# 位置表（64 位）。改动会导致签名失效。
_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_ILLEGAL_CHARS = "!'()*"


def _mixin_key(raw: str) -> str:
    return "".join(raw[i] for i in _MIXIN_KEY_ENC_TAB)[:32]


def extract_keys(img_url: str, sub_url: str) -> tuple[str, str]:
    """从 nav 返回的两个 URL 里取出 32 位 key。"""
    img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0]
    return img_key, sub_key


def sign(params: dict[str, Any], img_key: str, sub_key: str,
         ts: int | None = None) -> dict[str, Any]:
    """给参数加上 wts / w_rid，返回新字典（不修改入参）。"""
    mixin = _mixin_key(img_key + sub_key)
    signed = {k: v for k, v in params.items()}
    signed["wts"] = int(ts if ts is not None else time.time())

    cleaned: dict[str, str] = {}
    for key in sorted(signed):
        value = signed[key]
        if value is None:
            continue
        text = str(value)
        cleaned[key] = "".join(ch for ch in text if ch not in _ILLEGAL_CHARS)

    query = urllib.parse.urlencode(cleaned)
    signed["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
    return signed
