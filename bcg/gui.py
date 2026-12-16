"""tkinter 图形界面。

设计原则：
- 所有网络动作都在后台线程，界面不卡；随时可停。
- 删除永远先出报表（演练），确认后才真删——二次确认不可跳过。
- 每一条删除都落到 CSV 审计，界面上能直接看到结果。
"""

from __future__ import annotations

import csv
import queue
import sys
import threading
import time
import re
import tkinter as tk
import unicodedata
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, font as tkfont, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any

from .commentlist import CommentList  # noqa: E402
from . import (__version__, accounts, agent, api, automation, autostart, cover,
               daily, datapage, dataguide, db as dbmod, housekeeping, i18n, llm,
               login, media, qr, report, storage, theme, translate, verdict_io)
from . import store
from .reportpage import ReportPage
# 对话框走自己画的那套：系统 messagebox 是浅色的、按钮还是系统语言（英文界面里冒「确定」）
from . import dialogs
from . import dialogs as messagebox
from .datepick import attach_date_picker
from .i18n import is_en, localize as _localize, tr, trf
from .http import BiliError, Session, has_curl_cffi
from .rules import (Rule, RuleEngine, RuleError, KEYWORD_FILE_NAME,
                    ensure_keyword_file, load_keyword_rules)
from .dbckpt import DbCheckpoint
from .store import Checkpoint, Config, app_dir
from .worker import (Cancelled, DanmakuScanJob, DeleteJob, Row, ScanJob,
                     UpScanJob, row_from_db)

try:                       # 有 Pillow 就在列表里画封面，没有就退回纯文字
    from PIL import ImageTk
    HAS_THUMB = cover.HAS_PIL
except Exception:          # pragma: no cover - 无 Pillow 的环境
    ImageTk = None
    HAS_THUMB = False

PAD = 8
THUMB_W, THUMB_H = 110, 44        # 列表里的缩略图尺寸：再大一点，结果表一行就顶掉半屏


def _pick_font() -> tuple[str, int]:
    families = ("Microsoft YaHei UI", "微软雅黑", "PingFang SC", "Noto Sans CJK SC", "SimHei")
    try:
        import tkinter.font as tkfont
        available = set(tkfont.families())
        for name in families:
            if name in available:
                return name, 10
    except Exception:
        pass
    return "TkDefaultFont", 10



def _result_text(result: str) -> str:
    """结果列的取值翻一下前缀，原因部分按词表翻（查不到就留中文原文）。"""
    if not result:
        return result
    for prefix in ("skip: ", "fail: ", "error: "):
        if result.startswith(prefix):
            return prefix + tr(result[len(prefix):])
    return tr(result)


# 导出的表头放常量里：测试能直接核对列名，不用真去存文件
# 「弹幕数 / 评论数」是这条评论/弹幕所属稿件的总数；内容分两列，
# 评论行填「评论内容」、弹幕行填「弹幕内容」，另一列留空
CSV_ROWS_HEAD = ["账号", "稿件标题", "发布", "弹幕数", "评论数",
                 "BV号", "oid", "rpid", "UID", "用户名", "评论内容", "弹幕内容",
                 "命中规则", "AI判定", "AI理由", "判定", "动作", "结果",
                 "楼层关系", "ctime（本地时间）", "ctime（原始）"]
CSV_AGENT_HEAD = ["账号", "BV号", "rpid", "UID", "用户", "评论内容", "媒体",
                  "命中规则", "判定", "结果"]


CSV_RANK_HEAD = ["排名", "账号", "稿件标题", "BV号", "时长", "发布",
                 "弹幕数", "评论数", "播放", "点赞", "投币", "收藏", "分享"]


def export_row_values(row: Row) -> list:
    """结果 CSV 的一行（列序同 CSV_ROWS_HEAD）。

    评论和弹幕共用一份表头：评论行的正文进「评论内容」，弹幕行的进「弹幕内容」，
    另一列留空。这样导回来还是一张表，不用按类型分两个文件。
    """
    is_dm = row.kind == "danmaku"
    return [row.account_text, row.video_title, row.video_pub_text,
            row.video_dm or "", row.video_reply or "",
            row.bvid, row.oid, row.rpid, row.uid, row.uname,
            "" if is_dm else row.content,
            row.content if is_dm else "",
            "|".join(row.hits), row.ai_verdict, row.ai_reason, tr(row.verdict),
            row.action, row.result, row.floor_text, row.ctime_text, row.ctime_raw]


# 导出扫描结果时可选的排序列：key 稳定，label 与 CSV 表头一致（可复用现有翻译）
EXPORT_SORT_FIELDS: list[tuple[str, str]] = [
    ("account", "账号"), ("vtitle", "稿件标题"), ("pub", "发布"),
    ("dm", "弹幕数"), ("reply", "评论数"), ("bvid", "BV号"),
    ("oid", "oid"), ("rpid", "rpid"), ("uid", "UID"),
    ("uname", "用户名"), ("content", "评论内容"), ("dcontent", "弹幕内容"),
    ("hits", "命中规则"), ("ai_verdict", "AI判定"), ("ai_reason", "AI理由"),
    ("verdict", "判定"), ("action", "动作"), ("result", "结果"),
    ("floor", "楼层关系"), ("ctime", "ctime（本地时间）"),
    ("ctime_raw", "ctime（原始）"),
]
# 结果表表头字段 → 导出排序字段
ROW_TO_EXPORT_SORT = {
    "acc": "account", "vtitle": "vtitle", "bvid": "bvid", "ctime": "ctime",
    "uname": "uname", "content": "content", "verdict": "verdict",
    "hits": "hits", "action": "action", "result": "result",
    "floorrel": "floor", "rpid": "rpid",
}


def export_sort_value(row: Row, field: str):
    """导出 CSV 某一列的排序键：数字列按数值、时间按时间戳、文本按拼音近似序。"""
    if field == "pub":
        return int(row.video_pub or 0)
    if field == "dm":
        return int(row.video_dm or 0)
    if field == "reply":
        return int(row.video_reply or 0)
    if field == "oid":
        return int(row.oid or 0)
    if field == "rpid":
        return int(row.dmid if row.kind == "danmaku" else (row.rpid or 0))
    if field == "uid":
        return int(row.uid or 0)
    if field in ("ctime", "ctime_raw"):
        return int(row.ctime or 0)
    if field == "verdict":
        return {"正常": 0, "不正常": 1}.get(row.verdict, 0)
    if field == "account":
        return sort_text(row.account_text)
    if field == "vtitle":
        return sort_text(row.video_title)
    if field == "hits":
        return sort_text("|".join(row.hits))
    if field == "dcontent":
        return sort_text(row.content if row.kind == "danmaku" else "")
    if field == "content":
        return sort_text(row.content if row.kind != "danmaku" else "")
    if field == "floor":
        return sort_text(row.floor_text)
    return sort_text(getattr(row, field, ""))


def sorted_export_rows(rows: list[Row], field: str = "",
                       reverse: bool = False) -> list[Row]:
    """按选定字段排序导出用行；field 为空则保持原顺序。"""
    rows = list(rows)
    if not field:
        return rows
    return sorted(rows, key=lambda r: export_sort_value(r, field),
                  reverse=bool(reverse))


def rule_from_editor(name: str, pattern: str, is_regex: bool, note: str,
                     enabled_comment: bool, enabled_danmaku: bool,
                     guard: str = "", deny: str = "") -> Rule:
    """规则编辑框「保存」时造 Rule 的唯一入口（纯函数，便于单测）。

    守卫 / 排除必须原样带进来：以前保存时只取名称/规则内容/说明，
    编辑一次就把「必须同时命中」和「命中就作废」两个条件悄悄丢掉，
    规则从「带上下文才命中」变成裸关键词匹配，误伤一大片。
    """
    return Rule(name, pattern, bool(is_regex), True, note,
                enabled_comment=bool(enabled_comment),
                enabled_danmaku=bool(enabled_danmaku),
                guard=str(guard or ""), deny=str(deny or ""))


def row_values(row: Row) -> tuple:
    """结果表一行怎么显示（纯函数，便于单测）。"""
    # 正文前面带「[置顶]」「[回复 @xx]」：通道一次把一级和楼中楼混在一起
    # 返回，不标出来就分不清谁在回谁、哪条是 UP 主置顶
    content = row.display_text[:140]
    # 弹幕行没有 rpid，末列显示弹幕 id，前缀区分开
    ident = trf("弹{dmid}", dmid=row.dmid) if row.kind == "danmaku" else row.rpid
    # 稿件标题：表格里一行放不下，截到 60 字；导出 CSV 用全名
    title = row.video_title.replace("\n", " ")
    if len(title) > 60:
        title = title[:60] + "…"
    return (row.account_text, title, row.bvid, row.ctime_text, row.display_uname,
            row.media_text, content, tr(row.verdict),
            "|".join(tr(h) for h in row.hits), row.action,
            _result_text(row.result), row.floor_text, ident)


EMOJI_MAP = {
    "doge": "🐶", "吃瓜": "🍉", "笑哭": "😂", "呲牙": "😁", "大笑": "😆",
    "偷笑": "🤭", "害羞": "😳", "滑稽": "😏", "妙啊": "😏", "喜欢": "😍",
    "惊讶": "😲", "疑惑": "🤔", "生气": "😠", "大哭": "😭", "委屈": "🥺",
    "尴尬": "😅", "嫌弃": "😒", "再见": "👋", "鼓掌": "👏", "点赞": "👍",
    "打脸": "🖐", "小丑": "🤡", "辣眼睛": "😵", "口罩": "😷", "生病": "🤒",
    "冷": "🥶", "热": "🥵", "灵魂出窍": "👻", "歪嘴": "😏", "星星眼": "🤩",
    "给心心": "💗", "爱心": "❤", "思考": "🤔", "哦呼": "😮", "傲娇": "😤",
    "嫌弃脸": "😒", "OK": "👌", "委屈巴巴": "🥺", "崩坏": "🤯", "干杯": "🍻",
}


def emote_glyphs(text: str) -> str:
    """把 [doge] 这类表情名换成 emoji 字形：表格里也能直观看懂。"""
    def rep(m):
        name = m.group(1)
        return EMOJI_MAP.get(name, m.group(0))
    return re.sub(r"\[([^\[\]]{1,10})\]", rep, text)


def row_tag(row: Row) -> str:
    """行的着色分类。"""
    if row.result.startswith("ok"):
        return "done"
    if row.skip_reason or row.result.startswith("skip"):
        return "skip"
    if row.abnormal:
        return "hit"
    return ""


def row_visible(row: Row, only_hit: bool) -> bool:
    """结果表里是否显示这一行（纯函数，便于单测）。

    默认显示全部评论；勾了「只显示命中」才只留命中 / 跳过 / 有动作的。
    """
    if not only_hit:
        return True
    return bool(row.abnormal or row.skip_reason or row.result)


def all_ticked(selected: dict[str, bool], items) -> bool:
    """当前这批稿件是不是已经全勾上了（空列表算没勾满）。"""
    items = list(items)
    return bool(items) and all(selected.get(b, False) for b in items)


def select_toggle(selected: dict[str, bool], items) -> bool:
    """一个按钮两种结果：没勾满就全勾上（True），勾满了就全取消（False）。"""
    return not all_ticked(selected, items)


SCOPE_MODES = ("选中稿件", "本号全部稿件", "全部账号")
TIERS = ("继续读（接上次）", "日（今天）", "周（最近 7 天）", "月（最近 30 天）",
         "自定义区间", "全量（从头读）")
KINDS = ("评论", "弹幕", "两者")


def day_start(offset_days: int = 0) -> int:
    """本地时间的今天零点，往前推 offset_days 天。"""
    t = time.localtime()
    base = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    return int(base - offset_days * 86400)


def parse_day(text: str, end_of_day: bool = False) -> int:
    """把 2026-11-01 这种输入换成时间戳；空串返回 0；格式不对抛 ValueError。"""
    s = str(text or "").strip()
    if not s:
        return 0
    t = time.mktime(time.strptime(s, "%Y-%m-%d"))
    return int(t + (86399 if end_of_day else 0))


class ChainJob:
    """两个扫描任务串起来跑（先评论、后弹幕），对外表现得像是一个 job。"""

    def __init__(self, *jobs) -> None:
        self.jobs = jobs

    def cancel(self) -> None:
        for j in self.jobs:
            try:
                j.cancel()
            except Exception:
                pass

    def build_engine(self):
        return self.jobs[0].build_engine() if self.jobs else []


def delete_candidates(rows: list[Row], checked: list[Row],
                      whitelist=None) -> tuple[list[Row], str, int]:
    """决定这次到底删哪些（纯函数，便于单测）。

    勾选优先：只要勾了行，就删勾的，不管规则有没有命中；
    一行没勾，才退回到「判定=不正常」的全部结果。

    whitelist 给了就用**当前**白名单再挡一遍 —— 扫描之后才加进白名单的
    UID，库里 skip_reason 还是空的，不补这一步就会被删掉。
    返回 (可删的行, 范围说明, 被白名单挡下的条数)。
    """
    blocked = 0

    def usable(row: Row) -> bool:
        nonlocal blocked
        if row.result in ("ok",):
            return False
        # 扫描时被跳过的（skip_reason 只来自白名单），拿到当前白名单就以它为准：
        # 用户把 UID 从白名单里删掉，意思就是「现在允许处理」，不能被一条过期
        # 标记永久锁死。没给白名单时才退回按旧标记保守挡下。
        # 这和数据页 db_delete_candidates 是同一条口径。
        if row.skip_reason and whitelist is None:
            return False
        if whitelist is not None:
            hit = whitelist.blocked(row.uid, row.uname,
                                   row.dmid if row.kind == "danmaku" else row.rpid)
            if hit:
                blocked += 1
                return False
        return True

    if checked:
        # 勾了就以勾选为准；勾的全被白名单/已删挡掉，就一条都不删，
        # 绝不偷偷退回「删全部命中」——那太危险。
        return [r for r in checked if usable(r)], "勾选的", blocked
    return [r for r in rows if r.abnormal and usable(r)], "判定=不正常的", blocked


def db_delete_candidates(recs: list[dict], whitelist=None):
    """数据页选中的库记录 → 到底删哪些（纯函数，便于单测）。

    白名单用**当前**那份再挡一遍：扫描之后才加进白名单的 UID，
    库里 skip_reason 还是空的，不补这一步就会被删掉。
    返回 (可删的 Row, 白名单挡下, 已删过, 缺标识, [(谁, 为什么)] )。
    """
    usable: list[Row] = []
    blocked = already = noid = 0
    hits: list[tuple[str, str]] = []
    for d in recs:
        row = row_from_db(d)
        ident = row.dmid if row.kind == "danmaku" else row.rpid
        if ident <= 0 or not row.bvid:
            noid += 1
            continue
        if str(row.result or "") == "ok":
            already += 1
            continue
        why = whitelist.blocked(row.uid, row.uname, ident) if whitelist else ""
        if why:
            blocked += 1
            hits.append((str(row.uname or row.uid), str(why)))
            continue
        usable.append(row)
    return usable, blocked, already, noid, hits


def sort_text(text: str) -> bytes:
    """中文排序键：GBK 字节序对常用汉字近似等于拼音序（比 Unicode 码位直观）。"""
    raw = str(text or "").lower()
    try:
        return raw.encode("gbk", "ignore")
    except Exception:
        return raw.encode("utf-8", "ignore")


def content_units(text: str) -> int:
    """按内容算预览文本框宽度（汉字占 2 格），让配图紧贴文字而不是被顶到窗口最右边。"""
    best = 0
    for line in (text or "").split("\n") or [""]:
        unit = 0
        for ch in line:
            unit += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        best = max(best, unit)
    return max(12, min(best + 2, 62))


def rank_sort_key(field: str, item: dict[str, Any]) -> tuple[int, int]:
    """排行窗口的排序键：时长按秒数、发布按时间戳，其余按数值；同名再按评论数兜底。"""
    if field == "length":
        lead = cover.parse_duration(item.get("length", ""))
    elif field == "pub":
        lead = int(item.get("created") or 0)
    else:
        lead = int(item.get(field) or 0)
    return (lead, int(item.get("comment") or 0))


def filter_videos(items: list[dict], keyword: str = "",
                  sort: tuple[str, bool] | None = None,
                  only_replied: bool = False,
                  only_danmaku: bool = False) -> list[dict]:
    """稿件列表的筛选与排序（纯函数，便于单测）。

    only_replied / only_danmaku 两个开关是**并集**关系（用户 2026-12-08 定的）：
    两个都勾时显示「有评论 **或** 有弹幕」的稿件，而不是只留两者都有的。
    原因很实际——344 个稿件里只有 6 个有弹幕，交集会把列表压到几乎看不见。
    """
    key = (keyword or "").strip().lower()

    def keep(item: dict) -> bool:
        if key and key not in str(item.get("title", "")).lower() \
                and key not in str(item.get("bvid", "")).lower():
            return False
        has_reply = int(item.get("comment") or 0) > 0
        has_dm = int(item.get("danmaku") or 0) > 0
        if only_replied and only_danmaku:
            return has_reply or has_dm
        if only_replied:
            return has_reply
        if only_danmaku:
            return has_dm
        return True

    result = [item for item in items if keep(item)]
    if sort:
        field, reverse = sort
        keys = {
            "title": lambda i: sort_text(i.get("title", "")),
            "reply": lambda i: int(i.get("comment") or 0),
            "danmaku": lambda i: int(i.get("danmaku") or 0),
            "play": lambda i: int(i.get("play") or 0),
            "length": lambda i: cover.parse_duration(i.get("length", "")),
            "pub": lambda i: int(i.get("created") or 0),
        }
        if field in keys:
            result = sorted(result, key=keys[field], reverse=reverse)
    return result


def login_status_text(me: dict | None, at: str = "") -> str:
    """登录状态栏文案（纯函数，便于单测）。"""
    if not me:
        return "未登录"
    name = me.get("uname") or "（未知）"
    mid = me.get("mid") or 0
    level = me.get("level")
    tail = f"，Lv{level}" if level else ""
    stamp = f" · 校验于 {at}" if at else ""
    return f"已登录：{name}（UID {mid}{tail}）{stamp}"


def _fmt_sec(sec: float) -> str:
    """把秒数说成人话：45s / 3分12秒 / 1小时4分（英文按 s / m / h 走）。"""
    sec = max(0.0, float(sec))
    if is_en():
        if sec < 60:
            return f"{sec:.0f}s"
        if sec < 3600:
            return f"{int(sec // 60)}m{int(sec % 60)}s"
        return f"{int(sec // 3600)}h{int(sec % 3600 // 60)}m"
    if sec < 60:
        return f"{sec:.0f}秒"
    if sec < 3600:
        return f"{int(sec // 60)}分{int(sec % 60)}秒"
    return f"{int(sec // 3600)}小时{int(sec % 3600 // 60)}分"


def looks_like_login_expired(message: str) -> bool:
    """这条报错是不是「Cookie 失效 / 未登录」导致的（纯函数，便于单测）。"""
    text = (message or "").lower()
    keys = ("-101", "未登录", "账号未登录", "csrf", "-111", "登录已过期", "请先登录")
    return any(k.lower() in text for k in keys)


