"""AI 复核闭环：导出分片 → AI 改 → 回收 → 差异 → 采纳 / 撤销。

四条铁律（和数据层一致，别在这里松口子）：

1. 只送「规则没命中」的行。规则命中的判定，AI 无权推翻（人工改判可以）。
2. 回写只读 vc / vu 两列，正文、用户名、时间一律以库为准 —— AI 改不了证据。
3. AI 没返回的行 = 没处理，保持原判，不算通过。
4. 每条改动都写进 verdict_history，可以按批次整体撤销。

文件约定（都在 data/review/ 下，手动和自动分开）：

    auto/in_auto_日期_时间.jsonl        自动分片送出去的（按扫描先后、每片 N 条）
    auto/in_auto_日期_时间_out.jsonl    AI 改完的
    manual/in_manual_日期_时间.jsonl    数据页/CLI 手动分片（把筛选出的未处理行全导出）
    manual/in_manual_日期_时间_out.jsonl
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from . import db as dbmod

V_OK = dbmod.V_NORMAL
V_BAD = dbmod.V_BAD
DIRNAME = "review"

SYSTEM_PROMPT = (
    "你是平台 UP 主的评论区审核助手。逐条判断是否违规，分两个维度，互不影响：\n"
    "vc：正文维度 —— 是否广告引流、留联系方式、辱骂攻击他人、违法、色情、诈骗、"
    "刷屏或无意义堆砌。\n"
    "vu：用户名维度 —— 用户名本身是否是广告号特征，比如带「加V」「微信」「QQ」、"
    "手机号、网址、二维码引导、纯数字串。\n"
    "边界：正常的吐槽、批评 UP 主、玩梗、情绪化感叹、口语里的脏字但不是骂人，"
    "都算正常。宁可放过，不可误删 —— 误删一条真评论比放过一条广告更糟。\n"
    "输出必须是 JSON：{\"items\":[{\"key\":原样返回,\"vc\":\"正常|不正常\","
    "\"vu\":\"正常|不正常\",\"reason\":\"不超过20字\"}]}\n"
    "条数必须和输入完全一致，key 必须原样返回，不要合并、不要遗漏、不要解释。"
)

_OK_WORDS = {"正常", "normal", "ok", "clean", "pass", "通过", "无问题", "false", "0", "否"}
_BAD_WORDS = {"不正常", "违规", "bad", "violation", "violate", "true", "1", "是",
              "有问题", "广告", "abnormal"}


def review_dir(base: Path | None = None) -> Path:
    """复核文件总目录，默认 data/review/（状态标记文件也在这里）。"""
    d = (Path(base) if base else _data_dir()) / DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


ORIGIN_AUTO = "auto"
ORIGIN_MANUAL = "manual"


def origin_name(origin: str | None) -> str:
    """手动/自动两种分片流，只认这两个值。"""
    return ORIGIN_AUTO if str(origin or "").strip().lower() == ORIGIN_AUTO else ORIGIN_MANUAL


def origin_dir(base: Path | None = None, origin: str = ORIGIN_MANUAL) -> Path:
    """手动和自动分片各用各的子目录，互不覆盖、互不阻塞。"""
    d = review_dir(base) / origin_name(origin)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _data_dir() -> Path:
    try:
        from .store import app_dir
        return app_dir()
    except Exception:                       # pragma: no cover - 兜底
        return Path.cwd() / "data"


def new_batch_id(stamp: str | None = None) -> str:
    return stamp or time.strftime("%Y%m%d_%H%M%S")


def _unique_batch_id(d: Path, prefix: str = ORIGIN_MANUAL) -> str:
    """同一秒内连续导出时也不能撞名：撞了会覆盖上一批输入文件。

    批次号带 manual_ / auto_ 前缀，在数据页、状态和日志里一眼能分清来源。
    """
    base = f"{prefix}_{new_batch_id()}"
    if not (d / f"in_{base}.jsonl").exists():
        return base
    for i in range(1, 1000):
        cand = f"{base}_{i:02d}"
        if not (d / f"in_{cand}.jsonl").exists():
            return cand
    return f"{base}_{int(time.time() * 1000) % 1000000}"


def normalize(value: Any) -> str:
    """把各种写法收敛成「正常 / 不正常 / 空」。"""
    s = str(value or "").strip().lower()
    if not s:
        return ""
    if s in _OK_WORDS:
        return V_OK
    if s in _BAD_WORDS:
        return V_BAD
    return ""


def export(db: dbmod.DB, scope: str = "rest", soft_limit: int = 0,
           base: Path | None = None,
           include_suspect: bool | None = None,
           since: int = 0, until: int = 0,
           kinds: Sequence[str] = (), label: str = "",
           order: str = "newest", origin: str = ORIGIN_MANUAL) -> dict[str, Any]:
    """把要送审的行写成 JSONL，返回 {batch, path, rows, soft, none, origin}。

    手动分片（默认 origin=manual）：soft_limit 默认 0 = 把当前筛选范围内
    所有还没被 AI/人工改过的行一次全导出，写到 review/manual/。
    自动分片（origin=auto）：由 automation.auto_export 调用，每片条数受设置限制、
    按扫描先后从旧到新，写到 review/auto/。
    取数规则全在 db.review_pool() 里，就两挡：
    rest = 只送规则没命中的；all = 全部送（规则命中的也送，但写库时锁着）。
    since / until / kinds 是数据页上选的那段范围 —— 选了什么就只导什么。
    """
    o = origin_name(origin)
    rows = db.review_pool(scope=scope, soft_limit=soft_limit,
                          include_suspect=include_suspect,
                          since=since, until=until, kinds=kinds,
                          order=order)
    soft = sum(1 for r in rows if str(r.get("hits") or ""))
    none = len(rows) - soft
    scope_txt = f"规则命中 {soft} + 无命中 {none}"
    if label:
        scope_txt = f"{label} · {scope_txt}"
    d = origin_dir(base, o)
    batch = _unique_batch_id(d, o)
    p = d / f"in_{batch}.jsonl"
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            hits = [h for h in str(r.get("hits") or "").split("|") if h.strip()]
            key = str(r.get("key") or "")
            rpid = key.rsplit(":", 1)[-1] if ":" in key else ""
            f.write(json.dumps({
                "rpid": rpid,
                "key": key,
                "uname": r.get("uname", ""),
                "content": r.get("content", ""),
                "hits": hits,
                "why": str(r.get("suspect_reason") or ""),
                "vc": "?",
                "vu": "?",
            }, ensure_ascii=False) + "\n")
    if rows:
        db.add_batch(batch, scope_txt, len(rows), str(d), origin=o)
    return {"batch": batch, "path": str(p), "rows": len(rows),
            "soft": soft, "none": none, "origin": o}


def _iter_objects(text: str) -> Iterable[dict[str, Any]]:
    """吃 JSONL，也吃整包 {"items":[...]} 或纯数组 —— AI 三种写法都见过。"""
    text = text.strip()
    if not text:
        return
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            for it in data["items"]:
                if isinstance(it, dict):
                    yield it
            return
        if isinstance(data, list):
            for it in data:
                if isinstance(it, dict):
                    yield it
            return
        if isinstance(data, dict):
            yield data
            return
    for line in text.splitlines():
        line = line.strip().rstrip(",")
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def parse(text: str, valid_keys: set[str] | None = None) -> tuple[list[dict], int]:
    """解析 AI 回稿，返回 (items, 丢弃条数)。

    items 每项形如 {"key":..., "vc":..., "vu":..., "reason":...}，
    vc / vu 已经收敛成「正常 / 不正常」，两个都空的条目会被丢掉。
    """
    items: list[dict[str, Any]] = []
    dropped = 0
    seen: set[str] = set()
    for obj in _iter_objects(text):
        key = str(obj.get("key") or obj.get("id") or "").strip()
        if not key:
            dropped += 1
            continue
        if valid_keys is not None and key not in valid_keys:
            dropped += 1
            continue
        if key in seen:
            continue
        seen.add(key)

        vc = normalize(obj.get("vc") or obj.get("verdict_content")
                       or obj.get("content_verdict"))
        vu = normalize(obj.get("vu") or obj.get("verdict_uname")
                       or obj.get("uname_verdict"))
        if not vc and not vu:
            one = normalize(obj.get("verdict") or obj.get("is_violation"))
            if one:
                vc = vu = one
        if not vc and not vu:
            dropped += 1
            continue
        items.append({
            "key": key,
            "vc": vc,
            "vu": vu,
            "reason": str(obj.get("reason") or obj.get("why") or "")[:60],
        })
    return items, dropped


def _search_dirs(base: Path | None, origin: str | None = None,
                 extra: str = "") -> list[Path]:
    """参与查找的目录：指定 origin 只看对应子目录，否则手动+自动+旧根目录。"""
    root = review_dir(base)
    dirs: list[Path] = []
    if extra:
        dirs.append(Path(extra))
    if origin:
        dirs.append(root / origin_name(origin))
    else:
        dirs.extend([root / ORIGIN_MANUAL, root / ORIGIN_AUTO, root])
    # 去重但保持顺序
    out: list[Path] = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def find_out_files(base: Path | None = None,
                   origin: str | None = None) -> list[tuple[str, Path]]:
    """找 *_out.jsonl，按时间倒序，返回 [(batch, path)]。

    origin 给了就只找手动或自动子目录；不给就两边和旧根目录都找。
    """
    out: list[tuple[str, Path]] = []
    for d in _search_dirs(base, origin):
        if not d.exists():
            continue
        for p in d.glob("in_*_out.jsonl"):
            batch = p.name[len("in_"):-len("_out.jsonl")]
            out.append((batch, p))
    out.sort(key=lambda x: x[1].stat().st_mtime, reverse=True)
    return out


def collect(db: dbmod.DB, batch: str = "",
            base: Path | None = None, origin: str | None = None) -> dict[str, Any]:
    """读回 AI 的产出，算出「会改哪些」，先不落库。

    返回 {batch, path, rows, changed, to_bad, to_ok, dropped, items}
    """
    if batch:
        extra = ""
        try:
            row = db.conn.execute(
                "SELECT dir FROM ai_batches WHERE batch=?", (batch,)).fetchone()
            if row is not None and row["dir"]:
                extra = str(row["dir"])
        except Exception:
            extra = ""
        dirs = _search_dirs(base, origin, extra)
        p = dirs[0] / f"in_{batch}_out.jsonl"
        for d in dirs:
            cand = d / f"in_{batch}_out.jsonl"
            if cand.exists():
                p = cand
                break
        cand = [(batch, p)]
    else:
        cand = find_out_files(base, origin)
    if not cand:
        return {"batch": "", "path": "", "rows": 0, "changed": 0,
                "to_bad": 0, "to_ok": 0, "dropped": 0, "items": []}

    batch, p = cand[0]
    if not p.exists():
        return {"batch": batch, "path": str(p), "rows": 0, "changed": 0,
                "to_bad": 0, "to_ok": 0, "dropped": 0, "items": []}

    # 只认这一批真的送出去过的 key，防止 AI 自己编 key
    sent: set[str] = set()
    src = p.with_name(f"in_{batch}.jsonl")
    if not src.exists():
        for d in _search_dirs(base, origin):
            q = d / f"in_{batch}.jsonl"
            if q.exists():
                src = q
                break
    if src.exists():
        with open(src, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    sent.add(str(json.loads(line).get("key") or ""))
                except ValueError:
                    continue
    items, dropped = parse(p.read_text(encoding="utf-8"),
                           sent or None)

    cur = {}
    if items:
        keys = [it["key"] for it in items]
        for i in range(0, len(keys), 400):
            chunk = keys[i:i + 400]
            q = ("SELECT key, verdict, verdict_content, verdict_uname FROM results"
                 " WHERE key IN (%s)" % ",".join("?" * len(chunk)))
            for r in db.conn.execute(q, tuple(chunk)).fetchall():
                cur[str(r["key"])] = dict(r)

    to_bad = to_ok = changed = 0
    for it in items:
        old = cur.get(it["key"])
        it["old"] = str(old["verdict"]) if old else ""
        merged = V_BAD if (it["vc"] == V_BAD or it["vu"] == V_BAD) else V_OK
        it["new"] = merged
        if not old:
            it["skip"] = "库里没有这条"
            continue
        if merged == it["old"] and it["vc"] == str(old.get("verdict_content") or "") \
                and it["vu"] == str(old.get("verdict_uname") or ""):
            # 判定和细项都没动 —— 不写 history，免得撤销时把没改的也翻一遍
            it["skip"] = "无变化"
            continue
        changed += 1
        if merged == V_BAD:
            to_bad += 1
        else:
            to_ok += 1

    return {"batch": batch, "path": str(p), "rows": len(items), "changed": changed,
            "to_bad": to_bad, "to_ok": to_ok, "dropped": dropped, "items": items}


def apply(db: dbmod.DB, result: dict[str, Any]) -> dict[str, int]:
    """把 collect() 的结果写回库。规则命中的会被数据层挡下来（locked）。"""
    batch = str(result.get("batch") or "")
    items = [it for it in result.get("items") or [] if not it.get("skip")]
    stats = db.update_verdicts(items, source="ai", batch=batch)
    if batch:
        db.finish_batch(batch, int(result.get("rows") or 0),
                        int(stats.get("applied") or 0), state="applied")
    return stats


def ai_judge(db: dbmod.DB, client: Any, scope: str = "rest",
             soft_limit: int = 0, batch: str = "", include_suspect: bool | None = None,
             on_progress: Callable[[int, int], None] | None = None,
             base: Path | None = None, since: int = 0, until: int = 0,
             kinds: Sequence[str] = (), label: str = "",
             order: str = "newest", origin: str = ORIGIN_MANUAL) -> dict[str, Any]:
    """直接调 AI 判一遍并落库（不用人手搬文件）。

    用户名和正文一起送 —— 用户名本身就是一类违规证据。
    取数同样走 db.review_pool()：默认只送规则没命中的，scope=all 时全送；
    since / until / kinds 与生成分片用同一段范围。
    origin=manual 写手动目录（数据页按钮），origin=auto 写自动目录（自动化）。
    """
    o = origin_name(origin)
    rows = db.review_pool(scope=scope, soft_limit=soft_limit,
                          include_suspect=include_suspect,
                          since=since, until=until, kinds=kinds,
                          order=order)
    d = origin_dir(base, o)
    batch = batch or _unique_batch_id(d, o)
    if not rows:
        return {"batch": batch, "rows": 0, "applied": 0, "locked": 0, "failed": 0,
                "origin": o}

    src = d / f"in_{batch}.jsonl"
    with open(src, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps({
                "key": r.get("key", ""), "uname": r.get("uname", ""),
                "content": r.get("content", ""),
                "hits": [h for h in str(r.get("hits") or "").split("|") if h.strip()],
                "why": str(r.get("suspect_reason") or ""),
            }, ensure_ascii=False) + "\n")
    _soft = sum(1 for r in rows if str(r.get("hits") or ""))
    _scope_txt = f"AI 复核：规则命中 {_soft} + 无命中 {len(rows) - _soft}"
    if label:
        _scope_txt = f"AI 复核：{label} · 规则命中 {_soft} + 无命中 {len(rows) - _soft}"
    db.add_batch(batch, _scope_txt, len(rows), str(d), origin=o)

    size = max(1, min(int(getattr(client, "batch_size", 30) or 30), 50))
    applied = locked = failed = 0
    out: list[dict[str, Any]] = []
    touched: list[str] = []
    total = len(rows)
    for off in range(0, total, size):
        chunk = rows[off:off + size]
        payload = [{"key": r["key"], "uname": r.get("uname", ""),
                    "content": (r.get("content") or "")[:500]} for r in chunk]
        try:
            raw = client._chat([
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps({"items": payload},
                                                       ensure_ascii=False)},
            ])
            got, _drop = parse(raw, {c["key"] for c in chunk})
        except Exception:
            got = []
            failed += len(chunk)
        if got:
            stats = db.update_verdicts(got, source="ai", batch=batch)
            applied += int(stats.get("applied") or 0)
            locked += int(stats.get("locked") or 0)
            out.extend(got)
            touched.extend(str(it.get("key") or "") for it in got)
        if on_progress:
            try:
                on_progress(min(off + size, total), total)
            except Exception:
                pass

    dst = d / f"in_{batch}_out.jsonl"
    with open(dst, "w", encoding="utf-8", newline="\n") as f:
        for it in out:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    db.finish_batch(batch, len(out), applied,
                    state="applied" if applied else "imported")
    return {"batch": batch, "rows": total, "applied": applied,
            "locked": locked, "failed": failed, "path": str(dst),
            "keys": touched, "origin": o}
