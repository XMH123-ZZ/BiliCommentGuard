"""自动翻译：把稿件标题、用户名、评论内容换成界面语言。

只在设置里打开「自动翻译」时工作，而且必须已经配好 AI 接口：

1. 界面要显示文字时先来 `t(text)` 问一句，缓存里有译文就返回译文，没有就原样返回；
2. `feed(...)` 把目前表里这些文字攒进队列，后台一次翻一批（省调用次数）；
3. 翻完写进本地缓存文件，下次启动直接命中，不再花调用次数；
4. 每批翻完回调一次 `notify`，界面据此重画一遍，用户才看得到译文。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable, Iterable

CACHE_NAME = "translate_cache.json"
BATCH = 16            # 一次请求翻多少条：太多容易超长，太少调用次数上去了
MAX_CACHE = 20000     # 缓存上限，到这个数就整个清掉重来（文件也不会越滚越大）

_lock = threading.Lock()
_cache: dict[str, str] = {}
_target = ""           # "" = 关；"zh" / "en"
_client: Any = None
_queue: list[str] = []
_worker: threading.Thread | None = None
_path: Path | None = None
_notify: Callable[[], None] | None = None
_stats = {"done": 0, "fail": 0, "busy": False}


def has_cjk(text: str) -> bool:
    """有没有汉字：英文界面下只翻带汉字的，纯英文的标题不白花调用次数。"""
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            return True
    return False


def needs(text: str, target: str = "") -> bool:
    """这条文字值不值得翻。纯数字、纯表情、太短的都不翻。"""
    target = target or _target
    text = (text or "").strip()
    if len(text) < 2 or target not in ("zh", "en"):
        return False
    if target == "en":
        return has_cjk(text)
    return not has_cjk(text)


def configure(target: str, client: Any = None, cache_path: Path | None = None,
              notify: Callable[[], None] | None = None) -> None:
    """打开或关闭翻译。target 为空、或者没有可用接口，就相当于关掉。"""
    global _target, _client, _path, _notify, _worker
    with _lock:
        _target = target if target in ("zh", "en") else ""
        _client = client
        _path = Path(cache_path) if cache_path else None
        _notify = notify
        if _path is not None and not _cache:
            _load()
        if not enabled():
            _queue.clear()
    if enabled() and (_worker is None or not _worker.is_alive()):
        _worker = threading.Thread(target=_pump, name="bcg-translate", daemon=True)
        _worker.start()


def enabled() -> bool:
    return bool(_target) and _client is not None and getattr(_client, "ready", False)


def target() -> str:
    return _target


def t(text: str) -> str:
    """取译文；没打开、没翻过、或本来就是目标语言，都返回原文。"""
    if not _target or not text:
        return text
    hit = _cache.get(text)
    return hit if hit else text


def stats() -> dict:
    return dict(_stats)


def feed(texts: Iterable[str]) -> int:
    """把一批文字排进翻译队列，返回这次新排进去多少条。"""
    global _worker
    if not enabled():
        return 0
    added = 0
    with _lock:
        for raw in texts:
            text = (raw or "").strip()
            if text in _cache or text in _queue or not needs(text):
                continue
            if len(_queue) >= 4000:
                break
            _queue.append(text)
            added += 1
        # 上一轮把队列翻空后线程就退了，这里得把它叫醒，否则新文字永远排着不动
        need_worker = bool(_queue) and (_worker is None or not _worker.is_alive())
        if need_worker:
            _worker = threading.Thread(target=_pump, name="bcg-translate", daemon=True)
            _worker.start()
    return added


def feed_rows(rows: Iterable[Any]) -> int:
    """结果表：用户名 + 评论正文。"""
    out: list[str] = []
    for row in rows:
        out.append(getattr(row, "uname", "") or "")
        out.append(getattr(row, "content", "") or "")
    return feed(out)


def _load() -> None:
    global _cache
    if _path is None or not _path.exists():
        return
    try:
        data = json.loads(_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _cache = {str(k): str(v) for k, v in data.items()}
    except Exception:
        _cache = {}


def _save() -> None:
    if _path is None:
        return
    try:
        _path.parent.mkdir(parents=True, exist_ok=True)
        _path.write_text(json.dumps(_cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _pump() -> None:
    """后台一直翻到队列空；失败了就把这批丢掉，别死循环。"""
    _stats["busy"] = True
    try:
        while True:
            with _lock:
                if not _queue or not enabled():
                    break
                batch = _queue[:BATCH]
                del _queue[:BATCH]
            try:
                got = _client.translate_batch(batch, _target)
            except Exception:
                got = {}
                _stats["fail"] += len(batch)
            if got:
                with _lock:
                    if len(_cache) + len(got) > MAX_CACHE:
                        _cache.clear()
                    _cache.update(got)
                    _stats["done"] += len(got)
                _save()
                if _notify is not None:
                    try:
                        _notify()
                    except Exception:
                        pass
    finally:
        _stats["busy"] = False


def clear_cache() -> None:
    with _lock:
        _cache.clear()
    _save()
