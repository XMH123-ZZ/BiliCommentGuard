"""稿件封面缩略图：下载封面、裁成 16:9、右下角压时长、左上角画勾选态。

Pillow 是可选依赖：没装就整块退回纯文字列表（gui 里靠 HAS_PIL 判断）。
这里只做「图」和「纯函数」两件事，不碰 tkinter，方便单测。
封面缓存在 data/covers/，按 URL 哈希命名，同一个封面只下一次。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import requests

from .media import HEADERS, normalize_url
from .store import app_dir, cache_dir as storage_cache_dir

WIDTH, HEIGHT = 176, 99          # 16:9，平台列表缩略图差不多是这个比例

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    HAS_PIL = True
except Exception:                 # pragma: no cover - 没装 Pillow 的分支
    HAS_PIL = False

CLOCK = re.compile(r"(\d{1,3}):(\d{1,2})(?::(\d{1,2}))?")


def parse_duration(raw: Any) -> int:
    """把 "40:46" / "1:02:03" / 秒数 统一成整秒；看不懂的返回 0。"""
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    text = str(raw or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    match = CLOCK.fullmatch(text)
    if not match:
        return 0
    a, b, c = match.groups()
    if c is None:
        return int(a) * 60 + int(b)
    return int(a) * 3600 + int(b) * 60 + int(c)


def duration_text(raw: Any) -> str:
    """角标上的时长文案：一小时以上 1:02:03，以内 40:46。"""
    seconds = parse_duration(raw)
    if seconds <= 0:
        return ""
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def pub_date(created: Any) -> str:
    """稿件发布时间：平台给的是时间戳，转成本地 YYYY-MM-DD。"""
    try:
        stamp = int(created or 0)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    from datetime import datetime
    try:
        return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def cache_dir() -> Path:
    return storage_cache_dir() / "covers"


# 平台图片 CDN 支持在地址后面追加 @宽w_高h_1c.jpg 让服务端直接给缩略图。
# 实测（2026-12-08）同一张封面：原图 21,569 B / 0.17s，
# @264w_124h_1c.jpg 只有 4,565 B / 0.11s——界面缩略图才 132x62，
# 2 倍图足够清晰，流量和耗时都降到四分之一以下。
THUMB_SUFFIX = "@264w_124h_1c.jpg"


def thumb_url(url: str) -> str:
    """把封面原图地址换成 CDN 缩略图地址（已带参数的原样返回）。"""
    url = normalize_url(url)
    if not url or "@" in url.rsplit("/", 1)[-1]:
        return url
    return url + THUMB_SUFFIX


def cache_path(url: str) -> Path:
    url = normalize_url(url)
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
    return cache_dir() / (digest + ".img")


def fetch_cover(url: str, timeout: float = 8.0, thumb: bool = True) -> Path | None:
    """下封面到本地缓存；已经有了直接返回。失败一律 None，界面退回纯文字。

    thumb=True 时走 CDN 缩略图参数（见 THUMB_SUFFIX），比拉原图快得多。
    """
    url = normalize_url(url)
    if not url:
        return None
    if thumb:
        url = thumb_url(url)
    path = cache_path(url)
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


def fetch_covers(urls: list[str], workers: int = 8,
                 timeout: float = 8.0) -> dict[str, Path]:
    """并发下多张封面，返回 {原图地址: 本地路径}（失败的地址不进结果）。

    原来是一张一张串行下：344 个稿件要排 344 次队，界面只能干等。
    并发 8 路之后实测整批耗时从分钟级降到几秒。
    """
    todo = [u for u in dict.fromkeys(normalize_url(u) for u in urls) if u]
    if not todo:
        return {}
    out: dict[str, Path] = {}
    if len(todo) == 1:
        one = fetch_cover(todo[0], timeout=timeout)
        if one is not None:
            out[todo[0]] = one
        return out
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(todo)))) as pool:
        for url, path in zip(todo, pool.map(lambda u: fetch_cover(u, timeout=timeout),
                                            todo)):
            if path is not None:
                out[url] = path
    return out


def _font(size: int):
    """挑一个能显示数字和中文的字体，找不到就用 Pillow 自带的。"""
    roots = ("C:/Windows/Fonts/", "/usr/share/fonts/truetype/dejavu/",
             "/usr/share/fonts/opentype/noto/", "/usr/share/fonts/truetype/wqy/")
    for name in ("msyhbd.ttc", "msyh.ttc", "simhei.ttf",
                 "NotoSansCJK-Regular.ttc", "wqy-zenhei.ttc", "arialbd.ttf"):
        for root in roots:
            try:
                return ImageFont.truetype(root + name, size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def make_thumb(path: Path | None, duration: Any = "", checked: bool = False,
               size: tuple[int, int] = (WIDTH, HEIGHT)):
    """做一张缩略图：封面裁满 + 右下角时长 + 左上角勾选框。

    没有封面（下载失败）时画一块灰底占位，时长照样显示。
    返回 PIL.Image（RGB）；没装 Pillow 返回 None。
    """
    if not HAS_PIL:
        return None
    width, height = size
    image = None
    if path is not None:
        try:
            with Image.open(path) as raw:
                image = ImageOps.fit(raw.convert("RGB"), (width, height),
                                     method=Image.LANCZOS, centering=(0.5, 0.4))
        except Exception:
            image = None
    if image is None:
        image = Image.new("RGB", (width, height), (58, 60, 64))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, width - 1, height - 1), outline=(90, 92, 96))
        draw.text((width // 2, height // 2), "无封面", fill=(150, 152, 156),
                  font=_font(11), anchor="mm")

    # ---- 右下角时长角标 ----
    label = duration_text(duration)
    if label:
        layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        pen = ImageDraw.Draw(layer)
        font = _font(11)
        box = pen.textbbox((0, 0), label, font=font)
        tw, th = box[2] - box[0], box[3] - box[1]
        pad_x, pad_y = 4, 2
        x1, y1 = width - 4, height - 4
        x0, y0 = x1 - tw - pad_x * 2, y1 - th - pad_y * 2
        pen.rounded_rectangle((x0, y0, x1, y1), radius=3, fill=(0, 0, 0, 190))
        pen.text((x0 + pad_x, y0 + pad_y - box[1]), label, font=font, fill=(255, 255, 255, 255))
        image = Image.alpha_composite(image.convert("RGBA"), layer).convert("RGB")

    # ---- 左上角勾选框 ----
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    pen = ImageDraw.Draw(layer)
    box_side = 18
    left, top = 5, 5
    if checked:
        pen.rounded_rectangle((left, top, left + box_side, top + box_side), radius=4,
                              fill=(251, 114, 153, 235), outline=(255, 255, 255, 255))
        pen.line((left + 4, top + 9, left + 7, top + 12, left + 14, top + 5),
                 fill=(255, 255, 255, 255), width=2, joint="curve")
    else:
        pen.rounded_rectangle((left, top, left + box_side, top + box_side), radius=4,
                              fill=(0, 0, 0, 110), outline=(255, 255, 255, 220), width=2)
    return Image.alpha_composite(image.convert("RGBA"), layer).convert("RGB")
