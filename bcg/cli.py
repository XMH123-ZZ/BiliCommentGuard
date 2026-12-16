"""命令行入口：不配模型 Key，也能让「对话式 Agent」把复核跑完。

为什么要有这个：
用户的要求是「我用豆包对话执行，然后实行，不只 AI Key」。意思是这条
链路不能绑死在某一家模型 API 上 —— 任何能读文件、能跑命令的 Agent
都应该能接管：取池子 → 判定 → 写回 → 看结论。人只负责说一句「跑」。

三条约定：
1. 所有输出写 data/cli/last.json。打包成 GUI 程序后没有控制台，
   sys.stdout 是 None，读文件才是稳的；有控制台时同时打印一份。
2. 退出码：0 成功 / 2 出错 / 3 没有可处理的行。
3. 子命令都幂等。取数靠 db.review_pool()，写回靠 review.apply()，
   重复跑不会把判定翻来翻去。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

from . import dataguide
from . import review as rev
from .db import DB
from .store import app_dir


def _out(obj: dict[str, Any], code: int = 0) -> int:
    """结果落到 data/cli/last.json；有控制台再打一行。"""
    p = app_dir() / "cli"
    try:
        p.mkdir(parents=True, exist_ok=True)
        (p / "last.json").write_text(
            json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    try:
        if sys.stdout is not None:
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    except Exception:
        pass
    return code


# ---------------- 子命令 ----------------

def cmd_stats() -> int:
    """四格是「来源分布」，pool 才是「现在真能送多少」。

    两者别混：一条规则命中的行被 AI 放行之后，规则命中仍计 1，
    但它已经不在池子里了 —— pool 才算待办。
    """
    db = DB()
    c = db.counts()
    st = db.review_stats()
    pool = db.review_pool(scope="rest")
    rule_n = sum(1 for r in pool if str(r.get("hits") or ""))
    # 旧键 soft/suspect 是 1.19 之前的口径，留着免得老脚本断，
    # 新键 rest/all 才是现在这两个挡。
    return _out({"ok": True, "db": str(db.path), "stats": st,
                 "pool": {"total": len(pool), "rule_hit": rule_n,
                          "no_hit": len(pool) - rule_n,
                          "soft": rule_n, "suspect": len(pool) - rule_n,
                          "all": st.get("no_hit", 0)},
                 "counts": c, "batch": _last_batch(db)})


def _last_batch(db: DB, origin: str = "") -> dict[str, Any]:
    sql = ("SELECT batch, state, rows_sent, rows_applied, origin FROM ai_batches")
    params: tuple[Any, ...] = ()
    if origin:
        sql += " WHERE origin=?"
        params = (origin,)
    sql += " ORDER BY created_at DESC LIMIT 1"
    r = db.conn.execute(sql, params).fetchone()
    return dict(r) if r else {}


def cmd_export(scope: str = "rest") -> int:
    db = DB()
    try:
        r = rev.export(db, scope=scope, origin=rev.ORIGIN_MANUAL)
    except Exception as exc:
        return _out({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 2)
    if not r.get("rows"):
        return _out({"ok": False, "reason": "没有可送审的行", **r}, 3)
    return _out({"ok": True, **r,
                 "stats": db.review_stats()})


def cmd_pool_dump(per_file: int = 200) -> int:
    """把送审池切成小文件，一批一批读 —— 十万条也不会一次挤爆上下文。"""
    db = DB()
    rows = db.review_pool(scope="rest")
    if not rows:
        return _out({"ok": False, "reason": "池子是空的"}, 3)

    d = app_dir() / "review" / "pool"
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)

    per_file = max(20, int(per_file or 200))
    files: list[str] = []
    for i in range(0, len(rows), per_file):
        chunk = rows[i:i + per_file]
        p = d / f"part_{i // per_file + 1:03d}.jsonl"
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            for r in chunk:
                f.write(json.dumps({
                    "key": r.get("key", ""),
                    "uname": r.get("uname", ""),
                    "content": r.get("content", ""),
                    "hits": [h for h in str(r.get("hits") or "").split("|") if h.strip()],
                    "why": str(r.get("suspect_reason") or ""),
                }, ensure_ascii=False) + "\n")
        files.append(p.name)

    return _out({"ok": True, "rows": len(rows), "per_file": per_file,
                 "dir": str(d), "files": files})


def cmd_apply(path: str = "") -> int:
    """把改好的 JSONL 写回库。手动分片走 review/manual/，不给路径就用里面最新的 *_out.jsonl。"""
    db = DB()
    if path:
        p = Path(path)
        if not p.exists():
            return _out({"ok": False, "error": f"文件不存在：{p}"}, 2)
        last = _last_batch(db, rev.ORIGIN_MANUAL)
        batch = str(last.get("batch") or "")
        d = rev.origin_dir(origin=rev.ORIGIN_MANUAL)
        dst = d / (f"in_{batch}_out.jsonl" if batch else "in_cli_out.jsonl")
        try:
            shutil.copyfile(p, dst)
        except OSError as exc:
            return _out({"ok": False, "error": f"复制失败：{exc}"}, 2)
        col = (rev.collect(db, batch=batch, origin=rev.ORIGIN_MANUAL)
               if batch else rev.collect(db, origin=rev.ORIGIN_MANUAL))
    else:
        col = rev.collect(db, origin=rev.ORIGIN_MANUAL)

    if not col.get("rows"):
        return _out({"ok": False, "reason": "没解析到有效行", **{
            k: col.get(k) for k in ("batch", "path", "rows", "dropped")}}, 3)

    try:
        st = rev.apply(db, col)
    except Exception as exc:
        return _out({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 2)

    return _out({"ok": True, "batch": col.get("batch"), "rows": col.get("rows"),
                 "changed": col.get("changed"), "to_bad": col.get("to_bad"),
                 "to_ok": col.get("to_ok"), "dropped": col.get("dropped"),
                 "applied": st.get("applied"), "locked": st.get("locked"),
                 "missing": st.get("missing"), "stats": db.review_stats()})


def cmd_undo() -> int:
    db = DB()
    r = db.conn.execute(
        "SELECT batch FROM ai_batches WHERE state='applied'"
        " ORDER BY created_at DESC LIMIT 1").fetchone()
    if not r:
        return _out({"ok": False, "reason": "没有可撤销的批次"}, 3)
    n = db.undo_batch(str(r["batch"]))
    return _out({"ok": True, "batch": r["batch"], "undone": n,
                 "stats": db.review_stats()})


def cmd_query(sql: str) -> int:
    """只读查询。给对话式 Agent 看结论用，不许改库。"""
    q = (sql or "").strip()
    low = q.lower()
    if not low.startswith(("select", "with", "pragma", "explain")):
        return _out({"ok": False, "error": "只允许 SELECT / WITH / PRAGMA"}, 2)
    db = DB()
    try:
        cur = db.conn.execute(q)
        rows = [dict(r) for r in cur.fetchmany(2000)]
    except Exception as exc:
        return _out({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 2)
    return _out({"ok": True, "rows": rows, "n": len(rows)})


# ---------------- 入口 ----------------

_HELP = {
    "--review-stats": "四格统计 + 总数 + 最近批次",
    "--review-export": "手动分片：全量导出待复核（规则没命中的）到 review/manual/",
    "--review-export-soft": "手动分片：全量导出（含规则命中的，AI 推不翻）到 review/manual/",
    "--pool-dump [每文件条数]": "把送审池切成小文件，默认 200 条一个",
    "--review-apply [路径]": "把改好的 JSONL 写回 SQLite",
    "--review-undo": "撤销最近一批已采纳的 AI 判定",
    "--query \"SELECT ...\"": "只读 SQL，输出 JSON",
    "home [--set 目录 | --clear]": "看/换数据目录（换盘、换设备、挪过 exe 时用）",
    "daily": "只扫一遍（评论 + 弹幕）写库并出当天日报（旧行为，兼容保留）",
    "auto / --auto": "完整自动化：回采 → 自动删除 → 扫描/日报 → 分片或内置 AI",
    "auto-collect / --auto-collect": "回采 AI 回稿、采纳入库并按设置自动删除",
    "auto-status / --auto-status": "查看自动化上次结果、待处理批次与待处理数量",
    "auto-prompt / --auto-prompt": "输出豆包本地定时任务提示词与回采命令",
    "report [--date YYYY-MM-DD] [--period day|week|month] [--save]":
        "看某段统计：稿件数、新评论、新弹幕、人数（默认今天）",
}


def cmd_home(set_to: str = "", clear: bool = False) -> int:
    """数据目录：现在用哪个、为什么、这台机器上还有哪些。"""
    from . import store

    wrote = ""
    if set_to:
        try:
            wrote = str(store.write_pointer(set_to))
        except OSError as exc:
            return _out({"ok": False, "error": f"指针写不进去：{exc}"}, 2)
        store.reset_home_cache()
    cleared = False
    if clear:
        cleared = store.clear_pointer()
        store.reset_home_cache()

    info = store.describe_home()
    info.update({"ok": True, "pointer_set": wrote, "pointer_cleared": cleared})
    info["others"] = [c for c in info["candidates"]
                      if c["has_db"] and c["data"] != info["data"]]
    return _out(info)


def cmd_daily() -> int:
    """自动扫一遍并出当天日报（给计划任务用，输出 JSON）。"""
    from . import daily
    from .store import Config

    res = daily.scan_once(Config(), DB(), emit=lambda _e: None)
    code = 0 if (res.get("ok") or res.get("skipped")) else 2
    payload = dict(res)
    if payload.get("report"):
        payload["report"] = {k: v for k, v in payload["report"].items()
                             if k != "videos_hit"}
    payload["ok"] = bool(res.get("ok"))
    return _out(payload, code)


def _slim_report(payload: dict[str, Any]) -> None:
    if payload.get("report"):
        payload["report"] = {k: v for k, v in payload["report"].items()
                             if k != "videos_hit"}


def cmd_auto() -> int:
    """完整自动化周期：回采 → 删除 → 扫描/日报 → 分片/内置 AI → 删除。"""
    from . import automation
    from .store import Config

    res = automation.run_auto(Config(), DB(), emit=lambda _e: None)
    code = 0 if (res.get("ok") or res.get("skipped")) else 2
    payload = dict(res)
    _slim_report(payload)
    return _out(payload, code)


def cmd_auto_collect() -> int:
    """豆包定时任务写完 _out.jsonl 后：回采采纳并按设置自动删除。"""
    from . import automation
    from .store import Config

    res = automation.run_collect(Config(), DB(), emit=lambda _e: None,
                                 next_export=True)
    code = 0 if (res.get("ok") or res.get("skipped")) else 2
    return _out(dict(res), code)


def cmd_auto_status() -> int:
    """查看自动化当前状态：上次结果、待处理批次、待复核与待删数量。"""
    from . import automation
    from .store import Config

    db = DB()
    cfg = Config()
    counts = db.counts()
    batches = automation._pending_batches(db)
    cur = automation.active_batch(db)
    pool = db.review_pool(scope="rest")
    return _out({
        "ok": True, "db": str(db.path),
        "settings": automation.auto_settings(cfg),
        "dry_run": bool(cfg.get("delete.dry_run", True)),
        "last": automation.last_run(db),
        "active_batch": cur,
        "pending_batches": batches,
        "pending_pool": len(pool),
        "auto_order": "oldest_first",
        "pending_delete": counts.get("pending_delete", 0),
        "counts": counts,
        "review_dir": str(rev.review_dir()),
        "auto_review_dir": str(rev.origin_dir(origin=rev.ORIGIN_AUTO)),
        "manual_review_dir": str(rev.origin_dir(origin=rev.ORIGIN_MANUAL)),
        "collect_command": automation.collect_command(),
        "progress": automation.pipeline_status(db, cfg),
    })


def cmd_auto_prompt() -> int:
    """输出可直接粘贴到 AI 复核工具的提示词与回采命令。"""
    from . import automation
    from .store import Config

    cfg = Config()
    return _out({
        "ok": True, "title": automation.DOUBAO_TITLE,
        "tool": automation.ai_tool_name(cfg),
        "tool_key": automation.ai_tool_key(cfg),
        "status_file": automation.ai_status_file(cfg),
        "prompt_mode": automation.prompt_mode(cfg),
        "prompt": automation.doubao_prompt(cfg=cfg),
        "prompts": {
            "full": automation.doubao_prompt(cfg=cfg, mode="full"),
            "compact": automation.doubao_prompt(cfg=cfg, mode="compact"),
        },
        "collect_command": automation.collect_command(),
        "settings": automation.auto_settings(cfg),
    })


def cmd_report(day_text: str = "", save: bool = False,
               period: str = "day") -> int:
    """看某天/某周/某月的统计（今天默认），输出 JSON。"""
    from datetime import date as _date

    from . import report

    if period not in report.PERIODS:
        return _out({"ok": False,
                     "error": f"周期只能是 {'/'.join(report.PERIODS)}，收到：{period}"}, 2)
    day = _date.today()
    if day_text:
        try:
            day = _date.fromisoformat(day_text)
        except ValueError:
            return _out({"ok": False, "error": f"日期格式不对：{day_text}，要 YYYY-MM-DD"}, 2)
    if save:
        jp, mp, _r = report.save(DB(), day, period)
    else:
        jp = mp = None
    data = report.collect(DB(), day, period)
    data.update({"ok": True, "json": str(jp or ""), "md": str(mp or "")})
    return _out(data)


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if a.strip()]
    try:
        dataguide.ensure_guide()
    except Exception:
        pass
    if not args or args[0] in ("-h", "--help"):
        return _out({"ok": True, "usage": _HELP})

    cmd = args[0]
    rest = args[1:]
    try:
        if cmd == "--review-stats":
            return cmd_stats()
        if cmd == "--review-export":
            return cmd_export("rest")
        if cmd == "--review-export-soft":
            return cmd_export("all")
        if cmd == "--pool-dump":
            return cmd_pool_dump(int(rest[0]) if rest and rest[0].isdigit() else 200)
        if cmd == "--review-apply":
            return cmd_apply(rest[0] if rest else "")
        if cmd == "--review-undo":
            return cmd_undo()
        if cmd == "--query":
            return cmd_query(" ".join(rest))
        if cmd in ("home", "--home"):
            set_to, clear = "", False
            i = 0
            while i < len(rest):
                a = rest[i]
                if a in ("--set", "-s") and i + 1 < len(rest):
                    set_to = rest[i + 1]
                    i += 2
                    continue
                if a == "--clear":
                    clear = True
                i += 1
            return cmd_home(set_to, clear)
        if cmd in ("daily", "--daily"):
            return cmd_daily()
        if cmd in ("auto", "--auto"):
            return cmd_auto()
        if cmd in ("auto-collect", "--auto-collect"):
            return cmd_auto_collect()
        if cmd in ("auto-status", "--auto-status"):
            return cmd_auto_status()
        if cmd in ("auto-prompt", "--auto-prompt"):
            return cmd_auto_prompt()
        if cmd in ("report", "--report"):
            day_text, save, period = "", False, "day"
            i = 0
            while i < len(rest):
                a = rest[i]
                if a in ("--date", "-d") and i + 1 < len(rest):
                    day_text = rest[i + 1]
                    i += 2
                    continue
                if a in ("--period", "-p") and i + 1 < len(rest):
                    period = rest[i + 1]
                    i += 2
                    continue
                if a == "--save":
                    save = True
                i += 1
            return cmd_report(day_text, save, period)
    except Exception as exc:                       # noqa: BLE001
        return _out({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 2)

    return _out({"ok": False, "error": f"未知子命令：{cmd}", "usage": _HELP}, 2)
