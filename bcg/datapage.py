"""数据页：概览 / 分析图表 / 明细表。

全部进 SQLite（bcg.db），不碰 CSV，也不改扫描流程。
设计原则：图表只画「聚合后的 50 行以内」，明细表按页查，绝不把整表拉进内存。
"""
from __future__ import annotations

import csv
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Any

from . import db as dbmod
from . import dialogs as messagebox      # 自己画的主题化对话框（深色 + 中英按钮）
from . import i18n
from . import review as rev
from . import theme
from . import translate
from .datepick import attach_date_picker
from .i18n import tr, trf

REPORTS = ("判定分布", "来源权限", "进度", "违规来源", "每日趋势",
           "账号对比", "规则命中", "明细")
# 范围与工作台同一套口径：今天 / 最近 7 天 / 最近 30 天 / 自定义区间
RANGES = ("全部", "今天", "最近 7 天", "最近 30 天", "自定义区间")
KINDS = ("两者", "评论", "弹幕")
_KIND_MAP: dict[str, tuple[str, ...]] = {
    "评论": ("comment",), "弹幕": ("danmaku",), "两者": ("comment", "danmaku")}


def day_start(offset_days: int = 0) -> int:
    """本地时间今天零点，往前推 offset_days 天（口径同工作台）。"""
    t = time.localtime()
    base = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    return int(base - offset_days * 86400)


def parse_day(text: str, end_of_day: bool = False) -> int:
    """2026-11-01 → 时间戳；空串给 0；写错抛 ValueError。"""
    s = str(text or "").strip()
    if not s:
        return 0
    t = time.mktime(time.strptime(s, "%Y-%m-%d"))
    return int(t + (86399 if end_of_day else 0))


# 送审范围就两挡：规则命中先判掉，还是全都交给 AI 看一眼
SCOPES = (
    ("规则命中先判，剩下的进 AI", "rest"),
    ("全部进 AI", "all"),
)

_STATE_LABEL = {"exported": "已导出", "imported": "已回收",
                "applied": "已采纳", "rejected": "已撤销"}

# 明细表列：**与工作台结果表同名同序**（账号/BV/ctime/媒体/楼层关系/rpid 都补上），
# 最后一列「状态」是数据页独有的：删没删、是不是被隐藏。
# (显示名, 宽度, 排序用的库字段)
DETAIL_COLS = (
    ("账号", 70, "account"),
    ("稿件标题", 170, "video_title"),
    ("BV", 96, "bvid"),
    ("ctime", 140, "ctime"),
    ("用户", 90, "uname"),
    ("媒体", 62, "kind"),
    ("评论内容", 300, "content"),
    ("判定", 60, "verdict"),
    ("命中规则", 110, "hits"),
    ("动作", 55, "action"),
    ("结果", 110, "result"),
    ("楼层关系", 110, "floor_no"),
    ("rpid", 96, "rpid"),
    ("状态", 96, "state"),
)
# 列配置的版本：列名/顺序一变就得丢掉老王，否则会按旧名硬套出新顺序
COLS_VERSION = 2


def Path_for_show(p: Any) -> str:
    """状态条里只显示文件名，全路径页头已经有了。"""
    try:
        return Path(str(p)).name
    except Exception:
        return str(p)


def _row_state(r: dict) -> str:
    """这一行现在到哪一步了 —— 平台删没删、库里还在不在。"""
    res = str(r.get("result") or "")
    if _safe_int(r.get("deleted")):
        return tr("已隐藏（库内保留）")
    if res == "ok":
        return tr("已删（留档）")
    if res.startswith("skip"):
        return tr("跳过")
    if res.startswith("fail"):
        return tr("失败")
    if str(r.get("verdict") or "") == "不正常":
        return tr("待删")
    return tr("正常")


def _fmt_ts(ts: Any) -> str:
    try:
        v = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    if not v:
        return ""
    # 和工作台 ctime 列一个口径（带秒），两边对得上才对得齐
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v))


def _result_text(result: str) -> str:
    """「结果」列：和工作台一样，前缀保留、原因按词表翻。"""
    if not result:
        return result
    for prefix in ("skip: ", "fail: ", "error: "):
        if result.startswith(prefix):
            return prefix + tr(result[len(prefix):])
    return tr(result)


def _safe_int(v: Any) -> int:
    """库里取出来的可能是 None / 空串 / 字符串数字，统一成 int，取不到就是 0。"""
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _hit_names(hits: str) -> str:
    """命中规则：只留规则名，用 | 连起来 —— 和工作台一列显示一致。

    规则不分软硬；老库里可能还留着「硬:/软:」前缀，这里顺手剥掉。
    「AI:」前缀工作台是带着显示的，这里也留着。
    """
    out = []
    for h in str(hits or "").split("|"):
        h = h.strip()
        if not h:
            continue
        for pre in ("硬:", "软:"):
            if h.startswith(pre):
                h = h[len(pre):]
                break
        out.append(tr(h))
    return "|".join(out)


def _media_text(r: dict) -> str:
    """媒体列：弹幕显示出现时间点，评论显示「N图·N表情」。

    数量用入库时记下的精确计数（pictures_n / emots_n）—— 工作台读的是接口给的
    列表，早先数据页靠数正文里的 http 和 [，正文里的标记入库时会被截断
    （表情 6 个 / 配图 3 张），两边数字对不上。
    """
    if str(r.get("kind") or "") == "danmaku":
        return f"{_safe_int(r.get('progress')) / 1000:.1f}s"
    bits = []
    pics = _safe_int(r.get("pictures_n"))
    emots = _safe_int(r.get("emots_n"))
    if pics:
        bits.append(trf("{n}图", n=pics))
    if emots:
        bits.append(trf("{n}表情", n=emots))
    return "·".join(bits)


def _floor_text(r: dict) -> str:
    """楼层关系列：和工作台 floor_text 一个说法。"""
    if str(r.get("kind") or "") == "danmaku":
        return tr("弹幕 · 置顶") if _safe_int(r.get("is_protected")) else tr("弹幕")
    if _safe_int(r.get("is_top")):
        base = tr("置顶")
    elif _safe_int(r.get("is_sub")):
        name = str(r.get("reply_to") or "")
        base = trf("楼中楼 → @{name}", name=name) if name else tr("楼中楼")
    else:
        base = tr("1级")
    floor = _safe_int(r.get("floor_no"))
    if floor:
        base = trf("{base} · {n}楼", base=base, n=floor)
    return base


def _ident_text(r: dict) -> str:
    """rpid 列：弹幕没有 rpid，显示「弹dmid」，跟工作台末列一致。"""
    if str(r.get("kind") or "") == "danmaku":
        return trf("弹{dmid}", dmid=_safe_int(r.get("dmid")))
    return str(r.get("rpid") or "")


def _content_text(r: dict) -> str:
    """评论内容列：前面带 [置顶] / [回复 @xx]，正文截 140 字，和工作台一致。

    开了自动翻译就显示译文 —— 工作台那一列走的是 display_text，同一个口径。
    """
    body = str(r.get("content") or "").replace("\n", " ")
    tag = ""
    if str(r.get("kind") or "") == "danmaku":
        tag = tr("[置顶] ") if _safe_int(r.get("is_protected")) else ""
    elif _safe_int(r.get("is_top")):
        tag = tr("[置顶] ")
    elif _safe_int(r.get("is_sub")):
        reply = str(r.get("reply_to") or "")
        tag = trf("[回复 @{name}] ", name=reply) if reply else tr("[楼中楼] ")
    return translate.t(tag + body)[:140] if (tag or body) else ""


def row_values_db(r: dict) -> tuple:
    """数据页明细一行怎么显示：列序和取值口径都照搬工作台结果表。"""
    title = str(r.get("video_title") or "").replace("\n", " ")
    if len(title) > 60:
        title = title[:60] + "…"
    hits = _hit_names(str(r.get("hits") or ""))
    if not hits and _safe_int(r.get("suspect")):
        hits = tr("疑") + str(r.get("suspect_reason") or "")
    verdict = str(r.get("verdict") or "")
    return (
        # 账号列跟工作台一样只认 account：单号扫出来的行两边都留空
        str(r.get("account") or ""),
        title,
        str(r.get("bvid") or ""),
        _fmt_ts(r.get("ctime")),
        translate.t(str(r.get("uname") or "")),
        _media_text(r),
        _content_text(r),
        tr(verdict) if verdict else "",
        hits,
        str(r.get("action") or ""),
        _result_text(str(r.get("result") or "")),
        _floor_text(r),
        _ident_text(r),
        _row_state(r),
    )