class QrLoginPanel(ttk.Frame):
    """内嵌在主窗口「账号」页的扫码面板：本地画二维码，后台每 2 秒问一次状态。

    不再弹独立小窗，二维码就长在账号页里，不挡面板、不会被别的窗口盖住。
    用独立的匿名会话走通行证接口，登录成功才把 Cookie 交给主程序，
    这样中途关掉面板不会污染当前登录态。
    """

    CANVAS = 236
    QUIET = 4

    def __init__(self, app: "App", master: tk.Misc) -> None:
        super().__init__(master, style="Card.TFrame")
        self.app = app
        C = theme.C
        self.configure(borderwidth=0)

        self.session = Session()
        self.ticket: login.QrTicket | None = None
        self._stop = threading.Event()
        self._events: queue.Queue = queue.Queue()
        self._closed = False

        ttk.Label(self, text=tr("用手机客户端扫一扫即可登录"), style="CardMuted.TLabel",
                  wraplength=136, justify="left").pack(
            anchor="w", padx=10, pady=(8, 6))

        self.canvas = tk.Canvas(
            self, width=self.CANVAS, height=self.CANVAS,
            bg="white", highlightthickness=1, highlightbackground=C["line"],
        )
        self.canvas.pack(padx=10)

        self.lbl = ttk.Label(self, text=tr("正在获取二维码…"), style="Card.TLabel",
                             wraplength=140, justify="left")
        self.lbl.pack(anchor="w", padx=10, pady=(8, 2))

        ttk.Label(
            self,
            text=tr("打开手机客户端 → 右上角「扫一扫」→ 确认登录"),
            style="Hint.TLabel", wraplength=140, justify="left",
        ).pack(anchor="w", padx=10, pady=(0, 8))

        btns = ttk.Frame(self, style="Card.TFrame")
        btns.pack(anchor="w", padx=10, pady=(0, 10))
        ttk.Button(btns, text=tr("刷新二维码"), command=self.restart).pack(side="left")
        ttk.Button(btns, text=tr("收起"), command=self.close).pack(side="left", padx=6)

        self._pump_id = None

    def _font(self) -> tuple[str, int]:
        try:
            return _pick_font()
        except Exception:
            return ("TkDefaultFont", 10)

    # ------------------------------------------------------------------
    def restart(self) -> None:
        self._stop_qr()
        self._stop = threading.Event()
        self.ticket = None
        self.canvas.delete("all")
        self._set_text("正在获取二维码…", "#333")
        stop = self._stop

        def work() -> None:
            try:
                ticket = login.generate(self.session)
            except BiliError as exc:
                self._events.put(("error", f"获取二维码失败：{exc}"))
                return
            except Exception as exc:
                self._events.put(("error", f"获取二维码异常：{exc}"))
                return
            self._events.put(("ticket", ticket))

            while not stop.is_set():
                try:
                    status = login.poll(self.session, ticket.key)
                except BiliError as exc:
                    self._events.put(("error", f"轮询失败：{exc}"))
                    return
                except Exception as exc:
                    self._events.put(("error", f"轮询异常：{exc}"))
                    return
                if stop.is_set():
                    return
                self._events.put(("status", status))
                if status.done:
                    return
                stop.wait(login.POLL_INTERVAL)

        self._thread = threading.Thread(target=work, daemon=True)
        self._thread.start()

    def _stop_qr(self) -> None:
        if getattr(self, "_stop", None) is not None:
            self._stop.set()

    def _set_text(self, text: str, color: str = "#333") -> None:
        # 扫码占位文案有的来自 login.STATUS_TEXT（中文常量），这里统一过一遍词表
        self.lbl.config(text=tr(text), foreground=color)

    # ------------------------------------------------------------------
    def _pump(self) -> None:
        if self._closed:
            return
        try:
            while True:
                kind, payload = self._events.get_nowait()
                if kind == "ticket":
                    self.ticket = payload
                    self._draw(payload.url)
                    self._set_text(login.STATUS_TEXT[login.STATUS_WAITING], "#333")
                elif kind == "status":
                    self._on_status(payload)
                elif kind == "error":
                    self._set_text(str(payload), "#c0392b")
        except queue.Empty:
            pass
        self._pump_id = self.after(120, self._pump)

    def _on_status(self, status: login.QrStatus) -> None:
        if self._closed:
            return
        if status.status == login.STATUS_OK:
            self._set_text("登录成功，正在校验…", "#1e8449")
            self.app.apply_credential(
                status.cookies,
                buvid3=self.session.buvid3,
                buvid4=self.session.buvid4,
            )
            self.after(900, self.close)
        elif status.status == login.STATUS_SCANNED:
            self._set_text(login.STATUS_TEXT[login.STATUS_SCANNED], "#1a5276")
        elif status.status == login.STATUS_EXPIRED:
            self._set_text("二维码已过期，自动换一张…", "#b9770e")
            self.after(600, self.restart)
        elif status.status == login.STATUS_ERROR:
            self._set_text(trf("登录失败：{e}", e=status.message), "#c0392b")
        else:
            self._set_text(login.STATUS_TEXT[login.STATUS_WAITING], "#333")

    def _draw(self, text: str) -> None:
        self.canvas.delete("all")
        try:
            matrix = qr.encode(text, ecc="M")
        except qr.QrError as exc:
            self._set_text(trf("二维码生成失败：{e}", e=exc), "#c0392b")
            return
        n = len(matrix)
        total = n + self.QUIET * 2
        scale = max(2, self.CANVAS // total)
        side = total * scale
        x0 = (self.CANVAS - side) // 2
        y0 = (self.CANVAS - side) // 2
        self.canvas.create_rectangle(x0, y0, x0 + side, y0 + side, fill="white", width=0)

        for row_index, row in enumerate(matrix):
            y = y0 + (row_index + self.QUIET) * scale
            x = 0
            while x < n:
                if not row[x]:
                    x += 1
                    continue
                start = x
                while x < n and row[x]:
                    x += 1
                # 同一行连续黑块画成一个矩形，快得多
                self.canvas.create_rectangle(
                    x0 + (start + self.QUIET) * scale, y,
                    x0 + (x + self.QUIET) * scale, y + scale,
                    fill="#111111", width=0,
                )

    def close(self) -> None:
        """收起面板：停掉轮询线程，然后从界面上摘下来（随时能再点开）。"""
        if self._closed:
            return
        self._closed = True
        self._stop_qr()
        try:
            if getattr(self, "_pump_id", None):
                self.after_cancel(self._pump_id)
        except Exception:
            pass
        try:
            self.session.close()
        except Exception:
            pass
        try:
            self.pack_forget()
        except Exception:
            pass

    def reopen(self) -> None:
        """重新露出面板并换一张新码（收起后再点「扫码登录」走这里）。"""
        self._closed = False
        if getattr(self, "_pump_id", None):
            try:
                self.after_cancel(self._pump_id)
            except Exception:
                pass
        self.pack(fill="both", expand=True)
        self.session = Session()          # 上次收起时已经 close 过，得换一个新的
        self._pump_id = self.after(120, self._pump)
        self.restart()


def _system_dark() -> bool:
    """系统当前是不是深色。Windows 看个人化设置，其它平台先按亮色。"""
    if not sys.platform.startswith("win"):
        return False
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        winreg.CloseKey(key)
        return int(value) == 0
    except Exception:
        return False



# 右上角人像图标打开的在线说明文档。
# 默认是作者自己维护的那份公开说明；你要换成自己的，写进 data/config.json 的
# "ui.doc_url" 就行，比改代码省事。别把带权限的内网/私有链接硬编码进来，
# 仓库是公开的，链接会跟着一起被看到。
DOC_URL = "https://ecnv48v1cvx6.feishu.cn/wiki/Fa1KwwTPtiZVVTkm7wFcoO3Vnpg"
DOC_URL_KEY = "ui.doc_url"

class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.cfg = Config()
        try:
            dataguide.ensure_guide()   # 数据目录先看我说明：启动自动检查，误删会补回
        except Exception:
            pass
        # 语言要在建任何控件之前定下来：界面文案在 _build_ui 里就写死了
        i18n.set_language(self.cfg.get("ui.language", "auto"))
        self.title(trf("评论区管家 v{ver} · UP 主自用版", ver=__version__))
        self.geometry(self.cfg.get("ui.window", "1280x1000"))
        self.minsize(1180, 700)   # 结果工具栏一行放下 11 个按钮的最小宽度，再窄就会挤掉「清空结果」

        self.session: Session | None = None
        self.me: dict[str, Any] | None = None
        self.videos: list[dict[str, Any]] = []
        self.video_items: dict[str, str] = {}      # bvid -> iid
        self.video_selected: dict[str, bool] = {}
        self._video_len: dict[str, str] = {}       # bvid -> 时长原文
        self._cover_files: dict[str, str] = {}     # bvid -> 本地封面路径
        self._cover_thumb: dict[tuple[str, bool], Any] = {}   # (bvid, 勾选态) -> PhotoImage
        self._cover_tried: set[str] = set()        # 试过的就不反复重试，避免死循环
        self._cover_busy = False

        self.rows: list[Row] = []
        self.row_objs: dict[str, Row] = {}         # key -> Row
        self.tree_items: dict[str, str] = {}       # key -> iid

        self.queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.thread: threading.Thread | None = None
        self.job: ScanJob | DeleteJob | None = None
        self._count_dirty = False       # 「共 N 条」标签的攒批刷新标志
        # 轮扫：一个后台线程串着跑多个号，换号间隙没有 job，靠这个标志才能停
        self._rotating = False
        self._rotate_stop = threading.Event()

        self._verifying = False
        self._verify_timer: str | None = None
        self._expired_warned = False

        self._font = _pick_font()
        theme.set_dark(self._want_dark())
        self._setup_style()
        self._init_db()
        self._build_ui()
        _localize(self)          # 建完扫一遍：把静态中文文案换成当前语言
        self._apply_column_cfg()  # 结果表的列顺序 / 显隐：上次存下来的
        self._setup_translate()   # 自动翻译（默认关，设置里打开）
        self._load_config_to_ui()
        # 启动自检：有 Cookie 就先确认它还有效，没效直接标红让你重扫
        self.after(200, self.auto_verify_start)
        self._clean_timer: str | None = None
        self.after(5000, self._housekeeping_tick)
        self.after(120, self._fit_window)
        self._poll_id = self.after(80, self._poll_queue)
        self._poll_beat: float = time.time()
        # 任务看门狗：线程已经结束却一直没回话时，把状态条复位（别永远停在「准备中」）
        self._idle_checks: int = 0
        self._watch_id: str | None = None
        self.after(2000, self._watch_job)
        self._theme_id = self.after(4000, self._watch_theme)
        self.after(300, self._sync_titlebar)
        # 每天自动扫描的看门狗：启动两秒后开始，每 60 秒问一次「到点没」
        self._auto_busy: bool = False
        self._daily_id: str | None = None
        self._daily_last_mark: str = ""
        # Windows 计划任务（关闭软件后由系统到点拉起 --daily）
        self._autostart_registered: bool | None = None
        self._autostart_supported: bool | None = None
        self._autostart_time: str = ""
        self._autostart_error: str = ""
        self._autostart_busy = False
        self._housekeeping_id: str | None = None
        self.after(800, self._autostart_bootstrap)
        self.after(2000, self._daily_tick)
        self.bind("<Map>", self._on_map_theme, add="+")
        self._del_progress: dict[str, Any] = {}
        self.verdict_src: str = ""      # 判定被哪个文件覆盖过（空=按规则算）
        self._drop_ready = False
        self._install_hotkeys()
        self._arm_drop()      # 结果表挂拖放：CSV 拖进去就等于点了「导回判定」

    # ==================================================================
    # 快捷键
    # ==================================================================
    def _text_focus(self) -> bool:
        """焦点在输入框/文本框里时，字母类快捷键要让位给正常输入。"""
        w = self.focus_get()
        while w is not None:
            try:
                if w.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):
                    return True
            except Exception:
                pass
            w = getattr(w, "master", None)
        return False

    def _on_work_page(self) -> bool:
        """结果表所在的那一页是不是当前页。字母键只在工作台页生效。"""
        try:
            page = self.notebook.current()
            cur: object | None = self.tv_rows
            while cur is not None:
                if cur is page:
                    return True
                cur = getattr(cur, "master", None)
        except Exception:
            pass
        return False

    def _rows_focus(self) -> bool:
        """焦点在结果表里，或者干脆就站在工作台这一页（点过按钮也别失灵）。"""
        w = self.focus_get()
        if w is not None:
            cur: object | None = w
            while cur is not None:
                if cur is self.tv_rows:
                    return True
                cur = getattr(cur, "master", None)
        return self._on_work_page()

    def _install_hotkeys(self) -> None:
        """全局快捷键：按站的这套来。字母键只在工作台页、输入框外生效。"""
        def hot(seq: str, fn, work_only: bool = True,
                plain: bool = False) -> None:
            def wrapper(event=None):
                if self._text_focus():
                    return None
                if work_only and not self._on_work_page():
                    return None
                # plain=True 的键：带 Ctrl / Alt 时不算，避免 Ctrl+A 顺带触发 a
                if plain and event is not None and (getattr(event, "state", 0) & 0x000C):
                    return None
                fn()
                return "break"
            self.bind_all(seq, wrapper, add="+")

        # ---- 扫描 ----
        # F5 统一成「刷新」：数据页 F5 也是刷新，两页同一个键同一个意思。
        # 想扫描按 Q —— 扫描入口是工具栏那个「扫描」按钮（start_scan_any），
        # 它才认 范围 / 档位 / 类型 / 日期 / 上限 这几个下拉。
        hot("<F5>", self.refresh_videos)
        hot("<Key-q>", self.hot_scan, plain=True)          # Q 扫描；扫着时再按 = 停扫描
        hot("<Key-Q>", self.hot_scan, plain=True)
        hot("<Key-w>", self.hot_full_scan, plain=True)     # W 全量重扫
        hot("<Key-W>", self.hot_full_scan, plain=True)
        hot("<Key-e>", self.stop_scan, plain=True)         # E 停扫描（只停扫描）
        hot("<Key-E>", self.stop_scan, plain=True)
        # ---- 删除 ----
        hot("<F6>", lambda: self.start_delete(dry_run=True))
        # D / Delete 都走「批量删除」那条路：勾了删勾的，没勾就删命中的。
        # 以前 D 走的是 delete_selected_rows（一条没勾就弹提示），和按钮、和
        # 快捷键说明里写的「没勾就删命中」对不上。
        hot("<Key-d>", lambda: self.start_delete(dry_run=False), plain=True)
        hot("<Key-D>", lambda: self.start_delete(dry_run=False), plain=True)
        hot("<Key-s>", self.stop_delete, plain=True)       # S 停删除（只停删除）
        hot("<Key-S>", self.stop_delete, plain=True)
        # ---- 搜索框：和数据页一样，/ 和 Ctrl+F 跳过去 ----
        def _focus_rsearch():
            ent = getattr(self, "ent_rsearch", None)
            if ent is not None:
                try:
                    ent.focus_set()
                    ent.selection_range(0, "end")
                except Exception:
                    pass
        hot("<Key-slash>", _focus_rsearch, plain=True)
        hot("<Control-KeyPress-f>", _focus_rsearch)
        hot("<Control-KeyPress-F>", _focus_rsearch)
        # ---- 停止：任意页都能按，万一在别的页也想收手 ----
        hot("<Escape>", self.stop_job, work_only=False)
        # ---- 表格走位：焦点在哪张表就作用在哪张表 ----
        def table(rows_fn, videos_fn):
            def wrapper(event=None):
                if self._text_focus():
                    return None
                if not self._on_work_page():
                    return None
                if self._focus_in_videos():
                    videos_fn()
                else:
                    rows_fn()
                return "break"
            return wrapper

        self.bind_all("<Up>", table(lambda: self.tv_rows.move_sel(-1),
                                    lambda: self.video_move(-1)), add="+")
        self.bind_all("<Down>", table(lambda: self.tv_rows.move_sel(1),
                                      lambda: self.video_move(1)), add="+")
        # 稿件表翻页按"一页"算，就是当前「显示 N 行」那个数；结果表仍按 10 行
        self.bind_all("<Prior>", table(lambda: self.tv_rows.move_sel(-10),
                                       lambda: self.video_move(-self._video_rows())), add="+")
        self.bind_all("<Next>", table(lambda: self.tv_rows.move_sel(10),
                                      lambda: self.video_move(self._video_rows())), add="+")
        self.bind_all("<space>", table(lambda: self.tv_rows.toggle(),
                                       self.video_toggle), add="+")
        # ---- 其它 ----
        # Delete / Ctrl+D 只作用于结果表；焦点在稿件表上不跟着删评论，免得误删。
        # 和 D 一样走「批量删除」：勾了删勾的，没勾就删命中的。
        def _del_rows():
            if self._focus_in_videos():
                self.lbl_status.config(text=tr("Delete 只管结果表；稿件表里不删东西"))
                return
            self.start_delete(dry_run=False)
        hot("<Delete>", _del_rows)
        # Ctrl+A / Ctrl+E / Ctrl+D 走统一入口。Tk 在同一个 tag 上只执行"最具体"的
        # 那个绑定，泛 <KeyPress> 会被具体 pattern 压掉，所以这里把大小写两种 keysym
        # 都显式绑上（CapsLock 开着时 keysym 是大写），逻辑交给 _on_ctrl_key。
        for _seq in ("<Control-KeyPress-a>", "<Control-KeyPress-A>",
                     "<Control-KeyPress-e>", "<Control-KeyPress-E>",
                     "<Control-KeyPress-d>", "<Control-KeyPress-D>"):
            self.bind_all(_seq, self._on_ctrl_key, add="+")
        # F 只管结果表的「只显示命中」；稿件表的「只看有评论」走鼠标按钮
        def _f_only_hit():
            if self._focus_in_videos():
                self.lbl_status.config(
                    text=tr("稿件表用「只看有评论」按钮；F 只管结果表的「只显示命中」"))
                return
            self._hot_toggle_only_hit()
        hot("<Key-f>", _f_only_hit, plain=True)
        hot("<Key-F>", _f_only_hit, plain=True)

    def _focus_is_other_input(self) -> bool:
        """焦点在「别的」输入框里、而且里面有字 → Ctrl+A 让位给正常输入。

        例外：结果表正上方那个搜索框（ent_rsearch），在那里按 Ctrl+A 仍然是全选结果，
        因为在搜索框里全选文字没什么意义，而"筛完就全选"才是常见动作。
        """
        w = self.focus_get()
        if w is None:
            return False
        ent = getattr(self, "ent_rsearch", None)
        cur: object | None = w
        while cur is not None:
            if ent is not None and cur is ent:
                return False
            try:
                if cur.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):
                    try:
                        if str(cur.get()).strip():
                            return True
                    except Exception:
                        return True
            except Exception:
                pass
            cur = getattr(cur, "master", None)
        return False

    def _on_ctrl_key(self, event=None) -> str | None:
        """Ctrl+A / Ctrl+E / Ctrl+D 的统一入口，不挑大小写和 CapsLock 状态。"""
        state = getattr(event, "state", 0)
        if not (state & 0x0004) or (state & 0x0008):     # 必须有 Ctrl、且不是 AltGr
            return None
        key = (getattr(event, "keysym", "") or "").lower()
        if key == "a":
            if self._focus_is_other_input():
                return None
            if not self._on_work_page():                  # 在别的页也切过去，别让人觉得键坏了
                try:
                    self.notebook.select(self.tab_work)
                    self.update_idletasks()
                except Exception:
                    return None
            if self._focus_in_videos():                   # 焦点在稿件表 → 全选稿件
                self.video_select_all()
            else:
                self._select_all_rows()
            return "break"
        if self._text_focus() or not self._on_work_page():
            return None
        if key == "e":
            if self._focus_in_videos():
                self.export_videos()
            else:
                self.export_rows()
            return "break"
        if key == "d":
            if self._focus_in_videos():
                self.lbl_status.config(text=tr("Delete 只管结果表；稿件表里不删东西"))
                return "break"
            self.start_delete(dry_run=False)
            return "break"
        return None

    def _toggle_only_hit(self) -> None:
        """切结果表的「只显示命中」。"""
        self.var_only_hit.set(not self.var_only_hit.get())
        self._repopulate_rows()
        self.lbl_status.config(
            text=tr("只显示命中：开") if self.var_only_hit.get() else tr("只显示命中：关"))

    def _hot_toggle_only_hit(self, event=None):
        import time as _t
        if self._text_focus() or not self._on_work_page():
            return None
        now = _t.time()
        if now - getattr(self, "_toggle_t", 0.0) < 0.16:   # 挡住按住不放的自动重复
            return None
        self._toggle_t = now
        self._toggle_only_hit()
        return "break"

    def hot_scan(self) -> None:
        """Q：开始扫描；正扫着再按一次就停扫描；正在删就别乱开第二个任务。

        走的是工具栏「扫描」那条路（start_scan_any），范围 / 档位 / 类型 /
        日期 / 上限都按界面上的选法来 —— 以前这里直接调 start_scan，
        选「弹幕」或「全部账号」时按 Q 跑的还是老一套评论扫描。
        """
        if isinstance(self.job, ScanJob):
            self.stop_scan()
            return
        if isinstance(self.job, DeleteJob):
            self.log(tr("正在删评论，先按 S 停删除再扫描"), "warning")
            return
        self.start_scan_any()

    def hot_full_scan(self) -> None:
        """W：切到「全量（从头读）」档再扫（忽略断点，把老评论也拉一遍）。"""
        if isinstance(self.job, ScanJob):
            self.stop_scan()
            return
        if isinstance(self.job, DeleteJob):
            self.log(tr("正在删评论，先按 S 停删除再扫描"), "warning")
            return
        # W = 全量重扫：直接切到「全量（从头读）」档（勾选框已经删掉了）
        self.var_tier.set(tr(TIERS[5]))
        self._on_tier_change()
        self.start_scan_any()

    def _on_map_theme(self, event) -> None:
        """窗口第一次上屏（以及恢复显示）时，标题栏才有机会被重画。"""
        if event.widget is self:
            self._sync_titlebar()

    def _fit_window(self) -> None:
        """内容比记住的窗口还高时自动撑高一点，别把预览区挤到屏幕外。"""
        try:
            self.update_idletasks()
            need = self.winfo_reqheight()
            avail = self.winfo_screenheight() - 90
            target = min(max(need, 700), avail)
            size = self.geometry().split("+")[0]
            width, height = size.split("x")
            if int(height) < target:
                self.geometry(f"{width}x{target}")
        except Exception:
            pass

    # ==================================================================
    # 外观
    # ==================================================================
    # ------------------------------------------------------------------
    # 深浅色
    # ------------------------------------------------------------------
    def _theme_mode(self) -> str:
        mode = str(self.cfg.get("ui.theme", "auto") or "auto").strip().lower()
        return mode if mode in ("auto", "light", "dark") else "auto"

    def _want_dark(self) -> bool:
        mode = self._theme_mode()
        if mode == "dark":
            return True
        if mode == "light":
            return False
        return _system_dark()

    def _on_theme_pick(self, _event=None) -> None:
        label = self.var_theme_label.get()
        # 下拉里显示的是译文，反查时中英文都比一遍
        show = getattr(self, "_theme_show", {})
        mode = next((k for k, v in show.items() if v == label), None)
        if mode is None:
            mode = next((k for k, v in self._theme_labels.items() if v == label), "auto")
        self.cfg.set("ui.theme", mode)
        self.cfg.save()
        self._apply_theme()

    def _apply_theme(self, force: bool = False) -> None:
        """换调色板 → 重装 ttk 样式 → 把 tk 控件上的旧色逐层换掉。"""
        dark = self._want_dark()
        if not force and dark == theme.is_dark():
            return
        old = dict(theme.C)
        theme.set_dark(dark)
        theme.install(self)
        self._repaint_tree(self, old)
        try:
            self.configure(bg=theme.C["canvas"])
        except Exception:
            pass
        self._refresh_rows_theme()
        self._sync_titlebar()
        page = getattr(self, "data_page", None)
        if page is not None:
            try:
                page.apply_theme()          # 数据页自己的 Data.Treeview 不跟 theme.install 走
            except Exception:
                pass
        try:
            self.notebook.paint_theme_button()
        except Exception:
            pass

    def _open_user_doc(self) -> None:
        """页签栏那个人像：打开在线使用说明（优先读配置里的私有地址）。"""
        url = str(self.cfg.get(DOC_URL_KEY, "") or "").strip() or DOC_URL
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception as exc:
            self.log(trf('打开说明文档失败：{v1}', v1=exc), "error")
            messagebox.showinfo(
                tr("使用说明"),
                trf("评论区管家 v{v1}\n\n可以手动打开这个地址：\n{v2}",
                    v1=__version__, v2=url))

    def _open_help(self) -> None:
        """页签栏那个问号：优先打开说明书，找不到才弹关于。"""
        import os
        base = Path(app_dir())
        for cand in (base.parent / "使用说明.txt", base / "使用说明.txt"):
            if cand.exists():
                try:
                    os.startfile(str(cand))
                    return
                except Exception:
                    break
        messagebox.showinfo(
            tr("关于"),
            trf("评论区管家 v{v1}\nUP 主自用版\n\n数据目录：{v2}\n外观可在「设置 → 外观」里改，也能点右上角月亮/太阳直接切。",
                v1=__version__, v2=app_dir()))

    # 搜索行右侧那行小字点开就是这个：带解释的完整版
    SHORTCUTS = [
        ("扫描", [
            ("Q", "扫描（按界面上选的范围 / 档位 / 类型 / 日期 / 上限来）；正在扫描时再按一次就停"),
            ("W", "全量重扫：先把档位切到「全量（从头读）」再扫，忽略增量断点"),
            ("E", "停止扫描"),
            ("F5", "刷新稿件列表（和数据页的 F5 一样，都是刷新）"),
        ]),
        ("删除", [
            ("F6", "演练删除（不真删）"),
            ("D / Delete / Ctrl+D", "批量删除：勾了删勾的，一条没勾就删「命中」的"),
            ("S", "停止删除"),
        ]),
        ("稿件表", [
            ("↑ / ↓", "上移 / 下移一个稿件"),
            ("PageUp / PageDown", "上翻 / 下翻一页"),
            ("空格", "勾选 / 取消勾选当前稿件"),
            ("Ctrl+点击", "点任意一列都能加选 / 减选"),
            ("Ctrl+A", "全选当前筛出来的稿件"),
            ("Ctrl+E", "导出稿件清单 CSV"),
            ("「只看有评论」", "工具栏上的按钮：把 0 评论的稿件藏起来（排序默认评论数从多到少）"),
        ]),
        ("结果表", [
            ("F", "切换「只显示命中」"),
            ("↑ / ↓", "上移一行 / 下移一行"),
            ("PageUp / PageDown", "上翻 / 下翻 10 行（约一页）"),
            ("空格", "勾选 / 取消勾选当前行"),
            ("Ctrl+点击", "文件管理器式加选 / 减选"),
            ("Ctrl+A", "全选结果（任何页都能按，CapsLock 开着也管用）"),
            ("/ 或 Ctrl+F", "跳到结果表上方的搜索框"),
        ]),
        ("其它", [
            ("Ctrl+E", "导出 CSV（焦点在稿件表时导出稿件清单）"),
            ("Esc", "停止当前任务（扫描或删除）"),
        ]),
    ]

    def _show_shortcuts(self) -> None:
        """快捷键说明窗：键位 + 一句话解释，省得记。"""
        C = theme.C
        old = getattr(self, "_shortcut_win", None)
        if old is not None:
            try:
                if old.winfo_exists():
                    old.lift()
                    old.focus_force()
                    return
            except Exception:
                pass
        win = tk.Toplevel(self)
        win.withdraw()
        win.title(tr("快捷键说明"))
        win.configure(bg=C["canvas"])
        win.resizable(False, False)

        body = tk.Frame(win, bg=C["canvas"], padx=18, pady=14)
        body.pack(fill="both", expand=True)
        tk.Label(body, text=tr("工作台快捷键"), bg=C["canvas"], fg=C["text"],
                 font=(self._font[0], 12, "bold")).pack(anchor="w")
        tk.Label(body,
                 text=tr("字母键只在「稿件与工作台」页生效；鼠标在输入框里打字时自动让位。"),
                 bg=C["canvas"], fg=C["text3"],
                 font=(self._font[0], 8)).pack(anchor="w", pady=(2, 10))

        grid = tk.Frame(body, bg=C["canvas"])
        grid.pack(fill="both", expand=True)
        row = 0
        for group, items in self.SHORTCUTS:
            tk.Label(grid, text=tr(group), bg=C["canvas"], fg=C["brand"],
                     font=(self._font[0], 9, "bold"),
                     ).grid(row=row, column=0, columnspan=2, sticky="w",
                            pady=(10 if row else 0, 3))
            row += 1
            for key, desc in items:
                tk.Label(grid, text=tr(key), bg=C["canvas"], fg=C["text2"],
                         font=(self._font[0], 9, "bold"), anchor="w", width=20,
                         ).grid(row=row, column=0, sticky="w", pady=1)
                tk.Label(grid, text=tr(desc), bg=C["canvas"], fg=C["text"],
                         font=(self._font[0], 9), anchor="w", justify="left",
                         ).grid(row=row, column=1, sticky="w", padx=(6, 0), pady=1)
                row += 1

        ttk.Button(body, text=tr("知道了"), style="Primary.TButton",
                   command=win.destroy).pack(anchor="e", pady=(12, 0))

        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        x = self.winfo_rootx() + max((self.winfo_width() - w) // 2, 0)
        y = self.winfo_rooty() + max((self.winfo_height() - h) // 3, 0)
        win.geometry(f"+{x}+{y}")
        try:
            theme.set_titlebar_dark(win, theme.is_dark(), True)
        except Exception:
            pass
        # 不用 transient()：从属窗口的标题栏不吃 DWM 深色开关（会留一条白边），置顶 + grab 代替
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        win.deiconify()
        self._shortcut_win = win
        try:
            win.grab_set()
        except Exception:
            pass

    def _sync_titlebar(self) -> None:
        """标题栏在 Windows 上由系统画，得单独告诉它现在深还是浅。"""
        theme.set_titlebar_dark(self, theme.is_dark())

    def _toggle_theme(self) -> None:
        """点页签栏右上角那颗按钮：亮↔深 直接切，并固定下来。"""
        target = "light" if theme.is_dark() else "dark"
        self.cfg.set("ui.theme", target)
        self.cfg.save()
        try:
            self.var_theme_label.set(
                getattr(self, "_theme_show", self._theme_labels)[target])
        except Exception:
            pass
        self._apply_theme()

    def _repaint_tree(self, widget: tk.Misc, old: dict) -> None:
        """按「旧色值 → 同名新色值」把 tk 控件重刷一遍（ttk 由样式层管）。"""
        new = theme.C
        for opt in ("bg", "background", "highlightbackground", "highlightcolor",
                    "troughcolor", "selectbackground"):
            try:
                cur = str(widget.cget(opt)).lower()
            except Exception:
                continue
            for key, val in old.items():
                if val.lower() != cur:
                    continue
                if new.get(key, "").lower() != cur:
                    try:
                        widget.configure(**{opt: new[key]})
                    except Exception:
                        pass
                break
        for opt in ("fg", "foreground"):
            try:
                cur = str(widget.cget(opt)).lower()
            except Exception:
                continue
            for key in ("text", "text2", "text3", "ok", "warn", "bad",
                        "hit", "skip", "done", "blue", "brand"):
                if old.get(key, "").lower() == cur:
                    try:
                        widget.configure(**{opt: new[key]})
                    except Exception:
                        pass
                    break
        for child in widget.winfo_children():
            self._repaint_tree(child, old)

    def _refresh_rows_theme(self) -> None:
        """结果行是自绘的，按新色重画一遍；勾选状态保留。"""
        tv = getattr(self, "tv_rows", None)
        if tv is None:
            return
        C = theme.C
        keep = set()
        for iid in tv.get_children():
            if tv.item(iid, "text") == "☑":
                row = self._row_by_iid(iid)
                if row is not None:
                    keep.add(self._row_key(row))
        tv.tag_configure("hit", foreground=C["hit"], background=C["hit_bg"])
        tv.tag_configure("skip", foreground=C["skip"])
        tv.tag_configure("done", foreground=C["done"])
        try:
            self._repopulate_rows()
        except Exception:
            return
        for key in keep:
            iid = self.tree_items.get(key)
            if iid:
                tv.item(iid, text="☑")

    def _watch_theme(self) -> None:
        try:
            if self._theme_mode() == "auto" and _system_dark() != theme.is_dark():
                self._apply_theme()
                self.log(tr("系统切换了深浅色，界面已跟着换"))
        except Exception:
            pass
        try:
            self._theme_id = self.after(4000, self._watch_theme)
        except Exception:
            pass

    def _setup_style(self) -> None:
        """外观全交给 bcg.theme（颜色、字号、勾选框位图都在那儿）。"""
        theme.install(self)
        theme.set_window_icon(self)
        self.configure(bg=theme.C["canvas"])
        ttk.Style(self).configure(
            "Video.Treeview",
            rowheight=(THUMB_H + 12) if HAS_THUMB else 30)

    # ------------------------------------------------------------------
    def _logo_image(self):
        """标题栏左侧的小图标（有 Pillow 才画，没有就留白）。"""
        try:
            from PIL import Image
            path = theme.asset("app.png")
            if not path.exists():
                return None
            size = int(round(30 * (self.winfo_fpixels("1i") / 96.0)))
            im = Image.open(path).convert("RGBA").resize((size, size), Image.LANCZOS)
            key = ("logo", size)
            cache = getattr(self, "_logo_cache", {})
            if key not in cache:
                cache[key] = ImageTk.PhotoImage(im, master=self)
                self._logo_cache = cache
            return cache[key]
        except Exception:
            return None

    def _build_header(self) -> None:
        C = theme.C
        head = tk.Frame(self, bg=C["card"])
        head.pack(fill="x")

        left = tk.Frame(head, bg=C["card"])
        left.pack(side="left", padx=(14, 0), pady=6)
        logo = self._logo_image()
        if logo is not None:
            tk.Label(left, image=logo, bg=C["card"]).pack(side="left")
        else:
            tk.Label(left, text="B", bg=C["brand"], fg="#fff", font=(self._font[0], 13, "bold"),
                     width=2, height=1).pack(side="left")
        tk.Label(left, text=tr("评论区管家"), bg=C["card"], fg=C["text"],
                 font=(self._font[0], 13, "bold"), anchor="w").pack(side="left", padx=(8, 0))
        tk.Frame(self, bg=C["line"], height=1).pack(fill="x")

    def _init_db(self) -> None:
        """建库，并把 checkpoint.json 的老断点搬进 cursors（只搬一次）。

        老断点只有时间水位、没有页码，搬过来时 pn=0、done=1，
        语义等于「这个时间之前都读完了」，和升级前完全一致，不会触发重扫。
        """
        self.db = None
        self._db_error = ""
        self._db_note = ""
        try:
            self.db = dbmod.shared()
            if not self.cfg.get("ui.db_migrated", False):
                n = self.db.migrate_checkpoint(Checkpoint())
                self.cfg.set("ui.db_migrated", True)
                self.cfg.save()
                # 别在这里 print：打包成 GUI 程序时 sys.stdout 是 None，
                # print 会抛 AttributeError，把整个窗口拖崩（用户看到的就是「双击没反应」）
                self._db_note = f"migrated {n}"
        except Exception as exc:
            self._db_error = str(exc)
            self.db = None

    def _build_ui(self) -> None:
        C = theme.C
        # 品牌头已移除：把竖向空间全部留给功能内容

        status = tk.Frame(self, bg=C["card"])
        status.pack(side="bottom", fill="x")
        tk.Frame(status, bg=C["line"], height=1).pack(fill="x", side="top")
        srow = tk.Frame(status, bg=C["card"])
        srow.pack(fill="x", padx=16, pady=6)
        self.lbl_dot = tk.Label(srow, text="●", bg=C["card"], fg=C["ok"],
                                font=(self._font[0], 8))
        self.lbl_dot.pack(side="left")
        self.lbl_status = tk.Label(srow, text=tr("就绪"), bg=C["card"], fg=C["text2"],
                                   font=(self._font[0], 9), anchor="w")
        self.lbl_status.pack(side="left", padx=(6, 0))
        self.bar = ttk.Progressbar(srow, length=260, mode="determinate",
                                   style="Brand.Horizontal.TProgressbar")
        self.bar.pack(side="right")

        tv = theme.TabView(self, on_theme=self._toggle_theme,
                       on_help=self._open_help,
                       on_user=self._open_user_doc)
        tv.pack(fill="both", expand=True)
        self.notebook = tv
        host = tv.holder

        self.tab_account = tk.Frame(host, bg=C["canvas"])
        self.tab_work = tk.Frame(host, bg=C["canvas"])
        self.tab_data = tk.Frame(host, bg=C["canvas"])
        self.tab_report = tk.Frame(host, bg=C["canvas"])
        self.tab_rules = tk.Frame(host, bg=C["canvas"])
        self.tab_white = tk.Frame(host, bg=C["canvas"])
        self.tab_settings = tk.Frame(host, bg=C["canvas"])
        self.tab_log = tk.Frame(host, bg=C["canvas"])
        self.tab_agent = tk.Frame(host, bg=C["canvas"])

        for frame, label in (
            (self.tab_account, "账号"),
            (self.tab_work, "稿件与工作台"),
            (self.tab_data, "数据"),
            (self.tab_report, "统计"),
            (self.tab_rules, "规则"),
            (self.tab_white, "白名单"),
            (self.tab_settings, "设置"),
            (self.tab_log, "日志"),
            (self.tab_agent, "说人话操作"),
        ):
            tv.add(frame, label)

        self._build_account(self.tab_account)
        self._build_work(self.tab_work)
        self._build_data(self.tab_data)
        self._build_report(self.tab_report)
        self._build_rules(self.tab_rules)
        self._build_whitelist(self.tab_white)
        self._build_settings(self.tab_settings)
        self._build_log(self.tab_log)
        self._build_agent(self.tab_agent)

        # 切到「数据」页就重算一次：扫描可能在别的页签跑完了
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed, add="+")

    def _on_tab_changed(self, _evt=None) -> None:
        try:
            cur = str(self.notebook.select())
        except Exception:
            return
        if cur and cur == str(self.tab_data):
            self.refresh_data_page()
        if cur and cur == str(self.tab_report):
            try:
                self.report_page.refresh()
            except Exception:
                pass
        if cur and cur == str(self.tab_work):
            self._refresh_ck_label()

    # ---------------- 日报页 + 每天自动扫描 ----------------

    def _build_report(self, parent: tk.Misc) -> None:
        self.report_page = ReportPage(parent, self.db, self.cfg, host=self,
                                      on_scan=lambda: self.start_auto_scan("手动"))
        self.report_page.pack(fill="both", expand=True)

    def start_auto_scan(self, source: str = "定时") -> None:
        """跑一次自动化周期：回采 → 删除 → 扫描/日报 → 分片（或内置 AI）。

        真正的活全在 bcg.automation 里，这里只负责：别和正在跑的扫描打架、
        起线程、把日志丢回主线程。方法名沿用旧名，日报页「立即扫描」也走这里。
        """
        if self.job is not None:
            self.log(tr("有扫描正在跑，等它结束再自动扫"), "warning")
            return
        if getattr(self, "_auto_busy", False):
            self.log(tr("上一次自动扫描还没结束，跳过"), "warning")
            return
        self._auto_busy = True
        danmaku = bool(self.cfg.get("scan.daily_danmaku", True))
        session = self.session if (self.session and self.me) else None
        self.log(trf("自动化开始（{src}）：回采 → 删除 → 扫描/日报 → 分片/AI",
                     src=tr(source)))

        def emit(event: dict[str, Any]) -> None:
            if event.get("type") == "log":
                self.queue.put(event)

        def work() -> None:
            try:
                res = automation.run_auto(self.cfg, self.db, session=session,
                                          emit=emit, danmaku=danmaku)
            except Exception as exc:                # noqa: BLE001
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            self.queue.put({"type": "daily_done", "result": res})

        self._spawn(work, quiet=True)

    def _autostart_bootstrap(self) -> None:
        """启动时把已保存的「每天自动扫描」同步到 Windows 计划任务。

        只在开关打开时主动安装/更新；关闭状态只查询、不删除，避免临时数据目录
        或测试运行时误删真实计划任务。保存设置时才会按开关明确安装或移除。
        """
        if getattr(self, "lbl_autostart", None) is not None:
            self._refresh_autostart_label(checking=True)
        enabled = bool(self.cfg.get("scan.daily_enabled", False))
        hhmm = str(self.cfg.get("scan.daily_time", "03:00"))

        def work() -> None:
            try:
                if enabled:
                    res = autostart.sync(True, hhmm)
                else:
                    res = autostart.status()
            except Exception as exc:            # noqa: BLE001
                res = {"ok": False, "supported": autostart.supported(),
                       "registered": False,
                       "error": f"{type(exc).__name__}: {exc}"}
            self.queue.put({"type": "autostart_done", "result": res,
                            "silent": True})

        threading.Thread(target=work, daemon=True).start()

    def _autostart_apply_result(self, res: dict[str, Any]) -> None:
        """记下同步结果并刷新设置页上的计划任务状态。"""
        self._autostart_busy = False
        supported = res.get("supported")
        if supported is None:
            supported = autostart.supported()
        self._autostart_supported = bool(supported)
        if not self._autostart_supported:
            self._autostart_registered = False
            self._autostart_error = ""
            self._autostart_time = ""
            self._refresh_autostart_label()
            return
        if res.get("ok"):
            self._autostart_registered = bool(res.get("registered"))
            self._autostart_error = ""
            if self._autostart_registered:
                self._autostart_time = str(res.get("time") or "")
            else:
                self._autostart_time = ""
        else:
            self._autostart_error = str(res.get("error") or "同步失败")
            if "registered" in res:
                self._autostart_registered = bool(res.get("registered"))
        self._refresh_autostart_label()

    def _refresh_autostart_label(self, checking: bool = False) -> None:
        lbl = getattr(self, "lbl_autostart", None)
        if lbl is None:
            return
        C = theme.C
        supported = getattr(self, "_autostart_supported", None)
        registered = getattr(self, "_autostart_registered", None)
        if checking and registered is None and supported is None:
            lbl.config(text=tr("计划任务：正在检查…"), fg=C["text3"])
            return
        if supported is False:
            lbl.config(text=tr("计划任务：仅 Windows 支持后台计划任务"), fg=C["text3"])
            return
        err = str(getattr(self, "_autostart_error", "") or "")
        if err:
            lbl.config(text=trf("计划任务同步失败：{e}", e=err[:60]), fg=C["bad"])
            return
        enabled = bool(self.cfg.get("scan.daily_enabled", False))
        cur_time = str(self.cfg.get("scan.daily_time", "03:00"))
        if registered:
            shown = str(getattr(self, "_autostart_time", "") or cur_time)
            lbl.config(text=trf("计划任务：已注册（每天 {t}，关闭软件也会运行）",
                                t=shown), fg=C["ok"])
        elif enabled:
            lbl.config(text=tr("计划任务：未注册（保存设置或点「同步计划任务」）"),
                       fg=C["bad"])
        else:
            lbl.config(text=tr("计划任务：未注册（启用并保存后自动创建）"),
                       fg=C["text3"])

    def sync_autostart(self) -> None:
        """手动把当前设置同步到 Windows 计划任务。"""
        hm = daily.parse_hhmm(self.var_daily_time.get())
        if hm is None:
            messagebox.showwarning(tr("提示"), tr("扫描时间格式不对，要 HH:MM（24 小时制）"))
            return
        if getattr(self, "_autostart_busy", False):
            return
        self._autostart_busy = True
        enabled = bool(self.var_daily.get())
        hhmm = "%02d:%02d" % hm
        # 手动同步也把这几个自动化配置落盘，避免下次启动又按旧配置重注册/运行
        try:
            self.cfg.set("scan.daily_enabled", enabled)
            self.cfg.set("scan.daily_time", hhmm)
            self.cfg.set("scan.daily_danmaku", bool(self.var_daily_dm.get()))
            self._save_auto_config()
            self.cfg.save()
        except Exception:
            pass
        self._refresh_autostart_label(checking=True)
        self.lbl_autostart.config(text=tr("计划任务：正在同步…"), fg=theme.C["text3"])

        def work() -> None:
            try:
                res = autostart.sync(enabled, hhmm)
            except Exception as exc:            # noqa: BLE001
                res = {"ok": False, "supported": autostart.supported(),
                       "registered": False,
                       "error": f"{type(exc).__name__}: {exc}"}
            self.queue.put({"type": "autostart_done", "result": res,
                            "silent": False, "manual": True})

        threading.Thread(target=work, daemon=True).start()

    def _daily_tick(self) -> None:
        """每 60 秒看一眼：到点没、今天跑过没。"""
        try:
            enabled = bool(self.cfg.get("scan.daily_enabled", False))
            hhmm = str(self.cfg.get("scan.daily_time", "03:00"))
            if enabled and daily.due(self.db, hhmm):
                # Windows 计划任务已注册时由系统拉起无头 --daily，界面不再重复触发；
                # 未注册 / 非 Windows 时才退回软件内置定时器。
                if not self._autostart_registered:
                    if not autostart.supported() or self._autostart_registered is False:
                        self.start_auto_scan("定时")
            self._refresh_daily_label()
            self._refresh_autostart_label()
            # 计划任务在软件开着时也可能独立跑完：检测到上次结果变化就刷新统计页
            auto_last = automation.last_run(self.db) or {}
            last = daily.last_run(self.db) or {}
            mark = "|".join(
                [str(auto_last.get(k, "")) for k in
                 ("started", "finished", "ok", "comments", "danmaku", "error")]
                + [str(last.get(k, "")) for k in
                   ("started", "finished", "ok", "comments", "danmaku")])
            if self._daily_last_mark and mark != self._daily_last_mark \
                    and not self._auto_busy:
                try:
                    self.report_page.refresh()
                except Exception:
                    pass
            self._daily_last_mark = mark
        except Exception:
            pass
        finally:
            self._daily_id = self.after(60_000, self._daily_tick)

    def _daily_cfg_sync(self) -> None:
        """把定时那几个控件同步进内存配置：勾上马上生效，不必先点保存。"""
        try:
            self.cfg.set("scan.daily_enabled", bool(self.var_daily.get()))
            self.cfg.set("scan.daily_danmaku", bool(self.var_daily_dm.get()))
            hm = daily.parse_hhmm(self.var_daily_time.get())
            if hm is not None:
                self.cfg.set("scan.daily_time", "%02d:%02d" % hm)
            self._refresh_daily_label()
            self._refresh_autostart_label()
        except Exception:
            pass

    def _refresh_daily_label(self) -> None:
        lbl = getattr(self, "lbl_daily", None)
        if lbl is None:
            return
        auto_last = automation.last_run(self.db) or {}
        last = auto_last or (daily.last_run(self.db) or {})
        if not last:
            lbl.config(text=tr("自动化：还没跑过"), foreground=theme.C["text3"])
            self._refresh_auto_mode()
            self._refresh_auto_progress()
            return
        ok = bool(last.get("ok"))
        if auto_last:
            exp = auto_last.get("export") or {}
            ai = auto_last.get("ai") or {}
            col = auto_last.get("collect") or {}
            dl = auto_last.get("delete") or {}
            ai_n = ai.get("applied", exp.get("rows", 0)) if (ai or exp) else 0
            del_n = dl.get("deleted", 0)
            if dl.get("dry_run"):
                del_txt = trf("演练 {n}", n=dl.get("would_delete", 0))
            else:
                del_txt = str(del_n)
            text = trf(
                "自动化：上次 {t} · {v} · 评论 {c} / 弹幕 {d} · 回采 {r} · AI/分片 {a} · 删除 {x}",
                t=last.get("started", "?"),
                v=tr("成功") if ok else tr("部分完成/失败"),
                c=last.get("comments", 0), d=last.get("danmaku", 0),
                r=col.get("applied", 0), a=ai_n, x=del_txt)
        else:
            text = trf("自动扫描：上次 {t} · {v} · 评论 {c} / 弹幕 {d}",
                       t=last.get("started", "?"),
                       v=tr("成功") if ok else tr("失败"),
                       c=last.get("comments", 0), d=last.get("danmaku", 0))
        if not ok and last.get("error"):
            text += f"（{str(last['error'])[:60]}）"
        lbl.config(text=text,
                   foreground=theme.C["ok"] if ok else theme.C["bad"])
        self._refresh_auto_mode()
        self._refresh_auto_progress()

    def _current_ai_tool(self) -> tuple[str, str]:
        """当前设置页选中的 AI 复核工具（key, 显示名）。"""
        label = ""
        if hasattr(self, "var_ai_tool_label"):
            try:
                label = self.var_ai_tool_label.get()
            except Exception:
                label = ""
        key = getattr(self, "_ai_tool_show", {}).get(label)
        if key is None:
            key = automation.ai_tool_key(self.cfg)
        custom = ""
        if hasattr(self, "var_ai_tool_name"):
            try:
                custom = self.var_ai_tool_name.get().strip()
            except Exception:
                custom = ""
        if key == "custom":
            name = custom or tr("其他 AI 工具")
        else:
            name = tr(self._ai_tool_labels.get(key, "豆包"))
        return key, name

    def _on_ai_tool_change(self, _event=None) -> None:
        key, _name = self._current_ai_tool()
        try:
            self.cfg.set("auto.ai_tool", key)
            self.cfg.set("auto.ai_tool_name", self.var_ai_tool_name.get().strip())
        except Exception:
            pass
        self._refresh_ai_tool_ui()
        self._refresh_auto_progress()

    def _current_prompt_mode(self) -> tuple[str, str]:
        label = ""
        if hasattr(self, "var_prompt_mode_label"):
            try:
                label = self.var_prompt_mode_label.get()
            except Exception:
                label = ""
        key = getattr(self, "_prompt_mode_show", {}).get(label)
        if key is None:
            key = automation.prompt_mode(self.cfg)
        return key, tr(self._prompt_mode_labels.get(key, "全能版"))

    def _on_prompt_mode_change(self, _event=None) -> None:
        key, _name = self._current_prompt_mode()
        try:
            self.cfg.set("auto.prompt_mode", key)
        except Exception:
            pass
        self._refresh_ai_tool_ui()

    def _refresh_ai_tool_ui(self) -> None:
        """按选中的 AI 工具和提示词版本刷新设置页上的标题、说明和复制按钮。"""
        title_lbl = getattr(self, "lbl_ai_tool_title", None)
        if title_lbl is None:
            return
        key, name = self._current_ai_tool()
        mode_key, mode_name = self._current_prompt_mode()
        if key == "doubao":
            title_lbl.config(text=tr("豆包定时任务（AI 复核）"))
            self.lbl_doubao.config(
                text=tr("复制提示词，在豆包定时任务里选本机执行、时间设在扫描时间之后（如 04:00），"
                        "粘贴保存即可。豆包写完复核结果后会自动调用 --auto-collect 回采并删除。"))
            self.btn_ai_prompt.config(
                text=trf("复制豆包提示词（{mode}）", mode=mode_name))
        else:
            title_lbl.config(text=trf("{tool}定时任务（AI 复核）", tool=name))
            self.lbl_doubao.config(
                text=trf("复制提示词，粘贴到 {tool} 的定时任务/自动执行工具里，时间设在扫描时间之后"
                         "（如 04:00）。如果没有本机定时执行，也可以每次手动发给 {tool}。"
                         "完成后会调用 --auto-collect 回采并删除。", tool=name))
            self.btn_ai_prompt.config(
                text=trf("复制 {tool} 提示词（{mode}）", tool=name, mode=mode_name))
        mode_lbl = getattr(self, "lbl_prompt_mode", None)
        if mode_lbl is not None:
            mode_lbl.config(
                text=trf("当前提示词：{mode}（在「任务提示词」里切换）", mode=mode_name))

    def _refresh_auto_progress(self) -> None:
        """刷新自动化断点：扫描/分片/AI 复核启动与成功/回采/删除。"""
        labels = getattr(self, "_auto_step_labels", None)
        if not labels or self.db is None:
            return
        try:
            status = automation.pipeline_status(self.db, self.cfg)
        except Exception as exc:                # noqa: BLE001
            for lbl in labels.values():
                try:
                    lbl.config(text=f"读取自动化断点失败：{type(exc).__name__}: {exc}",
                               fg=theme.C["bad"])
                except Exception:
                    pass
            return
        C = theme.C
        words = {
            "done": ("完成", C["ok"]),
            "running": ("处理中", C["warn"]),
            "wait": ("等待", C["warn"]),
            "fail": ("失败", C["bad"]),
            "warn": ("注意", C["warn"]),
            "skip": ("跳过", C["text3"]),
        }
        _tool_key, tool_name = self._current_ai_tool()
        titles = {"scan": tr("扫描 / 日报"), "export": tr("自动分片"),
                  "doubao": trf("{tool}复核", tool=tool_name),
                  "collect": tr("自动回采"), "delete": tr("自动删除")}
        for step in status.get("steps") or []:
            key = step.get("key")
            lbl = labels.get(key)
            if lbl is None:
                continue
            word, color = words.get(step.get("state"), ("—", C["text3"]))
            line = f"{titles.get(key, key or '')} [{tr(word)}] {step.get('text') or ''}"
            if step.get("time"):
                line += f"（{step.get('time')}）"
            try:
                lbl.config(text=line, fg=color)
            except Exception:
                pass

    def _refresh_auto_mode(self) -> None:
        """把当前删除模式（演练 / 实际）写在自动化页，避免以为会自动真删。"""
        lbl = getattr(self, "lbl_auto_mode", None)
        if lbl is None:
            return
        try:
            dry = bool(self.var_dry.get())
        except Exception:
            dry = bool(self.cfg.get("delete.dry_run", True))
        if dry:
            lbl.config(text=tr("当前删除设置：演练模式（自动删除只演练，不会真删）；"
                               "要真删请到「删除」页关闭演练模式并保存。"),
                       fg=theme.C["warn"])
        else:
            lbl.config(text=tr("当前删除设置：实际删除（到期会真实删除判定不正常的"
                               "评论和弹幕，且不可恢复）。"),
                       fg=theme.C["bad"])

    def copy_doubao_prompt(self) -> None:
        """复制当前 AI 复核工具、当前版本的任务提示词（含复核目录、规则、回采命令）。"""
        self._on_ai_tool_change()
        self._on_prompt_mode_change()
        key, tool_name = self._current_ai_tool()
        _mode_key, mode_name = self._current_prompt_mode()
        try:
            text = automation.doubao_prompt(cfg=self.cfg)
        except Exception as exc:                    # noqa: BLE001
            messagebox.showerror(tr("复制失败"), f"{type(exc).__name__}: {exc}")
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
        except Exception as exc:                    # noqa: BLE001
            messagebox.showerror(tr("复制失败"), str(exc))
            return
        if key == "doubao":
            self.log(trf("豆包提示词（{mode}）已复制，请到豆包定时任务里选择本机执行并粘贴保存",
                         mode=mode_name))
            messagebox.showinfo(
                tr("已复制"),
                trf("豆包提示词已复制。\n\n在豆包定时任务里新建任务：\n"
                    "· 标题：{t}\n"
                    "· 执行环境：本机\n"
                    "· 时间：比扫描时间晚 30–60 分钟（如 04:00）\n"
                    "· 把刚复制的提示词粘贴到任务内容里即可。\n\n"
                    "提示词里已带本机复核目录和 --auto-collect 命令。",
                    t=automation.DOUBAO_TITLE))
            return
        self.log(trf("{tool}提示词已复制，请到 {tool} 里选择本机定时执行并粘贴保存",
                     tool=tool_name))
        messagebox.showinfo(
            tr("已复制"),
            trf("{tool}提示词已复制。\n\n在 {tool} 里新建定时任务/自动化：\n"
                "· 标题：{t}\n"
                "· 执行环境：本机\n"
                "· 时间：比扫描时间晚 30–60 分钟（如 04:00）\n"
                "· 粘贴刚复制的提示词并保存。\n\n"
                "提示词里已带本机复核目录和 --auto-collect 命令。"
                "没有本机定时执行功能时，也可以每次手动发给 {tool}。",
                tool=tool_name, t=automation.DOUBAO_TITLE))

    def _refresh_ck_label(self) -> None:
        """工作台上那行断点摘要：几个断点、有几个断在半路、最近读到哪页。"""
        lbl = getattr(self, "lbl_ck", None)
        if lbl is None:
            return
        try:
            rows = self.db.list_cursors(2000)
        except Exception:
            rows = []
        if not rows:
            lbl.configure(text=tr("还没有断点：第一次扫完就会记下来"))
            return
        half_rows = [r for r in rows
                     if not r.get("done") and int(r.get("pn") or 0) > 0]
        if half_rows:
            top = half_rows[0]
            tail = trf("断在半路的那条：{k} 停在第 {p} 页",
                       k=str(top.get("key", "")), p=int(top.get("pn") or 0))
        else:
            tail = tr("全部读完，下次只收新的")
        newest = max((int(r.get("ctime") or 0) for r in rows), default=0)
        if newest:
            tail += trf(" · 最新水位 {t}",
                        t=time.strftime("%Y-%m-%d %H:%M", time.localtime(newest)))
        lbl.configure(text=trf("断点 {n} 个 · 断在半路 {b} 个 · {t}",
                               n=len(rows), b=len(half_rows), t=tail))

    # ==================================================================
    # 1. 账号
    # ==================================================================
    def _build_account(self, parent: ttk.Frame) -> None:
        C = theme.C
        parent.configure(bg=C["canvas"])
        outer = tk.Frame(parent, bg=C["canvas"])
        outer.pack(fill="both", expand=True, padx=14, pady=(12, 10))
        self._qr_host = theme.Card(outer, title=tr("扫码登录"))   # 点了才出现
        left = tk.Frame(outer, bg=C["canvas"])
        left.pack(side="left", fill="both", expand=True)
        self._acc_left = left

        box = theme.Card(left, title=tr("登录凭证"))
        box.pack(fill="x")
        self.account_box = box
        self._qr_panel: QrLoginPanel | None = None
        body = box.body

        # ---- 多账号：一行下拉 + 切换 / 删除 ----
        acc_row = tk.Frame(body, bg=C["card"])
        acc_row.grid(row=0, column=0, columnspan=2, sticky="we", pady=(0, 10))
        tk.Label(acc_row, text=tr("账号"), bg=C["card"], fg=C["text2"],
                 font=(self._font[0], 10), width=16, anchor="w").pack(side="left")
        self._acc_mids: list[int] = []
        self.var_acc = tk.StringVar(value="")
        self.cb_acc = ttk.Combobox(acc_row, textvariable=self.var_acc,
                                   state="readonly", width=32)
        self.cb_acc.pack(side="left")
        ttk.Button(acc_row, text=tr("切换到此号"),
                   command=self._switch_account).pack(side="left", padx=(8, 0))
        ttk.Button(acc_row, text=tr("删除此号"),
                   command=self._remove_account).pack(side="left", padx=(6, 0))
        self.lbl_acc = tk.Label(acc_row, text="", bg=C["card"], fg=C["text3"],
                                font=(self._font[0], 9), wraplength=260,
                                justify="left")
        self.lbl_acc.pack(side="left", padx=(10, 0))

        tk.Label(body, text="SESSDATA", bg=C["card"], fg=C["text2"],
                 font=(self._font[0], 10), width=16, anchor="w").grid(
            row=1, column=0, sticky="w", pady=(0, 8))
        self.var_sess = tk.StringVar(value=self.cfg.get("account.sessdata", ""))
        ttk.Entry(body, textvariable=self.var_sess, width=64, show="*").grid(
            row=1, column=1, sticky="we", pady=(0, 8))

        tk.Label(body, text="bili_jct（csrf）", bg=C["card"], fg=C["text2"],
                 font=(self._font[0], 10), width=16, anchor="w").grid(
            row=2, column=0, sticky="w", pady=(0, 4))
        self.var_jct = tk.StringVar(value=self.cfg.get("account.bili_jct", ""))
        ttk.Entry(body, textvariable=self.var_jct, width=64).grid(
            row=2, column=1, sticky="we", pady=(0, 4))
        body.columnconfigure(1, weight=1)

        btns = tk.Frame(body, bg=C["card"])
        btns.grid(row=3, column=0, columnspan=2, sticky="we", pady=(8, 2))
        ttk.Button(btns, text=tr("扫码登录"), style="Primary.TButton",
                   command=self.qr_login).pack(side="left")
        ttk.Button(btns, text=tr("验证登录"), command=self.verify_login).pack(side="left", padx=8)
        ttk.Button(btns, text=tr("清空凭证"), command=self.clear_credential).pack(side="left")
        self.lbl_me = tk.Label(btns, text=tr("未登录"), fg=C["warn"], bg=C["card"],
                               font=(self._font[0], 9), anchor="w")
        self.lbl_me.pack(side="left", padx=(14, 0))

        tk.Frame(body, bg=C["line_soft"], height=1).grid(
            row=4, column=0, columnspan=2, sticky="we", pady=10)

        auto_row = tk.Frame(body, bg=C["card"])
        auto_row.grid(row=5, column=0, columnspan=2, sticky="w")
        self.var_auto_verify = tk.BooleanVar(
            value=bool(self.cfg.get("account.auto_verify", True)))
        self.chk_auto = ttk.Checkbutton(
            auto_row, text=tr("自动校验登录（启动自检 + 定时复查）"),
            variable=self.var_auto_verify, command=self._toggle_auto_verify,
            style="Card.TCheckbutton")
        self.chk_auto.pack(side="left")
        self.var_verify_interval = tk.StringVar(
            value=str(self.cfg.get("account.verify_interval", 10)))
        tk.Label(auto_row, text=tr("每"), bg=C["card"], fg=C["text2"]).pack(side="left", padx=(14, 4))
        ttk.Spinbox(auto_row, from_=1, to=120, width=4,
                    textvariable=self.var_verify_interval,
                    command=self._toggle_auto_verify).pack(side="left")
        tk.Label(auto_row, text=tr("分钟复查一次"), bg=C["card"], fg=C["text2"]).pack(side="left", padx=(4, 8))
        _auto_on = bool(self.cfg.get("account.auto_verify", True))
        self.lbl_auto_state = tk.Label(
            auto_row,
            text=(trf("已开启，每 {m} 分钟自动复查", m=self.var_verify_interval.get())
                  if _auto_on else tr("已关闭")),
            bg=C["card"], fg=C["ok"] if _auto_on else C["text3"],
            font=(self._font[0], 9))
        self.lbl_auto_state.pack(side="left")

        help_box = theme.Card(left, title=tr("怎么拿到这两个值"))
        help_box.pack(fill="both", expand=True, pady=(12, 0))
        cols = tk.Frame(help_box.body, bg=C["card"])
        cols.pack(fill="both", expand=True)

        steps = (
            "【推荐】点上面的「扫码登录」，用手机客户端扫一下，Cookie 自动填好。\n\n"
            "手动填的话：\n"
            "1. 用 Chrome / Edge 打开 bilibili.com 并确保已登录\n"
            "2. 按 F12 打开开发者工具，切到「应用程序 / Application」\n"
            "3. 左侧 Cookies → https://www.bilibili.com\n"
            "4. 找到 SESSDATA，复制它的 Value（含 %2C 是正常的）\n"
            "5. 找到 bili_jct，复制它的 Value（32 位十六进制）\n"
            "6. 粘贴到上面，点「验证登录」"
        )
        notes = (
            "这两串是什么：\n"
            "· SESSDATA 用于读取与删除，bili_jct 是 csrf 校验，删评论必须有它\n"
            "· Cookie 一般 1 个月左右过期，失效后重新扫码即可\n"
            "· 它们等于你的登录态，别发给别人；本工具只存在本地 data 目录"
        )
        backend = ("curl_cffi（已启用）" if has_curl_cffi()
                   else "requests（未装 curl_cffi，可选）")
        notes = tr(notes) + "\n\n" + trf("当前 HTTP 后端：{b}", b=tr(backend))
        tk.Label(cols, text=tr(steps), justify="left", anchor="nw", bg=C["card"],
                 fg=C["text2"], font=(self._font[0], 10), wraplength=540).grid(
            row=0, column=0, sticky="nw")
        tk.Label(cols, text=notes, justify="left", anchor="nw", bg=C["card"],
                 fg=C["text3"], font=(self._font[0], 9), wraplength=430).grid(
            row=0, column=1, sticky="nw", padx=(28, 0))
        self._refresh_account_list()

    def qr_login(self) -> None:
        """在账号页里展开扫码面板：第一次点建出来，之后点就是换一张新码。"""
        panel = getattr(self, "_qr_panel", None)
        # 右栏按固定宽度预留，否则英文长文案会把二维码挤到 139 px
        self._qr_host.configure(width=QrLoginPanel.CANVAS + 30)
        self._qr_host.pack_propagate(False)
        if panel is None:
            panel = QrLoginPanel(self, self._qr_host)
            panel.pack(fill="both", expand=True)
            self._qr_host.pack(side="right", fill="y", padx=(0, 12), pady=12, before=self._acc_left)
            self._qr_panel = panel
            panel.reopen()
            return
        if panel.winfo_ismapped():
            panel.restart()          # 已经展开，再点就当刷新
        else:
            self._qr_host.pack(side="right", fill="y", padx=(0, 12), pady=12)
            panel.reopen()

    # ---------- 多账号 ----------

    def _refresh_account_list(self) -> None:
        """把 accounts 列表刷进下拉框；标签写成「昵称 (mid) ← 当前」。"""
        items = accounts.list_accounts(self.cfg)
        cur = accounts.current(self.cfg)
        cur_mid = cur["mid"] if cur else 0
        labels: list[str] = []
        mids: list[int] = []
        for acc in items:
            name = acc["uname"] or tr("未命名")
            tag = f"{name} ({acc['mid']})"
            if acc["mid"] == cur_mid:
                tag += tr("  ← 当前")
            labels.append(tag)
            mids.append(acc["mid"])
        self._acc_mids = mids
        try:
            self.cb_acc["values"] = labels
            if labels:
                idx = mids.index(cur_mid) if cur_mid in mids else 0
                self.cb_acc.current(idx)
            else:
                self.var_acc.set("")
            self.lbl_acc.config(
                text=(trf("已存 {n} 个号", n=len(labels)) if labels
                      else tr("还没有号，扫码或填 Cookie 后自动入库")),
                fg=theme.C["text3"])
        except Exception:
            pass

    def _switch_account(self) -> None:
        idx = self.cb_acc.current()
        if idx < 0 or idx >= len(getattr(self, "_acc_mids", [])):
            messagebox.showinfo(tr("提示"), tr("先在上面选一个号"))
            return
        mid = self._acc_mids[idx]
        if int(self.cfg.get("account.mid", 0) or 0) == mid:
            self.log(tr("已经是这个号了"))
            return
        acc = accounts.activate(self.cfg, mid)
        if not acc:
            self.log(tr("切号失败：列表里找不到这个号"), "error")
            return
        self.cfg.save()
        self.var_sess.set(acc["sessdata"])
        self.var_jct.set(acc["bili_jct"])
        self.session = None
        self.me = None
        # 清空稿件表，免得看到上一个号的稿件
        try:
            self.videos.clear()
            self._render_videos()
        except Exception:
            pass
        self.log(trf('已切到 {v1}（UID {v2}），正在校验…', v1=acc['uname'] or acc['mid'], v2=mid))
        self._expired_warned = False
        api.reset_paged_channel()      # 换号了，让分页通道重新试一次
        self._verify(acc["sessdata"], acc["bili_jct"], silent=False)
        self._refresh_account_list()

    def _remove_account(self) -> None:
        idx = self.cb_acc.current()
        if idx < 0 or idx >= len(getattr(self, "_acc_mids", [])):
            messagebox.showinfo(tr("提示"), tr("先在上面选一个号"))
            return
        mid = self._acc_mids[idx]
        acc = accounts.find(self.cfg, mid)
        name = (acc or {}).get("uname") or mid
        if not messagebox.askyesno(
                tr("删除账号"),
                trf("从列表里删掉「{v1}」？\n\n只删本地保存的 Cookie，不影响平台账号本身。",
                    v1=name)):
            return
        accounts.remove(self.cfg, mid)
        self.cfg.save()
        self.var_sess.set(self.cfg.get("account.sessdata", ""))
        self.var_jct.set(self.cfg.get("account.bili_jct", ""))
        self.log(trf('已从列表删除 {v1}', v1=name))
        self._refresh_account_list()

    def apply_credential(self, cookies: dict[str, str],
                         buvid3: str = "", buvid4: str = "") -> None:
        """扫码成功后写入 Cookie 并校验（GUI 与 CLI 共用的一段）。"""
        sess = (cookies.get("SESSDATA") or "").strip()
        jct = (cookies.get("bili_jct") or "").strip()
        if not sess or not jct:
            self.log(tr("扫码返回的 Cookie 不完整（缺 SESSDATA 或 bili_jct），请重试"), "error")
            return
        self.var_sess.set(sess)
        self.var_jct.set(jct)
        self.cfg.set("account.sessdata", sess)
        self.cfg.set("account.bili_jct", jct)
        if buvid3:
            self.cfg.set("account.buvid3", buvid3)
        if buvid4:
            self.cfg.set("account.buvid4", buvid4)
        try:
            mid = int(cookies.get("DedeUserID") or 0)
        except ValueError:
            mid = 0
        if mid:
            self.cfg.set("account.mid", mid)
        self.cfg.save()
        self.log(tr("扫码登录成功，正在自动校验…"))
        self._expired_warned = False
        self._verify(sess, jct, silent=False)

    def verify_login(self) -> None:
        sess = self.var_sess.get().strip()
        jct = self.var_jct.get().strip()
        if not sess or not jct:
            messagebox.showwarning(tr("提示"), tr("SESSDATA 和 bili_jct 都需要填写"))
            return
        self.cfg.set("account.sessdata", sess)
        self.cfg.set("account.bili_jct", jct)
        self.cfg.save()
        self._expired_warned = False
        self._verify(sess, jct, silent=False)

    # ---------- 自动校验 ----------

    def auto_verify_start(self) -> None:
        """启动时后台自检一次：有 Cookie 就直接问平台「现在还是有效登录吗」。"""
        if not self.cfg.get("account.auto_verify", True):
            self._set_me_label("自动登录已关闭（去「账号」页可开）", "#b26a00")
            return
        if not self.cfg.get("account.sessdata") or not self.cfg.get("account.bili_jct"):
            self._set_me_label(tr("未登录：先扫码或填 Cookie"), "#b26a00")
            return
        # 让用户看见"在自动进行"，而不是干等一个「未登录」
        self._set_me_label("正在自动登录…", "#b26a00")
        self.log(tr("启动自动登录：正在校验 Cookie…"))
        self._verify(self.cfg.get("account.sessdata", ""),
                     self.cfg.get("account.bili_jct", ""),
                     silent=True, refresh=not self.me)

    def _toggle_auto_verify(self) -> None:
        on = bool(self.var_auto_verify.get())
        try:
            minutes = max(1, min(120, int(float(self.var_verify_interval.get() or 10))))
        except (TypeError, ValueError):
            minutes = 10
        self.var_verify_interval.set(str(minutes))
        self.cfg.set("account.auto_verify", on)
        self.cfg.set("account.verify_interval", minutes)
        self.cfg.save()
        try:
            self.lbl_auto_state.config(
                text=trf("已开启，每 {m} 分钟自动复查", m=minutes) if on else tr("已关闭"),
                fg="#1e7a3c" if on else "#777")
        except Exception:
            pass
        if on:
            self.log(trf('已开启自动校验登录，每 {v1} 分钟复查一次', v1=minutes))
            self.auto_verify_start()
        else:
            self.log(tr("已关闭自动校验登录"))
            self._cancel_verify_timer()

    def _schedule_verify(self) -> None:
        self._cancel_verify_timer()
        if not self.cfg.get("account.auto_verify", True):
            return
        try:
            minutes = float(self.cfg.get("account.verify_interval", 10) or 10)
        except (TypeError, ValueError):
            minutes = 10.0
        self._verify_timer = self.after(int(max(1.0, minutes) * 60_000), self._heartbeat)

    def _cancel_verify_timer(self) -> None:
        if getattr(self, "_verify_timer", None):
            try:
                self.after_cancel(self._verify_timer)
            except Exception:
                pass
            self._verify_timer = None

    def _heartbeat(self) -> None:
        """定时复查：悄悄跑，成功只更新时间戳，失败才标红提示。"""
        self._verify_timer = None
        if not self.cfg.get("account.auto_verify", True):
            return
        sess = self.cfg.get("account.sessdata", "")
        jct = self.cfg.get("account.bili_jct", "")
        if sess and jct:
            self._verify(sess, jct, silent=True, refresh=False)
        else:
            self._schedule_verify()

    def _set_me_label(self, text: str, color: str) -> None:
        try:
            self.lbl_me.config(text=tr(text), fg=color)
        except Exception:
            pass

    def _mark_login_expired(self, detail: str = "") -> None:
        """Cookie 失效：标红 + 日志 + 只弹一次窗，别每轮都打扰。"""
        self.session = None
        self.me = None
        self._set_me_label("登录已失效：点「扫码登录」重扫一次", "#c0392b")
        if not self._expired_warned:
            self._expired_warned = True
            tail = f"\n\n接口返回：{detail}" if detail else ""
            messagebox.showwarning(
                tr("登录已失效"),
                tr("平台提示当前 Cookie 不是有效登录（一般是过期了，或者换了设备/改了密码）。\n\n"
                   "点「扫码登录」用手机客户端扫一下，10 秒搞定，之后会自动校验。") + tail,
            )
        self.log(tr("登录校验失败：Cookie 已失效，需要重新扫码"), "error")

    def _verify(self, sess: str, jct: str, silent: bool = False,
                refresh: bool = True) -> None:
        if getattr(self, "_verifying", False):
            return
        self._verifying = True
        if not silent:
            self._set_me_label("校验中…", "#555")

        def work() -> None:
            try:
                session = Session(sessdata=sess, bili_jct=jct,
                                  buvid3=self.cfg.get("account.buvid3", ""),
                                  buvid4=self.cfg.get("account.buvid4", ""))
                session.ensure_buvid()
                me = api.get_nav(session)
                if not me or not me.get("mid"):
                    self.queue.put({"type": "login_expired",
                                    "message": tr("接口返回的不是有效登录态")})
                    return
                self.queue.put({"type": "login", "data": me, "session": session,
                                "refresh": refresh})
            except BiliError as exc:
                if looks_like_login_expired(str(exc)):
                    self.queue.put({"type": "login_expired", "message": str(exc)})
                else:
                    self.queue.put({"type": "login_failed",
                                    "message": trf("登录校验失败（网络或被拒绝）：{e}", e=exc)})
            except Exception as exc:
                self.queue.put({"type": "login_failed",
                                "message": trf("登录校验异常：{e}", e=exc)})
            finally:
                self.queue.put({"type": "verify_done"})

        self._spawn_verify(work)

    def _spawn_verify(self, target) -> None:
        """校验登录用独立线程：不占任务线程，扫描/删除在跑时也能复查。"""
        threading.Thread(target=target, daemon=True).start()

    def clear_credential(self) -> None:
        self.var_sess.set("")
        self.var_jct.set("")
        self.session = None
        self.me = None
        self._cancel_verify_timer()
        self._set_me_label("未登录", "#777")
        for key in ("sessdata", "bili_jct", "buvid3", "buvid4"):
            self.cfg.set(f"account.{key}", "")
        self.cfg.set("account.mid", 0)
        self.cfg.save()

    # ==================================================================
    # 2. 稿件与工作台
    # ==================================================================
    def _build_work(self, parent: ttk.Frame) -> None:
        C = theme.C
        parent.configure(bg=C["canvas"])

        host = tk.Frame(parent, bg=C["canvas"])
        host.pack(fill="both", expand=True, padx=12, pady=(4, 2))
        host.columnconfigure(0, weight=1)
        host.rowconfigure(1, weight=1)

        # ---- 稿件卡片 ----
        pv_card = theme.Card(host, title="", pad=10)
        toolbar = tk.Frame(pv_card.body, bg=C["card"])
        toolbar.pack(fill="x", pady=(0, 6))
        ttk.Button(toolbar, text=tr("刷新我的稿件"), style="Primary.TButton",
                   command=self.refresh_videos).pack(side="left")
        ttk.Button(toolbar, text=tr("手动加 BV"), command=self.add_bv_dialog).pack(side="left", padx=(8, 0))
        # 一个按钮干两件事：没勾满写「全选」，勾满了写「全不选」，省一格工具栏
        self.btn_vdsel = ttk.Button(toolbar, text=tr("全选"), command=self.video_select_all)
        self.btn_vdsel.pack(side="left", padx=(8, 0))
        # 稿件表两个筛选开关：默认都勾（并集），0 评论又 0 弹幕的稿件扫了也没东西可删
        self.var_video_only = tk.BooleanVar(value=True)
        ttk.Checkbutton(toolbar, text=tr("只看有评论"), variable=self.var_video_only,
                        style="Card.TCheckbutton",
                        command=self._on_video_only_btn).pack(side="left", padx=(8, 0))
        self.var_video_dm = tk.BooleanVar(value=True)
        ttk.Checkbutton(toolbar, text=tr("只看有弹幕"), variable=self.var_video_dm,
                        style="Card.TCheckbutton",
                        command=self._on_video_only_btn).pack(side="left", padx=(6, 0))
        # 未通过 / 已下架的稿件默认不在列表里（pubed 只有 344 个，拉起来 2.8 秒）；
        # 勾上就连 not_pubed 一起拉（1900+ 个，慢很多，但里面确实有带弹幕/评论的）
        self.var_video_all = tk.BooleanVar(value=False)
        ttk.Checkbutton(toolbar, text=tr("含未通过"), variable=self.var_video_all,
                        style="Card.TCheckbutton",
                        command=self.refresh_videos).pack(side="left", padx=(6, 0))
        # 封面单独一个开关：机器慢、或者只想看标题的时候可以关掉，列宽跟着收窄
        self.var_cover = tk.BooleanVar(value=bool(self.cfg.get("ui.show_cover", True)))
        ttk.Checkbutton(toolbar, text=tr("封面"), variable=self.var_cover,
                        style="Card.TCheckbutton",
                        command=self._on_cover_btn).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text=tr("排行"), command=self.show_rank).pack(
            side="left", padx=(8, 0))

        # 搜索框和「显示 N 行」单独一行：英文界面下按钮文案比中文长一半，
        # 挤在同一行里 pack 会把搜索框压成一条缝（框还在，框里什么都没有）。
        filter_bar = tk.Frame(pv_card.body, bg=C["card"])
        filter_bar.pack(fill="x", pady=(0, 6))

        search_box = tk.Frame(filter_bar, bg=C["line"], padx=1, pady=1)
        search_box.pack(side="left")
        inner = tk.Frame(search_box, bg=C["card"])
        inner.pack()
        tk.Label(inner, text="🔍", bg=C["card"], fg=C["text3"],
                 font=(self._font[0], 9)).pack(side="left", padx=(8, 0))
        self.var_search = tk.StringVar()
        entry = ttk.Entry(inner, textvariable=self.var_search, width=28, style="TEntry")
        entry.pack(side="left", pady=1)
        entry.bind("<KeyRelease>", lambda _e: self._render_videos())
        entry.bind("<Return>", lambda _e: self._render_videos())
        clear = tk.Label(inner, text="×", bg=C["card"], fg=C["text3"],
                         font=(self._font[0], 10), cursor="hand2")
        clear.pack(side="left", padx=(2, 6))
        clear.bind("<Button-1>", lambda _e: (self.var_search.set(""), self._render_videos()))
        tk.Label(filter_bar, text=tr("搜稿件标题 / BV"), bg=C["card"], fg=C["text3"],
                 font=(self._font[0], 9)).pack(side="left", padx=(8, 0))

        self.lbl_owned = tk.Label(filter_bar, text="", bg=C["card"], fg=C["text2"],
                                  font=(self._font[0], 9))
        self.lbl_owned.pack(side="right", padx=(10, 0))

        rowbox = tk.Frame(filter_bar, bg=C["card"])
        rowbox.pack(side="right", padx=(8, 2))
        tk.Label(rowbox, text=tr("显示"), bg=C["card"], fg=C["text2"],
                 font=(self._font[0], 9)).pack(side="left")
        self.var_vrows = tk.StringVar(value=str(self._video_rows()))
        cb = ttk.Combobox(rowbox, values=("1", "2", "3", "4", "5", "6"),
                          width=2, state="readonly", textvariable=self.var_vrows)
        cb.pack(side="left", padx=(4, 2))
        cb.bind("<<ComboboxSelected>>", self._on_video_rows)
        tk.Label(rowbox, text=tr("行"), bg=C["card"], fg=C["text2"],
                 font=(self._font[0], 9)).pack(side="left", padx=(0, 4))

        top = tk.Frame(pv_card.body, bg=C["card"])
        cols = ("title", "reply", "danmaku", "play", "length", "pub")
        self.tv_videos = ttk.Treeview(top, columns=cols, show="tree headings",
                                      height=self._video_rows(),
                                      style="Video.Treeview")
        self.tv_videos.heading("#0", text=tr("选"))
        self.tv_videos.column("#0", width=self._cover_col_w(),
                              anchor="center", stretch=False)
        self.video_sort: tuple[str, bool] | None = ("reply", True)   # 默认按评论数降序
        headers = (
            ("title", "稿件标题", 360),
            ("reply", "评论数", 76),
            ("danmaku", "弹幕数", 76),
            ("play", "播放", 76),
            ("length", "时长", 76),
            ("pub", "发布", 110),
        )
        for col, label, width in headers:
            self.tv_videos.heading(
                col, text=label, anchor="w" if col == "title" else "center",
                command=lambda c=col, t=label: self._sort_videos(c, t),
            )
            self.tv_videos.column(col, width=width, anchor="w" if col == "title" else "center")
        self._video_labels = {key: label for key, label, _w in headers}
        self._paint_video_headings()      # 一打开就显示「评论数 ▼」
        sb1 = ttk.Scrollbar(top, orient="vertical", command=self.tv_videos.yview)
        self.tv_videos.configure(yscrollcommand=sb1.set)
        self.tv_videos.pack(side="left", fill="both", expand=True)
        sb1.pack(side="right", fill="y", padx=(6, 0))
        self.tv_videos.bind("<Button-1>", self._on_video_click)
        self.tv_videos.bind("<Double-1>", self._on_video_double)
        top.pack(fill="x")
        pv_card.grid(row=0, column=0, sticky="ew", pady=(0, 4))

        # ---- 结果卡片 ----
        rs_card = theme.Card(host, title="", pad=10)

        # ---- 第一行：一个「扫描」主按钮，先选范围 / 档位 / 类型 ----
        self.var_scan_scope = tk.StringVar(value=tr(SCOPE_MODES[0]))
        # 默认档位从设置里来（设置页「默认读取档位」），工作台上随时可临时改
        try:
            _tier_i = int(self.cfg.get("scan.default_tier", 0) or 0)
        except Exception:
            _tier_i = 0
        if not 0 <= _tier_i < len(TIERS):
            _tier_i = 0
        self.var_tier = tk.StringVar(value=tr(TIERS[_tier_i]))
        self.var_kind = tk.StringVar(value=tr(KINDS[2]))
        self.var_since = tk.StringVar()
        self.var_until = tk.StringVar()
        self.var_max_rows = tk.StringVar(value="0")

        tool1 = tk.Frame(rs_card.body, bg=C["card"])
        tool1.pack(fill="x", pady=(0, 6))
        ttk.Button(tool1, text=tr("扫描"), style="ToolPrimary.TButton",
                   command=self.start_scan_any).pack(side="left")

        tk.Label(tool1, text=tr("范围"), bg=C["card"], fg=C["text2"],
                 font=theme.F["base"]).pack(side="left", padx=(12, 4))
        cb_scope = ttk.Combobox(tool1, textvariable=self.var_scan_scope,
                                width=theme.combo_width(12, *[tr(x) for x in SCOPE_MODES]),
                                state="readonly",
                                values=[tr(x) for x in SCOPE_MODES])
        cb_scope.pack(side="left")

        tk.Label(tool1, text=tr("档位"), bg=C["card"], fg=C["text2"],
                 font=theme.F["base"]).pack(side="left", padx=(12, 4))
        cb_tier = ttk.Combobox(tool1, textvariable=self.var_tier,
                               width=theme.combo_width(14, *[tr(x) for x in TIERS]),
                               state="readonly",
                               values=[tr(x) for x in TIERS])
        cb_tier.pack(side="left")
        cb_tier.bind("<<ComboboxSelected>>", lambda _e: self._on_tier_change())

        tk.Label(tool1, text=tr("类型"), bg=C["card"], fg=C["text2"],
                 font=theme.F["base"]).pack(side="left", padx=(12, 4))
        cb_kind = ttk.Combobox(tool1, textvariable=self.var_kind,
                               width=theme.combo_width(8, *[tr(x) for x in KINDS]),
                               state="readonly",
                               values=[tr(x) for x in KINDS])
        cb_kind.pack(side="left")

        # 日期只在「自定义区间」里有意义，其它档位置灰，免得以为填了会生效
        self.lbl_since = tk.Label(tool1, text=tr("从"), bg=C["card"], fg=C["text2"],
                                  font=theme.F["base"])
        self.lbl_since.pack(side="left", padx=(14, 4))
        self.ent_since = ttk.Entry(tool1, textvariable=self.var_since, width=11,
                                   state="disabled")
        self.ent_since.pack(side="left")
        attach_date_picker(self.ent_since, self.var_since)
        self.lbl_until = tk.Label(tool1, text=tr("到"), bg=C["card"], fg=C["text2"],
                                  font=theme.F["base"])
        self.lbl_until.pack(side="left", padx=(6, 4))
        self.ent_until = ttk.Entry(tool1, textvariable=self.var_until, width=11,
                                   state="disabled")
        self.ent_until.pack(side="left")
        attach_date_picker(self.ent_until, self.var_until)

        tk.Label(tool1, text=tr("上限"), bg=C["card"], fg=C["text2"],
                 font=theme.F["base"]).pack(side="left", padx=(12, 4))
        ttk.Entry(tool1, textvariable=self.var_max_rows, width=7
                  ).pack(side="left")
        tk.Label(tool1, text=tr("条（0 = 不限）"), bg=C["card"], fg=C["text3"],
                 font=theme.F["small"]).pack(side="left", padx=(4, 0))

        # ---- 第二行：整理、删除、导出；停止和列固定在右端 ----
        tool3 = tk.Frame(rs_card.body, bg=C["card"])
        tool3.pack(fill="x", pady=(0, 6))
        ttk.Button(tool3, text=tr("列"),
                   width=theme.button_width(tool3, tr("列"), 4, "Tool.TButton"),
                   style="Tool.TButton",
                   command=self.open_columns).pack(side="right", padx=(10, 0))
        ttk.Button(tool3, text=tr("批量选中"), style="Tool.TButton",
                   command=self._select_all_rows).pack(side="left")
        ttk.Button(tool3, text=tr("演练删除"), style="Tool.TButton",
                   command=lambda: self.start_delete(dry_run=True)).pack(
            side="left", padx=(8, 0))
        ttk.Button(tool3, text=tr("批量删除"), style="ToolDanger.TButton",
                   command=lambda: self.start_delete(dry_run=False)).pack(
            side="left", padx=(8, 0))

        tk.Frame(tool3, bg=C["line"], width=1, height=20).pack(
            side="left", padx=(12, 12), pady=4)
        ttk.Button(tool3, text=tr("导出 CSV"), style="Tool.TButton",
                   command=self.export_rows).pack(side="left")
        self.btn_import_verdict = ttk.Button(
            tool3, text=tr("导回判定"), style="Tool.TButton",
            command=self.import_verdicts)
        self.btn_import_verdict.pack(side="left", padx=(8, 0))
        ttk.Button(tool3, text=tr("清空结果"), style="Tool.TButton",
                   command=self.clear_rows).pack(side="left", padx=(8, 0))

        self.stop_box = tk.Frame(tool3, bg=C["card"])
        self.stop_box.pack(side="right")
        self.btn_stop_scan = ttk.Button(
            self.stop_box, text=tr("停止扫描"),
            width=theme.button_width(self.stop_box, tr("停止扫描"), 9, "Tool.TButton"),
            style="Tool.TButton",
            command=self.stop_scan)
        self.btn_stop_delete = ttk.Button(
            self.stop_box, text=tr("停止删除"),
            width=theme.button_width(self.stop_box, tr("停止删除"), 9, "ToolDanger.TButton"),
            style="ToolDanger.TButton",
            command=self.stop_delete)
        self.btn_stop_scan.pack(side="left")
        self.btn_stop_delete.pack(side="left", padx=(8, 0))

        # 跑删除时这里实时显示进度，底部状态栏在窗口最下面，容易看不见
        self.lbl_task = tk.Label(tool3, text="", bg=C["card"], fg=C["brand"],
                                 font=(self._font[0], 9), anchor="e", width=1)
        self.lbl_task.pack(side="right", padx=(10, 0))

        self.var_only_hit = tk.BooleanVar(value=False)   # 默认显示全部评论，命中的标红


        self.var_full_rescan = tk.BooleanVar(value=False)
        # 「从头重扫」不再是独立勾选框：档位里的「全量（从头读）」就是它。
        # 两个开关并存只会打架——勾了勾选框却选了「继续读」，到底听谁的？
        # 所以这里只留断点摘要，全量一律走档位。
        bar2 = tk.Frame(rs_card.body, bg=C["card"])
        bar2.pack(fill="x", pady=(0, 4))
        # 断点摘要：让人一眼知道「继续扫会从哪开始」，不用去翻日志
        self.lbl_ck = tk.Label(bar2, text="", bg=C["card"], fg=C["text3"],
                               font=(self._font[0], 9))
        self.lbl_ck.pack(side="left")
        self._refresh_ck_label()

        self.var_rsearch = tk.StringVar()
        rbox = tk.Frame(bar2, bg=C["card"])
        rbox.pack(side="left", padx=(18, 0))
        tk.Label(rbox, text="🔍", bg=C["card"], fg=C["text3"],
                 font=(self._font[0], 9)).pack(side="left", padx=(0, 4))
        rent = ttk.Entry(rbox, textvariable=self.var_rsearch, width=24)
        rent.pack(side="left", ipady=1)
        self.ent_rsearch = rent          # Ctrl+A 在结果搜索框里也要全选结果
        rent.bind("<KeyRelease>", lambda _e: self._repopulate_rows())
        self.lbl_count = tk.Label(bar2, text=trf("共 {total} 条 · 命中 {matched} 条",
                                                 total=0, matched=0), bg=C["card"],
                                  fg=C["text2"], font=(self._font[0], 9))
        self.lbl_count.pack(side="right")
        # 速查小字单独占一行：挤在 bar2 里会被「共 N 条」压扁，两头都被裁
        hint_row = tk.Frame(rs_card.body, bg=C["card"])
        hint_row.pack(fill="x", pady=(0, 4))
        # 「只显示命中」挪到这一行左侧：工具行已经塞满，放右边会被窗口裁掉
        ttk.Checkbutton(hint_row, text=tr("只显示命中"), variable=self.var_only_hit,
                        style="Card.TCheckbutton",
                        command=self._repopulate_rows).pack(side="left", padx=(2, 0))
        hint = tk.Label(hint_row,
                        text=tr("Q 扫描（再按停）· W 全量重扫 · F5 刷新稿件 · F6 演练 · D / Delete 删除 · E 停扫描 · S 停删除\n"
                                "↑↓ 走位 · 空格 勾选 · Ctrl+A 全选 · Ctrl+E 导出 · / 搜索 · F 只显示命中 · 两张表都认焦点 · 点这里看全部"),
                        justify="right", cursor="hand2", anchor="e",
                        bg=C["card"], fg=C["text2"], font=(self._font[0], 9))
        hint.pack(side="right", padx=(0, 2))
        hint.bind("<Button-1>", lambda _e: self._show_shortcuts())

        cols2 = ("acc", "vtitle", "bvid", "ctime", "uname", "media", "content",
                 "verdict", "hits", "action", "result", "floorrel", "rpid")
        self._data_cols = tuple(cols2)
        holder = tk.Frame(rs_card.body, bg=C["card"])
        holder.pack(fill="both", expand=True)
        # 自绘列表：一个单元格里能同时排评论文字和表情图
        self.tv_rows = CommentList(holder, columns=cols2)
        self.row_sort: tuple[str, bool] | None = None
        self._row_labels: dict[str, str] = {}
        for col, label in (
            ("acc", "账号"), ("vtitle", "稿件标题"), ("bvid", "BV"),
            ("ctime", "ctime"), ("uname", "用户"),
            ("media", "媒体"), ("content", "评论内容"), ("verdict", "判定"),
            ("hits", "命中规则"), ("action", "动作"), ("result", "结果"),
            ("floorrel", "楼层关系"), ("rpid", "rpid"),
        ):
            self._row_labels[col] = label
            self.tv_rows.heading(col, text=label,
                                 command=lambda c=col, t=label: self._sort_rows(c, t))
        self.tv_rows.tag_configure("hit", foreground=C["hit"], background=C["hit_bg"])
        self.tv_rows.tag_configure("skip", foreground=C["skip"])
        self.tv_rows.tag_configure("done", foreground=C["done"])
        self.tv_rows.grid(row=0, column=0, sticky="nsew")
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        self.tv_rows.on_columns_changed = self._on_columns_changed
        self.tv_rows.bind("<Button-1>", self._on_row_click)
        self.tv_rows.bind("<Double-1>", self._on_row_double)
        self.tv_rows.bind("<<TreeviewSelect>>", self._on_row_select)
        rs_card.grid(row=1, column=0, sticky="nsew")

        # ---- 评论原样预览（表情 / 配图）：贴底部一条，高度锁死 ----
        preview = theme.Card(host, title="", pad=10)
        pv_bar = tk.Frame(preview.body, bg=C["card"])
        pv_bar.pack(fill="x", pady=(0, 6))
        self.lbl_prev = tk.Label(pv_bar, text=tr("点上面任意一行，这里显示它原本的样子"),
                                 bg=C["card"], fg=C["text2"], font=(self._font[0], 9))
        self.lbl_prev.pack(side="left")
        ttk.Button(pv_bar, text=tr("打开评论页"), command=self._open_row_page).pack(side="right")
        ttk.Button(pv_bar, text=tr("打开图片"), command=self._open_row_picture).pack(side="right", padx=4)
        ttk.Button(pv_bar, text=tr("复制文字"), command=self._copy_row_text).pack(side="right")

        body = tk.Frame(preview.body, bg=C["card"])
        body.pack(fill="both", expand=True)
        self.band = tk.Frame(body, bg=C["card"], highlightbackground=C["line"],
                             highlightthickness=1)
        self.band.pack(anchor="nw", fill="x")
        self._text_host = tk.Frame(self.band, bg=C["card"])
        self._text_host.pack(side="left", fill="y", pady=2)
        self.txt_preview = tk.Text(self._text_host, height=2, width=46, wrap="word", spacing1=3, spacing2=5,
                                   state="disabled", relief="flat", bd=0,
                                   padx=12, pady=8, background=C["card"],
                                   font=(self._font[0], 10), foreground=C["text"],
                                   selectbackground=C["brand_soft"])
        self._pv_sb = ttk.Scrollbar(self._text_host, orient="vertical",
                                    command=self.txt_preview.yview)
        self.txt_preview.configure(yscrollcommand=self._pv_sb.set)
        self.txt_preview.pack(side="left", fill="y")
        self._pv_sb.pack(side="right", fill="y")
        self.pictures_bar = tk.Frame(self.band, bg=C["card"])
        self.pictures_bar.pack(side="left", anchor="n", padx=(14, 10), pady=4)
        self.lbl_pics = tk.Label(self.pictures_bar, text="", bg=C["card"],
                                 fg=C["text2"], font=(self._font[0], 9))
        self.lbl_pics.pack(side="top", anchor="nw")
        self._pic_row = tk.Frame(self.pictures_bar, bg=C["card"])
        self._pic_row.pack(side="top", anchor="nw")
        self.txt_preview.tag_configure("meta", foreground=C["text3"])
        self.txt_preview.tag_configure("emote", foreground=C["blue"])

        self._preview_row: Row | None = None
        self._preview_images: list[Any] = []
        self._preview_pics: list[str] = []
        self._pic_images: list[Any] = []          # 配图缩略图的 PhotoImage 引用
        self._pic_labels: dict[str, tuple] = {}   # 配图 URL -> (外框, 图)
        preview.grid(row=2, column=0, sticky="ew", pady=(4, 0))

    def _place_sash(self, _event=None) -> None:  # 保留空壳，旧代码可能引用
        return

    # ---- 封面缩略图 ----
    def _thumb_for(self, bvid: str):
        """取一张缩略图（封面 + 时长 + 勾选态）；封面还没到就返回 None，先显示文字勾选框。"""
        if not HAS_THUMB:
            return None
        checked = bool(self.video_selected.get(bvid, False))
        key = (bvid, checked)
        if key in self._cover_thumb:
            return self._cover_thumb[key]
        path = self._cover_files.get(bvid)
        if path is None:
            return None
        pil = cover.make_thumb(path, self._video_len.get(bvid, ""), checked,
                                  size=(THUMB_W, THUMB_H))
        if pil is None:
            return None
        photo = ImageTk.PhotoImage(pil)
        self._cover_thumb[key] = photo          # 必须留引用，否则会被回收成白块
        return photo

    def _paint_check(self, bvid: str) -> None:
        """只改一行的勾选态：有封面就重画缩略图，没封面就换那个 ☑/☐。"""
        iid = self.video_items.get(bvid)
        if not iid:
            return
        photo = self._thumb_for(bvid)
        if photo is not None:
            self.tv_videos.item(iid, image=photo, text="")
        else:
            self.tv_videos.item(iid, text="☑" if self.video_selected.get(bvid) else "☐")

    def _prefetch_covers(self, items: list[dict[str, Any]]) -> None:
        """后台把封面拖到本地（主线程不联网）；下到一张就往队列里丢一条。

        走 CDN 缩略图参数 + 8 路并发：原来串行拉原图，344 个稿件要等很久。
        """
        if not HAS_THUMB or getattr(self, "_cover_busy", False):
            return
        todo = [i for i in items
                if i.get("pic") and i.get("bvid")
                and i.get("bvid") not in self._cover_files
                and i.get("bvid") not in self._cover_tried]
        if not todo:
            return
        self._cover_busy = True

        def work() -> None:
            try:
                batch = todo[:120]
                for item in batch:
                    self._cover_tried.add(item.get("bvid", ""))
                got = cover.fetch_covers([i.get("pic", "") for i in batch], workers=8)
                for item in batch:
                    path = got.get(cover.normalize_url(item.get("pic", "")))
                    if path is not None:
                        self.queue.put({"type": "cover", "bvid": item.get("bvid", ""),
                                        "path": str(path)})
            finally:
                self.queue.put({"type": "covers_done"})

        threading.Thread(target=work, daemon=True).start()

    # ---- 稿件 ----
    def refresh_videos(self) -> None:
        if not self.session or not self.me:
            messagebox.showinfo(tr("提示"), tr("请先在「账号」页验证登录"))
            return
        self.log(tr("正在拉取稿件列表…"))

        def work() -> None:
            try:
                # 走稿件管理接口：ps 上限 50、字段更全（弹幕/点赞/投币/收藏/分享），
                # 实测 344 个稿件 2.8 秒；公开空间列表要翻 12 页、15 秒以上
                status = "all" if self.var_video_all.get() else "pubed"
                items, count, note = api.list_all_archives(self.session, status=status)
                if note:
                    self.queue.put({"type": "log", "level": "warning",
                                    "message": trf("稿件列表没拉完：{note}", note=note)})
                self.queue.put({"type": "videos", "data": items, "note": note})
            except Exception as exc:
                self.queue.put({"type": "error", "message": trf("拉取稿件失败：{e}", e=exc)})

        self._spawn(work, quiet=True)

    def _acc_name(self) -> str:
        """当前登录账号名；排行和导出要标清这个稿件是谁的。"""
        return str((self.me or {}).get("uname", "") or "")

    def _fill_videos(self, items: list[dict[str, Any]], note: str = "") -> None:
        acc = self._acc_name()
        for item in items:
            item.setdefault("account", acc)   # 换账号后重新拉，各自记自己的名字
        self.videos = items
        self.video_selected = {item.get("bvid", ""): False for item in items}
        self._video_len = {item.get("bvid", ""): item.get("length", "") for item in items}
        self.log(trf("已加载 {n} 个稿件{v}", n=len(items),
                      v=(trf("（{note}）", note=note) if note else "")))
        # 默认按评论数由多到少：评论多的稿件才值得先扫
        self._set_video_sort("reply", True)
        self._render_videos()
        self._prefetch_covers(items)

    def _video_rows(self) -> int:
        """稿件区固定显示几行，来自配置 ui.video_rows，默认 4。"""
        try:
            n = int(str(self.cfg.get("ui.video_rows", 4)))
        except Exception:
            n = 4
        return max(1, min(6, n))

    def _on_video_rows(self, _event=None) -> None:
        try:
            n = max(1, min(6, int(self.var_vrows.get())))
        except Exception:
            n = 2
        self.var_vrows.set(str(n))
        self.tv_videos.configure(height=n)
        self.cfg.set("ui.video_rows", n)
        self.cfg.save()

    def _render_videos(self) -> None:
        """按搜索词过滤 + 按当前排序重画稿件列表，勾选状态不丢。"""
        self.tv_videos.delete(*self.tv_videos.get_children())
        self.video_items.clear()

        keyword = self.var_search.get().strip().lower()
        items = filter_videos(self.videos, keyword, self.video_sort,
                              only_replied=self.var_video_only.get(),
                              only_danmaku=self.var_video_dm.get())

        for item in items:
            bvid = item.get("bvid", "")
            selected = self.video_selected.get(bvid, False)
            photo = self._thumb_for(bvid) if self.var_cover.get() else None
            iid = self.tv_videos.insert(
                "", "end",
                text=("" if photo is not None else ("☑" if selected else "☐")),
                image=(photo if photo is not None else ""),
                values=(
                    translate.t(item.get("title", "")), item.get("comment", 0),
                    item.get("danmaku", 0),
                    item.get("play", 0), cover.duration_text(item.get("length", "")),
                    cover.pub_date(item.get("created", 0)),
                ),
            )
            self.video_items[bvid] = iid

        total = len(self.videos)
        only = self.var_video_only.get() or self.var_video_dm.get()
        if keyword or only:
            # 这里只放短文案：右侧还要挤「显示 N 行」，太长会被窗口边缘裁掉
            self.lbl_owned.config(text=trf("筛出 {shown} / {total} 个",
                                           shown=len(items), total=total))
        else:
            self.lbl_owned.config(text=trf("共 {total} 个稿件", total=total))
        translate.feed([i.get("title", "") for i in items])   # 开了自动翻译就排队
        self._sync_vdsel_btn()

    def _paint_video_headings(self) -> None:
        """按 self.video_sort 给表头补 ▼ / ▲。"""
        if not getattr(self, "_video_labels", None):
            return
        for key, text in self._video_labels.items():
            label = i18n.trc(text)
            if self.video_sort and self.video_sort[0] == key:
                self.tv_videos.heading(key, text=label + i18n.arrow(self.video_sort[1]))
            else:
                self.tv_videos.heading(key, text=label)

    def _set_video_sort(self, field: str, reverse: bool) -> None:
        self.video_sort = (field, reverse)
        self._paint_video_headings()

    def _sort_videos(self, field: str, label: str) -> None:
        """点表头排序：降序 → 升序 → 取消。"""
        if self.video_sort is None or self.video_sort[0] != field:
            self.video_sort = (field, True)
        elif self.video_sort[1]:
            self.video_sort = (field, False)
        else:
            self.video_sort = None

        self._paint_video_headings()
        self._render_videos()

    def _on_video_click(self, event: tk.Event) -> None:
        iid = self.tv_videos.identify_row(event.y)
        if not iid:
            return
        ctrl = bool(getattr(event, "state", 0) & 0x0004)
        # 封面/勾选列点一下就切；按住 Ctrl 时点任意一列都切（文件管理器式加选/减选）
        if self.tv_videos.identify_column(event.x) != "#0" and not ctrl:
            return
        bvid = self._video_bvid(iid)
        if not bvid:
            return
        self.tv_videos.selection_set(iid)
        self.video_selected[bvid] = not self.video_selected.get(bvid, False)
        self._paint_check(bvid)
        self._sync_vdsel_btn()

    def _on_video_double(self, event: tk.Event) -> None:
        """双击任意一列（封面列除外，那里单击就已经切过了）= 勾选/取消这个稿件。"""
        if self.tv_videos.identify_column(event.x) == "#0":
            return
        iid = self.tv_videos.identify_row(event.y)
        if not iid:
            return
        bvid = next((b for b, i in self.video_items.items() if i == iid), "")
        if not bvid:
            return
        self.video_selected[bvid] = not self.video_selected.get(bvid, False)
        self._paint_check(bvid)
        self._sync_vdsel_btn()

    def _sync_vdsel_btn(self) -> None:
        """按钮文案跟着勾选状态走：全勾满了才显示「全不选」。"""
        btn = getattr(self, "btn_vdsel", None)
        if btn is None:
            return
        all_on = all_ticked(self.video_selected, self.video_items)
        btn.configure(text=tr("全不选") if all_on else tr("全选"))

    def _select_all(self, value: bool) -> None:
        """全选 / 全不选只作用于当前筛选出来的这些稿件。"""
        for bvid in self.video_items:
            self.video_selected[bvid] = value
            self._paint_check(bvid)
        self._sync_vdsel_btn()

    def add_bv_dialog(self) -> None:
        text = dialogs.askstring(tr("手动加 BV"), tr("输入 BV 号（多个用逗号/空格分隔）"),
                                 parent=self)
        if not text:
            return
        added = 0
        for token in text.replace(",", " ").replace("，", " ").split():
            bvid = token.strip().upper()
            if not bvid.startswith("BV"):
                continue
            if any(v.get("bvid") == bvid for v in self.videos):
                self.video_selected[bvid] = True
                continue
            self.videos.append({"bvid": bvid, "title": trf("（手动添加 {b}）", b=bvid),
                                "comment": 0, "play": 0, "length": ""})
            self.video_selected[bvid] = True
            added += 1
        self.log(trf('手动添加 {v1} 个 BV，已自动勾选', v1=added))
        self._render_videos()

    def show_rank(self) -> None:
        """全部排行：把全部稿件的互动数据列出来，点任意表头按那列排。

        数据优先用稿件表已经加载好的那份（刷新稿件时走稿件管理通道，
        一次就带齐弹幕/评论/播放/点赞/投币/收藏/分享），所以点开不用再等；
        稿件表还是空的时候才现拉一遍。
        """
        if not self.session or not self.me:
            messagebox.showinfo(tr("提示"), tr("请先在「账号」页验证登录"))
            return
        if self.videos:
            self._open_rank(self.videos, "")
            return
        self.log(tr("稿件列表还没加载，正在从平台拉取…"))

        def work() -> None:
            try:
                items, _count, note = api.list_all_archives(self.session)
            except Exception as exc:
                self.queue.put({"type": "error",
                                "message": trf("拉取稿件数据失败：{e}", e=exc)})
                return
            acc = self._acc_name()
            for item in items:
                item.setdefault("account", acc)
            self.queue.put({"type": "rank", "data": items, "note": note})

        self._spawn(work)

    def _open_rank(self, items: list[dict[str, Any]], note: str = "") -> None:
        """排行窗口本体（数据已经在后台拉好了）。"""
        if not items:
            messagebox.showinfo(tr("提示"), tr("没有拿到稿件数据"))
            return
        total_dm = sum(int(r.get("danmaku") or 0) for r in items)
        fallback_acc = self._acc_name()
        total_reply = sum(int(r.get("comment") or 0) for r in items)
        with_dm = sum(1 for r in items if int(r.get("danmaku") or 0) > 0)
        self.log(trf('排行：{v1} 个稿件，{v2} 个有弹幕，弹幕合计 {v3} 条，评论合计 {v4} 条', v1=len(items), v2=with_dm, v3=total_dm, v4=total_reply))

        win = tk.Toplevel(self)
        win.withdraw()
        win.title(tr("全部排行"))
        # 不用 transient()：从属窗口的标题栏不吃 DWM 深色开关，置顶 + grab 代替
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        win.configure(bg=theme.C["canvas"])
        w, h = 1180, 560
        x = self.winfo_rootx() + max(0, (self.winfo_width() - w) // 2)
        y = self.winfo_rooty() + max(0, (self.winfo_height() - h) // 2)
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.columnconfigure(0, weight=1)
        win.rowconfigure(1, weight=1)

        head_bar = tk.Frame(win, bg=theme.C["canvas"])
        head_bar.grid(row=0, column=0, sticky="we", padx=14, pady=(12, 6))
        head = tk.Label(
            head_bar, bg=theme.C["canvas"], fg=theme.C["text2"],
            font=(self._font[0], 9), anchor="w", justify="left",
            text=trf("共 {n} 个已发布稿件 · 有弹幕的 {dm} 个 · "
                     "弹幕合计 {dm_total} · 评论合计 {reply_total}"
                     "（点表头按该列排序，双击一行打开稿件）{note}",
                     n=len(items), dm=with_dm, dm_total=total_dm,
                     reply_total=total_reply, note=note))
        head.pack(side="left", fill="x", expand=True)
        # 右上角导出：导的就是当前排序后的这一份
        btn_export = ttk.Button(head_bar, text=tr("导出 CSV"),
                                width=theme.button_width(head_bar, tr("导出 CSV"), 10))
        btn_export.pack(side="right", padx=(10, 0))

        holder = tk.Frame(win, bg=theme.C["canvas"])
        holder.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 12))
        cols = ("rank", "acc", "title", "bvid", "length", "pub", "danmaku",
                "reply", "play", "like", "coin", "favorite", "share")
        tv = ttk.Treeview(holder, columns=cols, show="headings")
        labels = {
            "rank": ("排名", 58), "acc": ("账号", 92),
            "title": ("稿件标题", 176), "bvid": ("BV", 96),
            "length": ("时长", 62), "pub": ("发布", 102),
            "danmaku": ("弹幕数", 84), "reply": ("评论数", 88), "play": ("播放", 64),
            "like": ("点赞", 62), "coin": ("投币", 62), "favorite": ("收藏", 88),
            "share": ("分享", 64),
        }
        for col, (label, width) in labels.items():
            tv.heading(col, text=i18n.trc(label))
            tv.column(col, width=width,
                      anchor="w" if col in ("title", "bvid") else "center")
        sb = ttk.Scrollbar(holder, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.pack(fill="both", expand=True, side="left")
        sb.pack(side="right", fill="y", padx=(6, 0))

        state = {"sort": "danmaku", "reverse": True, "rows": []}

        def sort_key(item: dict[str, Any]) -> tuple[int, int]:
            return rank_sort_key(state["sort"], item)

        def fill() -> None:
            tv.delete(*tv.get_children())
            field, rev = state["sort"], state["reverse"]
            rows = sorted(items, key=sort_key, reverse=rev)
            state["rows"] = rows           # 导出走这一份，和屏幕上顺序一致
            for rank, item in enumerate(rows, 1):
                tv.insert("", "end", values=(
                    rank,
                    str(item.get("account") or fallback_acc)[:30],
                    str(item.get("title", ""))[:60],
                    item.get("bvid", ""),
                    cover.duration_text(item.get("length", "")),
                    cover.pub_date(item.get("created", 0)),
                    int(item.get("danmaku") or 0),
                    int(item.get("comment") or 0),
                    int(item.get("play") or 0),
                    int(item.get("like") or 0),
                    int(item.get("coin") or 0),
                    int(item.get("favorite") or 0),
                    int(item.get("share") or 0),
                ))
            for col, (label, _w) in labels.items():
                text = i18n.trc(label)
                mark = i18n.arrow(rev) if col == field else ""
                tv.heading(col, text=text + mark)

        def on_heading(col: str) -> None:
            if col in ("rank", "title", "bvid"):
                return                       # 这三列不参与排行
            if state["sort"] == col:
                state["reverse"] = not state["reverse"]
            else:
                state["sort"] = col
                state["reverse"] = True
            fill()

        for col in cols:
            tv.heading(col, command=lambda c=col: on_heading(c))

        fill()

        def open_video(_event=None) -> None:
            sel = tv.selection()
            if not sel:
                return
            bvid = tv.set(sel[0], "bvid") if "bvid" in tv["columns"] else ""
            if bvid:
                self._open_url(f"https://www.bilibili.com/video/{bvid}")

        tv.bind("<Double-1>", open_video)

        def export_rank() -> None:
            rows = state.get("rows") or []
            if not rows:
                messagebox.showinfo(tr("提示"), tr("还没有排行数据"), parent=win)
                return
            path = filedialog.asksaveasfilename(
                parent=win, title=tr("导出排行榜"), defaultextension=".csv",
                initialfile=f"rank_{datetime.now():%Y%m%d_%H%M}.csv",
                filetypes=[("CSV", "*.csv")],
            )
            if not path:
                return
            if store.c_guard_enabled() and store.is_c_path(path):
                messagebox.showerror(tr("提示"), tr("C 盘禁止写入任何数据，请选择其它盘存放。"),
                                     parent=win)
                return
            with open(path, "w", newline="", encoding="utf-8-sig") as fp:
                writer = csv.writer(fp)
                writer.writerow([i18n.trc(h) for h in CSV_RANK_HEAD])
                for rank, item in enumerate(rows, 1):
                    writer.writerow([
                        rank, str(item.get("account") or fallback_acc),
                        str(item.get("title", "")), item.get("bvid", ""),
                        cover.duration_text(item.get("length", "")),
                        cover.pub_date(item.get("created", 0)),
                        int(item.get("danmaku") or 0), int(item.get("comment") or 0),
                        int(item.get("play") or 0), int(item.get("like") or 0),
                        int(item.get("coin") or 0), int(item.get("favorite") or 0),
                        int(item.get("share") or 0)])
            self.log(trf('已导出排行榜 {v1}（{v2} 条，按当前排序）', v1=path, v2=len(rows)))
            messagebox.showinfo(tr("导出完成"),
                                trf("已导出 {v1} 条到\n{v2}", v1=len(rows), v2=path), parent=win)

        btn_export.configure(command=export_rank)

        win.update_idletasks()
        theme.set_titlebar_dark(win, theme.is_dark(), True)
        win.deiconify()
        win.grab_set()

    def _selected_videos(self) -> list[dict[str, Any]]:
        targets = []
        for bvid, selected in self.video_selected.items():
            if selected:
                targets.append({"bvid": bvid})
        return targets

    # ---- 稿件表快捷键：和结果表同一套手感 ----
    def _focus_in_videos(self) -> bool:
        """焦点是不是落在稿件表里（决定走位/勾选该作用在哪张表）。"""
        cur: object | None = self.focus_get()
        while cur is not None:
            if cur is self.tv_videos:
                return True
            cur = getattr(cur, "master", None)
        return False

    def _video_current(self) -> str:
        sel = self.tv_videos.selection()
        if sel:
            return sel[0]
        kids = self.tv_videos.get_children()
        return kids[0] if kids else ""

    def _video_bvid(self, iid: str) -> str:
        return next((b for b, i in self.video_items.items() if i == iid), "")

    def video_move(self, delta: int) -> None:
        kids = list(self.tv_videos.get_children())
        if not kids:
            return
        cur = self._video_current()
        idx = kids.index(cur) if cur in kids else -1
        idx = max(0, min(len(kids) - 1, idx + delta))
        self.tv_videos.selection_set(kids[idx])
        self.tv_videos.focus(kids[idx])
        self.tv_videos.see(kids[idx])

    def video_toggle(self) -> None:
        bvid = self._video_bvid(self._video_current())
        if not bvid:
            return
        self.video_selected[bvid] = not self.video_selected.get(bvid, False)
        self._paint_check(bvid)

    def video_select_all(self) -> None:
        """一个按钮两种结果：没勾满就全选，勾满了就全不选。
        只作用于当前筛出来的这些稿件，搜索/筛选之后不会误勾到看不见的。"""
        if not self.video_items:
            self.lbl_status.config(text=tr("稿件列表还是空的，先点「刷新我的稿件」"))
            self.log(tr("稿件列表还是空的，先点「刷新我的稿件」"), "warning")
            self._sync_vdsel_btn()
            return
        all_on = not select_toggle(self.video_selected, self.video_items)
        for bvid in self.video_items:
            self.video_selected[bvid] = not all_on
            self._paint_check(bvid)
        n = 0 if all_on else len(self.video_items)
        text = trf("已取消全选：勾选 {n} 个稿件" if all_on else "已全选：勾选 {n} 个稿件",
                   n=n)
        self.lbl_status.config(text=text)
        self.log(text)
        self._sync_vdsel_btn()

    def _on_video_only_btn(self) -> None:
        """「只看有评论 / 只看有弹幕」两个开关：重画稿件表，并把结果写进状态栏。"""
        self._render_videos()
        n = len(self.tv_videos.get_children())
        bits = []
        if self.var_video_only.get():
            bits.append(tr("有评论"))
        if self.var_video_dm.get():
            bits.append(tr("有弹幕"))
        scope = tr(" 或 ").join(bits) if bits else tr("全部")
        self.lbl_status.config(text=trf("稿件筛选：{v1}（{v2} 个）", v1=scope, v2=n))

    def _hot_video_only(self) -> None:
        """快捷键：把两个开关一起切，省得按两次。"""
        turn_on = not (self.var_video_only.get() or self.var_video_dm.get())
        self.var_video_only.set(turn_on)
        self.var_video_dm.set(turn_on)
        self._render_videos()
        self.lbl_status.config(
            text=tr("稿件筛选：有评论 或 有弹幕") if turn_on else tr("稿件筛选：全部"))

    def export_videos(self) -> None:
        """导出稿件清单 CSV（当前排序、当前筛选后的顺序）。"""
        items = filter_videos(self.videos, self.var_search.get().strip().lower(),
                              self.video_sort,
                              only_replied=self.var_video_only.get(),
                              only_danmaku=self.var_video_dm.get())
        if not items:
            messagebox.showinfo(tr("提示"), tr("稿件列表还是空的，先点「刷新我的稿件」"))
            return
        path = filedialog.asksaveasfilename(
            title=tr("导出稿件清单"), defaultextension=".csv",
            initialfile=f"videos_{datetime.now():%Y%m%d_%H%M}.csv",
            filetypes=[("CSV", "*.csv")],
        )
        if not path:
            return
        if store.c_guard_enabled() and store.is_c_path(path):
            messagebox.showerror(tr("提示"), tr("C 盘禁止写入任何数据，请选择其它盘存放。"))
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as fp:
            writer = csv.writer(fp)
            writer.writerow(["BV号", "标题", "评论数", "播放", "时长", "发布", "已勾选"])
            for item in items:
                bvid = item.get("bvid", "")
                writer.writerow([bvid, item.get("title", ""), item.get("comment", 0),
                                 item.get("play", 0),
                                 cover.duration_text(item.get("length", "")),
                                 cover.pub_date(item.get("created", 0)),
                                 "是" if self.video_selected.get(bvid) else ""])
        self.log(trf('已导出稿件清单 {v1}（{v2} 条）', v1=path, v2=len(items)))

    # ---- 结果表 ----
    def _row_key(self, row: Row) -> str:
        # 弹幕行 rpid 恒为 0，必须用 dmid 区分，否则所有弹幕会挤成一行
        ident = row.dmid if row.kind == "danmaku" else row.rpid
        return f"{row.kind}:{row.bvid}:{ident}:{row.uid}"

    def _row_values(self, row: Row) -> tuple:
        vals = list(row_values(row))
        # 按列名取下标，别写死 5：前面加列就会错位
        idx = self.tv_rows.data_cols.index("content")
        vals[idx] = emote_glyphs(vals[idx])   # 评论内容列：表情名换成 emoji
        return tuple(vals)

    def _row_tag(self, row: Row) -> str:
        return row_tag(row)

    # 结果表最多同时铺多少行。十万条全塞进 Treeview，Tk 会直接卡死；
    # 超出的只留计数（完整内容在数据库 / 数据页里），表里滚动看最近的。
    MAX_TREE_ROWS = 1000

    def _add_rows(self, batch: list[Row]) -> None:
        """批量进结果表：扫描时每 200 条推一批过来。

        逐行 _add_row 的写法在十万条量级上会 O(n²)（每行都重算统计、重建标签），Tk 直接躺平；
        这里一次性插完，最后只刷一次计数。
        """
        if not batch:
            return
        total = getattr(self, "_rows_total", 0)
        hit_n = getattr(self, "_hit_total", 0)
        only_hit = self.var_only_hit.get()
        grew = False
        for row in batch:
            key = self._row_key(row)
            if key in self.row_objs:
                self.row_objs[key] = row
                iid = self.tree_items.get(key)
                if iid:
                    try:
                        self.tv_rows.item(iid, values=row_values(row),
                                          tags=(self._row_tag(row),))
                    except Exception:
                        pass
                continue
            self.row_objs[key] = row
            self.rows.append(row)
            total += 1
            if row.abnormal and not row.skip_reason:
                hit_n += 1
            if not row_visible(row, only_hit):
                continue
            iid = self.tv_rows.insert("", "end", text="☐", row=row,
                                      values=row_values(row),
                                      tags=(self._row_tag(row),))
            self.tree_items[key] = iid
            if getattr(self, "_iid_key", None) is None:
                self._iid_key = {}
            self._iid_key[iid] = key
            grew = True
        children = self.tv_rows.get_children()
        extra = len(children) - self.MAX_TREE_ROWS
        if extra > 0:
            # 淘汰最旧的行时，tree_items / iid 反查表必须一起清，
            # 否则勾选和删除会拿到已经不在表里的 iid，十万条能把字典撑爆
            iid_key = getattr(self, "_iid_key", None) or {}
            for iid in children[:extra]:
                try:
                    self.tv_rows.delete(iid)
                except Exception:
                    pass
                gone = iid_key.pop(iid, "")
                if gone:
                    self.tree_items.pop(gone, None)
        self._rows_total = total
        self._hit_total = hit_n
        if grew or len(batch) > 1:
            self._count_dirty = False
            self._refresh_count()

    def _add_row(self, row: Row) -> None:
        key = self._row_key(row)
        if key in self.row_objs:
            self._update_row(row)
            return
        self.row_objs[key] = row
        self.rows.append(row)          # 扫描过程中就统计，别等扫完
        self._rows_total = getattr(self, "_rows_total", 0) + 1
        if row.abnormal and not row.skip_reason:
            self._hit_total = getattr(self, "_hit_total", 0) + 1
        if not row_visible(row, self.var_only_hit.get()):
            self._refresh_count()
            return
        iid = self.tv_rows.insert("", "end", text="☐", row=row,
                                  values=row_values(row),
                                  tags=(self._row_tag(row),))
        self.tree_items[key] = iid
        if getattr(self, "_iid_key", None) is None:
            self._iid_key = {}
        self._iid_key[iid] = key
        self._refresh_count()
        if len(self.rows) % 15 == 0:
            self._prefetch_row_emotes()

    def _update_row(self, row: Row) -> None:
        key = self._row_key(row)
        self.row_objs[key] = row
        iid = self.tree_items.get(key)
        if not iid:
            self._add_row(row)
            return
        self.tv_rows.item(iid, values=self._row_values(row), tags=(self._row_tag(row),))

    def _emote_thumb(self, row: Row):
        """把这条评论里的表情拼成一张小图，挂在行首（有缓存才画，不联网）。"""
        # 弹幕行 rpid 恒为 0，用 dmid 区分，否则缓存会互相覆盖
        ident = row.dmid if row.kind == "danmaku" else row.rpid
        key = (row.bvid, ident)
        cache = getattr(self, "_emote_thumbs", {})
        if key in cache:
            return cache[key]
        photo = None
        try:
            from PIL import Image as _Im
            tiles = []
            for url in list(row.emots.values())[:2]:
                path = media.cache_path(media.normalize_url(url))
                if path is None or not path.exists():
                    continue
                im = _Im.open(path).convert("RGBA")
                k = 24.0 / max(1, im.height)
                im = im.resize((max(1, int(im.width * k)), 24), _Im.LANCZOS)
                tiles.append(im)
            if tiles:
                w = sum(t.width for t in tiles) + 2 * (len(tiles) - 1)
                canvas = _Im.new("RGBA", (max(1, w), 24), (255, 255, 255, 0))
                x = 0
                for t in tiles:
                    canvas.alpha_composite(t, (x, 0))
                    x += t.width + 2
                photo = ImageTk.PhotoImage(canvas, master=self)
        except Exception:
            photo = None
        cache[key] = photo
        self._emote_thumbs = cache
        return photo

    def _prefetch_row_emotes(self) -> None:
        """后台把结果行里的表情拖到本地，到位后行首的小图才画得出来。"""
        if getattr(self, "_emote_busy", False):
            return
        urls: list[str] = []
        for row in self.row_objs.values():
            for u in row.emots.values():
                nu = media.normalize_url(u)
                path = media.cache_path(nu)
                if path is None or not path.exists():
                    urls.append(nu)
        urls = list(dict.fromkeys(urls))[:40]
        if not urls:
            return
        self._emote_busy = True

        def work() -> None:
            try:
                media.prefetch(urls)
                self.queue.put({"type": "row_emotes"})
            finally:
                self._emote_busy = False

        threading.Thread(target=work, daemon=True).start()

    def _row_sort_value(self, row: Row, field: str):
        """结果表每一列取什么值来排。"""
        if field == "rpid":
            # 弹幕行的 rpid 恒为 0，用 dmid 排才不会全部塌成同一值
            return row.dmid if row.kind == "danmaku" else row.rpid
        if field == "media":
            return row.media_text
        if field == "hits":
            return "|".join(row.hits)
        if field == "verdict":
            return {"正常": 0, "不正常": 1}.get(row.verdict, 0)
        if field == "ctime":
            return int(row.ctime or 0)          # 显示成本地时间，排序仍按时间戳
        if field == "floorrel":
            return sort_text(row.floor_text)
        return sort_text(getattr(row, field, ""))

    def _sorted_rows(self) -> list[Row]:
        """按当前表头排序返回 rows；没排序就原样返回扫描顺序。"""
        if not getattr(self, "row_sort", None):
            return self.rows
        field, reverse = self.row_sort
        return sorted(self.rows, key=lambda r: self._row_sort_value(r, field), reverse=reverse)

    def _sort_rows(self, field: str, label: str) -> None:
        """结果表点表头排序：降序 → 升序 → 取消。"""
        if self.row_sort is None or self.row_sort[0] != field:
            self.row_sort = (field, True)
        elif self.row_sort[1]:
            self.row_sort = (field, False)
        else:
            self.row_sort = None
        for key, text in self._row_labels.items():
            # 先把列名翻好再拼箭头：整串交给 trc 会查不到词，英文界面就退回中文了
            label = i18n.trc(text)
            if self.row_sort and self.row_sort[0] == key:
                label += i18n.arrow(self.row_sort[1])
            self.tv_rows.heading(key, text=label)
        self._repopulate_rows()

    def _repopulate_rows(self) -> None:
        self.tv_rows.delete(*self.tv_rows.get_children())
        self.tree_items.clear()
        self._iid_key = {}
        only_hit = self.var_only_hit.get()
        kw = self.var_rsearch.get().strip().lower() if hasattr(self, "var_rsearch") else ""
        limit = int(getattr(self, "MAX_TREE_ROWS", 1000))
        n = 0
        for row in self._sorted_rows():
            if n >= limit:
                break        # 大批量只铺前 limit 行，剩下的在「数据」页里看
            if not row_visible(row, only_hit):
                continue
            if kw and kw not in (row.content or "").lower() \
                    and kw not in (row.uname or "").lower():
                continue
            key = self._row_key(row)
            iid = self.tv_rows.insert("", "end", text="☐", row=row,
                                      values=row_values(row),
                                      tags=(self._row_tag(row),))
            self.tree_items[key] = iid
            self._iid_key[iid] = key
            n += 1
        self._rows_total = len(self.rows)
        # 命中数一次算完，别在每次刷新计数时重扫十万行
        self._hit_total = sum(1 for r in self.rows
                              if r.abnormal and not r.skip_reason)
        translate.feed_rows(self.rows)
        self._count_dirty = False
        self._refresh_count()

    def _refresh_count(self) -> None:
        """底部「共 N 条」：扫描时每进一条都会调，攒到这一帧空闲再刷一次标签。"""
        if getattr(self, "_count_dirty", False):
            return
        self._count_dirty = True
        try:
            self.after_idle(self._flush_count)
        except Exception:
            self._count_dirty = False

    def _flush_count(self) -> None:
        self._count_dirty = False
        try:
            if not self.winfo_exists():
                return
            total = getattr(self, "_rows_total", 0) or len(self.rows)
            hits = getattr(self, "_hit_total", -1)
            if hits < 0:
                hits = sum(1 for r in self.rows if r.abnormal and not r.skip_reason)
            shown = len(self.tv_rows.get_children())
            self.lbl_count.config(
                text=trf("共 {total} 条 · 命中 {hits} 条 · 当前显示 {shown} 行",
                         total=total, hits=hits, shown=shown))
        except Exception:
            pass

    def _on_row_click(self, event: tk.Event) -> None:
        if self.tv_rows.identify_column(event.x) != "#0":
            return
        iid = self.tv_rows.identify_row(event.y)
        if not iid:
            return
        new = "☑" if self.tv_rows.item(iid, "text") == "☐" else "☐"
        self.tv_rows.item(iid, text=new)

    def _on_row_double(self, event: tk.Event) -> None:
        """结果表双击任意一列 = 勾选/取消这条评论（最左边那列本来单击就切）。"""
        if self.tv_rows.identify_column(event.x) == "#0":
            return
        iid = self.tv_rows.identify_row(event.y)
        if not iid:
            return
        new = "☑" if self.tv_rows.item(iid, "text") == "☐" else "☐"
        self.tv_rows.item(iid, text=new)

    def _select_all_rows(self) -> None:
        """批量选中：当前显示的行全选；已经全勾了就全部取消。"""
        iids = self.tv_rows.get_children()
        if not iids:
            msg = "结果表还是空的，先按 Q 扫描一次"
            try:
                self.lbl_status.config(text=msg)
            except Exception:
                pass
            self.log(msg, "warning")
            return
        all_checked = all(self.tv_rows.item(i, "text") == "☑" for i in iids)
        mark = "☐" if all_checked else "☑"
        for iid in iids:
            self.tv_rows.item(iid, text=mark)
        n = 0 if all_checked else len(iids)
        text = trf("已取消全选：当前勾选 {n} 条" if all_checked else "已全选：当前勾选 {n} 条",
                   n=n)
        try:
            self.lbl_status.config(text=text)   # 状态栏也报一声，别只在日志里
        except Exception:
            pass
        self.log(text)
        try:
            self.tv_rows.see(iids[0])           # 拉回第一行，行多时也看得见变化
        except Exception:
            pass

    # ---- 评论原样预览 ----
    def _row_by_iid(self, iid: str) -> Row | None:
        for key, item in self.tree_items.items():
            if item == iid:
                return self.row_objs.get(key)
        return None

    def _on_row_select(self, _event=None) -> None:
        sel = self.tv_rows.selection()
        if not sel:
            return
        row = self._row_by_iid(sel[0])
        if row is not None:
            self.show_preview(row)

    def show_preview(self, row: Row) -> None:
        """把一条评论按平台原本的样子画出来：表情换成图，配图出按钮。"""
        self._preview_row = row
        self._preview_pics = list(row.pictures)
        if row.kind == "danmaku":
            head = (f"{row.uname}（UID {row.uid}） · 弹幕 {row.dmid}"
                    f" · 出现在 {row.progress / 1000:.1f}s"
                    + (" · 置顶（已保护）" if row.is_protected else ""))
        else:
            head = (f"{row.uname}（UID {row.uid}） · rpid {row.rpid}"
                    + (f" · {row.floor} 楼" if row.floor else "")
                    + (f" · 回复 @{row.reply_to}" if row.is_sub and row.reply_to else "")
                    + (" · 楼中楼" if row.is_sub and not row.reply_to else "")
                    + (" · 置顶" if row.is_top else ""))
        self.lbl_prev.config(text=head)
        self._draw_pictures()
        self._render_preview(row, {})

        urls = [media.normalize_url(u) for u in row.emots.values()]
        if not urls:
            return

        def work() -> None:
            paths = media.prefetch(urls)
            # 用 _row_key 而不是 rpid 匹配：弹幕行 rpid 恒为 0，会互相串
            self.queue.put({"type": "preview_media", "key": self._row_key(row),
                            "paths": {u: str(p) for u, p in paths.items()}})

        threading.Thread(target=work, daemon=True).start()

    def _render_preview(self, row: Row, paths: dict[str, str]) -> None:
        txt = self.txt_preview
        txt.configure(state="normal")
        txt.delete("1.0", "end")
        self._preview_images = []
        face = tkfont.Font(font=txt["font"])
        unit = max(1, face.measure("0"))
        line_px, widest = 0, 0
        for seg in media.segments(row.content, row.emots):
            if seg["kind"] == "text":
                txt.insert("end", seg["value"])
                for idx, part in enumerate(seg["value"].split("\n")):
                    if idx:
                        widest = max(widest, line_px)
                        line_px = 0
                    line_px += face.measure(part)
                continue
            local = paths.get(seg["url"]) or paths.get(media.normalize_url(seg["url"]))
            photo = self._load_photo(local)
            if photo is None:
                txt.insert("end", seg["value"], "emote")
                line_px += face.measure(seg["value"]) + 2
                continue
            txt.image_create("end", image=photo)
            self._preview_images.append(photo)
            line_px += photo.width() + 4
        widest = max(widest, line_px)
        if row.skip_reason:
            note = f"〔跳过：{row.skip_reason}〕"
            txt.insert("end", "\n" + note, "meta")
            widest = max(widest, face.measure(note))
        txt.configure(state="disabled")
        self._fit_band(widest, unit)

    def _fit_band(self, widest: int, unit: int) -> None:
        """按内容排版：宽到刚好放下（表情图也按像素算），最多 3 行，超了才出滚动条。"""
        char_w = max(1, unit)
        chars = max(16, min(int(widest / char_w) + 3, 78))
        wrap_px = max(1, chars * char_w)
        lines = max(1, -(-widest // wrap_px))
        self.txt_preview.configure(width=chars, height=min(lines, 3))
        if lines > 3:
            if not self._pv_sb.winfo_ismapped():
                self._pv_sb.pack(side="right", fill="y")
        else:
            self._pv_sb.pack_forget()

    def _load_photo(self, path: str | None) -> Any:
        """把本地表情图变成 PhotoImage；太大就抽样缩小，非 PNG/GIF 直接放弃。"""
        if not path:
            return None
        try:
            photo = tk.PhotoImage(file=path)
        except Exception:
            return None
        try:
            from PIL import Image as _Im
            im = _Im.open(path).convert("RGBA")
            k = 20.0 / max(1, im.height)
            if k < 1:
                im = im.resize((max(1, int(im.width * k)), 20), _Im.LANCZOS)
            photo = ImageTk.PhotoImage(im, master=self)
        except Exception:
            pass
        return photo

    def _draw_pictures(self) -> None:
        """把这条评论的配图直接画成缩略图；点一下用浏览器看原图。"""
        for child in self._pic_row.winfo_children():
            child.destroy()
        self._pic_images = []
        self._pic_labels = {}
        if not self._preview_pics:
            self.lbl_pics.config(text="")
            self.pictures_bar.pack_forget()
            return
        self.pictures_bar.pack(side="left", anchor="n", padx=(6, 8), pady=4)

        urls = list(dict.fromkeys(media.normalize_url(u) for u in self._preview_pics))
        row = self._preview_row
        row_key = self._row_key(row) if row is not None else ""
        self.lbl_pics.config(text="")

        if not getattr(media, "HAS_PIL", False):     # 没有 Pillow：退回按钮
            for idx, url in enumerate(urls):
                ttk.Button(self._pic_row, text=media.picture_name(idx),
                           command=lambda u=url: self._open_url(u)).pack(side="left", padx=2)
            return

        for url in urls[:4]:
            holder = tk.Frame(self._pic_row, bd=1, relief="solid", cursor="hand2",
                              bg="#f0f0f0", width=96, height=86)
            holder.pack(side="left", padx=4, pady=2)
            holder.pack_propagate(False)
            lbl = tk.Label(holder, text=tr("加载中…"), bd=0, bg="#e8e8e8", fg="#777777")
            lbl.pack(expand=True)
            for widget in (holder, lbl):
                widget.bind("<Button-1>", lambda _e, u=url: self._open_url(u))
            self._pic_labels[url] = (holder, lbl)
        if len(urls) > 4:
            ttk.Label(self._pic_row, text=trf("…另 {v1} 张", v1=len(urls) - 4)).pack(side="left", padx=4)

        def work() -> None:
            for url in urls[:4]:
                path = media.fetch_picture(url)
                self.queue.put({"type": "preview_pic", "key": row_key, "url": url,
                                "path": str(path) if path else ""})

        threading.Thread(target=work, daemon=True).start()

    def _apply_preview_pic(self, url: str, path: str) -> None:
        """配图下到了：缩成小图贴进那个方框。"""
        entry = self._pic_labels.get(url)
        if not entry:
            return
        holder, lbl = entry
        image = media.preview_image(path, 120, 66) if path else None
        if image is None:
            lbl.config(text=tr("打不开") if path else tr("下载失败"), image="")
            return
        photo = ImageTk.PhotoImage(image)
        self._pic_images.append(photo)
        self._pic_labels[url] = (holder, lbl)
        lbl.config(image=photo, text="")
        lbl.image = photo
        holder.config(width=image.width + 2, height=image.height + 2)

    def _open_url(self, url: str) -> None:
        try:
            webbrowser.open(media.normalize_url(url))
        except Exception as exc:
            self.log(trf('打开链接失败：{v1}', v1=exc), "error")

    def _open_row_picture(self) -> None:
        if not self._preview_pics:
            messagebox.showinfo(tr("这条没有配图"), tr("当前预览的评论没有上传图片。"))
            return
        self._open_url(self._preview_pics[0])

    def _open_row_page(self) -> None:
        row = self._preview_row
        if row is None:
            messagebox.showinfo(tr("提示"), tr("先在结果表里点一行"))
            return
        if not row.bvid:
            messagebox.showinfo(tr("提示"), tr("这一行没有 BV 号，无法定位稿件"))
            return
        if row.kind == "danmaku":
            # 弹幕没有独立落地页，跳到稿件对应时间点附近
            sec = int(row.progress / 1000)
            self._open_url(f"https://www.bilibili.com/video/{row.bvid}?t={sec}")
            return
        self._open_url(f"https://www.bilibili.com/video/{row.bvid}#reply{row.rpid}")

    def _copy_row_text(self) -> None:
        row = self._preview_row
        if row is None:
            return
        self.clipboard_clear()
        self.clipboard_append(row.content)
        self.log(tr("已复制这条评论的文字"))

    def _checked_rows(self) -> list[Row]:
        out = []
        for key, iid in self.tree_items.items():
            if self.tv_rows.exists(iid) and self.tv_rows.item(iid, "text") == "☑":
                row = self.row_objs.get(key)
                if row:
                    out.append(row)
        return out

    def clear_rows(self) -> None:
        self.rows.clear()
        self.row_objs.clear()
        self.tree_items.clear()
        self._rows_total = 0
        self._hit_total = 0
        self.tv_rows.delete(*self.tv_rows.get_children())
        self._refresh_count()

    def _ask_export_sort(self) -> tuple[str, bool] | None:
        """导出前选排序字段与方向；返回 (字段, 是否降序)，取消返回 None。"""
        labels = [tr("保持当前顺序")] + [
            i18n.trc(label) for _key, label in EXPORT_SORT_FIELDS]
        shown_to_key = {"": ""}
        for (key, label), shown in zip(EXPORT_SORT_FIELDS, labels[1:]):
            shown_to_key[shown] = key
        cur_key = ""
        cur_rev = True
        if getattr(self, "row_sort", None):
            cur_key = ROW_TO_EXPORT_SORT.get(self.row_sort[0], "")
            cur_rev = bool(self.row_sort[1])
        cur_label = tr("保持当前顺序")
        for key, label in EXPORT_SORT_FIELDS:
            if key == cur_key:
                cur_label = i18n.trc(label)
                break
        C = theme.C
        win = tk.Toplevel(self)
        win.withdraw()
        win.title(tr("导出排序"))
        win.configure(bg=C["canvas"])
        win.resizable(False, False)
        try:
            win.transient(self)
        except Exception:
            pass
        body = tk.Frame(win, bg=C["canvas"])
        body.pack(fill="both", expand=True, padx=14, pady=12)
        var_field = tk.StringVar(value=cur_label)
        var_dir = tk.StringVar(value=tr("降序") if cur_rev else tr("升序"))
        tk.Label(body, text=tr("排序字段"), bg=C["canvas"], fg=C["text"],
                 font=(self._font[0], 10)).grid(row=0, column=0, sticky="w", pady=6)
        cb_field = ttk.Combobox(body, textvariable=var_field, values=labels,
                                state="readonly", width=26)
        cb_field.grid(row=0, column=1, sticky="ew", padx=(10, 0), pady=6)
        tk.Label(body, text=tr("排序方向"), bg=C["canvas"], fg=C["text"],
                 font=(self._font[0], 10)).grid(row=1, column=0, sticky="w", pady=6)
        cb_dir = ttk.Combobox(body, textvariable=var_dir,
                              values=[tr("降序"), tr("升序")],
                              state="readonly", width=12)
        cb_dir.grid(row=1, column=1, sticky="w", padx=(10, 0), pady=6)

        def sync_dir(_event=None) -> None:
            key = shown_to_key.get(var_field.get(), "")
            cb_dir.config(state="readonly" if key else "disabled")

        cb_field.bind("<<ComboboxSelected>>", sync_dir)
        sync_dir()

        def ok() -> None:
            key = shown_to_key.get(var_field.get(), "")
            result["value"] = (key, var_dir.get() == tr("降序"))
            win.destroy()

        result = {"value": None}
        btns = tk.Frame(body, bg=C["canvas"])
        btns.grid(row=2, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(btns, text=tr("确定"), command=ok).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text=tr("取消"), command=win.destroy).pack(side="left")
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        win.update_idletasks()
        try:
            x = self.winfo_rootx() + max(0, (self.winfo_width() - win.winfo_reqwidth()) // 2)
            y = self.winfo_rooty() + max(0, (self.winfo_height() - win.winfo_reqheight()) // 2)
            win.geometry(f"+{x}+{y}")
            theme.set_titlebar_dark(win, theme.is_dark(), True)
        except Exception:
            pass
        win.deiconify()
        try:
            win.grab_set()
        except Exception:
            pass
        win.wait_window()
        return result["value"]

    def export_rows(self) -> None:
        if not self.rows:
            messagebox.showinfo(tr("提示"), tr("还没有结果可导出"))
            return
        chosen = self._ask_export_sort()
        if chosen is None:
            return
        sort_field, sort_rev = chosen
        rows = sorted_export_rows(self.rows, sort_field, sort_rev)
        path = filedialog.asksaveasfilename(
            title=tr("导出扫描结果"), defaultextension=".csv",
            initialfile=f"scan_{datetime.now():%Y%m%d_%H%M}.csv",
            filetypes=[("CSV", "*.csv")],
        )
        if not path:
            return
        if store.c_guard_enabled() and store.is_c_path(path):
            messagebox.showerror(tr("提示"), tr("C 盘禁止写入任何数据，请选择其它盘存放。"))
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as fp:
            writer = csv.writer(fp)
            writer.writerow([i18n.trc(h) for h in CSV_ROWS_HEAD])
            for row in rows:
                writer.writerow(export_row_values(row))
        if sort_field:
            label = dict(EXPORT_SORT_FIELDS).get(sort_field, sort_field)
            self.log(trf('已导出 {v1}（{v2} 条，按「{v3}」{v4}排序）',
                         v1=path, v2=len(rows), v3=i18n.trc(label),
                         v4=tr("降序") if sort_rev else tr("升序")))
        else:
            self.log(trf('已导出 {v1}（{v2} 条，保持原顺序）', v1=path, v2=len(rows)))

    # ------------------------------------------------------------ 导回判定
    def import_verdicts(self, path: str | None = None) -> None:
        """把人工改过「判定」列的 CSV 读回来，只改判定，其它列一个字都不动。

        行集也不由文件决定：文件里多出来的行忽略，没写的行保持原判。
        """
        if not self.rows:
            messagebox.showinfo(tr("提示"), tr("结果表还是空的：先扫一遍，再把改好的 CSV 拖进来"))
            return
        if path is None:
            path = filedialog.askopenfilename(
                title=tr("导回判定"),
                filetypes=[("CSV", "*.csv"), (tr("所有文件"), "*.*")],
            )
            if not path:
                return
        try:
            parsed = verdict_io.read(path)
        except verdict_io.VerdictFileError as exc:
            reason = str(exc)
            if reason == "no-verdict-column":
                body = tr("这份表里没找到「判定」列，可能不是本工具导出的结果 CSV")
            elif reason == "empty":
                body = tr("这个文件是空的")
            else:
                body = trf("读不了这个文件：{v1}", v1=reason)
            messagebox.showwarning(tr("导回判定"), body)
            self.log(trf("导回判定失败：{v1}", v1=path), "warning")
            return

        stats = verdict_io.apply(self.rows, parsed)
        # 落库：人工核过的 CSV 是终值，必须写进 SQLite。
        # 以前只改了内存里的 row.verdict_fix —— 数据页显示的还是原判，
        # 关掉程序结论全丢，两页各说各话。
        saved = self._persist_csv_verdicts()
        self._repopulate_rows()
        self._refresh_count()
        self.verdict_src = Path(path).name
        self.refresh_data_page()
        self.log(trf("判定来源：{v1}（覆盖 {v2} 条：上调 {v3}，下调 {v4}；已写库 {v5} 条）",
                     v1=self.verdict_src, v2=stats.touched,
                     v3=stats.up, v4=stats.down, v5=saved))

        lines = [trf("判定来源：{v1}", v1=self.verdict_src),
                 trf("本次结果 {v1} 条，文件里写明的 {v2} 条", v1=stats.total,
                     v2=len(parsed.entries)),
                 trf("上调为不正常 {v1} 条（这些会被删）", v1=stats.up),
                 trf("下调为正常 {v1} 条（这些不会被删）", v1=stats.down),
                 trf("与原来一致 {v1} 条", v1=stats.same)]
        if stats.unmatched:
            lines.append(trf("文件里有 {v1} 条在当前结果表里找不到，已忽略", v1=stats.unmatched))
        if parsed.blank:
            lines.append(trf("判定留空 {v1} 条，保持原判", v1=parsed.blank))
        if parsed.unknown:
            lines.append(trf("判定写得看不懂 {v1} 条，已跳过", v1=parsed.unknown))
        if parsed.bad_rpid or parsed.conflicts:
            lines.append(trf("rpid 不可用 {v1} 条、同一 rpid 判定冲突 {v2} 条，已跳过",
                             v1=parsed.bad_rpid, v2=parsed.conflicts))
        lines.append(trf("已写进数据库 {v1} 条（数据页同步生效，可「撤销上一批」）",
                         v1=saved))
        messagebox.showinfo(tr("导回判定"), "\n".join(lines))

    def _persist_csv_verdicts(self) -> int:
        """把内存里带 verdict_fix 的行写回库 —— CSV 导回的判定必须落库。

        走 mark_verdict_manual（source='csv'）：和右键改判同一条路，
        内容维度同步、落 verdict_history，撤销和排查都查得到。
        """
        groups: dict[str, list[str]] = {}
        for row in list(getattr(self, "rows", None) or []):
            v = str(getattr(row, "verdict_fix", "") or "")
            if v not in ("正常", "不正常"):
                continue
            key = dbmod.result_key(row.kind, row.bvid, row.rpid, row.cid, row.dmid)
            groups.setdefault(v, []).append(key)
        n = 0
        try:
            db = dbmod.shared()
            for verdict, keys in groups.items():
                n += int(db.mark_verdict_manual(keys, verdict, source="csv")
                         .get("applied") or 0)
        except Exception as exc:
            self.log(trf("导回判定写库失败：{v1}", v1=exc), "warning")
        return n

    def _arm_drop(self) -> bool:
        """把结果表区域变成拖放目标：把 CSV 拖进去就等于点了「导回判定」。"""
        try:
            from tkinterdnd2 import DND_FILES, TkinterDnD
            TkinterDnD._require(self)          # 加载 tkdnd 扩展
        except Exception as exc:
            self._drop_ready = False
            self.log(trf("拖放导入不可用（只影响拖拽，按钮照常）：{v1}", v1=exc), "warning")
            return False
        # 结果表是自绘的：外层 CommentList 是 Frame，真正盖住那块区域的是里面的 canvas，
        # 光标落在 canvas 上，所以两个都得注册，只挂 Frame 会出现「拖上去没反应」。
        targets = [self.tv_rows]
        for attr in ("canvas", "wrap"):
            widget = getattr(self.tv_rows, attr, None)
            if widget is not None:
                targets.append(widget)
        ok = 0
        for widget in targets:
            try:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop)
                ok += 1
            except Exception as exc:          # 其中一个挂不上不影响其余
                self.log(trf("拖放导入不可用（只影响拖拽，按钮照常）：{v1}", v1=exc), "warning")
        self._drop_ready = ok > 0
        return self._drop_ready

    def _on_drop(self, event: Any) -> str:
        """拖进来的文件只用第一个 .csv；别的一律不动。"""
        raw = str(getattr(event, "data", "") or "").strip()
        files = self.tk.splitlist(raw) if raw else []
        csvs = [f for f in files if str(f).lower().endswith(".csv")]
        if not csvs:
            messagebox.showwarning(tr("导回判定"), tr("只认 .csv 文件：把导出的结果表改好再拖进来"))
            return "break"
        self.import_verdicts(csvs[0])
        return "break"

    # ==================================================================
    # 3. 规则
    # ==================================================================
    # ------------------------------------------------------------ 列设置 / 封面
    def _cover_col_w(self) -> int:
        """勾选列宽度：显示封面时给缩略图留位置，关掉就收窄成一个小方框。"""
        if HAS_THUMB and getattr(self, "var_cover", None) is not None and self.var_cover.get():
            return THUMB_W + 52
        return 46

    def _on_cover_btn(self) -> None:
        """封面开关：立刻重画列表，并把选择记进配置。"""
        on = bool(self.var_cover.get())
        self.cfg.set("ui.show_cover", on)
        self.cfg.save()
        try:
            self.tv_videos.column("#0", width=self._cover_col_w())
        except Exception:
            pass
        self._render_videos()

    def _apply_column_cfg(self) -> None:
        """启动时按上次存的顺序/显隐摆列；配置是空的就保持代码里的默认。"""
        order = self.cfg.get("ui.result_columns", []) or []
        hidden = self.cfg.get("ui.result_hidden", []) or []
        # 老配置没有「稿件标题」这一列：一次性插到账号右边，别让它掉到表格最末尾
        if order and not self.cfg.get("ui.vtitle_col_migrated", False):
            if "vtitle" not in order and "vtitle" not in hidden:
                try:
                    at = order.index("acc") + 1
                except ValueError:
                    at = 0
                order.insert(at, "vtitle")
                self.cfg.set("ui.result_columns", list(order))
                self.cfg.save()
            self.cfg.set("ui.vtitle_col_migrated", True)
            self.cfg.save()
        try:
            self.tv_rows.set_columns(list(order), list(hidden))
        except Exception:
            pass

    def _on_columns_changed(self, order: list[str]) -> None:
        """列一动就存盘：下次打开还是这个样子。"""
        self.cfg.set("ui.result_columns", list(order))
        self.cfg.set("ui.result_hidden",
                     [c for c in self._data_cols if c not in order])
        self.cfg.save()

    def open_columns(self) -> None:
        """列设置窗口：每列一个开关，▲▼ 手动调位置（表头也能直接拖）。"""
        C = theme.C
        win = tk.Toplevel(self)
        win.title(tr("列设置"))
        win.configure(bg=C["canvas"])
        # 不用 transient()：从属窗口的标题栏不吃 DWM 深色开关（会留一条白边），置顶代替
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        body = tk.Frame(win, bg=C["canvas"])
        body.pack(fill="both", expand=True, padx=12, pady=10)
        tk.Label(body, text=tr("勾上就显示；▲▼ 调顺序；表头也能直接拖着换位置"),
                 bg=C["canvas"], fg=C["text2"], anchor="w", justify="left",
                 wraplength=330, font=(self._font[0], 9)).pack(anchor="w", pady=(0, 6))

        # 底部按钮先占住（side=bottom），列表再吃掉剩下的高度：
        # 175% 缩放下 13 列比屏幕高，以前「恢复默认 / 关闭」会被挤出屏幕外。
        bar = tk.Frame(body, bg=C["canvas"])
        bar.pack(side="bottom", fill="x", pady=(8, 0))

        holder = tk.Frame(body, bg=C["card"])
        holder.pack(fill="both", expand=True)
        canvas = tk.Canvas(holder, bg=C["card"], highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        box = tk.Frame(canvas, bg=C["card"])
        win_id = canvas.create_window((0, 0), window=box, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        box.bind("<Configure>",
                 lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(win_id, width=e.width))

        def _wheel(event):
            step = int(-event.delta / 120) or (-1 if event.delta > 0 else 1)
            canvas.yview_scroll(step, "units")
            return "break"

        win.bind("<MouseWheel>", _wheel)

        def rebuild() -> None:
            for child in box.winfo_children():
                child.destroy()
            shown = self.tv_rows.column_order()
            for col in self._data_cols:
                line = tk.Frame(box, bg=C["card"])
                line.pack(fill="x", pady=1)
                var = tk.BooleanVar(value=col in shown)
                ttk.Checkbutton(
                    line, text=i18n.trc(self._row_labels.get(col, col)), variable=var,
                    style="Card.TCheckbutton",
                    command=lambda c=col, v=var: (self.tv_rows.show_column(c, bool(v.get())),
                                                  rebuild())).pack(side="left")
                if col in shown:
                    # 箭头用 i18n.arrow 统一：中文 ▼▲，英文 v ^（Segoe UI 没有 ▼▲ 字形）
                    ttk.Button(line, text=i18n.arrow(True).strip(), width=3,
                               command=lambda c=col: (self.tv_rows.move_column(c, 1),
                                                      rebuild())).pack(side="right")
                    ttk.Button(line, text=i18n.arrow(False).strip(), width=3,
                               command=lambda c=col: (self.tv_rows.move_column(c, -1),
                                                      rebuild())).pack(side="right", padx=2)
            canvas.yview_moveto(0)

        rebuild()
        ttk.Button(bar, text=tr("恢复默认"),
                   command=lambda: (self.tv_rows.set_columns(list(self._data_cols), []),
                                    rebuild())).pack(side="left")
        ttk.Button(bar, text=tr("关闭"), command=win.destroy).pack(side="right")

        # 高度按内容算，但不超过屏幕：超出的部分靠列表里的滚动条
        win.update_idletasks()
        need_w = max(360, win.winfo_reqwidth())
        need_h = win.winfo_reqheight()
        screen_h = win.winfo_screenheight()
        w = min(need_w, max(320, win.winfo_screenwidth() - 80))
        h = min(need_h, max(280, screen_h - 160))
        x = self.winfo_rootx() + max(0, (self.winfo_width() - w) // 2)
        y = self.winfo_rooty() + max(0, (self.winfo_height() - h) // 3)
        x = max(0, min(int(x), max(0, win.winfo_screenwidth() - w)))
        y = max(0, min(int(y), max(0, screen_h - h)))
        win.geometry(f"{int(w)}x{int(h)}+{int(x)}+{int(y)}")
        win.minsize(320, 260)
        try:
            theme.set_titlebar_dark(win, theme.is_dark(), True)
        except Exception:
            pass

    # ------------------------------------------------------------ 自动翻译
    def _setup_translate(self) -> None:
        """按设置和界面语言接上翻译；接口没配好就只提示一次，不影响别的功能。"""
        want = bool(self.cfg.get("ui.auto_translate", False))
        target = "en" if i18n.is_en() else "zh"
        client = None
        if want:
            client = llm.LLMClient(api_key=self.cfg.get("llm.api_key", ""),
                                   base_url=self.cfg.get("llm.base_url", ""),
                                   model=self.cfg.get("llm.model", ""),
                                   provider=str(self.cfg.get("llm.provider", "deepseek")))
            if not client.ready:
                client = None
                if not getattr(self, "_tr_warned", False):
                    self._tr_warned = True
                    self.log(tr("自动翻译已打开，但 AI 接口还没配好（Base URL / 模型 / Key），"
                                "先配好接口才会生效"), "warning")
        translate.configure(target if client else "", client,
                            app_dir() / translate.CACHE_NAME,
                            notify=lambda: self.queue.put({"type": "translate_done"}))
        if client is not None:
            self._refresh_translated_rows()

    def _refresh_translated_rows(self) -> None:
        """翻译有了新结果：按行重新算显示值，勾选状态不动。"""
        try:
            iids = self.tv_rows.get_children()
        except Exception:
            return
        for iid in iids:
            row = self.tv_rows.row_of(iid)
            if row is None:
                continue
            try:
                self.tv_rows.item(iid, values=row_values(row))
            except Exception:
                pass

    # ==================================================================
    # 2.5 数据页（SQLite 概览 / 分析 / 明细）
    # ==================================================================
    def _build_data(self, parent: tk.Frame) -> None:
        parent.configure(bg=theme.C["canvas"])
        self.data_page = datapage.build(parent, self.cfg, host=self)
        self.data_page.pack(fill="both", expand=True)

    def refresh_data_page(self) -> None:
        """扫描完 / 删除完调一次，让数据页不至于停在旧数字上。"""
        page = getattr(self, "data_page", None)
        if page is not None:
            try:
                page.refresh()
            except Exception:
                pass

    def sync_verdict_rows(self, keys: list[str]) -> int:
        """库里改过判定之后，把工作台内存里的同一批行刷成库里的结论。

        两页是同一个真相源（SQLite），但工作台的 Row.verdict 是属性算出来的：
        改判 / AI 采纳 / 撤销 / 白名单刷新 / CSV 导回只要落了库，都得回灌一次，
        否则切回工作台还是旧判定，两页看着像各说各话。
        """
        want = {str(k) for k in (keys or []) if str(k or "")}
        if not want:
            return 0
        try:
            recs = dbmod.shared().rows_by_keys(sorted(want))
        except Exception:
            return 0
        by_key: dict[str, Row] = {}
        for row in list(getattr(self, "rows", None) or []):
            by_key.setdefault(
                dbmod.result_key(row.kind, row.bvid, row.rpid, row.cid,
                                 row.dmid), row)
        n = 0
        for d in recs:
            row = by_key.get(str(d.get("key") or ""))
            if row is None:
                continue
            v = str(d.get("verdict") or "")
            if not v:
                continue
            row.verdict_fix = v            # 库里的终值优先，覆盖本次重算
            vc = str(d.get("verdict_content") or "")
            # ai_verdict 只要非空就算「AI 判过 → 不正常」，所以只在这一种情况写
            row.ai_verdict = "不正常" if vc == "不正常" else ""
            row.ai_reason = str(d.get("ai_reason") or row.ai_reason or "")
            row.skip_reason = str(d.get("skip_reason") or "")
            self._update_row(row)
            n += 1
        if n:
            self._refresh_count()
        return n

    def _persist_rows(self, rows: list[Row]) -> None:
        """扫描结果写进 SQLite。

        判定列在库里是「首判定」：重复扫到同一条时只刷新正文/时间，
        判定不会被覆盖（AI 改过的结论因此能留下来）。

        上万条时丢后台线程写：这里在主线程，每次 commit 十几毫秒，
        十万条连着提交能把界面冻住半分钟。
        """
        if not rows:
            return
        if len(rows) > 3000:
            batch = list(rows)
            threading.Thread(target=self._persist_rows_bg, args=(batch,),
                             daemon=True).start()
            self.log(trf("量比较大（{n} 条），正在后台写库，写完会提示",
                         n=len(batch)))
            return
        self._persist_rows_sync(rows)

    def _write_rows(self, rows: list[Row]) -> int:
        mid_map: dict[str, int] = {}
        for a in accounts.list_accounts(self.cfg):
            mid_map[str(a.get("uname") or "")] = int(a.get("mid") or 0)
        cur_mid = int((self.me or {}).get("mid") or 0)
        groups: dict[int, list[Row]] = {}
        for r in rows:
            m = mid_map.get(str(r.account or ""), 0) or cur_mid
            groups.setdefault(m, []).append(r)
        store_db = dbmod.shared()
        total = 0
        for m, rs in groups.items():
            total += store_db.upsert_rows(rs, account_mid=m)
        return total

    def _persist_rows_sync(self, rows: list[Row]) -> None:
        try:
            total = self._write_rows(rows)
            self.log(trf("已写入数据库 {n} 条", n=total))
            self.refresh_data_page()
        except Exception as exc:
            self.log(trf("写入数据库失败：{e}", e=exc), "warning")

    def _persist_rows_bg(self, rows: list[Row]) -> None:
        try:
            total = self._write_rows(rows)
            self.queue.put({"type": "log", "level": "info",
                            "message": trf("已写入数据库 {n} 条", n=total)})
            self.queue.put({"type": "data_dirty"})
        except Exception as exc:
            self.queue.put({"type": "log", "level": "warning",
                            "message": trf("写入数据库失败：{e}", e=exc)})

    def _build_rules(self, parent: ttk.Frame) -> None:
        C = theme.C
        parent.configure(bg=C["canvas"])

        card = theme.Card(parent, title=tr("命中规则"))
        card.pack(fill="both", expand=True, padx=14, pady=(12, 8))
        top = tk.Frame(card.body, bg=C["card"])
        top.pack(fill="x", pady=(0, 10))

        tk.Label(top, text=tr("组合方式"), bg=C["card"], fg=C["text2"],
                 font=(self._font[0], 10)).pack(side="left")
        self.var_logic = tk.StringVar(value=self.cfg.get("rules.logic", "any"))
        ttk.Radiobutton(top, text=tr("任一命中"), value="any",
                        variable=self.var_logic).pack(side="left", padx=(8, 2))
        ttk.Radiobutton(top, text=tr("全部命中"), value="all",
                        variable=self.var_logic).pack(side="left", padx=2)
        self.var_case = tk.BooleanVar(value=bool(self.cfg.get("rules.case_sensitive", False)))
        ttk.Checkbutton(top, text=tr("区分大小写"), variable=self.var_case,
                        style="Card.TCheckbutton").pack(side="left", padx=14)

        ttk.Button(top, text=tr("＋ 新增规则"), style="Primary.TButton",
                   command=self.add_rule_dialog).pack(side="right")
        ttk.Button(top, text=tr("编辑"), command=self.edit_rule).pack(side="right", padx=(0, 8))
        ttk.Button(top, text=tr("删除"), command=self.del_rule).pack(side="right", padx=(0, 4))
        ttk.Button(top, text="↑", width=2, command=lambda: self._move_rule(-1)).pack(side="right", padx=2)
        ttk.Button(top, text="↓", width=2, command=lambda: self._move_rule(1)).pack(side="right")

        holder = tk.Frame(card.body, bg=C["card"])
        holder.pack(fill="both", expand=True)
        cols = ("name", "kind", "pattern", "cond", "comment", "danmaku", "note")
        self.tv_rules = ttk.Treeview(holder, columns=cols, show="headings")
        for col, label, width in (
            ("name", "名称", 130), ("kind", "类型", 90), ("pattern", "规则内容", 400),
            ("cond", "条件", 96),
            ("comment", "评论", 82), ("danmaku", "弹幕", 84), ("note", "说明", 280),
        ):
            self.tv_rules.heading(col, text=i18n.trc(label))
            self.tv_rules.column(col, width=width,
                                 anchor="center" if col in ("kind", "cond", "comment", "danmaku") else "w")
        sb = ttk.Scrollbar(holder, orient="vertical", command=self.tv_rules.yview)
        # 英文的规则说明比中文长一半，横着也得能拖到底
        sbx = ttk.Scrollbar(holder, orient="horizontal", command=self.tv_rules.xview)
        self.tv_rules.configure(yscrollcommand=sb.set, xscrollcommand=sbx.set)
        self.tv_rules.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        sbx.grid(row=1, column=0, sticky="we", pady=(4, 0))
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        self.tv_rules.bind("<Double-1>", lambda e: self.edit_rule())

        test = theme.Card(parent, title=tr("规则测试"))
        test.pack(fill="x", padx=14, pady=(0, 10))
        self.var_test = tk.StringVar()
        ttk.Entry(test.body, textvariable=self.var_test).pack(
            side="left", fill="x", expand=True)
        ttk.Button(test.body, text=tr("测试"), style="Primary.TButton",
                   command=self.test_rule).pack(side="left", padx=(8, 0))
        self.lbl_test = tk.Label(test.body, text="", bg=C["card"], fg=C["text2"],
                                 font=(self._font[0], 9))
        self.lbl_test.pack(side="left", padx=12)

        self._fill_rules()

    def _rule_objects(self) -> list[Rule]:
        return [Rule.from_dict(d) for d in self.cfg.get("rules.items", [])]

    def _fill_rules(self) -> None:
        self.tv_rules.delete(*self.tv_rules.get_children())
        for idx, rule in enumerate(self._rule_objects()):
            cond = " ".join(x for x in (
                tr("守卫") if rule.guard else "",
                tr("排除") if rule.deny else "",
            ) if x) or "—"
            self.tv_rules.insert("", "end", iid=str(idx), values=(
                tr(rule.name),
                tr("正则") if rule.is_regex else tr("关键词"),
                rule.pattern,
                cond,
                "✔" if rule.enabled_comment else "✘",
                "✔" if rule.enabled_danmaku else "✘",
                tr(rule.note),
            ))

    def _selected_rule_index(self) -> int | None:
        sel = self.tv_rules.selection()
        if not sel:
            return None
        try:
            return int(sel[0])
        except ValueError:
            return None

    def add_rule_dialog(self) -> None:
        self._rule_editor(None)

    def edit_rule(self) -> None:
        idx = self._selected_rule_index()
        if idx is None:
            return
        self._rule_editor(idx)

    def _rule_editor(self, idx: int | None) -> None:
        rules = self._rule_objects()
        current = rules[idx] if idx is not None and idx < len(rules) else Rule("", "", False, True, "")

        win = tk.Toplevel(self)
        win.withdraw()             # 先不显示：标题栏颜色定好再上屏，避免白条闪一下
        win.title(tr("规则编辑"))
        # 不用 transient()：从属窗口的标题栏不吃 DWM 深色开关（会留一条白边），置顶 + grab 代替
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        win.configure(bg=theme.C["canvas"])
        w, h = 720, 440
        x = self.winfo_rootx() + max(0, (self.winfo_width() - w) // 2)
        y = self.winfo_rooty() + max(0, (self.winfo_height() - h) // 2)
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.columnconfigure(1, weight=1)
        win.rowconfigure(8, weight=1)

        var_name = tk.StringVar(value=current.name)
        var_pattern = tk.StringVar(value=current.pattern)
        var_regex = tk.BooleanVar(value=current.is_regex)
        var_comment = tk.BooleanVar(value=bool(current.enabled_comment))
        var_danmaku = tk.BooleanVar(value=bool(current.enabled_danmaku))
        var_note = tk.StringVar(value=current.note)
        # 守卫 / 排除必须能看见、能改 —— 以前保存时直接把它们丢了：
        # 编辑一次「刷量服务」就把「必须带服务/价格/联系上下文」这个守卫丢掉，
        # 规则变成裸关键词匹配，误伤一大片，两页的命中一起变脏。
        var_guard = tk.StringVar(value=current.guard)
        var_deny = tk.StringVar(value=current.deny)

        rows = [
            ("名称", ttk.Entry(win, textvariable=var_name, width=50)),
            ("规则内容", ttk.Entry(win, textvariable=var_pattern, width=50)),
            ("守卫（必须同时命中）", ttk.Entry(win, textvariable=var_guard, width=50)),
            ("排除（命中就作废）", ttk.Entry(win, textvariable=var_deny, width=50)),
            ("说明", ttk.Entry(win, textvariable=var_note, width=50)),
        ]
        for i, (label, widget) in enumerate(rows):
            ttk.Label(win, text=tr(label)).grid(row=i, column=0, sticky="w", padx=10, pady=6)
            widget.grid(row=i, column=1, columnspan=2, sticky="we", padx=10, pady=6)
        ttk.Checkbutton(win, text=tr("按正则匹配（否则按纯文本包含）"),
                        variable=var_regex).grid(row=5, column=1, sticky="w", padx=10, pady=4)
        # 作用范围：评论、弹幕各一个开关，可以只开一边
        scope = tk.Frame(win, bg=theme.C["canvas"])
        scope.grid(row=6, column=1, columnspan=2, sticky="w", padx=10, pady=4)
        ttk.Checkbutton(scope, text=tr("评论开启"), variable=var_comment).pack(side="left")
        ttk.Checkbutton(scope, text=tr("弹幕开启"), variable=var_danmaku).pack(side="left", padx=(16, 0))
        tk.Label(scope, text=tr("（两个都关 = 这条规则停用）"), fg=theme.C["text3"],
                 bg=theme.C["canvas"], font=(self._font[0], 9)).pack(side="left", padx=(10, 0))
        tk.Label(win, text=tr("提示：正则里 | 表示「或」，\\d 表示数字，非贪婪用 *?；"
                              "守卫和排除永远按正则算，留空就是不加条件"),
                 fg=theme.C["text3"], bg=theme.C["canvas"],
                 font=(self._font[0], 9), justify="left", wraplength=680).grid(
            row=7, column=0, columnspan=3, sticky="w", padx=10)

        def save() -> None:
            name = var_name.get().strip()
            pattern = var_pattern.get()
            if not name or not pattern:
                messagebox.showwarning(tr("提示"), tr("名称和规则内容都不能为空"), parent=win)
                return
            new_rule = rule_from_editor(
                name, pattern, var_regex.get(), var_note.get().strip(),
                var_comment.get(), var_danmaku.get(),
                var_guard.get().strip(), var_deny.get().strip())
            import re
            try:
                if new_rule.is_regex:
                    re.compile(pattern)
                # 守卫 / 排除在引擎里永远按正则编译，存之前先验一遍
                for src in (new_rule.guard, new_rule.deny):
                    if src:
                        re.compile(src)
            except re.error as exc:
                messagebox.showerror(tr("正则错误"),
                                     trf("这个正则编译不通过：\n{v1}", v1=exc), parent=win)
                return
            data = self.cfg.get("rules.items", [])
            if idx is None:
                data.append(new_rule.to_dict())
            else:
                data[idx] = new_rule.to_dict()
            self.cfg.set("rules.items", data)
            self.cfg.save()
            self._fill_rules()
            win.destroy()

        ttk.Button(win, text=tr("保存"), command=save).grid(row=8, column=1, sticky="e", padx=10, pady=10)
        ttk.Button(win, text=tr("取消"), command=win.destroy).grid(row=8, column=2, sticky="w", padx=10)

        # 上屏前把 DWM 深色开关写好，窗口第一次露面标题栏就是深的
        win.update_idletasks()
        theme.set_titlebar_dark(win, theme.is_dark(), True)
        win.deiconify()
        win.grab_set()

    def del_rule(self) -> None:
        idx = self._selected_rule_index()
        if idx is None:
            return
        data = self.cfg.get("rules.items", [])
        if not (0 <= idx < len(data)):
            return
        if not messagebox.askyesno(tr("确认"),
                                   trf("删除规则「{name}」？", name=data[idx].get("name"))):
            return
        data.pop(idx)
        self.cfg.set("rules.items", data)
        self.cfg.save()
        self._fill_rules()

    def _move_rule(self, delta: int) -> None:
        idx = self._selected_rule_index()
        if idx is None:
            return
        data = self.cfg.get("rules.items", [])
        target = idx + delta
        if not (0 <= target < len(data)):
            return
        data[idx], data[target] = data[target], data[idx]
        self.cfg.set("rules.items", data)
        self.cfg.save()
        self._fill_rules()
        self.tv_rules.selection_set(str(target))

    def test_rule(self) -> None:
        text = self.var_test.get()
        try:
            engine = RuleEngine(
                self._rule_objects() + load_keyword_rules(app_dir() / KEYWORD_FILE_NAME),
                logic=self.var_logic.get(),
                case_sensitive=self.var_case.get(),
            )
            result = engine.match(text)
        except RuleError as exc:
            self.lbl_test.config(text=trf("规则有错：{v1}", v1=exc))
            return
        if result.matched:
            self.lbl_test.config(text=tr("✓ 命中：") + result.hit_text)
        else:
            self.lbl_test.config(text=tr("✗ 未命中"))

    # ==================================================================
    # 4. 白名单
    # ==================================================================
    def _build_whitelist(self, parent: ttk.Frame) -> None:
        C = theme.C
        parent.configure(bg=C["canvas"])
        note = tk.Label(
            parent,
            text=tr("白名单里的评论永远不会被删：熟人粉丝的 UID、固定用户名、或者某条具体评论的 rpid。每行一个。"),
            bg=C["canvas"], fg=C["text2"], font=(self._font[0], 9), anchor="w")
        note.pack(anchor="w", padx=18, pady=(12, 8))

        grid = tk.Frame(parent, bg=C["canvas"])
        grid.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        self.txt_uids = self._labeled_text(grid, "UID 白名单", 0)
        self.txt_names = self._labeled_text(grid, "用户名白名单", 1)
        self.txt_rpids = self._labeled_text(grid, "rpid 白名单", 2)
        for col in range(3):
            grid.columnconfigure(col, weight=1, uniform="wl")
        grid.rowconfigure(0, weight=1)

        bar = tk.Frame(parent, bg=C["canvas"])
        bar.pack(fill="x", padx=14, pady=(0, 12))
        ttk.Button(bar, text=tr("保存白名单"), style="Primary.TButton",
                   command=self.save_whitelist).pack(side="left")
        ttk.Button(bar, text=tr("按白名单刷新库里判定"), style="Tool.TButton",
                   command=self.refresh_whitelist_hits).pack(side="left", padx=(8, 0))
        tk.Label(bar, text=tr("白名单改了之后点一下：库里原来判违规、现在进了白名单的行会改回正常"),
                 bg=C["canvas"], fg=C["text3"],
                 font=(self._font[0], 9)).pack(side="left", padx=(10, 0))

        self.txt_uids.insert("1.0", "\n".join(str(u) for u in self.cfg.get("whitelist.uids", [])))
        self.txt_names.insert("1.0", "\n".join(self.cfg.get("whitelist.names", [])))
        self.txt_rpids.insert("1.0", "\n".join(str(r) for r in self.cfg.get("whitelist.rpids", [])))

    def _text_with_sb(self, master: tk.Misc, **kw: Any) -> tk.Text:
        """白底无边框文本 + 细滚动条，和卡片一个调子。"""
        C = theme.C
        box = tk.Frame(master, bg=C["card"], highlightbackground=C["line"],
                       highlightthickness=1, bd=0)
        box.pack(fill="both", expand=True)
        text = tk.Text(box, relief="flat", bd=0, padx=10, pady=8,
                       bg=C["card"], fg=C["text"], insertbackground=C["brand"],
                       selectbackground=C["brand_soft"], font=(self._font[0], 10),
                       highlightthickness=0, **kw)
        sb = ttk.Scrollbar(box, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=sb.set)
        text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        return text

    def _labeled_text(self, parent: tk.Misc, title: str, col: int) -> tk.Text:
        card = theme.Card(parent, title=tr(title))
        card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 10, 0))
        text = self._text_with_sb(card.body, height=18, width=26, wrap="none")
        return text

    def current_whitelist(self):
        """按界面上的白名单现读一份，删除前用它再挡一遍。"""
        from .rules import WhiteList
        return WhiteList(
            uids=self.cfg.get("whitelist.uids", []),
            names=self.cfg.get("whitelist.names", []),
            rpids=self.cfg.get("whitelist.rpids", []),
            case_sensitive=bool(self.cfg.get("whitelist.case_sensitive", False)),
        )

    def refresh_whitelist_hits(self) -> None:
        """白名单改过之后，把库里已经判死、但现在进了白名单的行改回正常。

        走 db.mark_whitelist_skip：verdict 和 verdict_content 一起改、落历史；
        改完回灌工作台内存行 + 刷数据页 —— 两页不能一个说正常一个说不正常。
        """
        wl = self.current_whitelist()
        rows = self.db.conn.execute(
            "SELECT key, uid, uname, rpid, dmid, kind FROM results"
            " WHERE deleted=0 AND verdict=? AND result<>'ok'", ("不正常",)).fetchall()
        items: list[tuple[str, str]] = []
        for r in rows:
            hit = wl.blocked(int(r["uid"] or 0), str(r["uname"] or ""),
                             int(r["dmid"] if r["kind"] == "danmaku" else r["rpid"]))
            if not hit:
                continue
            items.append((str(r["key"]), "白名单：" + str(hit)))
        n = self.db.mark_whitelist_skip(items) if items else 0
        self.sync_verdict_rows([k for k, _why in items])
        self.refresh_data_page()
        messagebox.showinfo(
            tr("白名单已刷新"),
            trf("库里 {n} 条原来判违规的记录命中白名单，已改回「正常」并备注原因。\n"
                "这些行不会再进删除候选。", n=n))

    def save_whitelist(self) -> None:
        def lines(text: ScrolledText) -> list[str]:
            return [line.strip() for line in text.get("1.0", "end").splitlines() if line.strip()]

        uids = [u for u in lines(self.txt_uids) if u.isdigit()]
        names = lines(self.txt_names)
        rpids = [r for r in lines(self.txt_rpids) if r.isdigit()]
        self.cfg.set("whitelist.uids", uids)
        self.cfg.set("whitelist.names", names)
        self.cfg.set("whitelist.rpids", rpids)
        self.cfg.save()
        self.log(trf('白名单已保存：UID {v1}，用户名 {v2}，rpid {v3}', v1=len(uids), v2=len(names), v3=len(rpids)))
        messagebox.showinfo(tr("完成"), tr("白名单已保存"))

    # ==================================================================
    # 5. 设置
    # ==================================================================
    def _build_settings(self, parent: ttk.Frame) -> None:
        C = theme.C
        parent.configure(bg=C["canvas"])

        # 底部「保存」条先 pack(side="bottom") 占位：pack 先到先得，
        # 不再像旧版那样排在卡片后面被窗口下缘裁掉。
        bottom = tk.Frame(parent, bg=C["canvas"])
        bottom.pack(side="bottom", fill="x", padx=14, pady=(0, 10))
        tk.Frame(bottom, bg=C["line_soft"], height=1).pack(fill="x", pady=(0, 10))
        bottom_row = tk.Frame(bottom, bg=C["canvas"])
        bottom_row.pack(fill="x")
        ttk.Button(bottom_row, text=tr("保存全部设置"), style="Primary.TButton",
                   command=self.save_settings).pack(side="left")
        tk.Label(bottom_row, text=tr("改完记得点保存；规则页的组合方式也一起存在这里"),
                 bg=C["canvas"], fg=C["text3"], font=(self._font[0], 9)).pack(
            side="left", padx=12)

        main = tk.Frame(parent, bg=C["canvas"])
        main.pack(fill="both", expand=True)

        # ---------- 左侧分类栏：左栏选分类，右侧只显示这一类的选项 ----------
        sidebar = tk.Frame(main, bg=C["head"], width=232)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        tk.Frame(main, bg=C["line"], width=1).pack(side="left", fill="y")

        tk.Label(sidebar, text=tr("设置"), bg=C["head"], fg=C["text"],
                 font=theme.F["h1"], anchor="w").pack(fill="x", padx=18, pady=(18, 12))

        detail = tk.Frame(main, bg=C["canvas"])
        detail.pack(side="left", fill="both", expand=True)
        detail.grid_rowconfigure(0, weight=1)
        detail.grid_columnconfigure(0, weight=1)

        self._settings_pages: dict[str, tk.Frame] = {}
        self._sidebar_rows: dict[str, tuple] = {}
        self._settings_section = "scan"

        # ---------- 变量先全部建好：切分类只是换显示，填的值不会丢 ----------
        # 扫描
        self.var_page_size = tk.IntVar(value=int(self.cfg.get("scan.page_size", 20)))
        self.var_sub = tk.BooleanVar(value=bool(self.cfg.get("scan.include_sub", True)))
        self.var_delay = tk.DoubleVar(value=float(self.cfg.get("scan.delay_base", 0.6)))
        self.var_max_pages = tk.IntVar(value=int(self.cfg.get("scan.max_pages", 0)))
        self._tier_show = [tr(t) for t in TIERS]
        try:
            _tier_cur = int(self.cfg.get("scan.default_tier", 0) or 0)
        except Exception:
            _tier_cur = 0
        if not 0 <= _tier_cur < len(TIERS):
            _tier_cur = 0
        self.var_default_tier = tk.StringVar(value=self._tier_show[_tier_cur])
        # 每天自动扫描 / 自动化
        self.var_daily = tk.BooleanVar(value=bool(self.cfg.get("scan.daily_enabled", False)))
        self.var_daily_time = tk.StringVar(value=str(self.cfg.get("scan.daily_time", "03:00")))
        self.var_daily_dm = tk.BooleanVar(value=bool(self.cfg.get("scan.daily_danmaku", True)))
        self.var_auto_export = tk.BooleanVar(
            value=bool(self.cfg.get("auto.export_enabled", True)))
        self.var_auto_collect = tk.BooleanVar(
            value=bool(self.cfg.get("auto.collect_enabled", True)))
        self.var_auto_delete = tk.BooleanVar(
            value=bool(self.cfg.get("auto.delete_enabled", True)))
        self.var_auto_direct = tk.BooleanVar(
            value=bool(self.cfg.get("auto.ai_direct", False)))
        self._ai_tool_labels = dict(automation.AI_TOOLS)
        self._ai_tool_show = {tr(v): k for k, v in self._ai_tool_labels.items()}
        _cur_ai = automation.ai_tool_key(self.cfg)
        self.var_ai_tool_label = tk.StringVar(
            value=tr(self._ai_tool_labels[_cur_ai]))
        self.var_ai_tool_name = tk.StringVar(
            value=str(self.cfg.get("auto.ai_tool_name", "") or ""))
        self._prompt_mode_labels = dict(automation.PROMPT_MODES)
        self._prompt_mode_show = {
            tr(v): k for k, v in self._prompt_mode_labels.items()}
        _cur_pm = automation.prompt_mode(self.cfg)
        self.var_prompt_mode_label = tk.StringVar(
            value=tr(self._prompt_mode_labels[_cur_pm]))
        self.var_auto_batch = tk.IntVar(
            value=int(self.cfg.get("auto.batch_size", 200) or 200))
        # 删除
        self.var_rate = tk.IntVar(value=int(self.cfg.get("delete.rate_per_minute", 10)))
        self.var_limit = tk.IntVar(value=int(self.cfg.get("delete.daily_limit", 100)))
        self.var_dry = tk.BooleanVar(value=bool(self.cfg.get("delete.dry_run", True)))
        self.var_skip_top = tk.BooleanVar(value=bool(self.cfg.get("delete.skip_top", True)))
        # AI 复核
        self.var_llm = tk.BooleanVar(value=bool(self.cfg.get("llm.enabled", False)))
        self.var_llm_key = tk.StringVar(value=self.cfg.get("llm.api_key", ""))
        self.var_llm_model = tk.StringVar(value=self.cfg.get("llm.model", "deepseek-chat"))
        self.var_llm_base = tk.StringVar(value=self.cfg.get("llm.base_url", "https://api.deepseek.com"))
        self._llm_provider = str(self.cfg.get("llm.provider", "deepseek"))
        self._llm_labels = {llm.provider_label(k): k for k in llm.PRESETS}
        self._llm_show = {tr(k): v for k, v in self._llm_labels.items()}
        self.var_llm_provider_label = tk.StringVar(
            value=tr(llm.provider_label(self._llm_provider)))
        # 外观与语言
        self._theme_labels = {"auto": "跟随系统", "light": "亮色", "dark": "深色"}
        self._theme_show = {k: tr(v) for k, v in self._theme_labels.items()}
        self.var_theme_label = tk.StringVar(
            value=self._theme_show.get(self._theme_mode(), tr("跟随系统")))
        self._lang_labels = {"auto": "跟随系统", "zh": "中文", "en": "English"}
        self._lang_show = {k: tr(v) for k, v in self._lang_labels.items()}
        cur_lang = str(self.cfg.get("ui.language", "auto")).lower()
        cur_lang = cur_lang if cur_lang in self._lang_labels else "auto"
        self.var_lang = tk.StringVar(value=self._lang_show[cur_lang])
        self.var_auto_tr = tk.BooleanVar(value=bool(self.cfg.get("ui.auto_translate", False)))
        # 缓存与垃圾清理
        self.var_keep_days = tk.IntVar(value=int(self.cfg.get("maintenance.cache_keep_days", 7)))
        self.var_audit_days = tk.IntVar(value=int(self.cfg.get("maintenance.audit_keep_days", 90)))
        self.var_auto_clean = tk.BooleanVar(value=bool(self.cfg.get("maintenance.auto_clean", True)))
        self.var_clean_audit = tk.BooleanVar(value=bool(self.cfg.get("maintenance.clean_audit", False)))

        # ---------- 页面与分组小工具 ----------
        def _page(key: str, title: str) -> tk.Frame:
            # 每个分类独立滚动：自动化这类配置项多的页，最小窗口下也能滚到全部内容
            outer = tk.Frame(detail, bg=C["canvas"])
            outer.grid(row=0, column=0, sticky="nsew")
            self._settings_pages[key] = outer
            head = tk.Frame(outer, bg=C["canvas"])
            head.pack(fill="x", padx=30, pady=(22, 16))
            tk.Label(head, text=tr(title), bg=C["canvas"], fg=C["text"],
                     font=theme.F["h1"], anchor="w").pack(side="left")
            wrap = tk.Frame(outer, bg=C["canvas"])
            wrap.pack(fill="both", expand=True, padx=(30, 10), pady=(0, 10))
            canvas = tk.Canvas(wrap, bg=C["canvas"], highlightthickness=0, bd=0)
            sb = ttk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
            body = tk.Frame(canvas, bg=C["canvas"])
            win = canvas.create_window((0, 0), window=body, anchor="nw")
            canvas.configure(yscrollcommand=sb.set)
            canvas.pack(side="left", fill="both", expand=True)

            def _sync_scroll(_e=None) -> None:
                canvas.configure(scrollregion=canvas.bbox("all"))
                need = body.winfo_reqheight()
                have = canvas.winfo_height()
                if need > have + 2:
                    if not sb.winfo_ismapped():
                        sb.pack(side="right", fill="y", padx=(4, 0))
                else:
                    if sb.winfo_ismapped():
                        sb.pack_forget()
                    canvas.yview_moveto(0)

            def _on_canvas(e) -> None:
                canvas.itemconfigure(win, width=max(100, e.width))
                _sync_scroll()

            def _wheel(e) -> None:
                if body.winfo_reqheight() <= canvas.winfo_height() + 2:
                    return
                d = getattr(e, "delta", 0)
                step = -1 if d > 0 else (1 if d < 0 else 0)
                if getattr(e, "num", 0) == 4:
                    step = -1
                elif getattr(e, "num", 0) == 5:
                    step = 1
                if step:
                    canvas.yview_scroll(step * 3, "units")

            def _enter(_e=None) -> None:
                canvas.bind_all("<MouseWheel>", _wheel)

            def _leave(_e=None) -> None:
                canvas.unbind_all("<MouseWheel>")

            body.bind("<Configure>", _sync_scroll)
            canvas.bind("<Configure>", _on_canvas)
            outer.bind("<Enter>", _enter)
            outer.bind("<Leave>", _leave)
            return body

        def _group(parent: tk.Frame, bottom: int = 16) -> tk.Frame:
            g = tk.Frame(parent, bg=C["card"], highlightbackground=C["line"],
                         highlightthickness=1, bd=0)
            g.pack(fill="x", pady=(0, bottom))
            return g

        def _sep(parent: tk.Frame) -> None:
            tk.Frame(parent, bg=C["line_soft"], height=1).pack(fill="x", padx=14)

        def _setting(parent: tk.Frame, label: str, factory, first: bool = False,
                     pady: int = 9) -> tk.Widget:
            """一行设置：说明在左，控件靠右对齐。"""
            if not first:
                _sep(parent)
            row = tk.Frame(parent, bg=C["card"])
            row.pack(fill="x", padx=14, pady=pady)
            row.grid_columnconfigure(0, weight=1)
            tk.Label(row, text=tr(label), bg=C["card"], fg=C["text"],
                     font=(self._font[0], 10), anchor="w").grid(
                row=0, column=0, sticky="w")
            widget = factory(row)
            widget.grid(row=0, column=1, sticky="e")
            return widget

        def _block(parent: tk.Frame, factory, first: bool = False,
                   pady=10) -> tk.Widget:
            if not first:
                _sep(parent)
            row = tk.Frame(parent, bg=C["card"])
            row.pack(fill="x", padx=14, pady=pady)
            return factory(row)

        def _note(parent: tk.Frame, text: str = "", top: int = 0,
                  bottom: int = 16) -> tk.Label:
            lbl = tk.Label(parent, text=text, bg=C["canvas"], fg=C["text3"],
                           font=(self._font[0], 9), anchor="w", justify="left",
                           wraplength=620)
            lbl.pack(fill="x", pady=(top, bottom))
            parent.bind("<Configure>",
                        lambda e, l=lbl: l.configure(
                            wraplength=max(240, e.width - 8)), add="+")
            return lbl

        def _toggle(var: tk.BooleanVar):
            return lambda p: ttk.Checkbutton(p, text="", variable=var,
                                             style="Card.TCheckbutton")

        # ---------- 扫描 ----------
        body = _page("scan", "扫描")
        g = _group(body)
        _setting(g, "每页评论数", lambda p: ttk.Spinbox(
            p, from_=10, to=50, increment=10, textvariable=self.var_page_size, width=10),
            first=True)
        _setting(g, "每页间隔(秒)", lambda p: ttk.Spinbox(
            p, from_=0.2, to=10, increment=0.2, textvariable=self.var_delay, width=10))
        _setting(g, "最多页数(0=不限)", lambda p: ttk.Spinbox(
            p, from_=0, to=500, increment=10, textvariable=self.var_max_pages, width=10))
        _setting(g, "连楼中楼一起扫", _toggle(self.var_sub))
        # 读取档位：工作台上随时能临时改，这里只决定「每次打开时的默认值」。
        g2 = _group(body)
        _setting(g2, "默认读取档位", lambda p: ttk.Combobox(
            p, textvariable=self.var_default_tier, values=self._tier_show,
            state="readonly", width=theme.combo_width(18, *self._tier_show)), first=True)
        _note(body, tr("工作台上随时能改；这里只决定每次打开时的默认值。"
                       "「全量（从头读）」等于不用断点。"), bottom=0)

        # ---------- 自动化 ----------
        body = _page("daily", "自动化")
        g = _group(body)
        _setting(g, "启用自动化", _toggle(self.var_daily), first=True)

        def _time_widget(p):
            box = tk.Frame(p, bg=C["card"])
            ttk.Entry(box, textvariable=self.var_daily_time, width=7).pack(side="left")
            tk.Label(box, text=tr("HH:MM（24 小时制）"), bg=C["card"], fg=C["text3"],
                     font=(self._font[0], 9)).pack(side="left", padx=(8, 0))
            return box

        _setting(g, "扫描时间", _time_widget)
        _setting(g, "连弹幕一起", _toggle(self.var_daily_dm))
        _setting(g, "自动分片（生成 AI 复核批次）", _toggle(self.var_auto_export))
        _setting(g, "每片条数", lambda p: ttk.Spinbox(
            p, from_=20, to=2000, increment=50, textvariable=self.var_auto_batch,
            width=8))
        _setting(g, "自动回采（采纳 AI 结果）", _toggle(self.var_auto_collect))
        _setting(g, "自动删除（判定不正常的行）", _toggle(self.var_auto_delete))
        _tool_combo = _setting(g, "AI 复核工具", lambda p: ttk.Combobox(
            p, textvariable=self.var_ai_tool_label,
            values=list(self._ai_tool_show), state="readonly",
            width=theme.combo_width(16, *self._ai_tool_show)))
        _tool_combo.bind("<<ComboboxSelected>>", self._on_ai_tool_change)

        def _ai_name_widget(p):
            entry = ttk.Entry(p, textvariable=self.var_ai_tool_name, width=24)
            entry.bind("<FocusOut>", self._on_ai_tool_change)
            entry.bind("<Return>", self._on_ai_tool_change)
            return entry

        _setting(g, "自定义工具名称（选「其他 AI」时填写）", _ai_name_widget)
        _prompt_combo = _setting(g, "任务提示词", lambda p: ttk.Combobox(
            p, textvariable=self.var_prompt_mode_label,
            values=list(self._prompt_mode_show), state="readonly",
            width=theme.combo_width(16, *self._prompt_mode_show)))
        _prompt_combo.bind("<<ComboboxSelected>>", self._on_prompt_mode_change)
        _setting(g, "内置 AI 直接处理（不用外部 AI 工具）", _toggle(self.var_auto_direct))
        _note(body, tr("自动处理按扫描先后从旧到新逐片跑完，"
                       "扫到多少待复核就处理多少；每片条数只决定单片大小。"),
              top=0, bottom=8)
        self.lbl_daily = _note(body, "")

        # 自动化断点：每一段跑没跑、豆包启动没有、成功没有
        g_prog = _group(body)

        def _progress_info(row):
            box = tk.Frame(row, bg=C["card"])
            tk.Label(box, text=tr("自动化断点（当前进度）"), bg=C["card"],
                     fg=C["text"], font=(self._font[0], 10, "bold"),
                     anchor="w").pack(anchor="w")
            self._auto_step_labels = {}
            for key, title in (("scan", "扫描 / 日报"), ("export", "自动分片"),
                               ("doubao", "豆包复核"), ("collect", "自动回采"),
                               ("delete", "自动删除")):
                lbl = tk.Label(box, text=f"— {tr(title)}", bg=C["card"],
                               fg=C["text3"], font=(self._font[0], 9),
                               anchor="w", justify="left", wraplength=640)
                lbl.pack(anchor="w", pady=(3 if key == "scan" else 1, 0))
                self._auto_step_labels[key] = lbl
            box.pack(fill="x")
            return box

        _block(g_prog, _progress_info, first=True, pady=10)

        # 豆包定时任务：本机定时任务负责 AI 判定，写完 _out.jsonl 后调用 --auto-collect
        g_doubao = _group(body)

        def _doubao_info(row):
            box = tk.Frame(row, bg=C["card"])
            self.lbl_ai_tool_title = tk.Label(
                box, text="", bg=C["card"], fg=C["text"],
                font=(self._font[0], 10, "bold"), anchor="w")
            self.lbl_ai_tool_title.pack(anchor="w")
            self.lbl_doubao = tk.Label(
                box,
                text="",
                bg=C["card"], fg=C["text3"], font=(self._font[0], 9), anchor="w",
                justify="left", wraplength=620)
            self.lbl_doubao.pack(anchor="w", pady=(3, 0))
            self.lbl_prompt_mode = tk.Label(
                box, text="", bg=C["card"], fg=C["text3"],
                font=(self._font[0], 9), anchor="w", justify="left",
                wraplength=620)
            self.lbl_prompt_mode.pack(anchor="w", pady=(4, 0))
            box.pack(fill="x")
            return box

        _block(g_doubao, _doubao_info, first=True, pady=10)

        def _doubao_btn(row):
            box = tk.Frame(row, bg=C["card"])
            self.btn_ai_prompt = ttk.Button(
                box, text="", command=self.copy_doubao_prompt)
            self.btn_ai_prompt.pack(side="left")
            box.pack(fill="x")
            return box

        _block(g_doubao, _doubao_btn, pady=(0, 10))
        self._refresh_ai_tool_ui()

        # Windows 计划任务：软件关闭后由系统到点启动 --auto，跑完整自动化周期后退出
        g2 = _group(body)

        def _autostart_info(row):
            box = tk.Frame(row, bg=C["card"])
            tk.Label(box, text=tr("Windows 后台自动化"), bg=C["card"],
                     fg=C["text"], font=(self._font[0], 10, "bold"),
                     anchor="w").pack(anchor="w")
            self.lbl_autostart = tk.Label(
                box, text=tr("计划任务：正在检查…"), bg=C["card"],
                fg=C["text3"], font=(self._font[0], 9), anchor="w",
                justify="left", wraplength=620)
            self.lbl_autostart.pack(anchor="w", pady=(3, 0))
            box.pack(fill="x")
            return box

        _block(g2, _autostart_info, first=True, pady=10)

        def _autostart_btn(row):
            box = tk.Frame(row, bg=C["card"])
            ttk.Button(box, text=tr("同步计划任务"),
                       command=self.sync_autostart).pack(side="left")
            box.pack(fill="x")
            return box

        _block(g2, _autostart_btn, pady=(0, 10))
        _note(body, tr("关闭软件后由 Windows 计划任务到点启动，跑完「回采→删除→扫描/日报→分片」"
                       "后自动退出；电脑关机或睡眠错过时，开机/唤醒后补跑。无需管理员权限。"
                       "自动删除遵守删除页的演练模式、白名单、置顶保护、限速和每日上限。"),
              bottom=8)
        self.lbl_auto_mode = tk.Label(body, text="", bg=C["canvas"],
                                      fg=C["text3"], font=(self._font[0], 9),
                                      anchor="w", justify="left", wraplength=620)
        self.lbl_auto_mode.pack(fill="x", pady=(0, 8))
        body.bind("<Configure>", lambda e: self.lbl_auto_mode.configure(
            wraplength=max(240, e.width - 8)), add="+")

        # ---------- 删除 ----------
        body = _page("delete", "删除")
        g = _group(body)
        _setting(g, "每分钟删除数", lambda p: ttk.Spinbox(
            p, from_=1, to=60, textvariable=self.var_rate, width=10), first=True)
        _setting(g, "每日删除上限", lambda p: ttk.Spinbox(
            p, from_=1, to=2000, textvariable=self.var_limit, width=10))
        _setting(g, "默认演练模式（不实际删除）", _toggle(self.var_dry))
        _setting(g, "置顶不处理（置顶评论 / 受保护弹幕）", _toggle(self.var_skip_top))

        # ---------- AI 复核 ----------
        body = _page("ai", "AI 复核")
        g = _group(body)
        _setting(g, "启用 AI 复核", _toggle(self.var_llm), first=True)
        combo = _setting(g, "接口类型", lambda p: ttk.Combobox(
            p, textvariable=self.var_llm_provider_label, values=list(self._llm_show),
            state="readonly", width=28))
        combo.bind("<<ComboboxSelected>>", self._on_provider_change)
        _setting(g, "Base URL", lambda p: ttk.Entry(
            p, textvariable=self.var_llm_base, width=40))
        _setting(g, "模型名", lambda p: ttk.Entry(
            p, textvariable=self.var_llm_model, width=28))
        _setting(g, "API Key", lambda p: ttk.Entry(
            p, textvariable=self.var_llm_key, width=40, show="*"))
        act = tk.Frame(body, bg=C["canvas"])
        act.pack(fill="x", pady=(0, 8))
        ttk.Button(act, text=tr("测试连接"), command=self.test_llm).pack(side="left")
        self.lbl_llm_hint = tk.Label(act, text=llm.preset(self._llm_provider)["hint"],
                                     bg=C["canvas"], fg=C["text3"],
                                     font=(self._font[0], 9), justify="left",
                                     anchor="w", wraplength=620)
        self.lbl_llm_hint.pack(side="left", padx=(12, 0))
        body.bind("<Configure>", lambda e: self.lbl_llm_hint.configure(
            wraplength=max(200, e.width - 110)), add="+")

        # ---------- 外观与语言 ----------
        body = _page("look", "外观与语言")
        g = _group(body)
        theme_combo = _setting(g, "外观", lambda p: ttk.Combobox(
            p, textvariable=self.var_theme_label, values=list(self._theme_show.values()),
            state="readonly", width=12), first=True)
        theme_combo.bind("<<ComboboxSelected>>", self._on_theme_pick)
        _setting(g, "界面语言", lambda p: ttk.Combobox(
            p, textvariable=self.var_lang, values=list(self._lang_show.values()),
            state="readonly", width=14))
        g2 = _group(body)
        _setting(g2, "自动翻译（稿件标题 / 用户名 / 评论内容）", _toggle(self.var_auto_tr),
                 first=True)
        _note(body, tr("翻成界面语言，走上面那个 AI 接口；译文会缓存，同样的文字只翻一次。"
                       "接口没配好时这个开关不生效。"), bottom=0)

        # ---------- 缓存与垃圾清理 ----------
        body = _page("house", "缓存与垃圾清理")

        # 位置：数据库 / 缓存垃圾各自可选目录并一键搬过去
        g_loc = _group(body)

        def _location_row(first: bool, title: str, label_attr: str, command) -> None:
            if not first:
                _sep(g_loc)
            row = tk.Frame(g_loc, bg=C["card"])
            row.pack(fill="x", padx=14, pady=6)
            left = tk.Frame(row, bg=C["card"])
            left.pack(side="left", fill="x", expand=True)
            tk.Label(left, text=tr(title), bg=C["card"], fg=C["text"],
                     font=(self._font[0], 10), anchor="w").pack(anchor="w")
            lbl = tk.Label(left, text="", bg=C["card"], fg=C["text3"],
                           font=(self._font[0], 9), anchor="w", justify="left",
                           wraplength=520)
            lbl.pack(anchor="w", pady=(2, 0))
            setattr(self, label_attr, lbl)
            ttk.Button(row, text=tr("选择位置并移动"), command=command).pack(
                side="right", padx=(12, 0))
            body.bind("<Configure>",
                      lambda e, l=lbl: l.configure(
                          wraplength=max(180, e.width - 210)), add="+")

        _location_row(True, "数据库位置", "lbl_db_dir", self.choose_move_db)
        _location_row(False, "缓存与垃圾位置", "lbl_cache_dir", self.choose_move_cache)

        # 数据目录说明：让用户一眼知道哪些是核心文件、哪些能清
        g_guide = _group(body)

        def _guide_block(row):
            box = tk.Frame(row, bg=C["card"])
            tk.Label(box, text=tr("数据目录说明（哪些不能删）"), bg=C["card"],
                     fg=C["text"], font=(self._font[0], 10, "bold"),
                     anchor="w").pack(anchor="w")
            self._guide_wrap_labels = []

            def _line(badge: str, color: str, text: str) -> None:
                line = tk.Frame(box, bg=C["card"])
                line.pack(fill="x", pady=(6, 0))
                tk.Label(line, text=tr(badge), bg=C["card"], fg=C[color],
                         font=(self._font[0], 9, "bold"), width=17,
                         anchor="w", justify="left").pack(side="left", anchor="n")
                desc = tk.Label(line, text=tr(text), bg=C["card"], fg=C["text2"],
                                font=(self._font[0], 9), anchor="w", justify="left",
                                wraplength=560)
                desc.pack(side="left", fill="x", expand=True)
                self._guide_wrap_labels.append(desc)

            _line("核心 · 勿删", "bad",
                  "bcg.db（全部记录） · config.json（设置和登录 Cookie） · keywords.txt（自定义词库）")
            _line("可清理 · 正在用的别删", "warn",
                  "review（已回采的旧分片） · cli（上次运行结果） · reports（日报） · audit_*.csv（删除审计）")
            _line("可删 · 自动重建", "ok",
                  "covers / emotes / pictures（缓存） · bcg.db.bak-*（确认主库正常后的旧备份）")
            self.lbl_guide_note = tk.Label(
                box, text="", bg=C["card"], fg=C["text3"],
                font=(self._font[0], 9), anchor="w", justify="left",
                wraplength=660)
            self.lbl_guide_note.pack(anchor="w", pady=(8, 0))
            self._refresh_guide_note()
            btns = tk.Frame(box, bg=C["card"])
            btns.pack(fill="x", pady=(8, 0))
            ttk.Button(btns, text=tr("打开数据目录"),
                       command=self.open_data_dir).pack(side="left")
            ttk.Button(btns, text=tr("重新生成说明文件"),
                       command=self.regen_data_guide).pack(side="left", padx=(8, 0))
            body.bind("<Configure>", lambda e: [
                lbl.configure(wraplength=max(260, e.width - 230))
                for lbl in self._guide_wrap_labels], add="+")
            box.pack(fill="x")
            return box

        _block(g_guide, _guide_block, first=True, pady=10)

        g = _group(body)

        def _usage_block(row):
            self.lbl_usage = tk.Label(row, text=tr("正在统计占用…"), bg=C["card"],
                                      fg=C["text2"], font=(self._font[0], 9),
                                      anchor="w", justify="left", wraplength=620)
            self.lbl_usage.pack(fill="x")
            return self.lbl_usage

        _block(g, _usage_block, first=True, pady=10)

        def _btn_block(row):
            box = tk.Frame(row, bg=C["card"])
            ttk.Button(box, text=tr("立即清理缓存"), command=self.clean_cache_now).pack(side="left")
            ttk.Button(box, text=tr("清理旧审计"), command=self.clean_audit_now).pack(
                side="left", padx=(8, 0))
            ttk.Button(box, text=tr("刷新占用"), command=self.refresh_usage).pack(
                side="left", padx=(8, 0))
            box.pack(fill="x")
            return box

        _block(g, _btn_block, pady=(10, 12))
        body.bind("<Configure>", lambda e: self.lbl_usage.configure(
            wraplength=max(240, e.width - 8)), add="+")
        g2 = _group(body)
        _setting(g2, "定时自动清理（启动时 + 每小时）", _toggle(self.var_auto_clean), first=True)

        def _keep_box(p):
            box = tk.Frame(p, bg=C["card"])
            ttk.Spinbox(box, from_=1, to=365, width=5,
                        textvariable=self.var_keep_days).pack(side="left")
            tk.Label(box, text=tr("天（超出的清掉）"), bg=C["card"], fg=C["text2"],
                     font=(self._font[0], 10)).pack(side="left", padx=(6, 0))
            return box

        _setting(g2, "缓存保留天数", _keep_box)
        _setting(g2, "连旧审计一起清", _toggle(self.var_clean_audit))

        def _audit_box(p):
            box = tk.Frame(p, bg=C["card"])
            ttk.Spinbox(box, from_=7, to=3650, increment=30, width=6,
                        textvariable=self.var_audit_days).pack(side="left")
            tk.Label(box, text=tr("天（超出的清掉）"), bg=C["card"], fg=C["text2"],
                     font=(self._font[0], 10)).pack(side="left", padx=(6, 0))
            return box

        _setting(g2, "审计保留天数", _audit_box)

        # ---------- 左栏分类项与切换 ----------
        sections = [
            ("scan", "扫描", "brand"),
            ("daily", "自动化", "blue"),
            ("delete", "删除", "bad"),
            ("ai", "AI 复核", "ok"),
            ("look", "外观与语言", "warn"),
            ("house", "缓存与垃圾清理", "text2"),
        ]
        for key, label, accent_key in sections:
            row = tk.Frame(sidebar, bg=C["head"], cursor="hand2")
            row.pack(fill="x", padx=10, pady=2)
            dot = tk.Label(row, text="●", bg=C["head"], fg=C[accent_key],
                           font=(self._font[0], 10))
            dot.pack(side="left", padx=(10, 8), pady=9)
            lbl = tk.Label(row, text=tr(label), bg=C["head"], fg=C["text"],
                           font=(self._font[0], 10), anchor="w")
            lbl.pack(side="left", fill="x", expand=True, pady=9)
            self._sidebar_rows[key] = (row, dot, lbl, accent_key)
            for w in (row, dot, lbl):
                w.bind("<Button-1>", lambda _e, k=key: self._settings_select(k))

        def _paint_sidebar() -> None:
            c = theme.C
            for k, (row, dot, lbl, accent_key) in self._sidebar_rows.items():
                sel = k == self._settings_section
                bg = c["brand"] if sel else c["head"]
                row.configure(bg=bg)
                dot.configure(bg=bg, fg="#FFFFFF" if sel else c[accent_key])
                lbl.configure(bg=bg, fg="#FFFFFF" if sel else c["text"],
                              font=(self._font[0], 10, "bold") if sel else (self._font[0], 10))

        def _show_section(key: str) -> None:
            if key not in self._settings_pages:
                return
            self._settings_section = key
            self._settings_pages[key].tkraise()
            _paint_sidebar()

        self._settings_select = _show_section
        _show_section("scan")

        # 勾上就立刻生效，不用先点保存；写文件仍然要点保存（下次启动才记得住）
        for _v in (self.var_daily, self.var_daily_time, self.var_daily_dm):
            _v.trace_add("write", lambda *_: self._daily_cfg_sync())
        self.var_dry.trace_add("write", lambda *_: self._refresh_auto_mode())
        self._refresh_daily_label()
        self._refresh_auto_mode()
        self._refresh_autostart_label(checking=True)
        self._refresh_storage_paths()
        self.after(300, self.refresh_usage)

    def _on_provider_change(self, _event=None) -> None:
        """换接口类型：把 Base URL / 模型名换成这个预设的默认值。"""
        shown = self.var_llm_provider_label.get()
        key = (self._llm_show.get(shown)
               or self._llm_labels.get(shown)
               or "custom")
        self._llm_provider = key
        info = llm.preset(key)
        self.var_llm_base.set(info["base_url"])
        self.var_llm_model.set(info["model"])
        try:
            self.lbl_llm_hint.config(text=tr(info["hint"]))
        except Exception:
            pass

    def test_llm(self) -> None:
        """连一下这个接口，把可用模型列出来——本地服务没起来这里会立刻暴露。"""
        provider = self._llm_provider
        base = self.var_llm_base.get().strip()
        model = self.var_llm_model.get().strip()
        key = self.var_llm_key.get().strip()
        self.lbl_llm_hint.config(text=tr("正在连接…"), foreground="#555555")

        def work() -> None:
            try:
                client = llm.LLMClient(api_key=key, base_url=base, model=model,
                                       provider=provider, timeout=15)
                models = client.list_models()
                self.queue.put({"type": "llm_test", "ok": True, "models": models,
                                "provider": provider})
            except Exception as exc:
                self.queue.put({"type": "llm_test", "ok": False, "message": str(exc),
                                "provider": provider})

        threading.Thread(target=work, daemon=True).start()

    def _save_auto_config(self) -> None:
        """把自动化闭环的开关写入内存配置（调用方负责 cfg.save()）。"""
        try:
            batch = int(self.var_auto_batch.get())
        except Exception:
            batch = 200
        batch = max(20, min(batch, 2000))
        try:
            self.var_auto_batch.set(batch)
        except Exception:
            pass
        self.cfg.set("auto.export_enabled", bool(self.var_auto_export.get()))
        self.cfg.set("auto.collect_enabled", bool(self.var_auto_collect.get()))
        self.cfg.set("auto.delete_enabled", bool(self.var_auto_delete.get()))
        self.cfg.set("auto.ai_direct", bool(self.var_auto_direct.get()))
        _tool_key, _tool_name = self._current_ai_tool()
        self.cfg.set("auto.ai_tool", _tool_key)
        self.cfg.set("auto.ai_tool_name", self.var_ai_tool_name.get().strip())
        _mode_key, _mode_name = self._current_prompt_mode()
        self.cfg.set("auto.prompt_mode", _mode_key)
        self.cfg.set("auto.batch_size", batch)

    def save_settings(self) -> None:
        self.cfg.set("scan.page_size", int(self.var_page_size.get()))
        self.cfg.set("scan.include_sub", bool(self.var_sub.get()))
        # 档位只有一个真相源：设置里的默认值 + 工作台上的临时选择
        try:
            _show = self.var_default_tier.get()
            _idx = self._tier_show.index(_show) if _show in self._tier_show else 0
        except Exception:
            _idx = 0
        self.cfg.set("scan.default_tier", int(_idx))
        self.cfg.set("scan.delay_base", float(self.var_delay.get()))
        self.cfg.set("scan.max_pages", int(self.var_max_pages.get()))
        self.cfg.set("delete.rate_per_minute", int(self.var_rate.get()))
        self.cfg.set("delete.daily_limit", int(self.var_limit.get()))
        self.cfg.set("delete.dry_run", bool(self.var_dry.get()))
        self.cfg.set("delete.skip_top", bool(self.var_skip_top.get()))
        self.cfg.set("llm.enabled", bool(self.var_llm.get()))
        self.cfg.set("llm.provider", self._llm_provider)
        self.cfg.set("llm.api_key", self.var_llm_key.get().strip())
        self.cfg.set("llm.model", self.var_llm_model.get().strip())
        self.cfg.set("llm.base_url", self.var_llm_base.get().strip())
        self.cfg.set("maintenance.auto_clean", bool(self.var_auto_clean.get()))
        self.cfg.set("maintenance.cache_keep_days", int(self.var_keep_days.get()))
        self.cfg.set("maintenance.audit_keep_days", int(self.var_audit_days.get()))
        self.cfg.set("maintenance.clean_audit", bool(self.var_clean_audit.get()))
        # 每天自动扫描：时间不合法的退回默认，别存一个跑不起来的配置
        if daily.parse_hhmm(self.var_daily_time.get()) is None:
            self.var_daily_time.set("03:00")
        daily_hm = daily.parse_hhmm(self.var_daily_time.get())
        daily_hhmm = "%02d:%02d" % daily_hm
        self.cfg.set("scan.daily_enabled", bool(self.var_daily.get()))
        self.cfg.set("scan.daily_time", daily_hhmm)
        self.cfg.set("scan.daily_danmaku", bool(self.var_daily_dm.get()))
        self._save_auto_config()
        self.cfg.set("rules.logic", self.var_logic.get())
        self.cfg.set("rules.case_sensitive", bool(self.var_case.get()))
        shown_lang = self.var_lang.get()
        new_lang = next((k for k, v in self._lang_show.items() if v == shown_lang), None)
        if new_lang is None:
            new_lang = next((k for k, v in self._lang_labels.items()
                             if v == shown_lang), "auto")
        lang_changed = new_lang != i18n.preference()
        self.cfg.set("ui.language", new_lang)
        self.cfg.set("ui.auto_translate", bool(self.var_auto_tr.get()))
        self.cfg.set("ui.show_cover", bool(self.var_cover.get()))
        self.cfg.save()
        # 每天自动扫描开关同步到 Windows 计划任务：开着就注册/更新时间，关掉就移除
        auto_warn = ""
        try:
            res = autostart.sync(bool(self.var_daily.get()), daily_hhmm)
            self._autostart_apply_result(res)
            if res.get("ok"):
                if res.get("registered"):
                    self.log(trf("Windows 计划任务已注册：每天 {t}", t=daily_hhmm))
                else:
                    self.log(tr("已移除 Windows 计划任务"))
            elif res.get("supported") is not False:
                auto_warn = str(res.get("error") or "同步失败")
                self.log(trf("计划任务同步失败：{e}", e=auto_warn), "error")
        except Exception as exc:                # noqa: BLE001
            auto_warn = f"{type(exc).__name__}: {exc}"
            self._autostart_error = auto_warn
            self._refresh_autostart_label()
            self.log(trf("计划任务同步失败：{e}", e=auto_warn), "error")
        # 默认档位改了就顺手同步到工作台，省得用户以为没生效
        try:
            if hasattr(self, "var_tier"):
                self.var_tier.set(self._tier_show[_idx])
                self._on_tier_change()
        except Exception:
            pass
        self._setup_translate()      # 开关改完立刻生效，不用等重启
        self._refresh_ai_tool_ui()
        self._refresh_daily_label()
        self._refresh_auto_mode()
        if self.videos:
            self._render_videos()
        self.log(tr("设置已保存"))
        if lang_changed:
            answer = messagebox.askyesno(
                tr("完成"),
                trf("界面语言已保存为 {lang}，重启后生效。现在重启吗？",
                    lang=self._lang_show.get(new_lang, new_lang)))
            if answer:
                self._restart_app()
            return
        if auto_warn:
            messagebox.showwarning(
                tr("完成"),
                trf("设置已保存，但 Windows 计划任务同步失败：{e}", e=auto_warn))
        else:
            messagebox.showinfo(tr("完成"), tr("设置已保存"))

    def _restart_app(self) -> None:
        """重启自己。

        语言是建界面之前定的（所有文案在那时就写进控件了），
        所以换语言只能重开一次进程；这里替用户把这一步做掉。
        """
        import subprocess
        try:
            if getattr(sys, "frozen", False):
                cmd = [sys.executable] + sys.argv[1:]
            else:
                cmd = [sys.executable] + sys.argv
            subprocess.Popen(cmd, cwd=str(app_dir()))
        except Exception as exc:
            messagebox.showwarning(
                tr("提示"),
                trf("自动重启失败：{err}。请手动关掉窗口再重新打开。", err=exc))
            return
        self.destroy()

    # ---- 缓存与垃圾清理 ----
    def _storage_busy(self) -> bool:
        th = getattr(self, "thread", None)
        return bool((th is not None and th.is_alive())
                    or getattr(self, "job", None) is not None)

    def _refresh_storage_paths(self) -> None:
        """刷新设置页上「数据库位置 / 缓存与垃圾位置」两行。"""
        lbl = getattr(self, "lbl_db_dir", None)
        if lbl is not None:
            try:
                path = Path(self.db.path) if self.db is not None else store.db_dir() / store.DB_NAME
            except Exception:
                path = store.db_dir() / store.DB_NAME
            try:
                lbl.config(text=str(path))
            except Exception:
                pass
        lbl2 = getattr(self, "lbl_cache_dir", None)
        if lbl2 is not None:
            try:
                lbl2.config(text=str(store.cache_dir()))
            except Exception:
                pass
        try:
            dataguide.ensure_guide(force=True)
        except Exception:
            pass
        self._refresh_guide_note()

    def _refresh_guide_note(self) -> None:
        """刷新「先看我」说明文件的位置与自动维护提示。"""
        lbl = getattr(self, "lbl_guide_note", None)
        if lbl is None:
            return
        try:
            path = store.app_dir() / dataguide.GUIDE_NAME
            lbl.config(text=trf(
                "说明文件：{v1}（每次启动自动检查，误删会自动补回）", v1=str(path)))
        except Exception:
            pass

    def regen_data_guide(self) -> None:
        """手动重新生成数据目录说明文件。"""
        path = dataguide.ensure_guide(force=True)
        if path is None:
            messagebox.showerror(tr("提示"), tr("生成失败：请检查数据目录是否可写"))
            return
        self._refresh_guide_note()
        self.log(trf("说明文件已重新生成：{v1}", v1=path))

    def choose_move_db(self) -> None:
        """选一个文件夹，把数据库搬过去并立刻切到新位置。"""
        if self.db is None:
            messagebox.showerror(tr("移动失败"), tr("数据库没有打开"))
            return
        cur = Path(self.db.path).parent
        dst = filedialog.askdirectory(parent=self, title=tr("选择数据库存放位置"),
                                      initialdir=str(cur))
        if not dst:
            return
        target = Path(dst)
        try:
            same = target.resolve() == cur.resolve()
        except OSError:
            same = False
        if same:
            messagebox.showinfo(tr("提示"), tr("数据库已经在这个位置了"))
            return
        if (target / store.DB_NAME).exists():
            messagebox.showinfo(
                tr("提示"), trf("目标位置已经有 {name}：\n{v1}", name=store.DB_NAME,
                               v1=str(target)))
            return
        if self._storage_busy():
            messagebox.showinfo(tr("提示"), tr("还有任务在跑，先停止再移动数据库"))
            return
        if not messagebox.askyesno(
                tr("移动数据库"),
                trf("把数据库从\n{v1}\n移动到\n{v2}？\n\n"
                    "老文件会改名留底（bcg.db.bak-时间），移动后立即生效。",
                    v1=str(cur), v2=str(target))):
            return
        try:
            res = storage.move_database(self.db, target)
        except Exception as exc:
            messagebox.showerror(tr("移动失败"), str(exc))
            return
        self.log(trf("数据库已移动到：{v1}（旧库留底：{v2}）",
                     v1=res["to"], v2=res["backup"]))
        self._refresh_storage_paths()

    def choose_move_cache(self) -> None:
        """选一个文件夹，把封面/表情/配图/审计 CSV 搬过去。"""
        cur = store.cache_dir()
        dst = filedialog.askdirectory(parent=self, title=tr("选择缓存与垃圾存放位置"),
                                      initialdir=str(cur))
        if not dst:
            return
        target = Path(dst)
        try:
            same = target.resolve() == cur.resolve()
        except OSError:
            same = False
        if same:
            messagebox.showinfo(tr("提示"), tr("缓存与垃圾已经在这个位置了"))
            return
        if self._storage_busy():
            messagebox.showinfo(tr("提示"), tr("还有任务在跑，先停止再移动缓存与垃圾"))
            return
        if not messagebox.askyesno(
                tr("移动缓存与垃圾"),
                trf("把缓存与垃圾（封面 / 表情 / 配图 / 审计 CSV）从\n{v1}\n移动到\n{v2}？\n\n"
                    "移动后立即生效。", v1=str(cur), v2=str(target))):
            return
        try:
            res = storage.move_cache(target)
        except Exception as exc:
            messagebox.showerror(tr("移动失败"), str(exc))
            return
        # 内存里记着的封面路径跟着换前缀，缩略图不用重新下载
        try:
            old_p = Path(res["from"]).resolve()
            new_p = Path(res["to"]).resolve()
            for bvid, path in list(getattr(self, "_cover_files", {}).items()):
                try:
                    rel = Path(path).resolve().relative_to(old_p)
                    self._cover_files[bvid] = str(new_p / rel)
                except Exception:
                    pass
        except Exception:
            pass
        self.log(trf("缓存与垃圾已移动到：{v1}（搬运 {v2} 个文件）",
                     v1=res["to"], v2=res["files"]))
        self._refresh_storage_paths()
        self.refresh_usage()

    def refresh_usage(self) -> None:
        """算一下 data 目录现在被多少缓存和审计占着。"""
        if not hasattr(self, "lbl_usage"):
            return
        try:
            cache = housekeeping.cache_usage()
            audit = housekeeping.audit_usage()
        except Exception as exc:
            self.lbl_usage.config(text=trf("统计失败：{err}", err=exc), foreground="#c0392b")
            return
        self.lbl_usage.config(
            text=trf(
                "缓存 {cache}（封面 {covers} · 表情 {emotes} · 配图 {pics} 个文件）"
                " ｜ 审计 {audit_files} 个文件 {audit_size}（最老 {days} 天）",
                cache=housekeeping.human_size(cache["total_bytes"]),
                covers=cache["covers"]["files"], emotes=cache["emotes"]["files"],
                pics=cache["pictures"]["files"], audit_files=audit["files"],
                audit_size=housekeeping.human_size(audit["bytes"]),
                days=f"{audit['oldest_days']:.0f}"),
            foreground="#555555")

    def clean_cache_now(self) -> None:
        """立即把封面/表情/配图缓存全清掉（配置和审计不动）。"""
        try:
            before = housekeeping.cache_usage()["total_bytes"]
            result = housekeeping.clean_cache(keep_days=None)
        except Exception as exc:
            messagebox.showerror(tr("清理失败"), str(exc))
            return
        self.log(trf('手动清理缓存：{v1} 个文件，释放 {v2}', v1=result['files'], v2=housekeeping.human_size(before - housekeeping.cache_usage()['total_bytes'])))
        self.refresh_usage()

    def clean_audit_now(self) -> None:
        """按设定天数删旧审计 CSV（删了就找不回来，先确认）。"""
        days = int(self.var_audit_days.get()) if hasattr(self, "var_audit_days") else 90
        if days <= 0:
            messagebox.showinfo(tr("提示"), tr("保留天数要大于 0"))
            return
        usage = housekeeping.audit_usage()
        if not messagebox.askyesno(
                tr("确认删除旧审计"),
                trf("会删掉 {v1} 里超过 {v2} 天的 audit_*.csv。\n当前共有 {v3} 个审计文件。\n\n删除后无法恢复，继续吗？",
                    v1=store.cache_dir(), v2=days, v3=usage['files'])):
            return
        result = housekeeping.clean_audit(days)
        self.log(trf('清理旧审计：删掉 {v1} 个，释放 {v2}', v1=result['files'], v2=housekeeping.human_size(result['bytes'])))
        self.refresh_usage()

    def _housekeeping_tick(self) -> None:
        """定时清理：启动后 5 秒跑一次，之后每小时一次。"""
        try:
            if bool(self.cfg.get("maintenance.auto_clean", True)):
                keep = int(self.cfg.get("maintenance.cache_keep_days", 7))
                audit_days = (int(self.cfg.get("maintenance.audit_keep_days", 90))
                              if bool(self.cfg.get("maintenance.clean_audit", False)) else 0)
                result = housekeeping.clean_all(keep_days=keep, audit_days=audit_days)
                if result["files"]:
                    self.log(trf('自动清理：{v1}', v1=result['text']))
                    self.refresh_usage()
        except Exception as exc:
            self.log(trf('自动清理失败：{v1}', v1=exc), "error")
        finally:
            try:
                self._clean_timer = self.after(3600 * 1000, self._housekeeping_tick)
            except Exception:
                pass

    def _load_config_to_ui(self) -> None:
        pass  # 各页在构建时已读入

    # ==================================================================
    # 6. 日志
    # ==================================================================
    def _build_log(self, parent: ttk.Frame) -> None:
        C = theme.C
        parent.configure(bg=C["canvas"])
        card = theme.Card(parent, title=tr("运行日志"))
        card.pack(fill="both", expand=True, padx=14, pady=(12, 10))
        bar = tk.Frame(card.body, bg=C["card"])
        bar.pack(fill="x", pady=(0, 8))
        ttk.Button(bar, text=tr("清空日志"),
                   command=lambda: self.txt_log.delete("1.0", "end")).pack(side="right")
        ttk.Button(bar, text=tr("打开数据目录"), command=self.open_data_dir).pack(side="right", padx=4)

        self.txt_log = self._text_with_sb(card.body, height=30, state="normal", wrap="word")
        self.txt_log.tag_configure("error", foreground=C["bad"])
        self.txt_log.tag_configure("warning", foreground=C["warn"])
        # _text_with_sb 已经把外框 pack 进 card.body，这里让它在 bar 下面占满
        self.txt_log.master.pack_configure(fill="both", expand=True)

    # ==================================================================
    # 7. 说人话操作（自然语言 → 固定工具序列）
    # ==================================================================
    def _build_agent(self, parent: ttk.Frame) -> None:
        C = theme.C
        parent.configure(bg=C["canvas"])
        card = theme.Card(parent, title=tr("说人话操作"))
        card.pack(fill="both", expand=True, padx=14, pady=(12, 10))
        body = card.body

        note = (
            "直接用一句话指挥：会先翻译成「找稿件 → 扫描 → 筛候选 → 删除/导出」这样的固定步骤，"
            "弹窗确认后才执行；不说「真删」一律只演练。"
        )
        tk.Label(body, text=note, bg=C["card"], fg=C["text2"], wraplength=980,
                 justify="left", anchor="w", font=(self._font[0], 10)).pack(
            anchor="w", pady=(0, 4))
        tk.Label(body, bg=C["card"], fg=C["text3"], wraplength=980, justify="left",
                 anchor="w", font=(self._font[0], 9),
                 text=tr("例：扫一下「{UP主}」最新的稿件，把像广告的评论演练删一遍　|　"
                         "把 {UP主} {YYYY-MM} 那个稿件的评论导出成 CSV　|　"
                         "清掉昨天的广告评论，真删")).pack(anchor="w", pady=(0, 10))

        self._agent_busy = False
        self._agent_selected: list[str] = []
        self._agent_candidates: list[int] = []

        bar = tk.Frame(body, bg=C["card"])
        bar.pack(fill="x", pady=(0, 8))
        self.var_agent_cmd = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=self.var_agent_cmd)
        entry.pack(side="left", fill="x", expand=True, ipady=2)
        entry.bind("<Return>", lambda _e: self.agent_submit())
        ttk.Button(bar, text=tr("执行"), style="Primary.TButton",
                   command=self.agent_submit).pack(side="left", padx=(8, 0))
        ttk.Button(bar, text=tr("只出计划"), command=lambda: self.agent_submit(dry_only=True)).pack(
            side="left", padx=4)

        opts = tk.Frame(body, bg=C["card"])
        opts.pack(fill="x", pady=(0, 8))
        self.var_agent_real = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text=tr("允许真删（不勾就只演练，说「真删」也没用）"),
                        variable=self.var_agent_real,
                        style="Card.TCheckbutton").pack(side="left")
        ttk.Button(opts, text=tr("清空对话"), command=self._clear_agent).pack(side="right")

        self.txt_agent = self._text_with_sb(body, height=18, state="disabled", wrap="word")
        self.txt_agent.master.pack_configure(fill="both", expand=True)
        mono = (self._font[0], self._font[1])
        self.txt_agent.tag_configure("me", foreground=C["blue"], font=(mono[0], mono[1], "bold"))
        self.txt_agent.tag_configure("ok", foreground=C["ok"])
        self.txt_agent.tag_configure("bad", foreground=C["bad"])
        self.txt_agent.tag_configure("hint", foreground=C["text3"])
        self._agent_log(tr("准备好了。上面输入一句话，比如「扫一下 {UP主} 的稿件，把广告评论演练删一遍」。"),
                        "hint")

    def _agent_log(self, text: str, tag: str = "") -> None:
        self.txt_agent.configure(state="normal")
        self.txt_agent.insert("end", tr(text) + "\n", (tag,) if tag else ())
        self.txt_agent.see("end")
        self.txt_agent.configure(state="disabled")

    def _clear_agent(self) -> None:
        self.txt_agent.configure(state="normal")
        self.txt_agent.delete("1.0", "end")
        self.txt_agent.configure(state="disabled")

    def _agent_state(self) -> dict[str, Any]:
        return {
            "logged_in": bool(self.session and self.me),
            "videos": [{"bvid": v.get("bvid", ""), "title": v.get("title", "")}
                       for v in self.videos],
            "selected": [b for b, on in self.video_selected.items() if on],
            "rows_total": len(self.rows),
            "rows_hits": sum(1 for r in self.rows if r.abnormal and not r.skip_reason),
            "dry_run": bool(self.cfg.get("delete.dry_run", True)),
            "rate": int(self.cfg.get("delete.rate_per_minute", 10)),
            "daily_limit": int(self.cfg.get("delete.daily_limit", 100)),
        }

    def _plan_client(self):
        """给自然语言规划用的模型调用；没配好就返回 None，走关键词兜底。"""
        client = llm.LLMClient(
            api_key=self.cfg.get("llm.api_key", ""),
            base_url=self.cfg.get("llm.base_url", ""),
            model=self.cfg.get("llm.model", ""),
            provider=self.cfg.get("llm.provider", "deepseek"),
            timeout=45,
        )
        if not client.ready:
            return None

        def call(messages: list[dict[str, str]]) -> str:
            return client._chat(messages, json_mode=True)

        return call

    def agent_submit(self, dry_only: bool = False) -> None:
        text = self.var_agent_cmd.get().strip()
        if not text:
            return
        if self._agent_busy:
            messagebox.showinfo(tr("提示"), tr("上一句还在执行，等它跑完"))
            return
        self._agent_log(tr("我：") + text, "me")
        self.var_agent_cmd.set("")
        state = self._agent_state()
        allow = bool(self.var_agent_real.get())
        quota = int(self.cfg.get("delete.daily_limit", 100))

        def work() -> None:
            plan = agent.make_plan(text, state, self._plan_client())
            plan, _warn = agent.apply_safety(plan, text, allow, quota)
            self.queue.put({"type": "agent_plan", "plan": plan,
                            "instruction": text, "dry_only": dry_only})

        threading.Thread(target=work, daemon=True).start()

    def _agent_execute(self, plan: dict[str, Any], instruction: str) -> None:
        """把计划跑起来。整段在后台线程里，只用 queue 跟界面说话。"""
        self._agent_busy = True
        session, mid = self.session, int((self.me or {}).get("mid", 0))
        me = self.me
        videos = list(self.videos)
        cfg = self.cfg
        queue_put = self.queue.put

        def work() -> None:
            nonlocal videos
            rows: list[Row] = list(self.rows)
            selected = list(self._agent_selected) or \
                [b for b, on in self.video_selected.items() if on]
            candidates: list[int] = []
            if not videos and session and mid:
                queue_put({"type": "agent_log", "level": "hint",
                           "text": tr("→ 稿件列表还没加载，我先拉一遍…")})
                try:
                    got: list[dict[str, Any]] = []
                    for pn in range(1, 5):
                        page = api.list_own_videos(session, mid, pn, 30)
                        if not page:
                            break
                        got.extend(page)
                    if got:
                        videos = got
                        queue_put({"type": "videos", "data": got})
                        queue_put({"type": "agent_log", "level": "ok",
                                   "text": trf("→ 拉到 {n} 个稿件", n=len(got))})
                except Exception as exc:
                    queue_put({"type": "agent_log", "level": "bad",
                               "text": trf("→ 拉稿件失败：{e}", e=exc)})
            try:
                for step in plan.get("steps", []):
                    tool = step["tool"]
                    args = {k: v for k, v in (step.get("args") or {}).items()
                            if not k.startswith("_")}
                    if tool == "find_videos":
                        sort = args.get("sort") or None
                        items = filter_videos(videos, args.get("keyword", ""),
                                              (sort, True) if sort else None)
                        limit = int(args.get("limit") or 0)
                        if limit > 0:
                            items = items[:limit]
                        selected = [i["bvid"] for i in items]
                        if not selected and not videos:
                            queue_put({"type": "agent_log", "level": "bad",
                                       "text": tr("→ 稿件列表还是空的：先去「2. 稿件与工作台」点一下「刷新我的稿件」")})
                        queue_put({"type": "agent_log", "level": "ok",
                                   "text": trf("→ 定位到 {n} 个稿件{k}", n=len(selected),
                                               k=(trf("（关键词「{w}」）", w=args.get("keyword"))
                                                  if args.get("keyword") else ""))})
                        queue_put({"type": "agent_videos", "bvids": selected})
                    elif tool == "scan":
                        if not selected:
                            queue_put({"type": "agent_log", "level": "bad",
                                       "text": tr("→ 没有指定稿件，先告诉我扫哪个（标题关键词或 BV 号）")})
                            continue
                        targets = [{"bvid": b, "title": ""} for b in selected]
                        pages = int(args.get("pages") or 0)
                        old_pages = cfg.get("scan.max_pages", 0)
                        if pages > 0:
                            cfg.set("scan.max_pages", pages)
                        queue_put({"type": "agent_log", "level": "",
                                   "text": trf("→ 扫描 {n} 个稿件…", n=len(targets))})
                        job = ScanJob(session, cfg, queue_put,
                                      incremental=not bool(args.get("full")),
                                      account=str((me or {}).get("uname", "")),
                                      checkpoint=DbCheckpoint(self.db))
                        try:
                            rows = job.run(targets, mid)
                        finally:
                            cfg.set("scan.max_pages", old_pages)
                        queue_put({"type": "agent_rows", "rows": rows})
                        queue_put({"type": "agent_log", "level": "ok",
                                   "text": trf("→ 扫到 {n} 条评论", n=len(rows))})
                    elif tool == "filter_rows":
                        picked = agent.pick_rows(rows, args)
                        candidates = [r.rpid for r in picked]
                        queue_put({"type": "agent_log", "level": "ok",
                                   "text": trf("→ 筛出 {n} 条候选", n=len(picked))})
                    elif tool == "delete":
                        pool = [r for r in rows if r.rpid in candidates] if candidates \
                            else [r for r in rows if r.abnormal and not r.skip_reason]
                        limit = int(args.get("limit") or 0)
                        if limit > 0:
                            pool = pool[:limit]
                        if not pool:
                            queue_put({"type": "agent_log", "level": "bad",
                                       "text": tr("→ 没有可删的评论（没命中规则、也没筛出候选）")})
                            continue
                        dry = bool(args.get("dry_run", True))
                        queue_put({"type": "agent_log", "level": "",
                                   "text": trf("→ {mode} {n} 条…",
                                               mode=tr("演练删除") if dry else tr("实际删除"),
                                               n=len(pool))})
                        stats = DeleteJob(session, cfg, queue_put,
                                          whitelist=self.current_whitelist()).run(
                                              pool, mid, dry_run=dry)
                        if not dry:
                            # 说话人这条链路也必须留档，否则库里永远是「待删」
                            try:
                                dbmod.shared().mark_action([
                                    (dbmod.result_key(r.kind, r.bvid, r.rpid,
                                                      r.cid, r.dmid),
                                     str(r.action or ""), str(r.result or ""))
                                    for r in pool
                                    if str(r.action or "") or str(r.result or "")
                                ])
                            except Exception as exc:           # noqa: BLE001
                                queue_put({"type": "agent_log", "level": "bad",
                                           "text": trf("→ 删除结果回写数据库失败：{e}",
                                                       e=exc)})
                        queue_put({"type": "agent_log", "level": "ok",
                                   "text": trf("→ {mode}完成：成功 {ok}，跳过 {skip}，失败 {fail}",
                                               mode=tr("演练") if dry else tr("删除"),
                                               ok=stats['ok'], skip=stats['skip'],
                                               fail=stats['fail'])})
                    elif tool == "export":
                        path = self._agent_export(rows, args.get("path", ""))
                        queue_put({"type": "agent_export", "path": str(path),
                                   "text": trf("→ 已导出 {p}", p=path)})
                    elif tool == "report":
                        hits = sum(1 for r in rows if r.abnormal and not r.skip_reason)
                        queue_put({"type": "agent_log", "level": "",
                                   "text": trf("→ 当前结果 {n} 条，命中 {h} 条；稿件 {v} 个",
                                               n=len(rows), h=hits, v=len(videos))})
            except Cancelled:
                queue_put({"type": "agent_log", "level": "bad", "text": tr("→ 已停止")})
            except Exception as exc:                       # noqa: BLE001
                queue_put({"type": "agent_log", "level": "bad", "text": trf("→ 出错了：{e}", e=exc)})
            finally:
                queue_put({"type": "agent_done"})

        threading.Thread(target=work, daemon=True).start()

    def _agent_export(self, rows: list[Row], path: str = "") -> Path:
        out = Path(path) if path else app_dir() / f"agent_export_{datetime.now():%Y%m%d_%H%M%S}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh)
            writer.writerow([i18n.trc(h) for h in CSV_AGENT_HEAD])
            for row in rows:
                writer.writerow([row.account_text, row.bvid, row.rpid, row.uid, row.uname, row.content,
                                 row.media_text, "|".join(row.hits), row.verdict, row.result])
        return out

    def open_data_dir(self) -> None:
        import subprocess
        import sys
        path = str(app_dir())
        try:
            if sys.platform.startswith("win"):
                subprocess.Popen(["explorer", path])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as exc:
            messagebox.showinfo(tr("数据目录"),
                                trf("{v1}\n\n（打开失败：{v2}）", v1=path, v2=exc))

    def _task_label(self, text: str) -> None:
        """工具行上的任务文字：有内容才撑开，没内容就缩回去。"""
        lbl = getattr(self, "lbl_task", None)
        if lbl is None:
            return
        try:
            lbl.config(text=text, width=max(len(text) + 1, 1) if text else 1)
        except Exception:
            pass

    def log(self, message: str, level: str = "info") -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        prefix = {"error": tr("[错误] "), "warning": tr("[注意] "), "debug": tr("[调试] ")}.get(level, "")
        self.txt_log.insert("end", f"{stamp} {prefix}{tr(message)}\n", (level,))
        self.txt_log.see("end")

    # ==================================================================
    # 任务控制
    # ==================================================================
    def _spawn(self, target, *args, quiet: bool = False) -> bool:
        if self.thread and self.thread.is_alive():
            msg = tr("还有任务在跑，先点「停止扫描」或「停止删除」")
            if quiet:
                # 扫描类操作不再弹窗挡路：写进日志就够
                self.log(msg, "warning")
            else:
                messagebox.showinfo(tr("提示"), msg)
            return False
        self._task_label("")          # 清掉上一条任务留下的进度文字
        self.thread = threading.Thread(target=target, args=args, daemon=True)
        self.thread.start()
        return True

    def _watch_job(self) -> None:
        """兜底看门狗：线程没了、队列也空了，还挂着 job，就把状态条复位。

        正常情况下 done_delete / stopped / error 会自己收尾，这里是防「永远停在
        『删除准备中…』」那种假死：状态条骗人比报错更难受。
        """
        try:
            # 轮询链断了（比如某个回调抛异常把 after 链断了）：重新挂上，
            # 否则界面看着还在，其实一条消息都不再处理 —— 表现就是状态条永远不动。
            if time.time() - float(getattr(self, "_poll_beat", 0) or 0) > 3:
                try:
                    if getattr(self, "_poll_id", None):
                        self.after_cancel(self._poll_id)
                except Exception:               # noqa: BLE001
                    pass
                self._poll_beat = time.time()
                self._poll_id = self.after(50, self._poll_queue)
            if self.job is None:
                self._idle_checks = 0
            elif (self.thread and self.thread.is_alive()) or not self.queue.empty():
                self._idle_checks = 0
            else:
                self._idle_checks += 1
                if self._idle_checks >= 5:      # 约 10 秒都没动静
                    self._idle_checks = 0
                    self.job = None
                    self._show_stop(None)
                    self.bar.configure(value=0, maximum=1)
                    self.lbl_dot.config(fg=theme.C["warn"])
                    self.lbl_status.config(
                        text=tr("任务线程结束了却没回话，状态已复位（看日志）"))
                    self.log(tr("任务线程结束了却没回话，状态已复位"), "warning")
        except Exception:                       # noqa: BLE001
            pass
        finally:
            try:
                self._watch_id = self.after(2000, self._watch_job)
            except Exception:                   # noqa: BLE001
                self._watch_id = None

    def _on_tier_change(self) -> None:
        """只有「自定义区间」才让人填日期，其它档位置灰。"""
        custom = self.var_tier.get() == tr(TIERS[4])
        # readonly 而不是 normal：日期只能从日历里点，不让手打
        state = "readonly" if custom else "disabled"
        try:
            self.ent_since.configure(state=state)
            self.ent_until.configure(state=state)
        except Exception:
            pass
        # 全量档位等于把断点扔了，同步给旧的「从头重扫」勾选框
        try:
            self.var_full_rescan.set(self.var_tier.get() == tr(TIERS[5]))
        except Exception:
            pass

    def _scan_plan(self) -> dict | None:
        """把「档位 / 从 / 到 / 上限」翻成扫描参数。

        日 = 今天 0 点起；周 = 今天 0 点往前 6 天；月 = 往前 29 天；
        自定义 = 用填的两个日期（可只填一头）；全量 = 不带时间限制且忽略断点。
        """
        try:
            cap = int(self.var_max_rows.get() or 0)
        except ValueError:
            messagebox.showinfo(tr("上限不是数字"),
                                tr("「上限」只填数字，0 表示不限条数。"))
            return None
        if cap < 0:
            cap = 0

        tier = self.var_tier.get()
        full = False
        since = until = 0
        if tier == tr(TIERS[5]):
            full = True
            label = tr("（全量：从头读）")
        elif tier == tr(TIERS[4]):
            try:
                since = parse_day(self.var_since.get(), end_of_day=False)
                until = parse_day(self.var_until.get(), end_of_day=True)
            except ValueError:
                messagebox.showinfo(tr("日期格式不对"),
                                    tr("日期写成 2026-11-01 这种形式。"))
                return None
            if not since and not until:
                messagebox.showinfo(tr("区间没填"),
                                    tr("自定义区间至少要填「从」或「到」其中一个。"))
                return None
            if since and until and since > until:
                messagebox.showinfo(tr("时间范围不对"),
                                    tr("「从」比「到」还晚，检查一下。"))
                return None
            label = tr("（自定义区间）")
        elif tier == tr(TIERS[3]):
            since = day_start(29)
            label = tr("（最近 30 天）")
        elif tier == tr(TIERS[2]):
            since = day_start(6)
            label = tr("（最近 7 天）")
        elif tier == tr(TIERS[1]):
            since = day_start(0)
            label = tr("（今天）")
        else:
            # 接上次：时间不设限，全靠每个稿件的断点（ctime 级）往下续
            since = until = 0
            label = tr("（接上次断点）")
        if cap:
            label += trf("，本次最多 {n} 条", n=cap)
        # bulk：量大的档位用满单页 50 条，并把界面改成批量显示（十万条也不卡）
        bulk = bool(full or (since and not until) or tier == tr(TIERS[3]))
        return {"full": full, "since": since, "until": until,
                "max_rows": cap, "label": label, "bulk": bulk}

    def _read_plan(self) -> dict | None:
        """老名字保留：几个扫描入口都还在用它。"""
        return self._scan_plan()

    def _pick_targets(self, scope: str):
        """范围 → 稿件列表。返回 None 表示这次不用稿件列表（本号全部走 UP 通道）。"""
        if scope == tr(SCOPE_MODES[1]):
            return None
        targets = self._selected_videos()
        if targets:
            return targets
        try:
            allv = list(self.videos)
        except AttributeError:
            allv = []
        return targets if scope == tr(SCOPE_MODES[0]) else allv

    def start_scan_any(self) -> None:
        """工具栏上唯一的「扫描」：按 范围 / 档位 / 类型 三挡派发。"""
        if not self.session or not self.me:
            self.log(tr("还没登录，正在自动校验一次 Cookie，稍等再点扫描"), "warning")
            self.auto_verify_start()
            messagebox.showinfo(tr("正在校验登录"),
                                tr("当前没有有效登录态，已自动校验一次。\n"
                                   "通过后状态栏会变绿色的「已登录」，再点扫描即可；\n"
                                   "标红就点「扫码登录」重扫。"))
            return

        plan = self._scan_plan()
        if plan is None:
            return
        self._on_tier_change()

        scope = self.var_scan_scope.get()
        kind = self.var_kind.get()
        want_c = kind in (tr(KINDS[0]), tr(KINDS[2]))
        want_d = kind in (tr(KINDS[1]), tr(KINDS[2]))

        if scope == tr(SCOPE_MODES[2]):
            if want_d:
                messagebox.showinfo(
                    tr("弹幕不支持多账号轮扫"),
                    tr("弹幕只能按稿件（cid）拉，一个号一个号轮会被限流。\n"
                       "要多账号就先选「评论」，弹幕改成「本号全部稿件」。"))
                if not want_c:
                    return
            self.start_rotate_scan()
            return

        if want_c and want_d:
            self.start_both(plan, scope)
            return
        if want_d:
            self.start_danmaku_scan()
            return
        if scope == tr(SCOPE_MODES[1]):
            self.start_up_scan()
            return
        self.start_scan()

    def start_both(self, plan: dict, scope: str) -> None:
        """评论 + 弹幕一次跑完：串行，评论在前。"""
        mid = int(self.me["mid"])
        targets = self._pick_targets(scope)
        if scope == tr(SCOPE_MODES[0]) and not targets:
            messagebox.showinfo(tr("提示"), tr("先在稿件列表里勾选要扫描的稿件"))
            return
        if scope != tr(SCOPE_MODES[1]) and not targets:
            try:
                targets = list(self.videos)
            except AttributeError:
                targets = []
        if not targets:
            messagebox.showinfo(tr("提示"), tr("稿件列表还是空的，先点「刷新我的稿件」。"))
            return

        self._sync_rule_config()
        self.clear_rows()
        self.rows = []
        acc = str(self.me.get("uname", ""))
        ck = DbCheckpoint(self.db)

        if scope == tr(SCOPE_MODES[1]):
            jc = UpScanJob(self.session, self.cfg, self.queue.put,
                           incremental=not plan.get("full"), account=acc,
                           checkpoint=ck, plan=plan)
        else:
            jc = ScanJob(self.session, self.cfg, self.queue.put,
                         incremental=not plan.get("full"), account=acc,
                         checkpoint=ck, plan=plan)
        jd = DanmakuScanJob(self.session, self.cfg, self.queue.put,
                            incremental=not plan.get("full"), account=acc,
                            checkpoint=ck, plan=plan)
        job = ChainJob(jc, jd)
        self.job = job
        self._show_stop("scan")
        self.log(trf("开始扫描：{scope} · {kind} {mode} · {n} 个稿件",
                     scope=tr(scope), kind=tr(KINDS[2]), n=len(targets),
                     mode=plan.get("label") or ""))
        self.notebook.select(self.tab_work)

        def work() -> None:
            try:
                if scope == tr(SCOPE_MODES[1]):
                    rows = jc.run(mid)
                else:
                    rows = jc.run(targets, mid)
                self.queue.put({"type": "progress", "text": tr("评论读完，开始拉弹幕…")})
                rows = rows + jd.run(targets, mid)
                self.queue.put({"type": "done_scan", "rows": rows})
            except Cancelled:
                self.queue.put({"type": "stopped"})
            except Exception as exc:                       # noqa: BLE001
                self.queue.put({"type": "error",
                                "message": trf("扫描失败：{e}", e=exc)})

        self._spawn(work, quiet=True)

    def start_scan_scoped(self) -> None:
        """按当前 范围 / 档位 / 类型 直接扫一次（脚本和快捷键都走这里）。"""
        self.start_scan_any()

    def start_scan(self) -> None:
        if not self.session or not self.me:
            self.log(tr("还没登录，正在自动校验一次 Cookie，稍等再点扫描"), "warning")
            self.auto_verify_start()
            messagebox.showinfo(tr("正在校验登录"),
                                tr("当前没有有效登录态，已自动校验一次。\n"
                                   "通过后状态栏会变绿色的「已登录」，再点扫描即可；\n"
                                   "标红就点「扫码登录」重扫。"))
            return
        targets = self._selected_videos()
        if not targets:
            messagebox.showinfo(tr("提示"), tr("先在稿件列表里勾选要扫描的稿件"))
            return

        plan = self._read_plan()
        if plan is None:
            return
        self._sync_rule_config()
        self.clear_rows()
        self.rows = []
        mid = int(self.me["mid"])
        full = bool(plan.get("full"))
        job = ScanJob(self.session, self.cfg, self.queue.put, incremental=not full,
                      account=str(self.me.get("uname", "")),
                      checkpoint=DbCheckpoint(self.db), plan=plan)
        self.job = job
        self._show_stop("scan")
        self.log(trf("开始扫描 {n} 个稿件，规则 {rules} 条{mode}",
                     n=len(targets), rules=len(job.build_engine()),
                     mode=plan.get("label") or ""))
        self.notebook.select(self.tab_work)

        def work() -> None:
            try:
                rows = job.run(targets, mid)
                self.queue.put({"type": "done_scan", "rows": rows})
            except Cancelled:
                self.queue.put({"type": "stopped"})
            except Exception as exc:
                self.queue.put({"type": "error", "message": trf("扫描失败：{e}", e=exc)})

        self._spawn(work, quiet=True)

    def start_up_scan(self) -> None:
        """评论管理通道：一次拉全账号所有稿件的评论（含楼中楼）。

        走 /x/v2/reply/up/fulllist，不用先拉稿件列表，也不用逐个稿件翻页。
        """
        if not self.session or not self.me:
            self.log(tr("还没登录，正在自动校验一次 Cookie，稍等再点"), "warning")
            self.auto_verify_start()
            messagebox.showinfo(tr("正在校验登录"),
                                tr("当前没有有效登录态，已自动校验一次。\n"
                                   "通过后状态栏会变绿色的「已登录」，再点即可。"))
            return

        self._sync_rule_config()
        self.clear_rows()
        self.rows = []
        mid = int(self.me["mid"])
        plan = self._scan_plan() or {"full": False}
        full = bool(plan.get("full"))
        job = UpScanJob(self.session, self.cfg, self.queue.put,
                        incremental=not full,
                        account=str(self.me.get("uname", "")),
                        checkpoint=DbCheckpoint(self.db),
                        plan=plan)
        self.job = job
        self._show_stop("scan")
        self.log(trf('开始 UP 主聚合拉取：跨全部稿件、含楼中楼，规则 {v1} 条{v2}', v1=len(job.build_engine()), v2=tr('（全量重扫）' if full else '（增量：只收新评论）')))
        self.notebook.select(self.tab_work)

        def work() -> None:
            try:
                rows = job.run(mid)
                self.queue.put({"type": "done_scan", "rows": rows})
            except Cancelled:
                self.queue.put({"type": "stopped"})
            except Exception as exc:
                self.queue.put({"type": "error", "message": trf("聚合拉取失败：{e}", e=exc)})

        self._spawn(work, quiet=True)

    def start_danmaku_scan(self) -> None:
        """弹幕管理通道：拉自己稿件下的弹幕。

        走 /x/v2/dm/search，按分 P（cid）逐个拉。total 精确、深翻不撞墙。
        注意跨稿件那条「最近弹幕」接口有 1000 条上限（管理页自己写着
        「弹幕列表显示最新的稿件弹幕，上限1000条」），所以默认逐稿件扫，
        勾了「只看最近弹幕」才走那条省请求的通道。
        """
        if not self.session or not self.me:
            self.log(tr("还没登录，正在自动校验一次 Cookie，稍等再点"), "warning")
            self.auto_verify_start()
            messagebox.showinfo(tr("正在校验登录"),
                                tr("当前没有有效登录态，已自动校验一次。\n"
                                   "通过后状态栏会变绿色的「已登录」，再点即可。"))
            return

        # 勾了稿件就只扫勾的；一个没勾就扫全部稿件
        targets = self._selected_videos()
        if not targets:
            try:
                targets = list(self.videos)
            except AttributeError:
                targets = []
        if not targets:
            messagebox.showinfo(tr("提示"),
                                tr("稿件列表还是空的。\n"
                                   "先到「稿件」页等列表加载出来，或勾选要扫的稿件。"))
            return

        self._sync_rule_config()
        self.clear_rows()
        self.rows = []
        mid = int(self.me["mid"])
        plan = self._scan_plan() or {"full": False}
        full = bool(plan.get("full"))
        recent_only = bool(getattr(self, "var_dm_recent", None)
                           and self.var_dm_recent.get())
        job = DanmakuScanJob(self.session, self.cfg, self.queue.put,
                             incremental=not full,
                             account=str(self.me.get("uname", "")),
                             recent_only=recent_only,
                             checkpoint=DbCheckpoint(self.db),
                             plan=plan)
        self.job = job
        self._show_stop("scan")
        self.log(trf('开始弹幕拉取：{v1} 个稿件，规则 {v2} 条{v3}{v4}', v1=len(targets), v2=len(job.build_engine()), v3=tr('（全量重扫）' if full else '（增量：只收新弹幕）'), v4=tr('（只看最近弹幕，上限 1000 条）' if recent_only else '')))
        self.notebook.select(self.tab_work)

        def work() -> None:
            try:
                rows = job.run(targets, mid)
                self.queue.put({"type": "done_scan", "rows": rows})
            except Cancelled:
                self.queue.put({"type": "stopped"})
            except Exception as exc:
                self.queue.put({"type": "error", "message": trf("弹幕拉取失败：{e}", e=exc)})

        self._spawn(work, quiet=True)

    def start_rotate_scan(self) -> None:
        """全部账号轮扫：按账号库顺序，一个号扫完再换下一个（并发必被限流）。"""
        accs = [a for a in accounts.list_accounts(self.cfg) if a.get("sessdata")]
        if not accs:
            messagebox.showinfo(
                tr("还没有可轮扫的账号"),
                tr("现在账号库里是空的。\n\n"
                   "做法：到「账号」页点「扫码登录」，登一个号、校验通过后会自动入库；\n"
                   "登完第二个号，回到这里点「全部账号轮扫」，就会按顺序一个个扫。"),
            )
            return
        if len(accs) == 1:
            if not messagebox.askyesno(
                tr("只存了 1 个账号"),
                trf("账号库现在只有「{v1}」一个号。\n轮扫会用它扫自己的全部稿件（评论数 > 0 的）。\n\n继续吗？",
                    v1=accs[0].get('uname') or accs[0]['mid']),
            ):
                return

        self._sync_rule_config()
        self.clear_rows()
        self.rows = []
        # 在主线程先把档位翻成参数（后台线程里弹提示框不安全）
        rotate_plan = self._scan_plan() or {"bulk": True}
        full = bool(rotate_plan.get("full"))
        self.job = None
        self._rotating = True
        self._rotate_stop.clear()
        self._show_stop("scan")
        self.notebook.select(self.tab_work)
        self.log(trf('开始轮扫 {v1} 个账号（串行，号间隔 5 秒）{v2}', v1=len(accs), v2=tr('（全量重扫）' if full else '（增量：只扫新评论）')))

        def work() -> None:
            all_rows: list[Row] = []
            retire: list[str] = []
            scanned = 0
            hits = 0
            try:
                for i, acc in enumerate(accs, 1):
                    if self._rotate_stop.is_set():
                        raise Cancelled()
                    mid = int(acc.get("mid") or 0)
                    name = acc.get("uname") or str(mid)
                    self.queue.put({"type": "log",
                                    "message": trf("[{i}/{n}] 切换到 {name}（UID {mid}）", i=i, n=len(accs), name=name, mid=mid)})
                    sess = Session(
                        sessdata=acc.get("sessdata", ""),
                        bili_jct=acc.get("bili_jct", ""),
                        buvid3=acc.get("buvid3", ""),
                        buvid4=acc.get("buvid4", ""),
                    )
                    job = ScanJob(sess, self.cfg, self.queue.put,
                                  incremental=not full, account=name,
                                  skip_ownership=True,
                                  checkpoint=DbCheckpoint(self.db),
                                  plan=rotate_plan)
                    self.job = job
                    try:
                        videos: list[dict[str, Any]] = []
                        for pn in range(1, 5):
                            page = api.list_own_videos(sess, mid, pn, 30)
                            if not page:
                                break
                            videos.extend(page)
                        targets = [v for v in videos if int(v.get("comment", 0) or 0) > 0] or videos
                        if not targets:
                            self.queue.put({"type": "log",
                                            "message": trf("{name} 没有稿件，跳过", name=name)})
                            continue
                        self.queue.put({
                            "type": "log",
                            "message": trf("{name}：{v} 个稿件，挑出有评论的 {t} 个开始扫",
                                       name=name, v=len(videos), t=len(targets))})
                        part = job.run(targets, mid)
                        scanned += len(part)
                        hits += sum(1 for r in part
                                    if r.abnormal and not r.skip_reason)
                        # 每个号扫完立刻落库：十个号各十万条全堆内存里会撑爆
                        self._persist_rows(part)
                        keep = part[-1500:] if len(part) > 1500 else part
                        all_rows.extend(keep)
                        part = None
                        accounts.touch_verify(self.cfg, mid, int(time.time()))
                    except Cancelled:
                        raise
                    except Exception as exc:
                        msg = str(exc)
                        self.queue.put({"type": "log",
                                        "message": trf("{name} 扫描失败：{e}", name=name, e=msg)})
                        if "-101" in msg or "-111" in msg or "未登录" in msg:
                            retire.append(name)
                    finally:
                        self.job = None
                    if i < len(accs):
                        # 换号留空档：同一 IP 连着打容易被限流；等待期间也能被「停止」打断
                        if self._rotate_stop.wait(5):
                            raise Cancelled()
                self.cfg.save()
                self.queue.put({"type": "done_scan", "rows": all_rows,
                                "scanned": scanned, "hits": hits})
                if retire:
                    self.queue.put({"type": "log", "level": "warning",
                                    "message": "这些号的 Cookie 失效了，要重新扫码登录：" +
                                               "、".join(retire)})
            except Cancelled:
                self.queue.put({"type": "stopped"})
            finally:
                self._rotating = False

        self._spawn(work, quiet=True)

    def _sync_rule_config(self) -> None:
        self.cfg.set("maintenance.auto_clean", bool(self.var_auto_clean.get()))
        self.cfg.set("maintenance.cache_keep_days", int(self.var_keep_days.get()))
        self.cfg.set("maintenance.audit_keep_days", int(self.var_audit_days.get()))
        self.cfg.set("maintenance.clean_audit", bool(self.var_clean_audit.get()))
        self.cfg.set("rules.logic", self.var_logic.get())
        self.cfg.set("rules.case_sensitive", bool(self.var_case.get()))
        self.cfg.set("delete.rate_per_minute", int(self.var_rate.get()))
        self.cfg.set("delete.daily_limit", int(self.var_limit.get()))
        self.cfg.set("delete.skip_top", bool(self.var_skip_top.get()))
        self.cfg.set("llm.enabled", bool(self.var_llm.get()))
        self.cfg.set("llm.api_key", self.var_llm_key.get().strip())
        self.cfg.set("scan.include_sub", bool(self.var_sub.get()))
        self.cfg.set("scan.page_size", int(self.var_page_size.get()))
        self.cfg.set("scan.max_pages", int(self.var_max_pages.get()))
        self.cfg.set("scan.delay_base", float(self.var_delay.get()))
        self.cfg.save()

    def start_delete(self, dry_run: bool, rows: list[Row] | None = None,
                     scope: str | None = None, confirmed: bool = False) -> None:
        if not self.session or not self.me:
            self.log(tr("还没登录，正在自动校验一次 Cookie，稍等再点删除"), "warning")
            self.auto_verify_start()
            messagebox.showinfo(tr("正在校验登录"),
                                tr("当前没有有效登录态，已自动校验一次。\n"
                                   "校验通过会显示绿色的「已登录」，再点删除即可；\n"
                                   "标红就说明 Cookie 过期了，点「扫码登录」重扫。"))
            return
        if scope is None:
            scope = tr("勾选的")
        if rows is None:
            rows, scope, wl_blocked = delete_candidates(
                self.rows, self._checked_rows(), self.current_whitelist())
            if wl_blocked and not rows:
                messagebox.showinfo(
                    tr("全被白名单挡住"),
                    trf("这次挑中的 {n} 条，现在都在白名单里（UID / 用户名 / "
                        "rpid 命中），一条都没删。\n\n白名单改了之后，"
                        "扫描时没挡住的旧记录要靠「按白名单刷新」才会跟着变。",
                        n=wl_blocked))
                return
        if not rows:
            messagebox.showinfo(
                tr("没有可删的评论"),
                tr("两种用法，选一个：\n\n"
                   "· 在结果表最左边一列打勾 ☑，再点「批量删除」——"
                   "勾了谁就删谁，不看规则是否命中\n"
                   "· 什么都不勾，点「批量删除」——只删「判定=不正常」的评论\n\n"
                   "这次没删的原因可能是：没有勾选行、也没有命中的评论，"
                   "或者勾的那几条在白名单里 / 已经删过了。"),
            )
            return

        if not dry_run and not confirmed:
            unchecked = sum(1 for r in rows if not r.abnormal)
            extra = (trf("\n其中 {v1} 条并没有命中任何规则（是你手动勾选的）。", v1=unchecked)
                     if unchecked else "")
            if not messagebox.askyesno(
                tr("确认删除"),
                trf("即将删除 {v1} 条{v2}评论，删除不可恢复。{v3}\n\n限速 {v4} 条/分钟，今日上限 {v5} 条。\n建议先跑一次「演练删除」确认结果无误。\n\n确定继续吗？",
                    v1=len(rows), v2=scope, v3=extra,
                    v4=self.var_rate.get(), v5=self.var_limit.get()),
            ):
                return

        self._sync_rule_config()
        mid = int(self.me["mid"])
        job = DeleteJob(self.session, self.cfg, self.queue.put,
                        whitelist=self.current_whitelist())
        self._del_rows = list(rows)       # 删完要把结果回写数据库（留档）
        self._show_stop("delete")
        self._del_progress = {}
        self._del_dry = bool(dry_run)
        self.bar.configure(maximum=max(len(rows), 1), value=0)
        self.lbl_dot.config(fg=theme.C["brand"])
        self.lbl_status.config(text=trf("{verb}准备中…共 {n} 条",
                                        verb=tr("演练") if dry_run else tr("删除"),
                                        n=len(rows)))
        self.log(trf("{verb}删除 {n} 条（{scope}）",
                     verb=tr("演练") if dry_run else tr("执行"),
                     n=len(rows), scope=tr(scope)))

        def work() -> None:
            try:
                stats = job.run(rows, mid, dry_run=dry_run)
                self.queue.put({"type": "done_delete", "stats": stats, "dry_run": dry_run})
            except Cancelled:
                self.queue.put({"type": "stopped"})
            except Exception as exc:
                self.queue.put({"type": "error", "message": trf("删除失败：{e}", e=exc)})

        if not self._spawn(work):
            # 线程没起来（上一个任务还没退）：别把「删除准备中…」挂在状态条上骗人
            self.job = None
            self._del_rows = []
            self.bar.configure(value=0, maximum=1)
            self.lbl_dot.config(fg=theme.C["warn"])
            self.lbl_status.config(
                text=tr("这次删除没起来：上一个任务还没退干净，先点停止再重试"))
            self.log(tr("这次删除没起来：上一个任务线程还活着，先点「停止扫描 / 停止删除」再重试"),
                     "warning")
            self._show_stop(None)
            return

        self.job = job

    def delete_selected_rows(self) -> None:
        checked = self._checked_rows()
        if not checked:
            messagebox.showinfo(tr("提示"), tr("先在结果表左边一列打勾 ☑，再点这个按钮"))
            return
        usable = [r for r in checked if not r.skip_reason and r.result not in ("ok",)]
        blocked = len(checked) - len(usable)
        if not usable:
            messagebox.showinfo(
                tr("这些行删不了"),
                trf("勾选的 {v1} 条里，全在白名单中或已经删过了。\n白名单是故意的保护，要去掉请到「4. 白名单」页。",
                    v1=len(checked)),
            )
            return
        if blocked:
            self.log(trf('勾选 {v1} 条，其中 {v2} 条在白名单/已删，已跳过', v1=len(checked), v2=blocked), "warning")
        self.start_delete(dry_run=False, rows=usable)

    # ---------------- 数据页删除：删平台，库里留档 ----------------

    def delete_rows_from_db(self, keys: list[str], dry_run: bool = False) -> None:
        """数据页选中若干行 → 删平台上的评论/弹幕，**库里的记录一条都不删**。

        白名单在这里先挡一遍（和删除任务里那道是同一份当前白名单），
        DeleteJob 下手前还会再挡一次 —— 扫描之后才加进白名单的 UID 也跑不掉。
        """
        keys = [str(k) for k in (keys or []) if str(k or "")]
        if not keys:
            messagebox.showinfo(tr("提示"), tr("先在明细表里选中要删的行"))
            return
        try:
            recs = dbmod.shared().rows_by_keys(keys)
        except Exception as exc:
            messagebox.showerror(tr("读库失败"), str(exc))
            return
        if not recs:
            messagebox.showinfo(tr("提示"), tr("这几行在库里已经找不到了，刷新一下看看"))
            self.refresh_data_page()
            return

        wl = self.current_whitelist()
        usable, blocked, already, noid, wl_hits = db_delete_candidates(recs, wl)
        for uname, why in wl_hits:
            self.log(trf("白名单挡住 {u}：{w}", u=uname, w=why), "warning")

        if not usable:
            messagebox.showinfo(
                tr("一条都删不了"),
                trf("选中的 {n} 条里：白名单挡住 {b} 条，已经删过 {a} 条，"
                    "缺标识（rpid/dmid 为 0）{x} 条。\n\n白名单是故意的保护，"
                    "要放开请到「4. 白名单」页。",
                    n=len(recs), b=blocked, a=already, x=noid))
            return

        tip = ""
        if blocked or already or noid:
            tip = trf("\n\n另有：白名单挡住 {b} 条、已删过 {a} 条、缺标识 {x} 条，"
                      "这些不会动。", b=blocked, a=already, x=noid)
        # 和工作台一样把「其实没命中任何规则、纯手动选的」条数说清楚，
        # 否则用户会以为这 N 条都是漏网的违规。
        unchecked = sum(1 for r in usable if not r.abnormal)
        if unchecked:
            tip += trf("\n其中 {n} 条并没有命中任何规则，是你手动选的。",
                       n=unchecked)
        if not dry_run:
            if not messagebox.askyesno(
                tr("确认删除（平台真删）"),
                trf("即将删除平台上的 {n} 条评论/弹幕，删除不可恢复。\n"
                    "库里的记录不会删，状态会变成「已删（留档）」，随时能追溯。{tip}\n\n"
                    "限速 {v4} 条/分钟，今日上限 {v5} 条。\n建议先点一次「演练删除」。\n\n确定继续吗？",
                    n=len(usable), tip=tip, v4=self.var_rate.get(),
                    v5=self.var_limit.get())):
                return
        self.start_delete(dry_run=dry_run, rows=usable,
                          scope=tr("数据页选中的"), confirmed=True)

    def _sync_delete_to_db(self) -> int:
        """把这次删除的结果回写数据库 —— 只更新 action/result，一行都不删。

        工作台删和数据页删走的是同一条链路，删完都从这里落库，
        数据页的「已删 / 待删」和明细表状态列才不会和实际脱节。
        """
        rows = list(getattr(self, "_del_rows", None) or [])
        dry = bool(getattr(self, "_del_dry", False))
        self._del_rows = []
        if not rows:
            return 0
        if dry:
            # 演练什么都没删，绝不能落库 —— 否则行会被标成「已删（留档）」
            return 0
        items = []
        for row in rows:
            action = str(row.action or "")
            result = str(row.result or "")
            if action == "dry-run":
                continue
            if not action and not result:
                continue           # 没轮到 / 被跳过没写结果，原样不动
            key = dbmod.result_key(row.kind, row.bvid, row.rpid, row.cid, row.dmid)
            items.append((key, action, result))
        n = 0
        if items:
            try:
                n = dbmod.shared().mark_action(items)
            except Exception as exc:
                self.log(trf("删除结果回写数据库失败：{e}", e=exc), "error")
                return 0
            # 工作台结果表里同一行也要跟着变（数据页删的那几条工作台可能也有）
            for row in rows:
                wk = self._row_key(row)
                cur = self.row_objs.get(wk)
                if cur is not None and cur is not row:
                    cur.action = row.action
                    cur.result = row.result
                    self._update_row(cur)
        if n:
            self.log(trf("删除结果已回写数据库 {n} 条（记录保留，状态=已删）", n=n))
        self.refresh_data_page()
        return n

    # ---------------- 停止：扫描和删除各管各的 ----------------
    def _show_stop(self, which: str | None) -> None:
        """按当前任务类型只亮对应的停止按钮，另一个收起，避免停错。"""
        for btn in (self.btn_stop_scan, self.btn_stop_delete):
            if btn.winfo_ismapped():
                btn.pack_forget()
        if which == "scan":
            self.btn_stop_scan.pack(side="left")
        elif which == "delete":
            self.btn_stop_delete.pack(side="left")

    def stop_scan(self) -> None:
        job = self.job
        if job is None and getattr(self, "_rotate_stop", None) is not None \
                and not self._rotate_stop.is_set() and self._rotating:
            self._rotate_stop.set()
            self.log(tr("已发出停止轮扫信号：当前稿件扫完就收尾，已扫到的评论都留在表里"))
            self.lbl_status.config(text=tr("正在停止轮扫…"))
            return
        if job is None:
            self.log(tr("现在没有任务在跑"), "warning")
            return
        if not isinstance(job, ScanJob):
            self.log(tr("现在跑的是删除，要停请点「停止删除」"), "warning")
            self.lbl_status.config(text=tr("当前跑的是删除，点「停止扫描」不会停它"))
            return
        job.cancel()
        if self._rotating:
            self._rotate_stop.set()
        self.log(tr("已发出停止扫描信号：当前这一页扫完就停，已扫到的评论都留在表里"))
        self.lbl_status.config(text=tr("正在停止扫描…（当前这一页扫完就停）"))

    def stop_delete(self) -> None:
        job = self.job
        if job is None:
            self.log(tr("现在没有任务在跑"), "warning")
            return
        if not isinstance(job, DeleteJob):
            self.log(tr("现在跑的是扫描，要停请点「停止扫描」"), "warning")
            self.lbl_status.config(text=tr("当前跑的是扫描，点「停止删除」不会停它"))
            return
        job.cancel()
        self.log(tr("已发出停止删除信号：当前这条处理完就停，已删的不会回滚"))
        self.lbl_status.config(text=tr("正在停止删除…（当前这条处理完就停）"))

    def stop_job(self) -> None:
        """Esc 和旧入口：看现在跑的是哪个，转发给对应的停止。"""
        if isinstance(self.job, ScanJob):
            self.stop_scan()
        elif isinstance(self.job, DeleteJob):
            self.stop_delete()

    # ==================================================================
    # 队列消费
    # ==================================================================
    def _poll_queue(self) -> None:
        # 一帧最多消化 60 条：一次吞几百条会让主线程长时间不响应，表现为拖不动滚动条
        self._poll_beat = time.time()
        handled = 0
        try:
            while handled < 60:
                msg = self.queue.get_nowait()
                handled += 1
                try:
                    self._handle(msg)
                except Exception:               # noqa: BLE001
                    # 单条消息处理炸了不能让整条轮询停掉，否则界面永远定格
                    import traceback

                    self.log(tr("界面处理一条消息时出错（不影响其它消息）：")
                             + traceback.format_exc(limit=2), "error")
        except queue.Empty:
            pass
        except Exception:                       # noqa: BLE001
            import traceback

            self.log(tr("消息轮询出错：") + traceback.format_exc(limit=2), "error")
        delay = 15 if not self.queue.empty() else 60
        self._poll_id = self.after(delay, self._poll_queue)

    def destroy(self) -> None:
        """关窗口时撤掉待执行的定时回调，否则 Tcl 会在退出后报 invalid command。"""
        try:
            if getattr(self, "_poll_id", None):
                self.after_cancel(self._poll_id)
        except Exception:
            pass
        self._cancel_verify_timer()
        try:
            if getattr(self, "_clean_timer", None):
                self.after_cancel(self._clean_timer)
        except Exception:
            pass
        try:
            if getattr(self, "_daily_id", None):
                self.after_cancel(self._daily_id)
        except Exception:
            pass
        try:
            if getattr(self, "_watch_id", None):
                self.after_cancel(self._watch_id)
        except Exception:
            pass
        panel = getattr(self, "_qr_panel", None)
        if panel is not None:
            try:
                panel.close()
            except Exception:
                pass
        super().destroy()

    def _handle(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "log":
            self.log(msg.get("message", ""), msg.get("level", "info"))
        elif kind == "progress":
            current, total = msg.get("current", 0), msg.get("total", 0)
            self.bar.configure(maximum=max(total, 1), value=current)
            text = msg.get("text", "")
            self.lbl_status.config(text=f"{text}  {current}/{total}" if total else text)
        elif kind == "delete_progress":
            index = int(msg.get("index", 0))
            total = int(msg.get("total", 0))
            elapsed = float(msg.get("elapsed") or 0)
            ok, skip, fail = (int(msg.get("ok", 0)), int(msg.get("skip", 0)),
                              int(msg.get("fail", 0)))
            self.bar.configure(maximum=max(total, 1), value=index)
            eta = ""
            if index and total > index and elapsed > 0:
                eta = tr(" · 剩 ") + _fmt_sec(elapsed / index * (total - index))
            self.lbl_status.config(
                text=trf("删除中 {v1}/{v2} · 成功 {v3} 跳过 {v4} 失败 {v5}{v6} · 当前 rpid {v7}",
                         v1=index, v2=total, v3=ok, v4=skip, v5=fail,
                         v6=eta, v7=msg.get('rpid', '')))
            self.lbl_dot.config(fg=theme.C["brand"])
            self._del_progress = msg
            if getattr(self, "lbl_task", None) is not None:
                self._task_label(
                    trf('{v1}中 {v2}/{v3}{v4}', v1=tr('演练' if getattr(self, '_del_dry', False) else '删除'), v2=index, v3=total, v4=eta))
        elif kind == "row":
            self._add_row(msg["data"])
        elif kind == "rows":
            self._add_rows(msg.get("data") or [])
        elif kind == "data_dirty":
            self.refresh_data_page()
        elif kind in ("update", "row_update"):
            self._update_row(msg["data"])
        elif kind == "login":
            self.session = msg["session"]
            self.me = msg["data"]
            self._verifying = False
            self._expired_warned = False
            self.cfg.set("account.mid", self.me.get("mid", 0))
            self.cfg.set("account.uname", self.me.get("uname", ""))
            self.cfg.set("account.buvid3", self.session.buvid3)
            self.cfg.set("account.buvid4", self.session.buvid4)
            # 校验通过 = 这个号可以入库/更新，凭证以 Session 里实际生效的为准
            try:
                accounts.upsert(
                    self.cfg, int(self.me.get("mid", 0) or 0),
                    str(self.me.get("uname", "") or ""),
                    sessdata=self.session.sessdata,
                    bili_jct=self.session.bili_jct,
                    buvid3=self.session.buvid3,
                    buvid4=self.session.buvid4,
                )
                accounts.activate(self.cfg, int(self.me.get("mid", 0) or 0))
                accounts.touch_verify(self.cfg, int(self.me.get("mid", 0) or 0),
                                      int(time.time()))
            except Exception as exc:
                self.log(trf('账号入库失败：{v1}', v1=exc), "error")
            api.reset_paged_channel()      # 刚登过录，分页通道立刻重试一次
            self.cfg.save()
            self._refresh_account_list()
            stamp = datetime.now().strftime("%H:%M:%S")
            self._set_me_label(login_status_text(self.me, stamp), "#1e7a3c")
            self.log(trf('登录有效：{v1} UID={v2}', v1=self.me.get('uname'), v2=self.me.get('mid')))
            self._schedule_verify()
            if msg.get("refresh", True) and self.cfg.get("ui.auto_load_videos", True):
                self.refresh_videos()
        elif kind == "login_expired":
            self._verifying = False
            self._mark_login_expired(msg.get("message", ""))
            self._schedule_verify()
        elif kind == "login_failed":
            self._verifying = False
            self.log(msg.get("message", ""), "error")
            self._set_me_label(tr("校验没成功（网络/被拒绝），稍后自动重试"), "#b26a00")
            self._schedule_verify()
        elif kind == "verify_done":
            self._verifying = False
        elif kind == "row_emotes":
            self.tv_rows.refresh_emotes()
        elif kind == "preview_media":
            if self._preview_row is not None \
                    and self._row_key(self._preview_row) == msg.get("key"):
                self._render_preview(self._preview_row, msg.get("paths") or {})
        elif kind == "agent_plan":
            plan = msg["plan"]
            self._agent_log(agent.plan_text(plan), "ok" if plan.get("steps") else "bad")
            if msg.get("dry_only"):
                self._agent_log(tr("（只出计划，没有执行）"), "hint")
                return
            if not messagebox.askyesno(tr("按这个计划执行？"), agent.plan_text(plan)):
                self._agent_log(tr("已取消。"), "hint")
                return
            self._agent_execute(plan, msg.get("instruction", ""))
        elif kind == "agent_log":
            self._agent_log(msg.get("text", ""), msg.get("level", ""))
        elif kind == "agent_videos":
            bvids = set(msg.get("bvids") or [])
            self._agent_selected = list(bvids)
            for item in self.videos:
                self.video_selected[item["bvid"]] = item["bvid"] in bvids
            self._render_videos()
        elif kind == "agent_rows":
            self.rows = list(msg["rows"])
            self.row_objs = {self._row_key(r): r for r in self.rows}
            self.tree_items.clear()
            self._repopulate_rows()
            self.lbl_status.config(text=trf("已完成：{v1} 条评论", v1=len(self.rows)))
        elif kind == "agent_export":
            self._agent_log(msg.get("text", ""), "ok")
        elif kind == "agent_done":
            self._agent_busy = False
            self.log(tr("自然语言任务结束"))
        elif kind == "translate_done":
            # 后台翻好一批：结果表换显示值，稿件表重画（勾选状态不丢）
            self._refresh_translated_rows()
            if self.videos:
                self._render_videos()
        elif kind == "llm_test":
            info = llm.preset(msg.get("provider", ""))
            if msg.get("ok"):
                models = msg.get("models") or []
                show = "、".join(models[:8]) + ("…" if len(models) > 8 else "")
                self.lbl_llm_hint.config(
                    text=trf("✓ 连上了，可用模型 {v1} 个：{v2}", v1=len(models),
                             v2=tr(show or "（没列出名字，但接口通）")),
                    foreground="#1e7a3c")
                self.log(trf('AI 接口可用（{v1}）：{v2}', v1=info['label'], v2=tr(show or '模型列表为空')))
            else:
                self.lbl_llm_hint.config(
                    text=trf("✗ 连不上：{v1}", v1=str(msg.get('message'))[:60]),
                    foreground="#c0392b")
                self.log(trf('AI 接口测试失败（{v1}）：{v2}', v1=info['label'], v2=msg.get('message')), "error")
                messagebox.showwarning(
                    tr("AI 接口连不上"),
                    trf("{v1}\n{v2}\n\n{v3}\n\n提示：{v4}",
                        v1=info['label'], v2=self.var_llm_base.get(),
                        v3=msg.get('message'), v4=info['hint']))
        elif kind == "preview_pic":
            row = self._preview_row
            # 弹幕行 rpid 恒为 0，用 _row_key 匹配才不会串到别的行
            if row is not None and msg.get("key") == self._row_key(row):
                self._apply_preview_pic(msg.get("url", ""), msg.get("path", ""))
        elif kind == "cover":
            bvid = msg.get("bvid", "")
            self._cover_files[bvid] = msg.get("path", "")
            self._paint_check(bvid)
        elif kind == "covers_done":
            self._cover_busy = False
            self._prefetch_covers(self.videos)      # 一批 80 个，还没拉完就接着拉
        elif kind == "videos":
            self._fill_videos(msg["data"], msg.get("note", ""))
        elif kind == "rank":
            self._open_rank(msg["data"], msg.get("note", ""))
        elif kind == "autostart_done":
            res = msg.get("result") or {}
            self._autostart_apply_result(res)
            silent = bool(msg.get("silent"))
            if res.get("ok"):
                if res.get("registered"):
                    if not silent:
                        self.log(trf(
                            "Windows 计划任务已注册：每天 {t}",
                            t=res.get("time") or str(self.cfg.get("scan.daily_time", "03:00"))))
                elif not silent:
                    self.log(tr("已移除 Windows 计划任务"))
            elif res.get("supported") is False:
                if not silent:
                    self.log(tr("仅 Windows 支持后台计划任务"), "warning")
            else:
                self.log(trf("计划任务同步失败：{e}",
                             e=res.get("error") or "?"), "error")
        elif kind == "daily_done":
            res = msg.get("result") or {}
            self._auto_busy = False
            if res.get("ok"):
                data = res.get("report") or {}
                line = report.summary_line(data) if data else tr("自动化完成")
                self.log(line)
                self.lbl_status.config(text=line)
                exp = res.get("export") or {}
                if exp.get("batch"):
                    _tool_key, _tool_name = self._current_ai_tool()
                    tag = (trf("自动分片已生成：{b}（{n} 条），等{tool}处理",
                               b=exp.get("batch"), n=exp.get("rows", 0),
                               tool=_tool_name)
                           if exp.get("rows") else tr("自动分片：没有待复核的行"))
                    self.log(tag)
                elif res.get("ai") and not res["ai"].get("error"):
                    self.log(trf("内置 AI 已处理 {n} 条（采纳 {a} 条）",
                                 n=res["ai"].get("rows", 0),
                                 a=res["ai"].get("applied", 0)))
            elif res.get("skipped") and not res.get("error"):
                self.log(str(res["skipped"]), "warning")
            else:
                err = res.get("error") or "?"
                scan_res = res.get("scan") or {}
                if scan_res.get("ok"):
                    self.log(trf("自动化部分完成（有步骤失败）：{e}", e=err), "warning")
                    data = scan_res.get("report") or {}
                    if data:
                        self.lbl_status.config(text=report.summary_line(data))
                else:
                    self.log(trf("自动扫描失败：{e}", e=err), "error")
            try:
                self.report_page.refresh()
            except Exception:
                pass
            auto_last = automation.last_run(self.db) or {}
            last = daily.last_run(self.db) or {}
            self._daily_last_mark = "|".join(
                [str(auto_last.get(k, "")) for k in
                 ("started", "finished", "ok", "comments", "danmaku", "error")]
                + [str(last.get(k, "")) for k in
                   ("started", "finished", "ok", "comments", "danmaku")])
            self._refresh_daily_label()
            self._refresh_auto_mode()
        elif kind == "done_scan":
            rows = msg["rows"]
            # 多账号轮扫时每号扫完就落库了，界面只留最近的若干行，
            # 真实条数靠 scanned / hits 带过来
            total_n = int(msg.get("scanned") or len(rows))
            hit_n = (int(msg["hits"]) if msg.get("hits") is not None
                     else sum(1 for r in rows if r.abnormal and not r.skip_reason))
            self.rows = rows
            self._rows_total = total_n
            self._hit_total = hit_n
            if len(rows) <= self.MAX_TREE_ROWS * 2:
                self._repopulate_rows()      # 小批量照旧整表重建
            else:
                # 大批量：扫描过程中已经分批铺过界面，这里只同步数据对象和计数，
                # 不然十万条重建一次 Treeview，主线程会僵住好几分钟
                self.row_objs = {self._row_key(r): r for r in rows}
                self._count_dirty = False
                self._refresh_count()
                self.log(trf("量大：结果表只铺最近 {n} 行，完整数据在「数据」页",
                             n=self.MAX_TREE_ROWS))
            self._persist_rows(rows)
            self._rows_total = total_n
            self._hit_total = hit_n
            self._count_dirty = False
            self._refresh_count()
            self.log(trf("扫描完成：共 {total} 条，命中 {hits} 条",
                         total=total_n, hits=hit_n))
            self.lbl_status.config(text=trf("扫描完成：{total} 条评论，命中 {hits} 条",
                                            total=total_n, hits=hit_n))
            self.bar.configure(value=0, maximum=1)
            self.job = None
            self._show_stop(None)
            if not rows:
                self._explain_empty_scan()
        elif kind == "done_delete":
            stats = msg["stats"]
            dry = msg.get("dry_run")
            spent = float((self._del_progress or {}).get("elapsed") or 0)
            tail = trf("，耗时 {sec}", sec=_fmt_sec(spent)) if spent else ""
            verb = tr("演练") if dry else tr("删除")
            done = (trf("{verb}结束：成功 {ok}，跳过 {skip}，失败 {fail}{tail}",
                        verb=verb, ok=stats["ok"], skip=stats["skip"],
                        fail=stats["fail"], tail=tail))
            self.log(done)
            self.lbl_status.config(
                text=trf("{verb}完成：成功 {ok}，跳过 {skip}，失败 {fail}{tail}",
                         verb=verb, ok=stats["ok"], skip=stats["skip"],
                         fail=stats["fail"], tail=tail))
            self.lbl_dot.config(fg=theme.C["ok"])
            self.bar.configure(value=0, maximum=1)
            if getattr(self, "lbl_task", None) is not None:
                self._task_label(
                    trf("{verb}完成 · 成功 {ok} 跳过 {skip} 失败 {fail}{tail}",
                        verb=verb, ok=stats["ok"], skip=stats["skip"],
                        fail=stats["fail"], tail=tail))
            self._del_progress = {}
            self.job = None
            self._show_stop(None)
            self._sync_delete_to_db()
        elif kind == "stopped":
            was = "扫描"
            if isinstance(self.job, DeleteJob):
                was = "删除"
            elif not isinstance(self.job, ScanJob):
                was = "任务"
            if was == "删除":
                # 中途停也要留档：已经删掉的那些必须写回库
                self._sync_delete_to_db()
            self.log(trf("{was}已停止", was=tr(was)))
            self.lbl_status.config(
                text=trf("{was}已停止", was=tr(was))
                     + (tr("（已扫到的评论都留在表里）") if was == "扫描"
                        else tr("（已完成的结果都已写回表格）") if was == "删除" else ""))
            self.lbl_dot.config(fg=theme.C["warn"])
            if getattr(self, "lbl_task", None) is not None:
                self._task_label(trf("{was}已停止", was=tr(was)))
            self.job = None
            self._show_stop(None)
        elif kind == "error":
            message = msg.get("message", "")
            self._sync_delete_to_db()
            self.log(message, "error")
            self.lbl_status.config(text=tr("出错，看日志"))
            self.job = None
            self._show_stop(None)
            if looks_like_login_expired(message):
                self._mark_login_expired(message)
                self._schedule_verify()

    def _explain_empty_scan(self) -> None:
        """扫完一条都没有时，别让用户对着空表猜。"""
        newest = 0
        try:
            rows = self.db.list_cursors(2000)
            newest = max((int(r.get("ctime") or 0) for r in rows), default=0)
        except Exception:
            newest = 0
        stamp = (time.strftime("%Y-%m-%d %H:%M", time.localtime(newest))
                 if newest else "")
        resume = self.var_tier.get() == tr(TIERS[0])

        tips = [tr("这次一条评论都没扫到。"), ""]
        if resume and newest:
            tips += [
                tr("最可能的原因：断点已经追到最新，不是坏了。"),
                trf("  库里的水位：{t}（上次扫到的最新一条评论）", t=stamp),
                tr("  「继续读（接上次）」只收这个时间之后的新评论，所以这次是 0 条。"),
                tr("  想把老评论再看一遍：把档位切到「全量（从头读）」，"
                   "或选「日 / 周 / 月 / 自定义区间」。"),
                "",
            ]
        tips += [
            tr("其它可能："),
            tr("  · 稿件本身没有评论，或者评论区已关闭"),
            tr("  · 评论都在楼中楼里：设置里「连楼中楼一起扫」要开着"),
            "",
            tr("扫描过程看「日志」页，那里写了每页取到几条。"),
        ]
        if resume:
            if messagebox.askyesno(
                    tr("没有扫到评论"), "\n".join(tips) + "\n\n" +
                    tr("要现在切到「全量（从头读）」再扫一遍吗？")):
                self.var_tier.set(tr(TIERS[5]))
                self._on_tier_change()
                self.start_scan_any()
        else:
            messagebox.showinfo(tr("没有扫到评论"), "\n".join(tips))


def main() -> None:
    try:
        import sys
        if sys.platform.startswith("win"):
            try:
                from ctypes import windll
                windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass
    except Exception:
        pass
    ensure_keyword_file(app_dir() / KEYWORD_FILE_NAME)  # 首次启动落一份可编辑词库
    app = App()
    app.mainloop()






























