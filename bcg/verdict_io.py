# -*- coding: utf-8 -*-
"""导回判定：把人工改过「判定」列的 CSV 读回来，只改这一列。

为什么只认一列：判定是结论，其它列是证据。人工核过之后要换的是结论，
证据（内容、命中规则、AI 理由）一律以这次扫描为准，否则删完之后说不清凭什么删。

行集也不由文件决定：文件里有、当前表里没有的，直接忽略；
当前表里有、文件里没写的（空值），保持原样。
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

NORMAL = "正常"
ABNORMAL = "不正常"

# 表头别名：中英文导出、以及人手改过的列名都尽量认
VERDICT_HEADS = ("判定", "判定结果", "verdict")
RPID_HEADS = ("rpid", "评论id", "评论 id", "commentid")
BVID_HEADS = ("bv", "bv号", "bvid")
UNAME_HEADS = ("用户名", "用户", "username", "user", "uname")
CONTENT_HEADS = ("内容", "评论内容", "弹幕内容", "content", "comment")

OK_WORDS = {"正常", "不删", "否", "n", "no", "0", "clean", "ok", "pass",
            "通过", "不违规", "保留", "没事"}
BAD_WORDS = {"不正常", "命中", "删", "删除", "是", "y", "yes", "1", "flagged",
             "hit", "违规", "有问题", "不正常。"}

RPID_RE = re.compile(r"^\d{10,20}$")


class VerdictFileError(Exception):
    """文件读不了或不像本工具的导出结果。"""


@dataclass
class Entry:
    verdict: str
    rpid: str = ""
    bvid: str = ""
    uname: str = ""
    content: str = ""

    @property
    def fallback_key(self) -> tuple[str, str, str] | None:
        if self.bvid and self.content:
            return (self.bvid.lower(), self.uname, self.content[:30])
        return None


@dataclass
class Parsed:
    path: str = ""
    entries: list[Entry] = field(default_factory=list)
    rows_total: int = 0        # 文件里有多少行数据
    blank: int = 0             # 判定留空 → 不动
    unknown: int = 0           # 判定写了看不懂的字
    bad_rpid: int = 0          # rpid 被 Excel 毁掉、又没有其它列可认
    conflicts: int = 0         # 同一个 rpid 出现两次且判定不同


@dataclass
class Applied:
    total: int = 0             # 当前结果表有多少行
    up: int = 0                # 正常 → 不正常
    down: int = 0              # 不正常 → 正常
    same: int = 0              # 判了，跟原来一样
    unmatched: int = 0         # 文件里的这条在当前表里找不到
    by_rpid: int = 0
    by_fallback: int = 0

    @property
    def touched(self) -> int:
        return self.up + self.down


def normalize(value: Any) -> str:
    """把人工填的各种写法折成两个值；空和看不懂的都返回空串（= 不动这一行）。"""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text in OK_WORDS:
        return NORMAL
    if text in BAD_WORDS:
        return ABNORMAL
    if text.startswith("不正常") or "违规" in text or "命中" in text:
        return ABNORMAL
    if text.startswith("正常") or "不删" in text:
        return NORMAL
    return ""


def _decode(raw: bytes) -> str:
    """Excel 另存 CSV 可能是 utf-8-sig、utf-8，也可能是 GBK。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _rows(text: str) -> list[list[str]]:
    """按表头里最常见的分隔符切。逗号是默认，制表符/分号也认（别人转存过）。"""
    lines = text.splitlines()
    head = next((ln for ln in lines[:20] if ln.strip()), "")
    delim = max((",", "\t", ";"), key=lambda d: head.count(d))
    if head.count(delim) == 0:
        delim = ","
    return list(csv.reader(lines, delimiter=delim))


def _find(index: dict[str, int], names: Iterable[str]) -> int | None:
    for name in names:
        if name in index:
            return index[name]
    return None


def _header_index(row: list[str]) -> dict[str, int] | None:
    """一行里含「判定」，就当表头。返回 小写列名 -> 下标。"""
    index = {}
    for i, cell in enumerate(row):
        key = str(cell or "").strip().lower()
        if key and key not in index:
            index[key] = i
    if _find(index, VERDICT_HEADS) is None:
        return None
    return index


def read(path: str | Path) -> Parsed:
    p = Path(path)
    try:
        text = _decode(p.read_bytes())
    except OSError as exc:
        raise VerdictFileError(str(exc)) from exc
    if not text.strip():
        raise VerdictFileError("empty")

    table = _rows(text)
    if not table:
        raise VerdictFileError("empty")

    header_at = None
    for i, row in enumerate(table[:20]):
        if _header_index(row) is not None:
            header_at = i
            break
    if header_at is None:
        raise VerdictFileError("no-verdict-column")

    index = _header_index(table[header_at]) or {}
    col_verdict = _find(index, VERDICT_HEADS)
    col_rpid = _find(index, RPID_HEADS)
    col_bvid = _find(index, BVID_HEADS)
    col_uname = _find(index, UNAME_HEADS)
    # 正文现在分「评论内容 / 弹幕内容」两列：按行取第一个非空的，
    # 弹幕行的 rpid 是 0，兜底匹配全靠这一格
    cols_content = [index[n] for n in CONTENT_HEADS if n in index]

    out = Parsed(path=str(p))
    seen: dict[str, str] = {}

    def cell(row: list[str], idx: int | None) -> str:
        if idx is None or idx >= len(row):
            return ""
        return str(row[idx] or "").strip()

    for row in table[header_at + 1:]:
        if not any(str(c or "").strip() for c in row):
            continue
        out.rows_total += 1
        verdict = normalize(cell(row, col_verdict))
        if not verdict:
            if cell(row, col_verdict):
                out.unknown += 1
            else:
                out.blank += 1
            continue
        raw_rpid = cell(row, col_rpid)
        rpid = raw_rpid if RPID_RE.match(raw_rpid) else ""
        content = ""
        for idx in cols_content:
            content = cell(row, idx)
            if content:
                break
        entry = Entry(verdict=verdict, rpid=rpid,
                      bvid=cell(row, col_bvid), uname=cell(row, col_uname),
                      content=content)
        if not rpid and entry.fallback_key is None:
            out.bad_rpid += 1
            continue
        if rpid:
            if rpid in seen and seen[rpid] != verdict:
                out.conflicts += 1
                continue
            seen[rpid] = verdict
        out.entries.append(entry)
    return out


def apply(rows: Iterable[Any], parsed: Parsed) -> Applied:
    """把文件里的判定盖到当前的 Row 上，只写 verdict_fix，别的一概不碰。"""
    rows = list(rows)
    stats = Applied(total=len(rows))
    if not rows:
        return stats
    by_rpid = {str(r.rpid): r for r in rows}
    by_fallback = {}
    for r in rows:
        key = (str(r.bvid).lower(), str(r.uname), str(r.content)[:30])
        by_fallback.setdefault(key, r)

    for entry in parsed.entries:
        target = by_rpid.get(entry.rpid) if entry.rpid else None
        if target is not None:
            stats.by_rpid += 1
        else:
            key = entry.fallback_key
            target = by_fallback.get(key) if key else None
            if target is not None:
                stats.by_fallback += 1
        if target is None:
            stats.unmatched += 1
            continue
        before = target.verdict                     # 覆盖前的值
        if before == entry.verdict:
            stats.same += 1
            target.verdict_fix = entry.verdict
            continue
        if entry.verdict == ABNORMAL:
            stats.up += 1
        else:
            stats.down += 1
        target.verdict_fix = entry.verdict
    return stats
