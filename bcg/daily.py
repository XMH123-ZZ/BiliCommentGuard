"""每天自动扫一次：评论走 UP 聚合通道，弹幕走跨稿件「最近弹幕」通道。

为什么单独一个模块，而不是让界面自己去点按钮：

1. 计划任务也要能跑同一条链路（`python cli.py daily`），逻辑写在模块里两边共用。
2. 无头运行不能有弹窗、不能切标签页 —— 它只碰数据库和日志。
3. 只扫不删。规则命中的也只在库里标着，删除永远要人再点一次。

三条硬规矩：

- 断点只用 SQLite 那份（DbCheckpoint / cursors 表）。以前 CLI 用 JSON 断点、
  界面用 SQLite 断点，两个水位各走各的，同一天能重复扫也能漏扫。
- 同一时刻只许有一次自动扫描在跑。用 meta 表的租约挡，租约超时自动作废，
  免得进程被杀之后永远锁死。
- 跑完立刻出当天的日报（report.save），不用人再去点一下。
"""

from __future__ import annotations

import json
import os
import socket
import time
from datetime import date, datetime
from typing import Any, Callable

from . import api, report
from .dbckpt import DbCheckpoint
from .http import Session
from .store import Config
from .worker import DanmakuScanJob, UpScanJob

LEASE_KEY = "daily.lease"
LAST_KEY = "daily.last"
LEASE_TTL = 45 * 60          # 秒；一次全量扫描远到不了这么久


# ---------------- meta 小工具 ----------------

def _meta_get(db: Any, key: str, default: Any = None) -> Any:
    try:
        row = db.conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    except Exception:
        return default
    if not row:
        return default
    try:
        return json.loads(row["v"])
    except (TypeError, ValueError):
        return default


