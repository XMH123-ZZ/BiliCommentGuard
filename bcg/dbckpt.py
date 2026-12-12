"""断点存 SQLite 的适配层：和 Checkpoint() 完全同接口，换后端不换调用。

为什么换（用户的原话是「读剩下的能再读」）：
1. JSON 版每页把整个文件重写一遍，进程被杀或断电时留下一个半截文件，
   下一次直接读不出来，断点全丢。
2. 它只记「时间水位」，不记「读到第几页」。十万条弹幕断在第 37 页，
   下一轮只能从第 1 页重来 —— 重复请求、重复判、还白烧限流额度。
   cursors 表本来就有 pn 列，逐页提交，pn 就是天然的书签。

这一层只做「翻译」，不搬逻辑：get 出 dict、update 进表，
老代码读 cp.get(k)["last_ctime"] 照旧能用。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class DbCheckpoint:
    """把 Checkpoint 的 get/update/clear 直接落到 db.cursors。"""

    def __init__(self, db: Any) -> None:
        self.db = db
        self.path = Path(getattr(db, "path", "bcg.db"))

    def get(self, key: str) -> dict[str, Any]:
        try:
            r = self.db.get_cursor(key)
        except Exception:
            return {}
        if not r:
            return {}
        return {
            "last_ctime": int(r.get("ctime") or 0),
            "pn": int(r.get("pn") or 0),
            "done": bool(r.get("done", 1)),
            "title": str(r.get("title") or ""),
            "origin": int(r.get("origin") or 0),
            "ps": int(r.get("ps") or 0),
            "updated": str(r.get("updated") or ""),
        }

    def update(self, key: str, **kw: Any) -> None:
        cur = self.get(key)
        ctime = int(kw.get("last_ctime", cur.get("last_ctime", 0)) or 0)
        pn = int(kw.get("pn", cur.get("pn", 0)) or 0)
        done = bool(kw.get("done", cur.get("done", True)))
        title = str(kw.get("title", cur.get("title", "")) or "")
        origin = int(kw.get("origin", cur.get("origin", 0)) or 0)
        ps = int(kw.get("ps", cur.get("ps", 0)) or 0)
        self.db.set_cursor(key, ctime, pn=pn, done=done, title=title,
                           origin=origin, ps=ps)

    def clear(self, key: str | None = None) -> None:
        self.db.clear_cursor(key)

    @property
    def data(self) -> dict[str, Any]:
        """兼容还在直接看 .data 的老代码（例如 _has_cid_checkpoint）。"""
        out: dict[str, Any] = {}
        for r in self.db.list_cursors(10000):
            out[r["key"]] = {
                "last_ctime": int(r.get("ctime") or 0),
                "pn": int(r.get("pn") or 0),
                "done": bool(r.get("done", 1)),
                "title": str(r.get("title") or ""),
                "origin": int(r.get("origin") or 0),
                "ps": int(r.get("ps") or 0),
            }
        return out
