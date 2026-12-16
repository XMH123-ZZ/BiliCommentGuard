"""SQLite 存储层：结果、进度、事件、判定历史、AI 批次。

为什么用 SQLite 而不是 json/csv：
- 三十万行结果要在库里聚合（判定分布、按天趋势、规则命中排行），
  CSV 每次都要全量读进内存再算，慢且随时可能被写到一半。
- 结果去重靠 UNIQUE 键，不再依赖内存里的 set（重启就丢）。
- 任务/进度的更新是高频小事务，逐行 UPDATE 是 SQLite 的主场。

两条铁律（改这个文件前先读）：
1. 扫描写库只更新「内容列」，绝不覆盖判定列。
   判定只由两处来源：规则首判（插入时）、AI 回写（update_verdicts）。
   否则日档每天重扫头部，AI 昨天改过的判定今天就没了。
2. 连接是每线程一个。sqlite3 的 Connection 不能跨线程共享，
   GUI 线程和扫描线程各用各的，靠 WAL 并行读写。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import store
from . import suspect as suspect_mod

SCHEMA_VERSION = 3
DB_NAME = "bcg.db"

# 判定只有两个值（用户明确要求），空串表示还没判
V_NORMAL = "正常"
V_BAD = "不正常"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

-- 结果：评论和弹幕同一张表，用 kind 区分
CREATE TABLE IF NOT EXISTS results (
    key             TEXT PRIMARY KEY,      -- comment: bvid:rpid   danmaku: cid:dmid
    kind            TEXT NOT NULL,         -- comment / danmaku
    bvid            TEXT NOT NULL DEFAULT '',
    oid             INTEGER NOT NULL DEFAULT 0,
    rpid            INTEGER NOT NULL DEFAULT 0,
    cid             INTEGER NOT NULL DEFAULT 0,
    dmid            INTEGER NOT NULL DEFAULT 0,
    uid             INTEGER NOT NULL DEFAULT 0,
    uname           TEXT NOT NULL DEFAULT '',
    content         TEXT NOT NULL DEFAULT '',
    ctime           INTEGER NOT NULL DEFAULT 0,
    likes           INTEGER NOT NULL DEFAULT 0,
    progress        INTEGER NOT NULL DEFAULT 0,
    is_top          INTEGER NOT NULL DEFAULT 0,
    is_protected    INTEGER NOT NULL DEFAULT 0,
    is_sub          INTEGER NOT NULL DEFAULT 0,
    floor_no        INTEGER NOT NULL DEFAULT 0,
    reply_to        TEXT NOT NULL DEFAULT '',
    hits            TEXT NOT NULL DEFAULT '',      -- 命中规则，| 分隔
    matched         INTEGER NOT NULL DEFAULT 0,
    suspect         INTEGER NOT NULL DEFAULT 0,    -- 无命中但可疑（送 AI 提级用）
    suspect_reason  TEXT NOT NULL DEFAULT '',      -- 可疑理由，中文标签
    verdict         TEXT NOT NULL DEFAULT '',      -- 正常 / 不正常 / ''
    verdict_content TEXT NOT NULL DEFAULT '',      -- 正文判定
    verdict_uname   TEXT NOT NULL DEFAULT '',      -- 用户名判定
    verdict_source  TEXT NOT NULL DEFAULT 'rule',  -- rule / ai / manual / csv
    uname_flag      INTEGER NOT NULL DEFAULT 0,    -- 1 = 这个号被判广告号，同 UID 全级联
    ai_reason       TEXT NOT NULL DEFAULT '',
    skip_reason     TEXT NOT NULL DEFAULT '',
    action          TEXT NOT NULL DEFAULT '',
    result          TEXT NOT NULL DEFAULT '',
    -- 媒体列要和工作台一个口径：工作台读接口给的 pictures / emots 列表，
    -- 库里不存列表就只剩「数正文里的 http 和 [」这种瞎猜，数字对不上。
    pictures_n      INTEGER NOT NULL DEFAULT 0,   -- 评论配图张数
    emots_n         INTEGER NOT NULL DEFAULT 0,   -- 表情个数
    -- 软删：1 = 从列表里隐藏，库内记录仍然留档（判定历史、命中记录都不丢）
    deleted         INTEGER NOT NULL DEFAULT 0,
    account         TEXT NOT NULL DEFAULT '',
    account_mid     INTEGER NOT NULL DEFAULT 0,
    video_title     TEXT NOT NULL DEFAULT '',
    video_pub       INTEGER NOT NULL DEFAULT 0,
    video_dm        INTEGER NOT NULL DEFAULT 0,
    video_reply     INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_results_verdict ON results(verdict);
CREATE INDEX IF NOT EXISTS idx_results_ctime   ON results(ctime);
CREATE INDEX IF NOT EXISTS idx_results_mid     ON results(account_mid);
CREATE INDEX IF NOT EXISTS idx_results_bvid    ON results(bvid);
CREATE INDEX IF NOT EXISTS idx_results_kind    ON results(kind);

-- 稿件：做「稿件排行」和「哪些稿件弹幕为 0」用
CREATE TABLE IF NOT EXISTS videos (
    bvid        TEXT PRIMARY KEY,
    mid         INTEGER NOT NULL DEFAULT 0,
    title       TEXT NOT NULL DEFAULT '',
    comment_cnt INTEGER NOT NULL DEFAULT 0,
    danmaku_cnt INTEGER NOT NULL DEFAULT 0,
    play        INTEGER NOT NULL DEFAULT 0,
    pub         INTEGER NOT NULL DEFAULT 0,
    duration    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT ''
);

-- 扫描进度：从 checkpoint.json 迁过来，key 原样保留
CREATE TABLE IF NOT EXISTS cursors (
    key     TEXT PRIMARY KEY,        -- BV / __DM__<cid> / __DM_RECENT__ / __UP_AGGREGATE__
    ctime   INTEGER NOT NULL DEFAULT 0,
    pn      INTEGER NOT NULL DEFAULT 0,   -- 0 = 没有页码概念（老断点）
    done    INTEGER NOT NULL DEFAULT 1,   -- 1 = 这一遍读完了
    title   TEXT NOT NULL DEFAULT '',
    origin  INTEGER NOT NULL DEFAULT 0,   -- 页码绑定的区间下界：区间一变，旧页码作废
    ps      INTEGER NOT NULL DEFAULT 0,   -- 页码绑定的每页条数：ps 一变，旧页码也作废
    updated TEXT NOT NULL DEFAULT ''
);

-- 动作流水：删除/扫描/被拒，做「每天删了多少、失败多少」用
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL DEFAULT '',
    kind    TEXT NOT NULL DEFAULT '',   -- scan / delete / risk / login
    bvid    TEXT NOT NULL DEFAULT '',
    ref     TEXT NOT NULL DEFAULT '',   -- rpid / dmid / cid
    action  TEXT NOT NULL DEFAULT '',
    ok      INTEGER NOT NULL DEFAULT 0,
    ms      INTEGER NOT NULL DEFAULT 0,
    note    TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_events_ts   ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);

-- 判定变迁：撤销、追溯「为什么这条被删」用
CREATE TABLE IF NOT EXISTS verdict_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL,
    ts          TEXT NOT NULL DEFAULT '',
    old_verdict TEXT NOT NULL DEFAULT '',
    new_verdict TEXT NOT NULL DEFAULT '',
    old_content TEXT NOT NULL DEFAULT '',
    new_content TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    batch       TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_vh_key ON verdict_history(key);

-- AI 复核分片：防重复送、记录回收情况
CREATE TABLE IF NOT EXISTS ai_batches (
    batch       TEXT PRIMARY KEY,       -- 20261211_001
    created_at  TEXT NOT NULL DEFAULT '',
    scope       TEXT NOT NULL DEFAULT '',   -- 范围描述（人看的）
    rows_sent   INTEGER NOT NULL DEFAULT 0,
    rows_back   INTEGER NOT NULL DEFAULT 0,
    rows_applied INTEGER NOT NULL DEFAULT 0,
    state       TEXT NOT NULL DEFAULT 'pending',  -- pending/exported/imported/applied/rejected
    dir         TEXT NOT NULL DEFAULT '',
    rejected_at TEXT NOT NULL DEFAULT '',
    origin      TEXT NOT NULL DEFAULT 'auto'      -- auto/手动 manual 分片流
);
"""


