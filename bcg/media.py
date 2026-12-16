"""评论里的媒体：平台表情图 + 评论配图。

tkinter 的 PhotoImage 只认 PNG / GIF，平台表情正好是这两种，所以
表情可以真的画到界面上；配图多是 jpg/webp，用 Pillow 读下来缩成小图预览，
没有 Pillow 就退回「点一下用系统看图打开」。

表情图缓存在 data/emotes/，配图缓存在 data/pictures/，同一张只下一次。
全是同步小函数，方便单测；网络失败一律返回 None，界面退回文字。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import requests

from .store import app_dir, cache_dir as storage_cache_dir

TOKEN = re.compile(r"\[[^\[\]]{1,24}\]")
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Referer": "https://www.bilibili.com/",
}
RENDERABLE = {".png", ".gif"}
PICTURE_SUFFIX = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}

try:                                   # Pillow 是可选的，没有就只显示按钮
    from PIL import Image
except Exception:                      # pragma: no cover
    Image = None

HAS_PIL = Image is not None


def normalize_url(url: str) -> str:
    """平台图片地址常以 // 开头，补成 https。"""
    url = (url or "").strip()
    if url.startswith("//"):
        return "https:" + url
    return url


def segments(text: str, emots: dict[str, str]) -> list[dict[str, Any]]:
    """把评论正文切成「文字 / 表情」片段（纯函数，便于单测）。

    只切真的在 emots 里有图的表情，其他 [xxx] 原样当文字。
    """
    text = text or ""
    emots = emots or {}
    out: list[dict[str, Any]] = []
    pos = 0
    for match in TOKEN.finditer(text):
        code = match.group(0)
        if code not in emots:
            continue
        if match.start() > pos:
            out.append({"kind": "text", "value": text[pos:match.start()]})
        out.append({"kind": "emote", "value": code, "url": normalize_url(emots[code])})
        pos = match.end()
    if pos < len(text):
        out.append({"kind": "text", "value": text[pos:]})
    if not out:
        out.append({"kind": "text", "value": text})
    return out


def emote_names(text: str, emots: dict[str, str]) -> list[str]:
    """这条评论用了哪些表情（去重、保序）。"""
    seen: list[str] = []
    for seg in segments(text, emots):
        if seg["kind"] == "emote" and seg["value"] not in seen:
            seen.append(seg["value"])
    return seen


def emote_dir() -> Path:
    return storage_cache_dir() / "emotes"


def cache_path(url: str) -> Path:
    """按 URL 哈希命名，保留原扩展名（Tk 认不出 webp，干脆不缓存）。"""
    url = normalize_url(url)
    suffix = Path(url.split("?")[0]).suffix.lower()
    if suffix not in RENDERABLE:
        suffix = ".png"
    return emote_dir() / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + suffix)


def fetch_emote(url: str, timeout: float = 8.0) -> Path | None:
    """下表情到本地缓存；已经有了就直接返回。失败返回 None。"""
    url = normalize_url(url)
    if not url:
        return None
    path = cache_path(url)
    if path.exists() and path.stat().st_size > 0:
        return path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        if not resp.content:
            return None
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(resp.content)
        tmp.replace(path)
        return path
    except Exception:
        return None


def prefetch(urls: list[str], limit: int = 40) -> dict[str, Path]:
    """批量下表情，返回 {url: 本地路径}，失败的键直接不出现。"""
    out: dict[str, Path] = {}
    for url in urls[:limit]:
        path = fetch_emote(url)
        if path is not None:
            out[normalize_url(url)] = path
    return out


def picture_name(index: int) -> str:
    return f"🖼 图{index + 1}"


def is_renderable(path: Path | None) -> bool:
    return bool(path) and Path(path).suffix.lower() in RENDERABLE and Path(path).exists()


# ----------------------------------------------------------------------
# 评论配图（jpg / webp 居多，靠 Pillow 画成缩略图）
# ----------------------------------------------------------------------
def picture_dir() -> Path:
    return storage_cache_dir() / "pictures"


def picture_path(url: str) -> Path:
    """按 URL 哈希存，扩展名不保留（内容靠 Pillow 嗅探）。"""
    url = normalize_url(url)
    return picture_dir() / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ".img")


def fetch_picture(url: str, timeout: float = 10.0) -> Path | None:
    """下评论配图到本地缓存；失败返回 None。"""
    url = normalize_url(url)
    if not url:
        return None
    path = picture_path(url)
    if path.exists() and path.stat().st_size > 0:
        return path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        if not resp.content:
            return None
        tmp = path.with_suffix(".part")
        tmp.write_bytes(resp.content)
        tmp.replace(path)
        return path
    except Exception:
        return None


def preview_image(path: Path | str | None, max_w: int = 150, max_h: int = 96):
    """把配图缩成 (max_w, max_h) 以内的小图，返回 PIL.Image；没有 Pillow 返回 None。

    动图取第一帧；竖图按高度缩，横图按宽度缩，不拉伸。
    """
    if Image is None or not path:
        return None
    try:
        with Image.open(path) as raw:
            if getattr(raw, "is_animated", False):
                raw.seek(0)
            image = raw.convert("RGB")
            image.thumbnail((max_w, max_h), Image.LANCZOS)
            return image
    except Exception:
        return None


def preview_size(path: Path | str | None) -> tuple[int, int] | None:
    """配图原始尺寸；读不出来返回 None。"""
    if Image is None or not path:
        return None
    try:
        with Image.open(path) as raw:
            return raw.size
    except Exception:
        return None
