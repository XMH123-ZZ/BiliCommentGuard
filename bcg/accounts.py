"""多账号：一份 config 里存多个号的登录凭证，同一时间只有一个「当前号」。

设计取舍：
- 不做 session 池。程序里到处都在用 `self.session`，改成字典要动几十处；
  这里改成「切号 = 把该号的凭证写回 account.*」，上面那套代码一行不用改。
- 每个号的凭证独立存（sessdata / bili_jct / buvid3 / buvid4），互不串味。
- 老配置（只有 account.sessdata 一份）首次读自动迁移成一条 accounts。
"""

from __future__ import annotations

from typing import Any

from .store import Config

# 存在 accounts 里的字段
FIELDS = ("sessdata", "bili_jct", "buvid3", "buvid4")


def _norm(acc: dict[str, Any]) -> dict[str, Any]:
    mid = acc.get("mid", 0)
    try:
        mid = int(mid or 0)
    except (TypeError, ValueError):
        mid = 0
    out = {
        "mid": mid,
        "uname": str(acc.get("uname", "") or ""),
        "last_verify": int(acc.get("last_verify", 0) or 0),
    }
    for f in FIELDS:
        out[f] = str(acc.get(f, "") or "")
    return out


def list_accounts(cfg: Config) -> list[dict[str, Any]]:
    raw = cfg.get("accounts", [])
    if not isinstance(raw, list):
        return []
    return [_norm(x) for x in raw if isinstance(x, dict)]


def _write(cfg: Config, items: list[dict[str, Any]]) -> None:
    cfg.set("accounts", [_norm(x) for x in items])


def find(cfg: Config, mid: int) -> dict[str, Any] | None:
    for acc in list_accounts(cfg):
        if acc["mid"] == int(mid):
            return acc
    return None


def migrate_from_single(cfg: Config) -> bool:
    """老配置只有 account.sessdata 一份时，补成 accounts 里的第一条。"""
    if list_accounts(cfg):
        return False
    sess = str(cfg.get("account.sessdata", "") or "")
    jct = str(cfg.get("account.bili_jct", "") or "")
    if not (sess and jct):
        return False
    _write(cfg, [{
        "mid": int(cfg.get("account.mid", 0) or 0),
        "uname": str(cfg.get("account.uname", "") or ""),
        "sessdata": sess,
        "bili_jct": jct,
        "buvid3": str(cfg.get("account.buvid3", "") or ""),
        "buvid4": str(cfg.get("account.buvid4", "") or ""),
    }])
    cfg.set("account.current", int(cfg.get("account.mid", 0) or 0))
    return True


def upsert(cfg: Config, mid: int, uname: str = "", **creds: str) -> dict[str, Any]:
    """新增或更新一个号（按 mid 认人）。"""
    mid = int(mid or 0)
    items = list_accounts(cfg)
    hit = None
    for acc in items:
        if acc["mid"] == mid:
            hit = acc
            break
    if hit is None:
        hit = _norm({"mid": mid, "uname": uname})
        items.append(hit)
    if uname:
        hit["uname"] = uname
    for f in FIELDS:
        if f in creds and creds[f]:
            hit[f] = str(creds[f])
    _write(cfg, items)
    return hit


def remove(cfg: Config, mid: int) -> bool:
    mid = int(mid or 0)
    items = list_accounts(cfg)
    left = [a for a in items if a["mid"] != mid]
    if len(left) == len(items):
        return False
    _write(cfg, left)
    if int(cfg.get("account.current", 0) or 0) == mid:
        cfg.set("account.current", left[0]["mid"] if left else 0)
        if left:
            activate(cfg, left[0]["mid"])
        else:
            for f in FIELDS:
                cfg.set(f"account.{f}", "")
            cfg.set("account.mid", 0)
            cfg.set("account.uname", "")
    return True


def activate(cfg: Config, mid: int) -> dict[str, Any] | None:
    """把某号设成当前号：凭证写回 account.*，上面那套单账号代码照旧工作。"""
    acc = find(cfg, mid)
    if acc is None:
        return None
    for f in FIELDS:
        cfg.set(f"account.{f}", acc[f])
    cfg.set("account.mid", acc["mid"])
    cfg.set("account.uname", acc["uname"])
    cfg.set("account.current", acc["mid"])
    return acc


def current(cfg: Config) -> dict[str, Any] | None:
    mid = int(cfg.get("account.current", 0) or 0)
    if mid:
        hit = find(cfg, mid)
        if hit:
            return hit
    # 没标 current 时退回第一个，顺便当成当前号
    items = list_accounts(cfg)
    return items[0] if items else None


def touch_verify(cfg: Config, mid: int, when: int) -> None:
    items = list_accounts(cfg)
    for acc in items:
        if acc["mid"] == int(mid):
            acc["last_verify"] = int(when)
            _write(cfg, items)
            return