def db_path() -> Path:
    return store.db_dir() / DB_NAME


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def result_key(kind: str, bvid: str, rpid: int, cid: int = 0, dmid: int = 0) -> str:
    """结果的唯一键。评论按 bvid:rpid，弹幕按 cid:dmid（弹幕没有 rpid）。"""
    if kind == "danmaku":
        return f"danmaku:{int(cid)}:{int(dmid)}"
    return f"comment:{bvid}:{int(rpid)}"


class DB:
    """一个进程内多处共用一个 DB 实例，内部按线程分连接。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else db_path()
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._init_schema()

    # ---------------- 连接 ----------------

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            if str(self.path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(str(self.path), timeout=15,
                                check_same_thread=False)
            c.row_factory = sqlite3.Row
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.DatabaseError:
                pass
            c.execute("PRAGMA busy_timeout=15000")
            self._local.conn = c
        return c

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
            self._local.conn = None

    def relocate(self, path: Path | str) -> None:
        """数据库被移动到新位置后，把共享实例指过去并重新打开连接。"""
        self.close()
        self.path = Path(path)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._write_lock:
            self.conn.executescript(_SCHEMA)
            self._migrate_suspect()
            self._migrate_uname_flag()
            self._migrate_deleted()
            self._migrate_media_counts()
            self._migrate_hits_prefix()
            self._migrate_cursor_origin()
            self._migrate_batch_origin()
            row = self.conn.execute(
                "SELECT v FROM meta WHERE k='schema_version'").fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO meta(k,v) VALUES('schema_version',?)",
                    (str(SCHEMA_VERSION),))
            else:
                self.conn.execute(
                    "UPDATE meta SET v=? WHERE k='schema_version'",
                    (str(SCHEMA_VERSION),))
            self.conn.commit()

    def _migrate_suspect(self) -> None:
        """老库补 suspect 两列，并把无命中的存量行重新判一遍可疑。

        v1 的库没有这两列，直接 SELECT 会炸；补完只回填 hits='' 的行，
        有规则命中的本来就不靠可疑度送审。
        """
        cols = {r["name"] for r in
                self.conn.execute("PRAGMA table_info(results)").fetchall()}
        if "suspect" not in cols:
            self.conn.execute(
                "ALTER TABLE results ADD COLUMN suspect INTEGER NOT NULL DEFAULT 0")
            self.conn.execute(
                "ALTER TABLE results ADD COLUMN suspect_reason TEXT NOT NULL DEFAULT ''")
            rows = self.conn.execute(
                "SELECT key, content, uname FROM results WHERE hits=''").fetchall()
            upd = []
            for r in rows:
                reason = suspect_mod.scan(r["content"] or "", r["uname"] or "")
                if reason:
                    upd.append((1, reason, r["key"]))
            if upd:
                self.conn.executemany(
                    "UPDATE results SET suspect=1, suspect_reason=? WHERE key=?", 
                    [(u[1], u[2]) for u in upd])
            self.conn.commit()

    def _migrate_deleted(self) -> None:
        """老库补 deleted 列。

        「删平台」和「从库里移除」是两件事：前者只标记 result='ok'，行永远留着；
        后者以前是物理 DELETE，判定历史一起没了。现在改成软删 —— 列表里看不见，
        库里还在，随时能恢复。
        """
        cols = {r["name"] for r in
                self.conn.execute("PRAGMA table_info(results)").fetchall()}
        if "deleted" not in cols:
            self.conn.execute(
                "ALTER TABLE results ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")
            self.conn.commit()

    def _migrate_media_counts(self) -> None:
        """老库补 pictures_n / emots_n 两列。

        工作台「媒体」列读的是接口给的配图/表情列表；库里原来只把标记拼进正文，
        数量一多就被截断（表情最多拼 6 个、配图最多拼 3 张），数据页只能去数正文里的
        http 和 [，跟工作台对不上。补上精确计数后两边同源。
        老行补 0 = 「当时没记」，不猜。
        """
        cols = {r["name"] for r in
                self.conn.execute("PRAGMA table_info(results)").fetchall()}
        for name in ("pictures_n", "emots_n"):
            if name not in cols:
                self.conn.execute(
                    f"ALTER TABLE results ADD COLUMN {name} "
                    "INTEGER NOT NULL DEFAULT 0")
        self.conn.commit()

    def _migrate_cursor_origin(self) -> None:
        """老库给 cursors 补 origin / ps 两列。

        origin：页码书签绑定的区间下界，换日期范围后再用旧页码会错位。
        ps    ：页码书签绑定的每页条数，改「每页评论数」后再用旧页码同样错位。
        补 0 = 「没绑定」，老断点按水位语义走，宽松放行。
        """
        cols = {r["name"] for r in
                self.conn.execute("PRAGMA table_info(cursors)").fetchall()}
        if "origin" not in cols:
            self.conn.execute(
                "ALTER TABLE cursors ADD COLUMN origin INTEGER NOT NULL DEFAULT 0")
        if "ps" not in cols:
            self.conn.execute(
                "ALTER TABLE cursors ADD COLUMN ps INTEGER NOT NULL DEFAULT 0")
        self.conn.commit()

    def _migrate_batch_origin(self) -> None:
        """老库给 ai_batches 补 origin 列，默认按自动批次算（旧版本只有自动分片）。"""
        cols = {r["name"] for r in
                self.conn.execute("PRAGMA table_info(ai_batches)").fetchall()}
        if "origin" not in cols:
            self.conn.execute(
                "ALTER TABLE ai_batches ADD COLUMN origin TEXT NOT NULL DEFAULT 'auto'")
            self.conn.commit()

    def _migrate_hits_prefix(self) -> None:
        """把老库里「硬:/软:」前缀剥掉，只留规则名。

        规则不再分软硬：命中就是命中。前缀是旧版本按 tier 补进去的，
        留着会让「命中规则」列显示成「硬:暗号单字」，也会让保护判断对不上。
        「AI:」前缀是另一回事，保留。
        """
        rows = self.conn.execute(
            "SELECT key, hits FROM results WHERE hits<>''"
            " AND (hits LIKE '硬:%' OR hits LIKE '软:%'"
            " OR hits LIKE '%|硬:%' OR hits LIKE '%|软:%')").fetchall()
        for r in rows:
            parts = [p for p in str(r["hits"]).split("|") if p]
            new = []
            for p in parts:
                if p.startswith(("硬:", "软:")):
                    p = p[2:]
                new.append(p)
            self.conn.execute("UPDATE results SET hits=? WHERE key=?",
                              ("|".join(new), r["key"]))
        self.conn.commit()

    def _migrate_uname_flag(self) -> None:
        """v3 补 uname_flag。已经判过「用户名违规」的，按 UID 级联补标记。"""
        cols = {r["name"] for r in
                self.conn.execute("PRAGMA table_info(results)").fetchall()}
        if "uname_flag" in cols:
            return
        self.conn.execute(
            "ALTER TABLE results ADD COLUMN uname_flag INTEGER NOT NULL DEFAULT 0")
        uids = [r[0] for r in self.conn.execute(
            "SELECT DISTINCT uid FROM results WHERE verdict_uname=? AND uid>0",
            (V_BAD,)).fetchall()]
        now = _now()
        for uid in uids:
            self.conn.execute(
                "UPDATE results SET uname_flag=1,"
                " verdict=CASE WHEN verdict=? THEN verdict ELSE ? END,"
                " ai_reason=CASE WHEN ai_reason='' THEN ? ELSE ai_reason END,"
                " updated_at=? WHERE uid=? AND hits=''",
                (V_BAD, V_BAD, "级联：同 UID 用户名违规", now, int(uid)))
        self.conn.commit()

    # ---------------- 写：结果 ----------------

    _UPSERT = """
    INSERT INTO results (
        key, kind, bvid, oid, rpid, cid, dmid, uid, uname, content, ctime,
        likes, progress, is_top, is_protected, is_sub, floor_no, reply_to,
        hits, matched, suspect, suspect_reason,
        verdict, verdict_content, verdict_uname, verdict_source, uname_flag,
        ai_reason, skip_reason, action, result, account, account_mid,
        pictures_n, emots_n,
        video_title, video_pub, video_dm, video_reply, created_at, updated_at
    ) VALUES (
        :key, :kind, :bvid, :oid, :rpid, :cid, :dmid, :uid, :uname, :content, :ctime,
        :likes, :progress, :is_top, :is_protected, :is_sub, :floor_no, :reply_to,
        :hits, :matched, :suspect, :suspect_reason,
        :verdict, :verdict_content, :verdict_uname, :verdict_source, 0,
        :ai_reason, :skip_reason, :action, :result, :account, :account_mid,
        :pictures_n, :emots_n,
        :video_title, :video_pub, :video_dm, :video_reply, :created_at, :updated_at
    )
    ON CONFLICT(key) DO UPDATE SET
        -- 只更新内容列；判定列一律不动（见文件头铁律 1）
        content     = excluded.content,
        ctime       = excluded.ctime,
        likes       = excluded.likes,
        progress    = excluded.progress,
        is_top      = excluded.is_top,
        is_protected= excluded.is_protected,
        is_sub      = excluded.is_sub,
        floor_no    = excluded.floor_no,
        reply_to    = excluded.reply_to,
        hits        = excluded.hits,
        matched     = excluded.matched,
        suspect     = excluded.suspect,
        suspect_reason = excluded.suspect_reason,
        skip_reason = excluded.skip_reason,
        pictures_n  = excluded.pictures_n,
        emots_n     = excluded.emots_n,
        -- 删除留档是铁律：库里已经是 result='ok'（平台上删掉了）的行，
        -- 重扫再碰到也绝不能被空值覆盖回去，否则「已删」会凭空消失。
        action      = CASE WHEN results.result='ok' THEN results.action ELSE excluded.action END,
        result      = CASE WHEN results.result='ok' THEN results.result ELSE excluded.result END,
        video_title = CASE WHEN excluded.video_title <> '' THEN excluded.video_title ELSE results.video_title END,
        video_pub   = CASE WHEN excluded.video_pub <> 0 THEN excluded.video_pub ELSE results.video_pub END,
        video_dm    = CASE WHEN excluded.video_dm <> 0 THEN excluded.video_dm ELSE results.video_dm END,
        video_reply = CASE WHEN excluded.video_reply <> 0 THEN excluded.video_reply ELSE results.video_reply END,
        updated_at  = excluded.updated_at
    """

    def _row_dict(self, row: Any, account_mid: int = 0) -> dict[str, Any]:
        # 命中规则只存规则名 —— 规则不分软硬，没有前缀。
        hits = [str(h) for h in (getattr(row, "hits", None) or [])]
        emots = getattr(row, "emots", None) or {}
        pics = getattr(row, "pictures", None) or []
        kind = getattr(row, "kind", "comment") or "comment"
        bvid = str(getattr(row, "bvid", "") or "")
        rpid = int(getattr(row, "rpid", 0) or 0)
        cid = int(getattr(row, "cid", 0) or 0)
        dmid = int(getattr(row, "dmid", 0) or 0)
        verdict = str(getattr(row, "verdict", "") or "")
        # 正文里带上表情/配图的标记，导出去看不出差别会让人以为丢图
        content = str(getattr(row, "content", "") or "")
        if emots:
            content += "  " + " ".join(f"[{k}]" for k in list(emots)[:6])
        if pics:
            content += "  " + " ".join(pics[:3])
        now = _now()
        _hits_txt = "|".join(str(h) for h in hits)
        _suspect_reason = ""
        _suspect_flag = 0
        if not _hits_txt:  # 有规则命中的不需要再标可疑
            _suspect_reason = suspect_mod.scan(content, str(getattr(row, "uname", "") or ""))
            _suspect_flag = 1 if _suspect_reason else 0
        return {
            "key": result_key(kind, bvid, rpid, cid, dmid),
            "kind": kind,
            "bvid": bvid,
            "oid": int(getattr(row, "oid", 0) or 0),
            "rpid": rpid,
            "cid": cid,
            "dmid": dmid,
            "uid": int(getattr(row, "uid", 0) or 0),
            "uname": str(getattr(row, "uname", "") or ""),
            "content": content,
            "ctime": int(getattr(row, "ctime", 0) or 0),
            "likes": int(getattr(row, "likes", 0) or 0),
            "progress": int(getattr(row, "progress", 0) or 0),
            "is_top": 1 if getattr(row, "is_top", False) else 0,
            "is_protected": 1 if getattr(row, "is_protected", False) else 0,
            "is_sub": 1 if getattr(row, "is_sub", False) else 0,
            "floor_no": int(getattr(row, "floor", 0) or 0),
            "reply_to": str(getattr(row, "reply_to", "") or ""),
            "hits": "|".join(str(h) for h in hits),
            "matched": 1 if getattr(row, "matched", False) else 0,
            "suspect": _suspect_flag,
            "suspect_reason": _suspect_reason,
            "uname_flag": 0,
            "verdict": verdict,
            "verdict_content": verdict,
            "verdict_uname": "",
            "verdict_source": "rule",
            "ai_reason": str(getattr(row, "ai_reason", "") or ""),
            "skip_reason": str(getattr(row, "skip_reason", "") or ""),
            "action": str(getattr(row, "action", "") or ""),
            "result": str(getattr(row, "result", "") or ""),
            "account": str(getattr(row, "account", "") or ""),
            "account_mid": int(account_mid or 0),
            # 精确计数：正文里的标记会被截断（表情 6 个 / 配图 3 张），数正文不准
            "pictures_n": len(pics),
            "emots_n": len(emots),
            "video_title": str(getattr(row, "video_title", "") or ""),
            "video_pub": int(getattr(row, "video_pub", 0) or 0),
            "video_dm": int(getattr(row, "video_dm", 0) or 0),
            "video_reply": int(getattr(row, "video_reply", 0) or 0),
            "created_at": now,
            "updated_at": now,
        }

    def upsert_rows(self, rows: Iterable[Any], account_mid: int = 0,
                    chunk: int = 300) -> int:
        """批量写结果。返回写入（含忽略重复）的条数。

        冲突时只刷新内容列，判定不动 —— 这是整个设计的铁律。
        """
        buf: list[dict[str, Any]] = []
        n = 0
        for r in rows:
            buf.append(self._row_dict(r, account_mid))
            if len(buf) >= chunk:
                n += self._flush(buf)
                buf.clear()
        if buf:
            n += self._flush(buf)
        return n

    def _flush(self, buf: list[dict[str, Any]]) -> int:
        with self._write_lock:
            try:
                self.conn.executemany(self._UPSERT, buf)
                self.conn.commit()
                return len(buf)
            except sqlite3.DatabaseError:
                self.conn.rollback()
                raise

    # ---------------- 写：判定（AI / 人工） ----------------

    def update_verdicts(self, items: Sequence[dict[str, Any]],
                        source: str = "ai", batch: str = "") -> dict[str, int]:
        """回写判定（AI 走这条）。items 每项要有 key 和 vc / vu。

        只动判定三列 + 来源，其余字段一律忽略 —— 即使调用方传了正文也不采纳。
        规则命中的行 AI 无权推翻（规则库已经判了违规），只能留一条「AI 当时怎么想」；
        人工改判走 mark_verdict_manual，那里没有这道锁。
        返回 {'applied': n, 'missing': n, 'locked': n}，
        locked = 规则命中被保护、没有采纳的条数。
        """
        applied = missing = locked = 0
        cascade_uids: set[int] = set()
        now = _now()
        with self._write_lock:
            for it in items:
                key = str(it.get("key") or "")
                if not key:
                    missing += 1
                    continue
                cur = self.conn.execute(
                    "SELECT verdict, verdict_content, verdict_uname, hits, uid "
                    "FROM results WHERE key=?", (key,)).fetchone()
                if cur is None:
                    missing += 1
                    continue
                if str(cur["hits"] or ""):
                    # 规则库判定命中即判违规：不管 AI 说正常还是违规，都不采纳。
                    # 送进来只是为了留一条「AI 当时怎么想」的记录。
                    locked += 1
                    continue
                vc = str(it.get("vc") or "").strip()
                vu = str(it.get("vu") or "").strip()
                if not vc and not vu:
                    missing += 1
                    continue
                merged = V_BAD if (vc == V_BAD or vu == V_BAD) else (
                    V_NORMAL if (vc == V_NORMAL or vu == V_NORMAL) else "")
                if not merged:
                    missing += 1
                    continue
                self.conn.execute(
                    "UPDATE results SET verdict=?, verdict_content=?, "
                    "verdict_uname=?, verdict_source=?, updated_at=? WHERE key=?",
                    (merged, vc or cur["verdict_content"], vu or "",
                     source, now, key))
                self.conn.execute(
                    "INSERT INTO verdict_history(key, ts, old_verdict, new_verdict,"
                    " old_content, new_content, source, batch)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (key, now, cur["verdict"], merged,
                     cur["verdict_content"], vc, source, batch))
                applied += 1
                if vu == V_BAD and int(cur["uid"] or 0) > 0:
                    cascade_uids.add(int(cur["uid"]))
            for uid in cascade_uids:
                self._cascade_uname(uid, source, batch, now)
            self.conn.commit()
        return {"applied": applied, "missing": missing, "locked": locked}

    def mark_verdict_manual(self, keys: Sequence[str], verdict: str,
                            source: str = "manual") -> dict[str, int]:
        """人工改判（数据页右键「改判为正常 / 不正常」走这一条）。

        人工说了算：改「正常」就是正常，改「不正常」就是不正常，**没有任何锁定** ——
        规则命中的也一样，人看过之后的人工结论就是终值。
        仍然守住的三条：
        * 改判同时写 verdict_content，内容维度和总判定不会一个说违规一个说正常；
        * 每次改判都落 verdict_history，「撤销上一批」能撤回；
        * 只动判定列，正文、命中规则、动作、删除留档一个字都不碰。

        返回 {'applied': n, 'missing': n}。
        """
        target = str(verdict or "").strip()
        applied = missing = 0
        if target not in (V_BAD, V_NORMAL):
            return {"applied": 0, "missing": len(keys or [])}
        now = _now()
        with self._write_lock:
            for k in keys or []:
                key = str(k or "")
                if not key:
                    missing += 1
                    continue
                cur = self.conn.execute(
                    "SELECT verdict, verdict_content FROM results WHERE key=?",
                    (key,)).fetchone()
                if cur is None:
                    missing += 1
                    continue
                if (str(cur["verdict"] or "") == target
                        and str(cur["verdict_content"] or "") == target):
                    continue                     # 已经是这个判定，不重复记历史
                self.conn.execute(
                    "UPDATE results SET verdict=?, verdict_content=?,"
                    " verdict_source=?, updated_at=? WHERE key=?",
                    (target, target, source, now, key))
                self.conn.execute(
                    "INSERT INTO verdict_history(key, ts, old_verdict, new_verdict,"
                    " old_content, new_content, source, batch)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (key, now, cur["verdict"], target,
                     cur["verdict_content"], target, source, ""))
                applied += 1
            self.conn.commit()
        return {"applied": applied, "missing": missing}

    def mark_whitelist_skip(self, items: Sequence[tuple[str, str]]) -> int:
        """白名单刷新：把这些行改回「正常」并记下是哪条白名单挡的。

        items 每项是 (key, 原因)。和人工改判同一套规矩：
        * verdict 和 verdict_content 一起改成正常 —— 不留「总判定正常、内容维度
          还说不正常」这种自相矛盾的行；
        * 落 verdict_history，「撤销上一批」和排查都查得到；
        * skip_reason 写清楚是哪条白名单，之后删候选靠当前白名单再挡一道，
          这里只是把「当时为什么放过它」记下来。
        """
        n = 0
        now = _now()
        with self._write_lock:
            for key, reason in items or []:
                key = str(key or "")
                if not key:
                    continue
                cur = self.conn.execute(
                    "SELECT verdict, verdict_content FROM results WHERE key=?",
                    (key,)).fetchone()
                if cur is None:
                    continue
                self.conn.execute(
                    "UPDATE results SET verdict=?, verdict_content=?,"
                    " verdict_source='manual', skip_reason=?, updated_at=?"
                    " WHERE key=?",
                    (V_NORMAL, V_NORMAL, str(reason or ""), now, key))
                self.conn.execute(
                    "INSERT INTO verdict_history(key, ts, old_verdict, new_verdict,"
                    " old_content, new_content, source, batch)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (key, now, cur["verdict"], V_NORMAL,
                     cur["verdict_content"], V_NORMAL, "whitelist", ""))
                n += 1
            self.conn.commit()
        return n

    def _cascade_uname(self, uid: int, source: str, batch: str,
                       now: str) -> int:
        """一个号被判广告号，他名下所有评论一起标违规。

        这是「批量清理」的关键：AI 只要判对一次「这个人是广告号」，
        200 个稿件下的留言就不用一条条判了。规则命中的行不动
        （它们本来就不正常，也不需要 AI 背书）。
        """
        uid = int(uid)
        # 名下所有记录先打上标记 —— 规则命中的也算「这个号黑过」，
        # 只是它的 verdict 早就不正常了，不用 AI 再背书。
        self.conn.execute(
            "UPDATE results SET uname_flag=1, updated_at=? WHERE uid=?", (now, uid))
        rows = self.conn.execute(
            "SELECT key, verdict, verdict_content, verdict_uname FROM results"
            " WHERE deleted=0 AND uid=? AND hits=''", (uid,)).fetchall()
        n = 0
        for r in rows:
            if (str(r["verdict"]) == V_BAD
                    and (r["verdict_content"] == V_BAD
                         or r["verdict_uname"] == V_BAD)):
                continue          # 已经判过违规（正文或用户名），不用再动
            self.conn.execute(
                "UPDATE results SET verdict=?, verdict_uname=?, verdict_source=?,"
                " ai_reason=CASE WHEN ai_reason='' THEN ? ELSE ai_reason END,"
                " updated_at=? WHERE key=?",
                (V_BAD, V_BAD, source, "级联：同 UID 用户名违规", now, r["key"]))
            self.conn.execute(
                "INSERT INTO verdict_history(key, ts, old_verdict, new_verdict,"
                " old_content, new_content, source, batch)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (r["key"], now, r["verdict"], V_BAD,
                 r["verdict_content"], r["verdict_content"], source,
                 f"{batch}#cascade"))
            n += 1
        return n

    def undo_batch(self, batch: str) -> int:
        """撤销某一批 AI 判定：按 verdict_history 倒序回滚。

        级联产生的记录挂在 `<batch>#cascade` 下，一起回滚 —— 否则
        「撤销了却还剩一堆被连带判违规的」。
        """
        return self.undo_batch_with_keys(batch)[0]

    def undo_batch_with_keys(self, batch: str) -> tuple[int, list[str]]:
        """同 undo_batch，另外把回滚过的 key 交出来 —— 调用方要拿它刷新工作台内存行。"""
        n = 0
        keys: list[str] = []
        uids: set[int] = set()
        with self._write_lock:
            rows = self.conn.execute(
                "SELECT id, key, old_verdict, old_content FROM verdict_history"
                " WHERE batch=? OR batch=? ORDER BY id DESC",
                (batch, f"{batch}#cascade")).fetchall()
            for r in rows:
                self.conn.execute(
                    "UPDATE results SET verdict=?, verdict_content=?,"
                    " verdict_uname='', verdict_source='rule', ai_reason='',"
                    " updated_at=? WHERE key=?",
                    (r["old_verdict"], r["old_content"], _now(), r["key"]))
                n += 1
                keys.append(str(r["key"]))
            if n:
                self.conn.execute(
                    "UPDATE ai_batches SET state='rejected', rejected_at=?"
                    " WHERE batch=?", (_now(), batch))
                # 撤销后重算「谁是广告号」：一个 UID 只要没人再判违规，
                # 标记就得摘掉，不然这批人永远进不了复核池。
                for r in self.conn.execute(
                        "SELECT DISTINCT uid FROM results WHERE key IN"
                        f" ({','.join('?' * len(rows))})",
                        tuple(r["key"] for r in rows)).fetchall():
                    if int(r["uid"] or 0) > 0:
                        uids.add(int(r["uid"]))
                for uid in uids:
                    alive = self.conn.execute(
                        "SELECT 1 FROM results WHERE uid=? AND verdict_uname=?"
                        " LIMIT 1", (uid, V_BAD)).fetchone()
                    if not alive:
                        self.conn.execute(
                            "UPDATE results SET uname_flag=0 WHERE uid=?", (uid,))
            self.conn.commit()
        return n, keys

    # ---------------- 写：事件 / 进度 ----------------

    def add_event(self, kind: str, *, bvid: str = "", ref: str = "",
                  action: str = "", ok: bool = False, ms: int = 0,
                  note: str = "") -> None:
        with self._write_lock:
            self.conn.execute(
                "INSERT INTO events(ts, kind, bvid, ref, action, ok, ms, note)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (_now(), kind, bvid, ref, action, 1 if ok else 0, ms, note))
            self.conn.commit()

    def set_cursor(self, key: str, ctime: int, pn: int = 0, done: bool = True,
                   title: str = "", origin: int = 0, ps: int = 0) -> None:
        with self._write_lock:
            self.conn.execute(
                "INSERT INTO cursors(key, ctime, pn, done, title, origin, ps, updated)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET ctime=excluded.ctime,"
                " pn=excluded.pn, done=excluded.done,"
                " title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE cursors.title END,"
                " origin=excluded.origin,"
                " ps=CASE WHEN excluded.ps>0 THEN excluded.ps ELSE cursors.ps END,"
                " updated=excluded.updated",
                (key, int(ctime), int(pn), 1 if done else 0, title,
                 int(origin), int(ps), _now()))
            self.conn.commit()

    def get_cursor(self, key: str) -> dict[str, Any]:
        r = self.conn.execute("SELECT * FROM cursors WHERE key=?", (key,)).fetchone()
        return dict(r) if r else {}

    def list_cursors(self, limit: int = 500) -> list[dict[str, Any]]:
        """所有断点，最近更新的在前 —— 界面「读到哪里了」就看这张表。"""
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM cursors ORDER BY updated DESC LIMIT ?",
            (int(limit),)).fetchall()]

    def clear_cursor(self, key: str | None = None) -> int:
        """清断点：给 key 清一个，不给就全清（等于下次全量重扫）。"""
        with self._write_lock:
            if key:
                cur = self.conn.execute("DELETE FROM cursors WHERE key=?", (key,))
            else:
                cur = self.conn.execute("DELETE FROM cursors")
            self.conn.commit()
            return int(cur.rowcount or 0)

    def migrate_checkpoint(self, cp: Any) -> int:
        """把 checkpoint.json 的老断点搬进 cursors。

        老结构只有 last_ctime，没有页码概念：pn=0、done=1，
        语义等于「这条时间之前都读完了」，与升级前行为一致。
        """
        n = 0
        data = getattr(cp, "data", None) or {}
        for key, item in data.items():
            if not isinstance(item, dict):
                continue
            self.set_cursor(key, int(item.get("last_ctime", 0) or 0), pn=0,
                            done=True, title=str(item.get("title", "") or ""))
            n += 1
        return n

    # ---------------- 写：AI 批次 ----------------

    def add_batch(self, batch: str, scope: str, rows_sent: int, folder: str,
                  origin: str = "auto") -> None:
        with self._write_lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO ai_batches(batch, created_at, scope,"
                " rows_sent, state, dir, origin) VALUES(?,?,?,?,'exported',?,?)",
                (batch, _now(), scope, int(rows_sent), folder,
                 "manual" if str(origin or "").lower() == "manual" else "auto"))
            self.conn.commit()

    def finish_batch(self, batch: str, rows_back: int, rows_applied: int,
                     state: str = "applied") -> None:
        with self._write_lock:
            self.conn.execute(
                "UPDATE ai_batches SET rows_back=?, rows_applied=?, state=?"
                " WHERE batch=?", (int(rows_back), int(rows_applied), state, batch))
            self.conn.commit()

    # ---------------- 读：概览与分析 ----------------

    def counts(self) -> dict[str, int]:
        c = self.conn
        total = c.execute(
            "SELECT COUNT(*) FROM results WHERE deleted=0").fetchone()[0]
        bad = c.execute("SELECT COUNT(*) FROM results WHERE deleted=0 AND verdict=?",
                        (V_BAD,)).fetchone()[0]
        ok = c.execute("SELECT COUNT(*) FROM results WHERE deleted=0 AND verdict=?",
                       (V_NORMAL,)).fetchone()[0]
        deleted = c.execute(
            "SELECT COUNT(*) FROM results WHERE deleted=0 AND result='ok'").fetchone()[0]
        pending_del = c.execute(
            "SELECT COUNT(*) FROM results WHERE deleted=0 AND verdict=? AND result=''",
            (V_BAD,)).fetchone()[0]
        dm = c.execute("SELECT COUNT(*) FROM results WHERE deleted=0 AND kind='danmaku'"
                       ).fetchone()[0]
        uname_bad = c.execute(
            "SELECT COUNT(DISTINCT uid) FROM results"
            " WHERE deleted=0 AND uname_flag=1 AND uid>0").fetchone()[0]
        return {"total": total, "bad": bad, "normal": ok,
                "deleted": deleted, "pending_delete": pending_del,
                "danmaku": dm, "comment": total - dm,
                "uname_bad": int(uname_bad)}

    def by_dimension(self) -> list[tuple[str, int]]:
        """内容判定和用户名判定分开数 —— 分开才看得出「是这条坏还是这个人坏」。"""
        c = self.conn
        out: list[tuple[str, int]] = []
        for label, col in (("内容", "verdict_content"), ("用户名", "verdict_uname")):
            bad = int(c.execute(
                f"SELECT COUNT(*) FROM results WHERE deleted=0 AND {col}=?",
                (V_BAD,)).fetchone()[0])
            ok = int(c.execute(
                f"SELECT COUNT(*) FROM results WHERE deleted=0 AND {col}=?",
                (V_NORMAL,)).fetchone()[0])
            other = int(c.execute(
                f"SELECT COUNT(*) FROM results WHERE deleted=0 AND {col} NOT IN (?,?)",
                (V_BAD, V_NORMAL)).fetchone()[0])
            out.append((f"{label}·违规", bad))
            out.append((f"{label}·正常", ok))
            out.append((f"{label}·未判", other))
        return out

    def by_verdict(self) -> list[tuple[str, int]]:
        rows = self.conn.execute(
            "SELECT verdict, COUNT(*) n FROM results WHERE deleted=0"
            " GROUP BY verdict ORDER BY n DESC").fetchall()
        return [(str(r["verdict"] or "未判"), int(r["n"])) for r in rows]

    def by_account(self, limit: int = 10,
                   days: int = 0) -> list[tuple[str, int, int]]:
        sql = ("SELECT account, account_mid, COUNT(*) n,"
               " SUM(CASE WHEN verdict=? THEN 1 ELSE 0 END) bad"
               " FROM results WHERE deleted=0")
        args: list[Any] = [V_BAD]
        if days:
            sql += " AND ctime>=?"
            args.append(int(time.time()) - days * 86400)
        sql += " GROUP BY account, account_mid ORDER BY n DESC LIMIT ?"
        args.append(limit)
        rows = self.conn.execute(sql, tuple(args)).fetchall()
        return [(str(r["account"] or str(r["account_mid"])), int(r["n"]),
                 int(r["bad"] or 0)) for r in rows]

    def by_day(self, days: int = 30) -> list[tuple[str, int, int]]:
        since = int(time.time()) - days * 86400
        rows = self.conn.execute(
            "SELECT date(ctime,'unixepoch','localtime') d, COUNT(*) n,"
            " SUM(CASE WHEN verdict=? THEN 1 ELSE 0 END) bad"
            " FROM results WHERE deleted=0 AND ctime>=? GROUP BY d ORDER BY d",
            (V_BAD, since)).fetchall()
        return [(str(r["d"]), int(r["n"]), int(r["bad"] or 0)) for r in rows]

    def top_hits(self, limit: int = 10, days: int = 0) -> list[tuple[str, int]]:
        """命中规则排行。hits 是 | 分隔的多条，先拆再统计。"""
        tally: dict[str, int] = {}
        sql = "SELECT hits FROM results WHERE deleted=0 AND hits<>''"
        args: tuple[Any, ...] = ()
        if days:
            sql += " AND ctime>=?"
            args = (int(time.time()) - days * 86400,)
        rows = self.conn.execute(sql, args).fetchall()
        for r in rows:
            for h in str(r["hits"]).split("|"):
                h = h.strip()
                if h:
                    tally[h] = tally.get(h, 0) + 1
        return sorted(tally.items(), key=lambda kv: kv[1], reverse=True)[:limit]

    def by_kind(self) -> list[tuple[str, int]]:
        rows = self.conn.execute(
            "SELECT kind, COUNT(*) n FROM results WHERE deleted=0"
            " GROUP BY kind").fetchall()
        return [(str(r["kind"]), int(r["n"])) for r in rows]

    # 允许排序的列：白名单，防止 order 被拼成 SQL 注入
    _ORDER_OK = frozenset({
        "key", "kind", "bvid", "oid", "rpid", "cid", "dmid", "uid", "uname",
        "content", "ctime", "likes", "hits", "verdict", "verdict_source",
        "skip_reason", "action", "result", "account", "account_mid",
        "video_title", "video_pub", "updated_at", "floor_no", "progress",
        "is_top", "is_sub", "is_protected", "deleted", "pictures_n", "emots_n",
    })

    @classmethod
    def _order_sql(cls, order: str) -> str:
        """把「列 + 方向」校验成安全的 ORDER BY 片段；不合法就返回空串。

        允许一到两组「列 方向」，第二组给「状态」「楼层关系」这种算出来的列用
        （先按 deleted / is_top 分堆，再按 result / floor_no 排）。
        每一段都必须在白名单里，方向只能是 ASC / DESC —— 拼不出别的东西。
        """
        parts = str(order or "").replace(",", " ").split()
        if len(parts) not in (1, 2, 4):
            return ""
        out: list[str] = []
        for i in range(0, len(parts), 2):
            col = parts[i]
            if col not in cls._ORDER_OK:
                return ""
            if i + 1 < len(parts):
                d = parts[i + 1].upper()
                if d not in ("ASC", "DESC"):
                    return ""
                out.append(f"{col} {d}")
            else:
                out.append(f"{col} ASC")
        return ", ".join(out) + ", key DESC"

    def page(self, offset: int = 0, limit: int = 200, where: str = "",
             args: Sequence[Any] = (), include_hidden: bool = False,
             order: str = "") -> list[dict[str, Any]]:
        sql = "SELECT * FROM results"
        conds = []
        if not include_hidden:
            conds.append("deleted=0")
        if where:
            conds.append("(" + where + ")")
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY " + (self._order_sql(order) or "ctime DESC, key DESC")
        sql += " LIMIT ? OFFSET ?"
        rows = self.conn.execute(sql, (*args, int(limit), int(offset))).fetchall()
        return [dict(r) for r in rows]

    def count_where(self, where: str = "", args: Sequence[Any] = (),
                    include_hidden: bool = False) -> int:
        sql = "SELECT COUNT(*) FROM results"
        conds = []
        if not include_hidden:
            conds.append("deleted=0")
        if where:
            conds.append("(" + where + ")")
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        return int(self.conn.execute(sql, tuple(args)).fetchone()[0])

    # ---------------- 写：删除结果留档 / 软删 ----------------

    def rows_by_keys(self, keys: Sequence[str]) -> list[dict[str, Any]]:
        """按 key 取完整行（数据页要把库里的记录还原成 Row 去删平台）。"""
        out: list[dict[str, Any]] = []
        ks = [str(k) for k in keys if str(k or "")]
        if not ks:
            return out
        for i in range(0, len(ks), 300):
            part = ks[i:i + 300]
            sql = ("SELECT * FROM results WHERE key IN"
                   f" ({','.join('?' * len(part))})")
            out.extend(dict(r) for r in self.conn.execute(sql, part).fetchall())
        return out

    def mark_action(self, items: Sequence[tuple[str, str, str]]) -> int:
        """回写删除结果：只更新 action / result / updated_at，**绝不删行**。

        items 每项是 (key, action, result)。从平台删成功就写 result='ok'，
        这一行从此在库里留档 —— 数据页显示「已删（留档）」，重扫也覆盖不掉。

        留档是铁律：库里已经是 result='ok' 的行，后来再跑一遍删除（哪怕这次被判
        「跳过」），也不许把它从「已删」改回别的状态。
        """
        now = _now()
        n = 0
        with self._write_lock:
            for key, action, result in items:
                key = str(key or "")
                if not key:
                    continue
                cur = self.conn.execute(
                    "UPDATE results SET action=?, result=?, updated_at=?"
                    " WHERE key=? AND NOT (result='ok' AND ?<>'ok')",
                    (str(action or ""), str(result or ""), now, key,
                     str(result or "")))
                n += int(cur.rowcount or 0)
            self.conn.commit()
        return n

    def hide_rows(self, keys: Sequence[str]) -> int:
        """从列表里隐藏（软删）：行还在库里，判定历史、命中记录都留着。"""
        now = _now()
        n = 0
        with self._write_lock:
            for key in keys:
                key = str(key or "")
                if not key:
                    continue
                cur = self.conn.execute(
                    "UPDATE results SET deleted=1, updated_at=? WHERE key=?",
                    (now, key))
                n += int(cur.rowcount or 0)
            self.conn.commit()
        return n

    def restore_rows(self, keys: Sequence[str]) -> int:
        """把隐藏的行放回列表。"""
        now = _now()
        n = 0
        with self._write_lock:
            for key in keys:
                key = str(key or "")
                if not key:
                    continue
                cur = self.conn.execute(
                    "UPDATE results SET deleted=0, updated_at=? WHERE key=?",
                    (now, key))
                n += int(cur.rowcount or 0)
            self.conn.commit()
        return n

    def count_hidden(self) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) FROM results WHERE deleted=1").fetchone()[0])

    # ---------------- 复核：按来源分三档 ----------------

    def review_stats(self) -> dict[str, int]:
        """两格：规则先判掉多少、剩下的要送多少。

        rule_hit  规则命中：直接判违规，不进 AI 队列
        no_hit    无命中：进 AI 队列（模式一送全部无命中，模式二全送）
        ai_changed  AI 动过的行数，看它到底改了多少
        """
        c = self.conn
        rule_hit = int(c.execute(
            "SELECT COUNT(*) FROM results WHERE deleted=0 AND hits<>''").fetchone()[0])
        no_hit = int(c.execute(
            "SELECT COUNT(*) FROM results WHERE deleted=0 AND hits=''").fetchone()[0])
        ai_changed = int(c.execute(
            "SELECT COUNT(*) FROM results WHERE deleted=0 AND verdict_source='ai'").fetchone()[0])
        # 旧键留着，老报表和命令行还在读。规则不再分软硬：
        # 命中的一律 AI 推不翻，所以 hard=rule_hit、soft=0。
        return {"rule_hit": rule_hit, "no_hit": no_hit,
                "ai_changed": ai_changed,
                "hard": rule_hit, "soft": 0,
                "suspect": 0, "clean": no_hit, "none": no_hit, "total": rule_hit + no_hit}

    _COLS = ("key, rpid, uid, uname, content, hits, suspect, suspect_reason,"
             " verdict, ctime")

    def review_pool(self, scope: str = "rest", soft_limit: int = 0,
                    include_suspect: bool | None = None,
                    since: int = 0, until: int = 0,
                    kinds: Sequence[str] = (),
                    order: str = "newest") -> list[dict[str, Any]]:
        """挑出要送 AI 的行。规则只写在这一处，别处不许绕。

        两挡，就是界面下拉那两个：
        - rest（规则先判，剩下的进 AI）：只送 hits='' 的行。
          规则命中的已经判违规，不进队列。
        - all（全部进 AI）：所有还没被 AI 动过的行都送，
          规则命中的也送 —— 送过去是为了让 AI 说它同不同意，
          但写库时规则命中的仍然锁住（规则库判定命中即判违规）。

        verdict_source='rule' 是共同条件：只送「还没人动过」的行，
        否则 AI 判过一遍的下次还在池子里，每天重送一遍，额度白烧。

        order：
        - newest（界面手动导出默认）：最新评论优先。
        - oldest（自动化专用）：按评论时间从旧到新，跟上扫描水位顺序，
          旧积压不会被新评论插队，扫到的待复核行最终都能轮到。
        """
        if include_suspect is not None:      # 老签名兼容
            scope = "all" if include_suspect else "rest"
        where = "deleted=0 AND verdict_source='rule'"
        args: list[Any] = []
        if scope != "all":
            where += " AND hits=''"
        # 送审范围：只把界面上选中的那段（时间 + 类型）送出去，
        # 选完就生成分片 —— 别的地方不许再自己补条件。
        if since:
            where += " AND ctime>=?"
            args.append(int(since))
        if until:
            where += " AND ctime<=?"
            args.append(int(until))
        clean = [k for k in (kinds or ()) if k in ("comment", "danmaku")]
        if len(clean) == 1:
            where += " AND kind=?"
            args.append(clean[0])
        direction = "ASC" if str(order or "").lower() == "oldest" else "DESC"
        sql = (f"SELECT {self._COLS} FROM results WHERE {where}"
               f" ORDER BY ctime {direction}, key ASC")
        if soft_limit:
            sql += f" LIMIT {int(soft_limit)}"
        return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def repeat_spam_keys(self, min_bvid: int = 3, limit: int = 5000) -> list[str]:
        """同一 UID 把同一段话铺到多个稿件下 —— 刷屏，规则抓不到但明显可疑。

        单独算：要跨行看，单行判据看不出来。结果并进送审池。
        """
        sql = f"""
        SELECT DISTINCT r.key FROM results r
        JOIN (
            SELECT uid, content FROM results
            WHERE deleted=0 AND hits='' AND length(content) >= 6
            GROUP BY uid, content HAVING COUNT(DISTINCT bvid) >= ?
        ) g ON r.uid=g.uid AND r.content=g.content
        WHERE r.deleted=0 AND r.hits='' AND r.verdict=?
        LIMIT ?
        """
        try:
            return [r[0] for r in self.conn.execute(
                sql, (int(min_bvid), V_NORMAL, int(limit))).fetchall()]
        except sqlite3.DatabaseError:
            return []

    def pending_review(self, limit: int = 0) -> list[dict[str, Any]]:
        """兼容老调用：等价于 review_pool(True, limit)。"""
        return self.review_pool(True, limit)

    def checkpoint_export(self) -> dict[str, dict[str, Any]]:
        """导出成老 checkpoint 结构（兼容还没切过来的代码路径）。"""
        out: dict[str, dict[str, Any]] = {}
        for r in self.conn.execute("SELECT * FROM cursors").fetchall():
            out[r["key"]] = {"last_ctime": int(r["ctime"] or 0),
                             "updated": r["updated"] or ""}
        return out


_shared: DB | None = None
_shared_lock = threading.Lock()


def shared() -> DB:
    """全局单例。GUI 和 worker 都用它，内部按线程分连接。"""
    global _shared
    if _shared is None:
        with _shared_lock:
            if _shared is None:
                _shared = DB()
    return _shared


def reset_shared() -> None:
    """测试用：丢掉单例，下次 shared() 重新建。"""
    global _shared
    with _shared_lock:
        if _shared is not None:
            _shared.close()
        _shared = None