class DataPage(tk.Frame):
    def __init__(self, parent: tk.Misc, db: dbmod.DB | None = None,
                 cfg: Any = None, host: Any = None) -> None:
        C = theme.C
        super().__init__(parent, bg=C["canvas"])
        self.db = db or dbmod.shared()
        self.cfg = cfg
        # host = 主界面 App：数据页要删平台内容必须走它那条删除链路
        # （登录态、限速、每日上限、白名单二次拦截、审计、回写库都在那边）
        self.host = host
        self._ai_busy = False
        self._review_msg = ""
        self._last_collect = None
        self._chart_items: list[tuple[str, int]] = []
        self._chart_extra: list[int] = []
        self._page = 0
        self.page_size = 100
        self._total_pages = 1
        self.var_show_hidden = tk.BooleanVar(value=False)
        self.var_search = tk.StringVar()
        self.var_only_hit = tk.BooleanVar(value=False)
        self._sort: tuple[str, bool] | None = None      # (列, 是否降序)
        self._col_order: list[str] = [c[0] for c in DETAIL_COLS]
        self._col_hidden: set[str] = set()

        # 默认就落在「明细」：数据页最常干的事是查这一条条记录、删其中几条，
        # 每次开页先看图表再手动切回来纯属多余。
        self.var_report = tk.StringVar(value=tr(REPORTS[-1]))
        self.var_range = tk.StringVar(value=tr(RANGES[3]))
        self.var_kind = tk.StringVar(value=tr(KINDS[0]))
        self.var_since = tk.StringVar()
        self.var_until = tk.StringVar()
        self._refresh_job: str | None = None
        self._range_busy = False

        self._build_toolbar()
        self._sec("概览")
        self._build_cards()
        self._sec("分析")
        self._build_chart()
        self._sec("复核")
        self._build_review()
        self._build_detail()
        self.refresh()

    def _sec(self, name: str) -> None:
        """三个分区标题：概览看总量 → 分析看哪层有问题 → 复核只处理那层。"""
        C = theme.C
        tk.Label(self, text=tr(name), bg=C["canvas"], fg=C["text2"],
                 font=theme.F["bold"], anchor="w").pack(
                     fill="x", padx=14, pady=(6, 2))

    # ---------------- 骨架 ----------------

    def _build_toolbar(self) -> None:
        C = theme.C
        bar = tk.Frame(self, bg=C["canvas"])
        bar.pack(fill="x", padx=14, pady=(12, 6))

        tk.Label(bar, text=tr("报表"), bg=C["canvas"], fg=C["text2"],
                 font=theme.F["base"]).pack(side="left")
        cb = ttk.Combobox(bar, textvariable=self.var_report, width=10,
                          values=[tr(x) for x in REPORTS], state="readonly")
        cb.pack(side="left", padx=(6, 14))
        cb.bind("<<ComboboxSelected>>", lambda e: self.refresh())

        tk.Label(bar, text=tr("范围"), bg=C["canvas"], fg=C["text2"],
                 font=theme.F["base"]).pack(side="left")
        cb2 = ttk.Combobox(bar, textvariable=self.var_range,
                           width=theme.combo_width(10, *[tr(x) for x in RANGES]),
                           values=[tr(x) for x in RANGES], state="readonly")
        cb2.pack(side="left", padx=(6, 14))
        self.var_range.trace_add("write", lambda *_: self._on_range_change())

        # 类型跟工作台同一个含义：只看评论 / 只看弹幕 / 两者都要
        tk.Label(bar, text=tr("类型"), bg=C["canvas"], fg=C["text2"],
                 font=theme.F["base"]).pack(side="left")
        cb3 = ttk.Combobox(bar, textvariable=self.var_kind,
                           width=theme.combo_width(8, *[tr(x) for x in KINDS]),
                           values=[tr(x) for x in KINDS], state="readonly")
        cb3.pack(side="left", padx=(6, 14))
        self.var_kind.trace_add("write", lambda *_: self.refresh())

        # 日期只在「自定义区间」里有意义，其它档位置灰（和工作台一样）
        self.lbl_since = tk.Label(bar, text=tr("从"), bg=C["canvas"],
                                  fg=C["text2"], font=theme.F["base"])
        self.lbl_since.pack(side="left")
        self.ent_since = ttk.Entry(bar, textvariable=self.var_since, width=11,
                                   state="disabled")
        self.ent_since.pack(side="left", padx=(6, 10))
        attach_date_picker(self.ent_since, self.var_since)
        self.lbl_until = tk.Label(bar, text=tr("到"), bg=C["canvas"],
                                  fg=C["text2"], font=theme.F["base"])
        self.lbl_until.pack(side="left")
        self.ent_until = ttk.Entry(bar, textvariable=self.var_until, width=11,
                                   state="disabled")
        self.ent_until.pack(side="left", padx=(6, 14))
        attach_date_picker(self.ent_until, self.var_until)

        ttk.Button(bar, text=tr("刷新"), command=self.refresh).pack(side="left")

        # 选完就刷新：范围/类型一改立刻重算；日期是点日历填进来的，
        # 也跟一次（攒 350 ms，免得连点时刷好几遍）
        self.var_since.trace_add("write", lambda *_: self._schedule_refresh())
        self.var_until.trace_add("write", lambda *_: self._schedule_refresh())

        # 库路径单独占一行：塞进工具栏会把下拉和按钮挤到互相压字
        self.lbl_path = tk.Label(self, text="", bg=C["canvas"], fg=C["text3"],
                                 font=theme.F["small"], anchor="e")
        self.lbl_path.pack(fill="x", padx=14, pady=(0, 2))

    # ---------------- 复核（AI 闭环）----------------

    def _build_review(self) -> None:
        """一条复核栏：导出 → 交给 AI → 回收 → 采纳 / 撤销。"""
        C = theme.C
        # 两行放：左边「导出 → 回收 → 看差异」是一串动作；
        # 右边「采纳 / 自动复核 / 撤销 / 清空」是另一组。挤一行英文会互相压字。
        bar = tk.Frame(self, bg=C["canvas"])
        bar.pack(fill="x", padx=14, pady=(0, 8))

        tk.Label(bar, text=tr("送审"), bg=C["card"], fg=C["text2"],
                 font=theme.F["base"]).pack(side="left", padx=(0, 6))
        self.var_scope = tk.StringVar(value=tr(SCOPES[0][0]))
        cb = ttk.Combobox(bar, textvariable=self.var_scope,
                          width=theme.combo_width(22, *[tr(s[0]) for s in SCOPES]),
                          values=[tr(s[0]) for s in SCOPES], state="readonly")
        cb.pack(side="left", padx=(0, 8))
        cb.bind("<<ComboboxSelected>>", lambda e: self._refresh_review_label())

        ttk.Button(bar, text=tr("生成分片"), width=theme.button_width(bar, tr("生成分片"), 10),
                   command=self._on_export).pack(side="left")
        ttk.Button(bar, text=tr("回收并采纳"), width=theme.button_width(bar, tr("回收并采纳"), 11),
                   command=self._on_collect).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text=tr("看差异"), width=theme.button_width(bar, tr("看差异"), 9),
                   command=self._on_diff).pack(side="left", padx=(6, 0))

        bar2 = tk.Frame(self, bg=C["canvas"])
        bar2.pack(fill="x", padx=14, pady=(0, 6))
        ttk.Button(bar2, text=tr("清空断点"), width=theme.button_width(bar2, tr("清空断点"), 9),
                   command=self._on_clear_ck).pack(side="right")
        ttk.Button(bar2, text=tr("撤销上一批"), width=theme.button_width(bar2, tr("撤销上一批"), 10),
                   command=self._on_undo).pack(side="right", padx=(0, 6))
        self.btn_ai = ttk.Button(bar2, text=tr("AI 自动复核"),
                                 width=theme.button_width(bar2, tr("AI 自动复核"), 11),
                                 command=self._on_ai)
        self.btn_ai.pack(side="right", padx=(0, 6))
        ttk.Button(bar2, text=tr("采纳"), width=theme.button_width(bar2, tr("采纳"), 8),
                   command=self._on_apply).pack(side="right", padx=(0, 6))

        # 状态条单独占一行，全宽显示 —— 三档 + 抽样 + 待办都要看得见
        self.lbl_review = tk.Label(self, text="", bg=C["canvas"], fg=C["text3"],
                                   font=theme.F["small"], justify="left",
                                   anchor="w", wraplength=1040)
        self.lbl_review.pack(fill="x", padx=14, pady=(0, 6))
        self._refresh_review_label()

    def _schedule_refresh(self) -> None:
        """日期一改就排队刷新（350 ms 内连着改只刷最后一次）。"""
        if self._range_busy:
            return
        try:
            if self._refresh_job:
                self.after_cancel(self._refresh_job)
            self._refresh_job = self.after(350, self._auto_refresh)
        except Exception:
            self._refresh_job = None

    def _auto_refresh(self) -> None:
        self._refresh_job = None
        if self._range_busy:
            return
        # 只填了一半 / 日期还写错的时候不刷，也不弹提示打扰输入
        if self.var_range.get() == tr(RANGES[4]) and self._range_bounds(alert=False) is None:
            return
        self.refresh()

    def _on_range_change(self) -> None:
        """切到「自定义区间」才放开日期框，其它档位置灰。"""
        custom = self.var_range.get() == tr(RANGES[4])
        state = "readonly" if custom else "disabled"
        try:
            self.ent_since.configure(state=state)
            self.ent_until.configure(state=state)
        except Exception:
            pass
        # 填默认值会触发两条 trace，先关掉自动刷新，最后统一刷一次
        self._range_busy = True
        try:
            if custom:
                # 切过来先给个「最近 30 天」的默认值，省得两个空框愣在那儿
                if not self.var_since.get():
                    self.var_since.set(time.strftime("%Y-%m-%d",
                                                     time.localtime(day_start(29))))
                if not self.var_until.get():
                    self.var_until.set(time.strftime("%Y-%m-%d", time.localtime()))
        finally:
            self._range_busy = False
        self.refresh()

    def _range_bounds(self, alert: bool = True) -> tuple[int, int, str] | None:
        """当前范围 → (since, until, 给人看的标签)。和工作台同一套口径。

        今天 = 今天 0 点起；最近 7 天 = 往前 6 天 0 点起；最近 30 天 = 往前 29 天；
        自定义 = 填的两个日期，可只填一头；全部 = 不加时间条件。
        """
        cur = self.var_range.get()
        if cur == tr(RANGES[1]):
            return day_start(0), 0, tr("今天")
        if cur == tr(RANGES[2]):
            return day_start(6), 0, tr("最近 7 天")
        if cur == tr(RANGES[3]):
            return day_start(29), 0, tr("最近 30 天")
        if cur == tr(RANGES[4]):
            try:
                since = parse_day(self.var_since.get(), end_of_day=False)
                until = parse_day(self.var_until.get(), end_of_day=True)
            except ValueError:
                if alert:
                    messagebox.showinfo(tr("日期格式不对"),
                                        tr("日期写成 2026-11-01 这种形式。"))
                return None
            if not since and not until:
                if alert:
                    messagebox.showinfo(tr("区间没填"),
                                        tr("自定义区间至少要填「从」或「到」其中一个。"))
                return None
            if since and until and since > until:
                if alert:
                    messagebox.showinfo(tr("时间范围不对"),
                                        tr("「从」比「到」还晚，检查一下。"))
                return None
            a = self.var_since.get().strip() or tr("最早")
            b = self.var_until.get().strip() or tr("至今")
            return since, until, trf("{a} ~ {b}", a=a, b=b)
        return 0, 0, tr("全部")

    def _kind_values(self) -> tuple[str, ...]:
        """类型 → 库里的 kind 值。两者 = 评论 + 弹幕（中英都能对上）。"""
        cur = self.var_kind.get()
        for label, vals in _KIND_MAP.items():
            if tr(label) == cur or label == cur:
                return vals
        return ("comment", "danmaku")

    def _scope_args(self) -> tuple[str, int]:
        """当前下拉对应 (取数层, 上限)。rest = 只送没命中的；all = 全送。"""
        cur = self.var_scope.get()
        for label, scope in SCOPES:
            if tr(label) == cur:
                return scope, 0
        return SCOPES[0][1], 0

    def _pending_count(self) -> int:
        """当前范围下「实际会送」的条数（不是全部可复核数）。"""
        scope, soft_limit = self._scope_args()
        bounds = self._range_bounds(alert=False)
        if bounds is None:
            return 0
        since, until, _label = bounds
        try:
            return len(self.db.review_pool(scope=scope, soft_limit=soft_limit,
                                           since=since, until=until,
                                           kinds=self._kind_values()))
        except Exception:
            return 0

    def _refresh_review_label(self) -> None:
        try:
            scope, soft_limit = self._scope_args()
            st = self.db.review_stats()
            pend = min(self._pending_count(), 99999)
            outs = len(rev.find_out_files())
            last = self.db.conn.execute(
                "SELECT batch, state, rows_applied, rows_sent FROM ai_batches"
                " ORDER BY created_at DESC LIMIT 1").fetchone()
            tail = ""
            if last:
                state_txt = _STATE_LABEL.get(str(last["state"] or ""),
                                            str(last["state"] or ""))
                state_now = str(last["state"] or "")
                num = (last["rows_sent"] if state_now in ("exported", "imported", "pending")
                       else last["rows_applied"]) or 0
                tail = trf("　最近 {b}（{s} {n} 条）", b=last["batch"],
                           s=tr(state_txt), n=num)
            parts = []
            if self._review_msg:
                parts.append(self._review_msg)
            parts.append(trf(
                "规则命中 {r}（已判违规，不进 AI）· 无命中 {n}（进 AI 队列）·"
                "AI 已改过 {a}",
                r=f"{st['rule_hit']:,}", n=f"{st['no_hit']:,}",
                a=f"{st['ai_changed']:,}"))
            bounds = self._range_bounds(alert=False)
            rng = bounds[2] if bounds else tr("全部")
            parts.append(trf("待复核 {p} 条（{g} · {k}）　待回收 {o} 个文件",
                             p=f"{pend:,}", g=rng, k=self.var_kind.get(), o=outs)
                         + tail)
            self.lbl_review.configure(text="　·　".join(parts))
        except Exception:
            pass

    def _set_review(self, text: str) -> None:
        """记一句最近操作结果，并立刻刷新整条状态（结果 + 计数并存）。"""
        self._review_msg = text
        self._refresh_review_label()

    def _sync_workbench(self, keys) -> None:
        """库里判定变了 → 回灌工作台内存里的同一批行。

        AI 采纳 / 回收 / 撤销都只动了库；工作台的判定是属性算出来的，
        不回灌就会一个说违规一个说正常。
        """
        host = self.host
        if host is None or not hasattr(host, "sync_verdict_rows"):
            return
        try:
            host.sync_verdict_rows([str(k) for k in (keys or []) if str(k or "")])
        except Exception:
            pass

    def _on_export(self) -> None:
        scope, soft_limit = self._scope_args()
        bounds = self._range_bounds()
        if bounds is None:
            return
        since, until, label = bounds
        try:
            r = rev.export(self.db, scope=scope, soft_limit=soft_limit,
                           since=since, until=until,
                           kinds=self._kind_values(), label=label)
        except Exception as exc:
            messagebox.showerror(tr("导出失败"), str(exc))
            return
        if not r["rows"]:
            self._set_review(tr("没有可送审的行（规则命中的已判违规，这条路上不送）"))
            return
        self._set_review(trf("已导出 {n} 条（{g} · 规则命中 {s} + 无命中 {m}）→ {p}",
                             n=r["rows"], g=label, s=r["soft"], m=r["none"],
                             p=Path_for_show(r["path"])))
        self._refresh_review_label()

    def _collect_now(self) -> dict | None:
        try:
            c = rev.collect(self.db)
        except Exception as exc:
            messagebox.showerror(tr("回收失败"), str(exc))
            return None
        if not c["rows"]:
            self._set_review(tr("没找到 *_out.jsonl：把文件交给 AI 改完，存成同名加 _out"))
            return None
        return c

    def _on_collect(self) -> None:
        """回收即采纳：AI 的结果读进来算完差异，直接写库，不用再点一次「采纳」。

        想先看再落库就点「看差异」；落错了用「撤销上一批」退回去。
        """
        c = self._collect_now()
        if c is None:
            return
        self._last_collect = c
        if not c["changed"]:
            self._set_review(trf("已回收{b}：{n} 条，没有需要改的（丢弃 {d} 条）",
                                 b=c["batch"], n=c["rows"], d=c["dropped"]))
            self._refresh_review_label()
            return
        try:
            st = rev.apply(self.db, c)
        except Exception as exc:
            messagebox.showerror(tr("采纳失败"), str(exc))
            return
        self._last_collect = None
        self._set_review(trf(
            "已回收并采纳 {b}：改 {a} 条（判违规 {bad} / 改回正常 {ok}），"
            "规则命中保护 {k} 条",
            b=c["batch"], a=st.get("applied", 0), bad=c["to_bad"],
            ok=c["to_ok"], k=st.get("locked", 0)))
        self._sync_workbench([it.get("key") for it in (c.get("items") or [])])
        self.refresh()

    def _on_diff(self) -> None:
        """看差异：逐条列出「这一条会从什么改成什么」。"""
        c = self._last_collect or self._collect_now()
        if not c:
            return
        self._last_collect = c
        C = theme.C
        win = tk.Toplevel(self)
        win.title(trf("看差异· 批次 {b}", b=c["batch"]))
        win.configure(bg=C["canvas"])
        win.geometry("980x560")
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        head = tk.Label(
            win, bg=C["canvas"], fg=C["text2"], font=theme.F["base"],
            justify="left", anchor="w",
            text=trf("AI 返回 {n} 条，丢弃 {d} 条（key 对不上）　"
                     "将改 {c} 条：判违规{bad} · 改回正常 {ok}",
                     n=c["rows"], d=c["dropped"], c=c["changed"],
                     bad=c["to_bad"], ok=c["to_ok"]))
        head.pack(fill="x", padx=12, pady=(10, 6))

        cols = ("key", "uname", "vc", "vu", "reason")
        tv = ttk.Treeview(win, columns=cols, show="headings", height=18)
        for col, txt, w in (("key", "key", 200), ("uname", "用户名", 130),
                            ("vc", "正文", 80), ("vu", "用户名", 80),
                            ("reason", "AI 理由", 400)):
            tv.heading(col, text=i18n.trc(txt))
            tv.column(col, width=w, anchor="w")
        for it in c.get("items") or []:
            tv.insert("", "end", values=(
                it.get("key", ""), it.get("uname", ""),
                tr(str(it.get("vc") or "?")), tr(str(it.get("vu") or "?")),
                str(it.get("reason") or "")[:200]))
        tv.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        bar = tk.Frame(win, bg=C["canvas"])
        bar.pack(fill="x", padx=12, pady=(0, 10))
        ttk.Button(bar, text=tr("采纳这批"), command=lambda: (
            win.destroy(), self._on_apply())).pack(side="right")
        try:
            theme.set_titlebar_dark(win, theme.is_dark(), True)
        except Exception:
            pass

    def _on_apply(self) -> None:
        """采纳：把回收到的结果真正写库。"""
        c = self._last_collect or self._collect_now()
        if not c:
            return
        if not messagebox.askyesno(
                tr("采纳 AI 判定"),
                trf("批次 {b}：将改 {c} 条（判违规 {bad} / 改回正常 {ok}）。\n"
                    "规则命中的不会被 AI 覆盖（人工改判可以）。确认写库？",
                    b=c["batch"], c=c["changed"], bad=c["to_bad"], ok=c["to_ok"])):
            return
        try:
            st = rev.apply(self.db, c)
        except Exception as exc:
            messagebox.showerror(tr("采纳失败"), str(exc))
            return
        self._last_collect = None
        self._set_review(trf("已采纳 {n} 条（规则命中保护跳过 {k} 条）",
                             n=st.get("applied", 0), k=st.get("locked", 0)))
        self._sync_workbench([it.get("key") for it in (c.get("items") or [])])
        self.refresh()

    def _on_undo(self) -> None:
        row = None
        try:
            row = self.db.conn.execute(
                "SELECT batch, rows_applied FROM ai_batches WHERE state='applied'"
                " ORDER BY created_at DESC LIMIT 1").fetchone()
        except Exception:
            pass
        if not row:
            self._set_review(tr("没有可撤销的批次"))
            return
        if not messagebox.askyesno(
                tr("撤销 AI 判定"),
                trf("撤销批次 {b}（{n} 条）？\n撤销后这些行回到 AI 改之前的判定，"
                    "该批次也不会再自动送给 AI。", b=row["batch"], n=row["rows_applied"])):
            return
        try:
            n, keys = self.db.undo_batch_with_keys(str(row["batch"]))
        except Exception as exc:
            messagebox.showerror(tr("撤销失败"), str(exc))
            return
        self._set_review(trf("已撤销 {n} 条", n=n))
        self._sync_workbench(keys)
        self.refresh()

    def _make_client(self):
        if self.cfg is None:
            messagebox.showinfo(tr("还没有 AI"),
                                tr("先到「设置」里配 AI 接口（Base URL / 模型 / Key）"))
            return None
        from .llm import LLMClient
        cli = LLMClient(
            api_key=self.cfg.get("llm.api_key", ""),
            base_url=self.cfg.get("llm.base_url", ""),
            model=self.cfg.get("llm.model", ""),
            provider=self.cfg.get("llm.provider", "deepseek"),
            batch_size=int(self.cfg.get("llm.batch_size", 30) or 30),
        )
        if not cli.ready:
            messagebox.showinfo(
                tr("还没有 AI"),
                trf("当前接口：{p}\n先去「设置 → AI 接口」把 Key / 模型填好，再来点这里。",
                    p=cli.base_url or tr("（空）")))
            return None
        return cli

    def _on_clear_ck(self) -> None:
        """清断点等于下次从头扫，请求量不小，必须先问一句。"""
        try:
            rows = self.db.list_cursors(10000)
        except Exception:
            rows = []
        if not rows:
            self._set_review(tr("没有断点"))
            return
        if not messagebox.askyesno(
                tr("清空断点"),
                trf("会删掉 {n} 个断点，下次每个稿件都从头扫一遍。确定？", n=len(rows))):
            return
        try:
            k = self.db.clear_cursor()
        except Exception as exc:
            messagebox.showerror(tr("清空失败"), str(exc))
            return
        self._set_review(trf("已清掉 {n} 个断点，下次全量重扫", n=k))
        self.refresh()

    def _on_ai(self) -> None:
        if self._ai_busy:
            return
        pend = self._pending_count()
        if not pend:
            self._set_review(tr("没有待复核的行"))
            return
        cli = self._make_client()
        if cli is None:
            return

        self._ai_busy = True
        try:
            self.btn_ai.state(["disabled"])
        except Exception:
            pass
        self._set_review(trf("AI 复核中… 0/{n}", n=pend))

        def progress(done: int, total: int) -> None:
            self.after(0, lambda: self._set_review(
                trf("AI 复核中… {d}/{t}", d=done, t=total)))

        scope, soft_limit = self._scope_args()
        bounds = self._range_bounds(alert=False) or (0, 0, tr("全部"))
        since, until, label = bounds

        def work() -> None:
            try:
                res = rev.ai_judge(self.db, cli, scope=scope,
                                   soft_limit=soft_limit, on_progress=progress,
                                   since=since, until=until,
                                   kinds=self._kind_values(), label=label)
            except Exception as exc:              # 网络/Key 错误都走这里
                self.after(0, lambda e=exc: self._ai_fail(e))
                return
            self.after(0, lambda r=res: self._ai_done(r))

        threading.Thread(target=work, daemon=True).start()

    def _ai_done(self, res: dict) -> None:
        self._ai_busy = False
        try:
            self.btn_ai.state(["!disabled"])
        except Exception:
            pass
        self._set_review(trf(
            "AI 复核完成：{n} 条，采纳 {a} 条，规则命中锁定 {k} 条，失败 {f} 条",
            n=res.get("rows", 0), a=res.get("applied", 0),
            k=res.get("locked", 0), f=res.get("failed", 0)))
        self._sync_workbench(res.get("keys") or [])
        self.refresh()

    def _ai_fail(self, exc: BaseException) -> None:
        self._ai_busy = False
        try:
            self.btn_ai.state(["!disabled"])
        except Exception:
            pass
        self._set_review(trf("AI 复核失败：{e}", e=exc))
        messagebox.showerror(tr("AI 复核失败"), str(exc))

    def _build_cards(self) -> None:
        C = theme.C
        wrap = tk.Frame(self, bg=C["canvas"])
        wrap.pack(fill="x", padx=14, pady=(2, 8))
        self._cards: dict[str, tk.Label] = {}
        specs = (("total", "总条数"), ("bad", "违规"),
                 ("uname_bad", "违规账号"), ("pending_delete", "待删"),
                 ("deleted", "已删"), ("comment", "评论"), ("danmaku", "弹幕"))
        for i, (key, label) in enumerate(specs):
            card = tk.Frame(wrap, bg=C["card"], highlightthickness=1,
                            highlightbackground=C["line"])
            card.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            wrap.columnconfigure(i, weight=1)
            tk.Label(card, text=tr(label), bg=C["card"], fg=C["text3"],
                     font=theme.F["small"]).pack(anchor="w", padx=12, pady=(8, 0))
            v = tk.Label(card, text="0", bg=C["card"], fg=C["text"],
                         font=theme.F["h2"])
            v.pack(anchor="w", padx=12, pady=(0, 8))
            self._cards[key] = v

    def _build_chart(self) -> None:
        C = theme.C
        box = tk.Frame(self, bg=C["card"], highlightthickness=1,
                       highlightbackground=C["line"])
        box.pack(fill="x", expand=False, padx=14, pady=(0, 8))
        self.chart_box = box
        self.lbl_chart_title = tk.Label(box, text="", bg=C["card"], fg=C["text"],
                                        font=theme.F["h3"], anchor="w")
        self.lbl_chart_title.pack(fill="x", padx=12, pady=(8, 4))
        self.canvas = tk.Canvas(box, bg=C["card"], highlightthickness=0, height=240)
        self.canvas.pack(fill="x", expand=False, padx=8, pady=(0, 8))
        self.canvas.bind("<Configure>", lambda e: self._draw())

    def _build_detail(self) -> None:
        C = theme.C
        box = tk.Frame(self, bg=C["card"], highlightthickness=1,
                       highlightbackground=C["line"])
        box.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        self.detail_box = box

        head = tk.Frame(box, bg=C["card"])
        head.pack(fill="x", padx=10, pady=(8, 4))
        self.lbl_page = tk.Label(head, text=tr("明细"), bg=C["card"],
                                 fg=C["text"], font=theme.F["h3"])
        self.lbl_page.pack(side="left")
        self.btn_next = ttk.Button(head, text=tr("下一页"),
                                   width=theme.button_width(head, tr("下一页"), 8),
                                   command=lambda: self._turn(1))
        self.btn_next.pack(side="right")
        self.btn_prev = ttk.Button(head, text=tr("上一页"),
                                   width=theme.button_width(head, tr("上一页"), 8),
                                   command=lambda: self._turn(-1))
        self.btn_prev.pack(side="right", padx=(0, 6))

        # 删平台内容但库里留档：删除链路只有一条（主界面的 DeleteJob），
        # 数据页只是另一个入口 —— 白名单、限速、每日上限都照旧生效。
        ttk.Button(head, text=tr("演练删除"),
                   width=theme.button_width(head, tr("演练删除"), 9),
                   command=lambda: self._delete_selected(True)).pack(
                       side="left", padx=(12, 0))
        ttk.Button(head, text=tr("删除选中"),
                   width=theme.button_width(head, tr("删除选中"), 9),
                   command=lambda: self._delete_selected(False)).pack(
                       side="left", padx=(6, 0))
        ttk.Checkbutton(head, text=tr("显示已隐藏"),
                        variable=self.var_show_hidden,
                        style="Card.TCheckbutton",
                        command=self._load_page).pack(side="left", padx=(10, 0))
        # 导出走的是「当前筛选 + 当前排序」的全部行，不是只有本页这 100 条
        ttk.Button(head, text=tr("导出明细"),
                   width=theme.button_width(head, tr("导出明细"), 9),
                   command=self._export_detail).pack(side="left", padx=(10, 0))
        self._build_filter_row(box)

        style = ttk.Style()
        try:
            style.configure("Data.Treeview", background=C["card"],
                            fieldbackground=C["card"], foreground=C["text"],
                            rowheight=24, borderwidth=0)
            style.configure("Data.Treeview.Heading", background=C["head"],
                            foreground=C["text2"], borderwidth=0)
        except tk.TclError:
            pass

        cols = [c[0] for c in DETAIL_COLS]
        # extended：Ctrl / Shift 可以多选，批量删除才不用一条条点
        self.tree = ttk.Treeview(box, columns=cols, show="headings",
                                 style="Data.Treeview", selectmode="extended")
        self._col_key = {name: key for name, _w, key in DETAIL_COLS}
        for name, width, _key in DETAIL_COLS:
            label = i18n.trc(name)
            # 英文列名普遍比中文长，按字数补一点，免得标题被截成「Verdice」
            need = len(label) * 8 + 22 if label.isascii() else width
            # 点表头排序：再点一次换方向，第三次取消
            self.tree.heading(name, text=label,
                              command=lambda n=name: self._sort_by(n))
            self.tree.column(name, width=max(width, need), anchor="w",
                             stretch=(name == "评论内容"))
        ys = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        # 快捷键提示先占住底部一行（side=bottom），表格再吃掉剩下的高度，
        # 否则窗口一高就被表格顶出可视区。
        tk.Label(box, text=tr("快捷键：F5 刷新 · F6 演练删除 · D / Delete 删除选中 · "
                              "F 只显示命中 · Ctrl+A 全选本页 · Ctrl+E 导出明细 · "
                              "/ 搜索 · Ctrl+H 隐藏 · Ctrl+PgUp/PgDn 翻页 · "
                              "点表头排序 · Esc 停任务"),
                 bg=C["card"], fg=C["text3"], font=theme.F["small"],
                 anchor="w", justify="left").pack(side="bottom", fill="x",
                                                  padx=10, pady=(0, 6))
        ys.pack(side="right", fill="y", pady=(0, 4))
        self.tree.pack(fill="both", expand=True, padx=(10, 0), pady=(0, 4))
        self.tree.bind("<Button-3>", self._on_tree_menu)
        self._apply_col_cfg()
        self._bind_keys()

    # ---------------- 筛选行：搜索 / 只显示命中 / 列 ----------------

    def _build_filter_row(self, parent: tk.Frame) -> None:
        C = theme.C
        row = tk.Frame(parent, bg=C["card"])
        row.pack(fill="x", padx=10, pady=(0, 4))

        tk.Label(row, text="🔍", bg=C["card"], fg=C["text3"],
                 font=theme.F["small"]).pack(side="left", padx=(0, 4))
        ent = ttk.Entry(row, textvariable=self.var_search, width=22)
        ent.pack(side="left", ipady=1)
        self.ent_search = ent
        ent.bind("<KeyRelease>", lambda _e: self._on_filter_change())
        ent.bind("<Escape>", lambda _e: self._clear_search())

        ttk.Checkbutton(row, text=tr("只显示命中"), variable=self.var_only_hit,
                        style="Card.TCheckbutton",
                        command=self._on_filter_change).pack(side="left",
                                                             padx=(10, 0))
        ttk.Button(row, text=tr("列"), width=theme.button_width(row, tr("列"), 4),
                   command=self.open_columns).pack(side="left", padx=(8, 0))
        ttk.Button(row, text=tr("清空筛选"),
                   width=theme.button_width(row, tr("清空筛选"), 9),
                   command=self._clear_search).pack(side="left", padx=(8, 0))

        self.lbl_filter = tk.Label(row, text="", bg=C["card"], fg=C["text3"],
                                   font=theme.F["small"], anchor="e")
        self.lbl_filter.pack(side="right")

    def _on_filter_change(self) -> None:
        self._page = 0
        self._load_page()

    def _clear_search(self) -> None:
        self.var_search.set("")
        self.var_only_hit.set(False)
        self._on_filter_change()

    # ---------------- 排序 ----------------

    def _sort_by(self, name: str) -> None:
        if name not in self._col_key:
            return
        if self._sort and self._sort[0] == name:
            if self._sort[1]:                      # 已经降序 → 取消排序
                self._sort = None
            else:
                self._sort = (name, True)
        else:
            self._sort = (name, False)
        self._page = 0
        self._refresh_headings()
        self._load_page()

    def _order_sql(self) -> str:
        if not self._sort:
            return ""
        name, desc = self._sort
        d = "DESC" if desc else "ASC"
        col = self._col_key.get(name, "")
        if col == "state":
            # 状态是算出来的：先分「隐藏 / 没隐藏」两堆，堆里再按 result 排，
            # 只按 result 排的话勾上「显示已隐藏」时隐藏行会混进正常行里。
            return f"deleted {d}, result {d}"
        if col == "floor_no":
            # 楼层关系显示的是「置顶 / 楼中楼 / 1级 · N楼」：先置顶，再按楼层号
            return f"is_top {d}, floor_no {d}"
        if not col:
            return ""
        return f"{col} {d}"

    def _refresh_headings(self) -> None:
        """表头文字 + 排序箭头。"""
        for name, _w, _key in DETAIL_COLS:
            label = i18n.trc(name)
            if self._sort and self._sort[0] == name:
                label += i18n.arrow(self._sort[1])
            self.tree.heading(name, text=label,
                              command=lambda n=name: self._sort_by(n))

    def apply_theme(self) -> None:
        """深浅色切完把本页自己的样式重刷一遍。

        theme.install 只管「Treeview」这一支；本页用的是 Data.Treeview，
        不重刷的话切到深色后表格还停在浅色（白底），和周围的深色对不上。
        """
        C = theme.C
        style = ttk.Style()
        try:
            style.configure("Data.Treeview", background=C["card"],
                            fieldbackground=C["card"], foreground=C["text"],
                            rowheight=24, borderwidth=0)
            style.configure("Data.Treeview.Heading", background=C["head"],
                            foreground=C["text2"], borderwidth=0)
        except tk.TclError:
            pass
        tree = getattr(self, "tree", None)
        if tree is not None:
            try:
                tree.configure(style="Data.Treeview")
            except Exception:
                pass
            self._refresh_headings()

    # ---------------- 列设置 ----------------

    def _apply_col_cfg(self) -> None:
        """按上次存的顺序/显隐摆列；列设计换过版本就一律回到默认。"""
        names = [c[0] for c in DETAIL_COLS]
        ver = int(self.cfg.get("ui.data_cols_version", 0) or 0) if self.cfg else COLS_VERSION
        if ver != COLS_VERSION:
            # 1.24.7 之前叫「时间/内容/状态」，现在按工作台的名和序重排，
            # 老配置硬套只会排出一堆错位，直接丢掉。
            self._col_order = list(names)
            self._col_hidden = set()
            if self.cfg is not None:
                self.cfg.set("ui.data_cols_version", COLS_VERSION)
                self._save_col_cfg()
            self._show_cols()
            return
        order = list(self.cfg.get("ui.data_columns", []) or []) if self.cfg else []
        hidden = set(self.cfg.get("ui.data_hidden", []) or []) if self.cfg else set()
        order = [n for n in order if n in names]
        order += [n for n in names if n not in order]      # 新列补到末尾
        self._col_order = order
        self._col_hidden = {n for n in hidden if n in names}
        self._show_cols()

    def _show_cols(self) -> None:
        shown = [n for n in self._col_order if n not in self._col_hidden]
        if not shown:                                       # 一列都不选会报错
            shown = [self._col_order[0]]
        try:
            self.tree.configure(displaycolumns=shown)
        except tk.TclError:
            pass

    def _save_col_cfg(self) -> None:
        if self.cfg is None:
            return
        self.cfg.set("ui.data_columns", list(self._col_order))
        self.cfg.set("ui.data_hidden", sorted(self._col_hidden))
        try:
            self.cfg.save()
        except Exception:
            pass

    def open_columns(self) -> None:
        """列设置：每列一个开关，▲▼ 调顺序。关掉重开还是这个样子。"""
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
        tk.Label(body, text=tr("勾上就显示；▲▼ 调顺序"),
                 bg=C["canvas"], fg=C["text2"], anchor="w",
                 font=theme.F["small"]).pack(anchor="w", pady=(0, 6))

        # 底部按钮先占住（side=bottom），列表再吃掉剩下的高度：
        # 175% 缩放下 14 列比屏幕还高，以前按钮会被挤出屏幕外。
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
            for name in self._col_order:
                line = tk.Frame(box, bg=C["card"])
                line.pack(fill="x", pady=1)
                var = tk.BooleanVar(value=name not in self._col_hidden)
                ttk.Checkbutton(
                    line, text=i18n.trc(name), variable=var,
                    style="Card.TCheckbutton",
                    command=lambda n=name, v=var: self._toggle_col(n, bool(v.get()))
                ).pack(side="left")
                ttk.Button(line, text=i18n.arrow(False).strip(), width=3,
                           command=lambda n=name: (self._move_col(n, -1),
                                                   rebuild())).pack(side="right")
                ttk.Button(line, text=i18n.arrow(True).strip(), width=3,
                           command=lambda n=name: (self._move_col(n, 1),
                                                   rebuild())).pack(side="right",
                                                                    padx=2)
            canvas.yview_moveto(0)

        rebuild()
        ttk.Button(bar, text=tr("恢复默认"),
                   command=lambda: (self._reset_cols(), rebuild())).pack(side="left")
        ttk.Button(bar, text=tr("关闭"), command=win.destroy).pack(side="right")

        # 高度按内容算，但不超过屏幕：超出的部分靠列表里的滚动条
        win.update_idletasks()
        need_w = max(340, win.winfo_reqwidth())
        need_h = win.winfo_reqheight()
        screen_h = win.winfo_screenheight()
        h = min(need_h, max(260, screen_h - 160))
        w = min(need_w, max(320, win.winfo_screenwidth() - 80))
        top = self.winfo_toplevel()
        try:
            x = top.winfo_rootx() + max(0, (top.winfo_width() - w) // 2)
            y = top.winfo_rooty() + max(0, (top.winfo_height() - h) // 3)
        except Exception:
            x = y = 0
        x = max(0, min(int(x), max(0, win.winfo_screenwidth() - w)))
        y = max(0, min(int(y), max(0, screen_h - h)))
        win.geometry(f"{int(w)}x{int(h)}+{int(x)}+{int(y)}")
        win.minsize(320, 240)
        try:
            theme.set_titlebar_dark(win, theme.is_dark(), True)
        except Exception:
            pass

    def _toggle_col(self, name: str, on: bool) -> None:
        if on:
            self._col_hidden.discard(name)
        else:
            self._col_hidden.add(name)
        self._show_cols()
        self._save_col_cfg()

    def _move_col(self, name: str, delta: int) -> None:
        if name not in self._col_order:
            return
        i = self._col_order.index(name)
        j = max(0, min(len(self._col_order) - 1, i + delta))
        if i == j:
            return
        self._col_order.pop(i)
        self._col_order.insert(j, name)
        self._show_cols()
        self._save_col_cfg()

    def _reset_cols(self) -> None:
        self._col_order = [c[0] for c in DETAIL_COLS]
        self._col_hidden = set()
        self._show_cols()
        self._save_col_cfg()

    # ---------------- 快捷键 ----------------

    def _bind_keys(self) -> None:
        """数据页自己的快捷键。只在本页可见、且焦点不在输入框时生效。

        键位和工作台对齐：同一个键在两页干同一件事 ——
        F5 刷新 · F6 演练删除 · D / Delete 删除 · F 只显示命中 ·
        Ctrl+A 全选 · Ctrl+E 导出 · / 和 Ctrl+F 跳搜索框。
        """
        def guard(fn, plain: bool = False):
            def run(_e=None):
                try:
                    if not self.winfo_ismapped():
                        return None
                    w = self.focus_get()
                    # 在输入框里打字时一律不抢键（搜索框自己的 Esc / 回车单独绑了）
                    if isinstance(w, (tk.Entry, ttk.Entry)):
                        return None
                    # 裸字母键：带 Ctrl / Alt 时不算，免得 Ctrl+D 顺带触发 d
                    if plain and _e is not None and (getattr(_e, "state", 0) & 0x000C):
                        return None
                except Exception:
                    return None
                fn()
                return "break"
            return run

        def bind(seq: str, fn, plain: bool = False) -> None:
            self.tree.bind(seq, guard(fn, plain))
            self.bind(seq, guard(fn, plain))

        bind("<F5>", self.refresh)
        bind("<Control-a>", self._select_all)
        bind("<Control-A>", self._select_all)
        bind("<Delete>", lambda: self._delete_selected(False))
        bind("<Key-d>", lambda: self._delete_selected(False), plain=True)
        bind("<Key-D>", lambda: self._delete_selected(False), plain=True)
        bind("<F6>", lambda: self._delete_selected(True))
        bind("<Control-d>", lambda: self._delete_selected(True))   # 老习惯，留着
        bind("<Control-D>", lambda: self._delete_selected(True))
        bind("<Control-e>", self._export_detail)
        bind("<Control-E>", self._export_detail)
        bind("<Key-f>", self._toggle_only_hit, plain=True)
        bind("<Key-F>", self._toggle_only_hit, plain=True)
        bind("<Key-slash>", lambda: self.ent_search.focus_set(), plain=True)
        bind("<Control-f>", lambda: self.ent_search.focus_set())
        bind("<Control-F>", lambda: self.ent_search.focus_set())
        bind("<Control-h>", self._hide_selected)
        bind("<Control-Next>", lambda: self._turn(1))
        bind("<Control-Prior>", lambda: self._turn(-1))
        self.ent_search.bind("<Escape>", lambda _e: self._clear_search())
        self.ent_search.bind("<Return>", lambda _e: self._on_filter_change())

    def _export_detail(self) -> None:
        """把当前筛选 + 当前排序下的**全部**明细导出成 CSV（不是只有本页 100 条）。

        列跟着表头走：列设置里藏起来的列不导，顺序也按你排好的来。
        """
        where, args = self._where()
        show_hidden = bool(self.var_show_hidden.get())
        try:
            total = self.db.count_where(where, args, include_hidden=show_hidden)
        except Exception as exc:
            messagebox.showerror(tr("导出明细"), trf("读库失败：{e}", e=exc))
            return
        if not total:
            messagebox.showinfo(tr("导出明细"),
                                tr("当前筛选下一条都没有，先放宽筛选再导出"))
            return
        path = filedialog.asksaveasfilename(
            title=tr("导出明细"), defaultextension=".csv",
            initialfile=time.strftime("明细_%Y%m%d_%H%M%S.csv"),
            filetypes=[(tr("CSV 文件"), "*.csv"), (tr("所有文件"), "*.*")])
        if not path:
            return
        names = [c[0] for c in DETAIL_COLS]
        shown = [n for n in self._col_order if n not in self._col_hidden]
        idx = [names.index(n) for n in shown if n in names] or [0]
        n = 0
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow([names[i] for i in idx])
                step = 500
                for off in range(0, total, step):
                    for r in self.db.page(off, step, where, args,
                                          include_hidden=show_hidden,
                                          order=self._order_sql()):
                        vals = row_values_db(r)
                        w.writerow([vals[i] for i in idx])
                        n += 1
        except Exception as exc:
            messagebox.showerror(tr("导出明细"), trf("导出失败：{e}", e=exc))
            return
        messagebox.showinfo(tr("导出明细"), trf("已导出 {n} 条 → {p}", n=n, p=path))

    def _select_all(self) -> None:
        kids = self.tree.get_children()
        if kids:
            self.tree.selection_set(kids)

    def _toggle_only_hit(self) -> None:
        self.var_only_hit.set(not self.var_only_hit.get())
        self._on_filter_change()

    # ---------------- 数据 ----------------

    def _days(self) -> int:
        """图表要的「最近 N 天」：从范围换算，自定义区间按起始日折算。"""
        r = self.var_range.get()
        if r == tr(RANGES[1]) or r == RANGES[1]:
            return 1
        if r == tr(RANGES[2]) or r == RANGES[2]:
            return 7
        if r == tr(RANGES[3]) or r == RANGES[3]:
            return 30
        if r == tr(RANGES[4]) or r == RANGES[4]:
            bounds = self._range_bounds(alert=False)
            since = bounds[0] if bounds else 0
            if since:
                return max(1, int((time.time() - since) // 86400) + 1)
        return 0

    def refresh(self) -> None:
        try:
            self._refresh()
        except Exception as exc:  # 库还没建好 / 被占用
            self.lbl_path.configure(text=trf("读库失败：{e}", e=exc))
        self._refresh_review_label()

    def _refresh(self) -> None:
        c = self.db.counts()
        for k, lbl in self._cards.items():
            lbl.configure(text=f"{c.get(k, 0):,}")
        size = ""
        try:
            if self.db.path.exists():
                size = f"{self.db.path.stat().st_size / 1048576:.1f} MB"
        except OSError:
            pass
        self.lbl_path.configure(text=trf("{p}　{sz}", p=str(self.db.path), sz=size))

        report = self.var_report.get()
        zh = report
        for r in REPORTS:
            if tr(r) == report:
                zh = r
                break
        self._chart_items = []
        self._chart_extra = []
        days = self._days()
        title = tr(zh)
        if zh == "判定分布":
            title = trf("{t}（正文和用户名分开数：违规 {a} 条 / 广告号 {b} 个）",
                        t=tr("判定分布"), a=f"{c.get('bad', 0):,}",
                        b=f"{c.get('uname_bad', 0):,}")
            self._chart_items = self.db.by_dimension()
        elif zh == "来源权限":
            title = tr("规则先判掉多少 / 还要送多少")
            st = self.db.review_stats()
            self._chart_items = [
                (tr("规则命中 · 已判违规"), st["rule_hit"]),
                (tr("无命中 · 进 AI 队列"), st["no_hit"]),
                (tr("AI 已经改过"), st["ai_changed"]),
            ]
        elif zh == "进度":
            rows = self.db.list_cursors(2000)
            done = sum(1 for r in rows if r.get("done"))
            half = len(rows) - done
            latest = ""
            half_rows = [r for r in rows
                         if not r.get("done") and int(r.get("pn") or 0) > 0]
            if half_rows:
                top = half_rows[0]
                latest = f" · {top.get('key', '')} 停在 第 {int(top.get('pn') or 0)} 页"
            title = trf("断点 {n} 个：读完 {a} · 断在半路 {b}{t}",
                        n=len(rows), a=done, b=half, t=latest)
            self._chart_items = [(tr("已读完"), done), (tr("断在半路"), half)]
        elif zh == "违规来源":
            title = tr("违规来源：规则判的，还是 AI 判的")
            self._chart_items = self._violation_source(days)
        elif zh == "每日趋势":
            days = days or 30
            title = trf("{t}（最近 {d} 天）", t=tr("每日趋势"), d=days)
            self._chart_items = [(d, n) for d, n, _b in self.db.by_day(days)]
            self._chart_extra = [b for _d, _n, b in self.db.by_day(days)]
        elif zh == "账号对比":
            title = tr("账号对比：条数 / 违规")
            rows = self.db.by_account(10, days)
            self._chart_items = [(a, n) for a, n, _b in rows]
            self._chart_extra = [b for _a, _n, b in rows]
        elif zh == "规则命中":
            title = tr("规则命中 Top 10")
            self._chart_items = self.db.top_hits(10, days)
        self.lbl_chart_title.configure(text=title)
        self._draw()

        if zh == "明细":
            self.chart_box.pack_forget()
        elif not self.chart_box.winfo_manager():
            self.chart_box.pack(fill="x", expand=False, padx=14, pady=(0, 8),
                                before=self.detail_box)
        self._load_page()

    def _violation_source(self, days: int = 0) -> list[tuple[str, int]]:
        """违规来源：谁把它判成违规的，以及 AI 到底改动了多少。
        规则命中   —— 不经 AI，规则直接定（AI 推不翻，人工改判可以）
        无命中→AI —— AI 自己提级的，这个数越大说明规则库漏得越多
        AI 放行   —— AI 把规则判的违规改回正常，属于撤销误判
        """
        c = self.db.conn
        where = "deleted=0"
        args: list[Any] = []
        if days:
            where = "deleted=0 AND ctime>=?"
            args.append(int(time.time()) - days * 86400)

        def pick(cond: str, a: tuple = ()) -> int:
            sql = f"SELECT COUNT(*) FROM results WHERE {where} AND {cond}"
            return int(c.execute(sql, tuple(args) + a).fetchone()[0])

        bad, ok = dbmod.V_BAD, dbmod.V_NORMAL
        by_rule = pick("verdict=? AND hits<>''", (bad,))
        by_ai = pick("verdict=? AND hits='' AND verdict_source='ai'", (bad,))
        let_go = pick("verdict=? AND verdict_source='ai'", (ok,))
        return [(tr("规则命中（不进 AI）"), int(by_rule)),
                (tr("无命中→AI 判违规"), int(by_ai)),
                (tr("AI 改回正常（放过）"), int(let_go))]

    def _where(self) -> tuple[str, tuple]:
        """明细表的筛选条件：时间范围 + 类型 + 搜索词 + 只显示命中。"""
        conds: list[str] = []
        args: list[Any] = []
        # 和上面那行「范围 / 类型」同一个真相源：选了什么，明细就只显示什么，
        # 生成分片也照这段取数（同一段代码，不会出现「看到的」和「送出去的」不一致）
        bounds = self._range_bounds(alert=False)
        since, until, _label = bounds or (0, 0, tr("全部"))
        if since:
            conds.append("ctime>=?")
            args.append(int(since))
        if until:
            conds.append("ctime<=?")
            args.append(int(until))
        kinds = self._kind_values()
        if len(kinds) == 1:
            conds.append("kind=?")
            args.append(kinds[0])
        kw = self.var_search.get().strip()
        if kw:
            like = f"%{kw}%"
            # rpid / dmid 现在是明面上的列，搜「弹123」或直接贴 id 都得能搜到
            conds.append("(content LIKE ? OR uname LIKE ? OR video_title LIKE ?"
                         " OR hits LIKE ? OR bvid LIKE ? OR account LIKE ?"
                         " OR CAST(rpid AS TEXT) LIKE ?"
                         " OR CAST(dmid AS TEXT) LIKE ?)")
            args.extend([like] * 8)
        if self.var_only_hit.get():
            # 和工作台「只显示命中」一个口径：判违规 / 被跳过 / 已经动过手的
            conds.append("(verdict=? OR skip_reason<>'' OR result<>'')")
            args.append(dbmod.V_BAD)
        return " AND ".join(conds), tuple(args)

    def _load_page(self) -> None:
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        where, args = self._where()
        show_hidden = bool(self.var_show_hidden.get())
        total = self.db.count_where(where, args, include_hidden=show_hidden)
        self._total_pages = max(1, (total + self.page_size - 1) // self.page_size)
        self._page = max(0, min(self._page, self._total_pages - 1))
        rows = self.db.page(self._page * self.page_size, self.page_size,
                            where, args, include_hidden=show_hidden,
                            order=self._order_sql())
        for r in rows:
            self.tree.insert("", "end", iid=str(r.get("key") or ""),
                             values=row_values_db(r))
        self.lbl_page.configure(
            text=trf("明细　第 {p}/{t} 页　共 {n} 条",
                     p=self._page + 1, t=self._total_pages, n=f"{total:,}"))
        bits = []
        bounds = self._range_bounds(alert=False)
        if bounds:
            bits.append(trf("范围 {g}", g=bounds[2]))
        if self.var_kind.get() != tr(KINDS[0]):
            bits.append(trf("类型 {k}", k=self.var_kind.get()))
        kw = self.var_search.get().strip()
        if kw:
            bits.append(trf("搜索「{k}」", k=kw))
        if self.var_only_hit.get():
            bits.append(tr("只显示命中"))
        if show_hidden:
            bits.append(tr("含已隐藏"))
        if self._sort:
            bits.append(trf("按{col}{d}", col=tr(self._sort[0]),
                            d=tr("降序") if self._sort[1] else tr("升序")))
        self.lbl_filter.configure(text="　·　".join(bits))

    def _on_tree_menu(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        if iid not in self.tree.selection():
            self.tree.selection_set(iid)
        m = tk.Menu(self, tearoff=0)
        m.add_command(label=tr("删除平台上的这几条（库里留档）"),
                      command=lambda: self._delete_selected(False))
        m.add_command(label=tr("演练删除（不真删）"),
                      command=lambda: self._delete_selected(True))
        m.add_separator()
        m.add_command(label=tr("改判为正常"), command=lambda: self._set_selected("正常"))
        m.add_command(label=tr("改判为不正常"), command=lambda: self._set_selected("不正常"))
        m.add_separator()
        m.add_command(label=tr("从列表隐藏（库内保留）"),
                      command=self._hide_selected)
        m.add_command(label=tr("恢复显示"), command=self._restore_selected)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _selected_keys(self) -> list[str]:
        return [str(k) for k in self.tree.selection() if k]

    def _delete_selected(self, dry_run: bool) -> None:
        """删平台上的评论/弹幕，库里的记录一条都不删。"""
        keys = self._selected_keys()
        if not keys:
            messagebox.showinfo(tr("提示"), tr("先在明细表里选中要删的行"
                                              "（Ctrl / Shift 可以多选）"))
            return
        if self.host is None or not hasattr(self.host, "delete_rows_from_db"):
            messagebox.showerror(tr("删不了"), tr("数据页没连上主界面，删除链路不可用。"))
            return
        self.host.delete_rows_from_db(keys, dry_run)

    def _hide_selected(self) -> None:
        """软删：列表里看不见了，库里的行、判定历史、命中记录全都还在。"""
        keys = self._selected_keys()
        if not keys:
            return
        if not messagebox.askyesno(
                tr("从列表隐藏"),
                trf("会把选中的 {n} 条从明细表里隐藏（平台上的评论/弹幕不动）。\n"
                    "库里的记录、判定历史、命中记录全部保留，\n"
                    "勾上「显示已隐藏」就能再看、右键「恢复显示」就能放回来。确定？",
                    n=len(keys))):
            return
        self.db.hide_rows(keys)
        self.refresh()

    def _restore_selected(self) -> None:
        keys = self._selected_keys()
        if not keys:
            return
        n = self.db.restore_rows(keys)
        self.refresh()
        self._set_review(trf("已恢复显示 {n} 条", n=n))

    def _drop_selected(self) -> None:
        """兼容老入口：现在一律走软删，库里的数据不再物理删除。"""
        self._hide_selected()

    def _set_selected(self, verdict: str) -> None:
        """人工改判：人工说了算，改「正常」就是正常，改「不正常」就是不正常。

        规则命中的也一样能改 —— 没有任何锁定。同时同步 verdict_content、
        落 verdict_history（「撤销上一批」能撤回来），并回灌工作台内存行 ——
        两页不能一个说违规一个说正常。
        """
        keys = self._selected_keys()
        if not keys:
            return
        r = self.db.mark_verdict_manual(keys, verdict)
        msg = trf("已改判 {n} 条为「{v}」", n=r["applied"], v=tr(verdict))
        if r["missing"]:
            msg += trf("；{n} 条库里已找不到", n=r["missing"])
        self._set_review(msg)
        host = self.host
        if host is not None and hasattr(host, "sync_verdict_rows"):
            host.sync_verdict_rows(keys)
        self.refresh()

    def _turn(self, step: int) -> None:
        self._page += step
        self._load_page()

    # ---------------- 画图 ----------------

    def _draw(self) -> None:
        cv = self.canvas
        cv.delete("all")
        items = self._chart_items
        if not items:
            cv.create_text(20, 20, anchor="nw", text=tr("还没有数据，先扫一次"),
                           fill=theme.C["text3"], font=theme.F["base"])
            return
        w = max(cv.winfo_width(), 200)
        h = max(cv.winfo_height(), 80)
        n = len(items)
        mx = max(v for _k, v in items) or 1
        # 标签区固定宽度，条从 120 起；右侧留 70 px 写数字
        left = min(120, int(w * 0.2))
        right = 70
        bar_max = max(40, w - left - right - 20)
        gap = 6
        row_h = 24 if n <= 10 else 18
        fs = theme.F["small"]

        for i, (label, val) in enumerate(items):
            y = 8 + i * (row_h + gap)
            cv.create_text(8, y + row_h / 2, text=str(label)[:14], anchor="w",
                           fill=theme.C["text2"], font=fs)
            bw = int(bar_max * (val / mx))
            color = theme.C["brand"]
            if self._chart_extra and i < len(self._chart_extra):
                # 双色条：总条数用淡色打底，违规叠深色
                total = val or 1
                bad = self._chart_extra[i]
                cv.create_rectangle(left, y, left + bw, y + row_h,
                                    fill=theme.C["brand_soft"], outline="")
                bw2 = int(bar_max * (bad / mx))
                cv.create_rectangle(left, y, left + max(2, bw2), y + row_h,
                                    fill=theme.C["bad"], outline="")
                txt = f"{val:,} / {bad:,}"
            else:
                color = theme.C["brand"] if val else theme.C["line"]
                lbl = str(label)
                if "锁定" in lbl or "Locked" in lbl:
                    color = theme.C["bad"]
                elif "可提级" in lbl or "escalat" in lbl:
                    color = theme.C.get("brand_soft", theme.C["brand"])
                elif "跳过" in lbl or "skipped" in lbl.lower():
                    color = theme.C["text3"]
                elif any(k in str(label) for k in ("不正常", "违规", "Abnormal", "Violation")):
                    color = theme.C["bad"]
                elif "未判" in lbl or "unjudged" in lbl.lower():
                    color = theme.C["text3"]
                elif any(k in str(label) for k in ("正常", "Normal")):
                    color = theme.C["ok"]
                cv.create_rectangle(left, y, left + max(2, bw), y + row_h,
                                    fill=color, outline="")
                txt = f"{val:,}"
            cv.create_text(left + bw + 8, y + row_h / 2, text=txt, anchor="w",
                           fill=theme.C["text2"], font=fs)

        # 画布高度只跟行数走：行少收短、行多封顶 360，右侧不滚动
        need = 10 + n * (row_h + gap) + 8
        cv.configure(height=max(70, min(need, 360)))


def build(parent: tk.Misc, cfg: Any = None, host: Any = None) -> DataPage:
    return DataPage(parent, cfg=cfg, host=host)