def _meta_set(db: Any, key: str, value: Any) -> None:
    try:
        db.conn.execute(
            "INSERT INTO meta(k, v) VALUES(?, ?)"
            " ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, json.dumps(value, ensure_ascii=False)))
        db.conn.commit()
    except Exception:
        pass


# ---------------- 租约：同一时刻只跑一次 ----------------

def lease_holder(db: Any) -> dict[str, Any] | None:
    """当前占着租约的是谁；没有或已过期返回 None。"""
    cur = _meta_get(db, LEASE_KEY)
    if not isinstance(cur, dict):
        return None
    if float(cur.get("until") or 0) > time.time():
        return cur
    return None


def take_lease(db: Any, ttl: int = LEASE_TTL) -> bool:
    """抢占租约。已有人占着（且没过期）就返回 False。"""
    if lease_holder(db) is not None:
        return False
    now = time.time()
    _meta_set(db, LEASE_KEY, {
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "since": now,
        "until": now + ttl,
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    return True


def release_lease(db: Any) -> None:
    try:
        db.conn.execute("DELETE FROM meta WHERE k=?", (LEASE_KEY,))
        db.conn.commit()
    except Exception:
        pass


def last_run(db: Any) -> dict[str, Any] | None:
    cur = _meta_get(db, LAST_KEY)
    return cur if isinstance(cur, dict) else None


# ---------------- 会话 ----------------

def build_session(cfg: Config) -> Session:
    """用配置里的 Cookie 建会话。没有 Cookie 就抛 RuntimeError，消息能直接给人看。"""
    sessdata = str(cfg.get("account.sessdata", "")).strip()
    jct = str(cfg.get("account.bili_jct", "")).strip()
    if not sessdata or not jct:
        raise RuntimeError("还没登录：没有 SESSDATA / bili_jct，先扫码登录再开定时扫描")
    session = Session(
        sessdata=sessdata, bili_jct=jct,
        buvid3=str(cfg.get("account.buvid3", "")),
        buvid4=str(cfg.get("account.buvid4", "")),
    )
    session.ensure_buvid()
    return session


# ---------------- 主流程 ----------------

def _noop(_event: dict[str, Any]) -> None:
    return


def scan_once(cfg: Config, db: Any, session: Session | None = None,
              account: str = "", danmaku: bool = True,
              emit: Callable[[dict[str, Any]], None] | None = None,
              make_report: bool = True) -> dict[str, Any]:
    """扫一遍并写库，完事出日报。

    Returns:
        {'ok': bool, 'comments': n, 'danmaku': n, 'skipped': 原因,
         'error': 文本, 'report': 日报数据}
    """
    emit = emit or _noop
    send = emit                      # 兼容两套叫法
    started = datetime.now()
    out: dict[str, Any] = {
        "ok": False, "comments": 0, "danmaku": 0, "skipped": "",
        "error": "", "started": started.strftime("%Y-%m-%d %H:%M:%S"),
        "report": None,
    }

    holder = lease_holder(db)
    if holder is not None:
        out["skipped"] = (f"上一次自动扫描还在跑（{holder.get('started') or ''}"
                          f"，pid {holder.get('pid')}），这次跳过")
        send({"type": "log", "level": "warning", "message": out["skipped"]})
        return out
    take_lease(db)

    try:
        if session is None:
            session = build_session(cfg)
        mid = int(cfg.get("account.mid") or 0)
        if not mid:
            mid = int(api.get_nav(session).get("mid") or 0)
        acct = account or str(cfg.get("account.uname", ""))

        # 1) 评论：UP 聚合通道，一次跨全部稿件，含楼中楼
        send({"type": "log", "message": "自动扫描：开始拉评论（UP 聚合通道）"})
        ck = DbCheckpoint(db)
        job = UpScanJob(session, cfg, emit, incremental=True, account=acct,
                        checkpoint=ck, plan={})
        rows = job.run(mid)
        if rows:
            db.upsert_rows(rows, account_mid=mid)
        out["comments"] = len(rows)
        send({"type": "log",
              "message": f"自动扫描：评论 {len(rows)} 条已入库"})

        # 2) 弹幕：跨稿件「最近弹幕」，不需要稿件列表，也不会开弹窗
        if danmaku:
            send({"type": "log", "message": "自动扫描：开始拉弹幕（最近弹幕通道）"})
            job2 = DanmakuScanJob(session, cfg, emit, incremental=True,
                                  account=acct, recent_only=True,
                                  checkpoint=DbCheckpoint(db), plan={})
            rows2 = job2.run()
            if rows2:
                db.upsert_rows(rows2, account_mid=mid)
            out["danmaku"] = len(rows2)
            send({"type": "log",
                  "message": f"自动扫描：弹幕 {len(rows2)} 条已入库"})

        out["ok"] = True
        if make_report:
            _json, _md, data = report.save(db, date.today())
            out["report"] = data
            send({"type": "log", "message": "自动扫描：" + report.summary_line(data)})
    except Exception as exc:                      # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        send({"type": "log", "level": "error",
              "message": f"自动扫描失败：{out['error']}"})
    finally:
        release_lease(db)
        out["elapsed"] = round((datetime.now() - started).total_seconds(), 1)
        out["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 成功和失败都留一条，界面和责任计划任务都靠它判断「今天到底跑没跑」
        _meta_set(db, LAST_KEY, {k: v for k, v in out.items() if k != "report"})
    return out


# ---------------- 定时：该不该现在跑 ----------------

def parse_hhmm(text: str) -> tuple[int, int] | None:
    """把 "3:05" / "03:05" 解析成 (3, 5)；不合法返回 None。"""
    try:
        hh, mm = str(text).strip().replace("：", ":").split(":")
        h, m = int(hh), int(mm)
    except (TypeError, ValueError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def due(db: Any, hhmm: str, now: datetime | None = None) -> bool:
    """到点了、今天还没成功跑过 —— 才返回 True。"""
    hm = parse_hhmm(hhmm)
    if hm is None:
        return False
    now = now or datetime.now()
    if (now.hour, now.minute) < hm:
        return False
    last = last_run(db) or {}
    stamp = str(last.get("started") or "")
    if last.get("ok") and stamp.startswith(now.date().isoformat()):
        return False
    return True