"""结果列表控件：自绘行，评论文字与表情图能直接排在同一行里。

Tk 的 Treeview 一个单元格只能放文字或一张图，没法做「文字 + 表情图」混排，
所以这里自己画：外层 Canvas 滚动，内嵌一个 Frame，每行一个等高 Frame，
评论内容列里按 media.segments() 的切分依次摆文字 Label 和表情图 Label。

对外 API 尽量贴着 Treeview 写（insert/item/get_children/delete/exists/
heading/column/tag_configure/bind/selection），上层代码基本不用改。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont, ttk
from typing import Any, Callable

from PIL import Image as _Image
from PIL import ImageTk

from . import media, theme
from .i18n import tr, trc

COL_W = {
    # 勾选列：中文「选」很窄，英文 "Select" 要 50 上下，取 52 两边都不难看
    "#0": 52, "acc": 96, "bvid": 108, "rpid": 118, "uname": 112, "media": 82,
    "hits": 132, "verdict": 92, "action": 64, "result": 78,
    # ctime 按「2026-12-10 05:21:04」19 个字符放，窄了最右边那条就被裁掉
    "ctime": 142, "floorrel": 148,
    # 稿件标题：一行放不下就省略，鼠标悬停看全名（和内容列一样的处理）
    "vtitle": 190,
}
# 评论内容列固定宽：列一多，整表就比窗口宽，靠底部横向滚动条左右拖。
CONTENT_W = 460
HEAD_TEXT = {
    "#0": "选", "acc": "账号", "bvid": "BV", "rpid": "rpid", "uname": "用户", "media": "媒体",
    "content": "评论内容", "hits": "命中规则", "verdict": "判定",
    "action": "动作", "result": "结果", "floorrel": "楼层关系", "ctime": "ctime",
    "vtitle": "稿件标题",
}
ROW_H = 40
EMOTE_H = 32
HEAD_H = 34
# 视口上下各多画几行，滚动时不会先看到空白再补行
OVERSCAN = 6


def resolve_columns(data_cols: tuple[str, ...] | list[str],
                    order: list[str] | None = None,
                    hidden: list[str] | None = None) -> list[str]:
    """算出该显示哪些列、按什么顺序（纯函数，便于单测）。

    - 只认 data_cols 里有的键，配置文件里多出来的脏数据直接忽略
    - 顺序没提到、又没被关掉的列补在最后：老配置遇到新加的列不会把新列弄丢
    - 全被关完就把所有列放回来：表里一列都没有等于整张表失灵
    """
    hidden_set = set(hidden or ())
    data = list(data_cols)
    base = [c for c in (order or []) if c in data and c not in hidden_set]
    for c in data:
        if c not in base and c not in hidden_set:
            base.append(c)
    return base or data


class CommentList(tk.Frame):
    def __init__(self, master: tk.Misc, columns: tuple[str, ...] | list[str], **kw: Any) -> None:
        super().__init__(master, bg=theme.C["card"], **kw)
        # 数据顺序（row_values 给的下标）永远不动，显示哪些列、怎么排另记一份，
        # 这样用户拖列、关列都不会让某一列读到隔壁的数据
        self.data_cols = tuple(columns)
        self.columns = self.data_cols            # 兼容老调用方
        self._shown: list[str] = list(self.data_cols)
        self.on_columns_changed: Callable[[list[str]], None] | None = None
        self._drag: tuple[str, int] | None = None
        self._rows: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._sel: str | None = None
        self._seq = 0
        self._cmd: dict[str, Callable[[], None]] = {}
        self._tags: dict[str, dict[str, str]] = {}
        self._widths = dict(COL_W)
        self._head: dict[str, tk.Label] = {}
        self._photo_cache: dict[str, Any] = {}
        # 稿件标题按像素截断：算过的结果记下来，滚动时不重复量字
        self._fit_cache: dict[tuple[str, int], str] = {}
        self._fit_font: Any = None
        self._bindings: dict[str, Callable[[tk.Event], Any]] = {}
        # 只渲染视口内的行：几千条评论时，行控件是唯一真正贵的东西
        self._live: set[str] = set()        # 已经建了控件的 iid
        self._pool: list[tk.Frame] = []     # 回收池：滚出视口的行骨架留着复用
        self._pos: dict[str, int] | None = None   # iid -> 行号，结构变了才重建
        self._dirty = False
        self._vacant = True                 # 「还没有结果」那行是不是显示着
        self._in_ensure = False
        self._scroll_sig: tuple[int, int] | None = None
        self._tag = self._make_tag()     # 必须在 _build 之前：Configure 事件可能马上触发渲染
        self._build()

    # ------------------------------------------------------------------ 结构
    def _col_w(self, col: str) -> int:
        """某一列占多宽。内容列固定，其余按 COL_W（column() 可改）。"""
        if col == "content":
            return CONTENT_W
        return self._widths.get(col, 90)

    def _fit(self, text: str, px: int) -> str:
        """按像素宽把文字截到放得下，末尾补省略号；量过的结果缓存起来。"""
        if not text or px <= 0:
            return ""
        key = (text, px)
        hit = self._fit_cache.get(key)
        if hit is not None:
            return hit
        if self._fit_font is None:
            self._fit_font = tkfont.Font(font=theme.F["base"])
        f = self._fit_font
        if f.measure(text) <= px:
            out = text
        else:
            lo, hi = 0, len(text)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if f.measure(text[:mid] + "…") <= px:
                    lo = mid
                else:
                    hi = mid - 1
            out = text[:lo] + "…"
        if len(self._fit_cache) > 2000:
            self._fit_cache.clear()
        self._fit_cache[key] = out
        return out

    def _total_w(self) -> int:
        """整表宽度：列多时比窗口宽，滚动区按这个算。"""
        return sum(self._col_w(c) for c in self.all_cols)

    @property
    def all_cols(self) -> tuple[str, ...]:
        """表头和行实际画哪些列、按什么顺序（勾选列永远在最左）。"""
        return ("#0",) + tuple(self._shown)

    def _build_head(self) -> None:
        """重画表头。列顺序或显隐变了就整块重建，别一处一处对。"""
        C = theme.C
        for child in self.head_inner.winfo_children():
            child.destroy()
        self._head.clear()
        for col in self.all_cols:
            self.head_inner.columnconfigure(self.all_cols.index(col), weight=0, minsize=1)
        for i, col in enumerate(self.all_cols):
            w = self._col_w(col)
            self.head_inner.columnconfigure(i, weight=0, minsize=w)
            # 表头也套同样的固定框：行和表头的列宽必须来自同一套数字，
            # 否则一旦文字撑宽某一格，表头和内容就会一路错位
            box = tk.Frame(self.head_inner, bg=C["head"], width=w, height=HEAD_H)
            box.grid(row=0, column=i, sticky="nsew")
            box.grid_propagate(False)
            lbl = tk.Label(box, text=trc(HEAD_TEXT.get(col, col)), bg=C["head"],
                           fg=C["text2"], font=(theme.F["small"][0], 9),
                           anchor="w" if col in ("content", "uname", "hits", "vtitle") else "center",
                           cursor="hand2")
            if col in ("content", "uname", "hits", "vtitle"):
                lbl.place(x=6, y=0, width=max(1, w - 12), relheight=1)
            else:
                lbl.place(x=0, y=0, width=w, relheight=1)
            # 单击排序、按住拖拽换位置：按下先记账，松手时看有没有拖过
            lbl.bind("<ButtonPress-1>", lambda e, c=col: self._head_press(c, e))
            lbl.bind("<B1-Motion>", self._head_drag)
            lbl.bind("<ButtonRelease-1>", lambda e, c=col: self._head_release(c, e))
            self._head[col] = lbl

    def _build(self) -> None:
        C = theme.C
        self.head = tk.Frame(self, bg=C["head"], height=HEAD_H)
        self.head.pack(fill="x")
        self.head.pack_propagate(False)
        # 表头单独一层：横向滚动时整块 translate，跟内容一起走
        self.head_inner = tk.Frame(self.head, bg=C["head"], height=HEAD_H)
        self.head_inner.place(x=0, y=0, width=1, height=HEAD_H)
        self._build_head()
        tk.Frame(self, bg=C["line"], height=1).pack(fill="x")

        self.wrap = tk.Frame(self, bg=C["card"])
        self.wrap.pack(fill="both", expand=True)
        self.vsb = ttk.Scrollbar(self.wrap, orient="vertical", style="Thin.Vertical.TScrollbar")
        self.canvas = tk.Canvas(self.wrap, bg=C["card"], bd=0, highlightthickness=0,
                                yscrollcommand=self._on_yscroll, yscrollincrement=ROW_H,
                                xscrollcommand=self._on_xscroll, xscrollincrement=24)
        self.vsb.configure(command=self.canvas.yview)
        self.vsb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        # 底部横向滚动条：按住滑块就能左右拖
        st = ttk.Style(self)
        try:
            # 自定义样式要先把横向滚动条的布局抄过来，不然 ttk 找不到布局
            st.layout("BcgH.TScrollbar", st.layout("Horizontal.TScrollbar"))
        except tk.TclError:
            pass
        st.configure("BcgH.TScrollbar", background=C["bar"], troughcolor=C["canvas"],
                     bordercolor=C["canvas"], arrowcolor=C["text2"],
                     lightcolor=C["bar"], darkcolor=C["bar"],
                     relief="flat", arrowsize=12, width=14)
        st.map("BcgH.TScrollbar",
               background=[("active", C["scroll_hover"]), ("pressed", C["scroll_press"])])
        self.hsb = ttk.Scrollbar(self, orient="horizontal", style="BcgH.TScrollbar")
        self.hsb.configure(command=self.canvas.xview)
        self.hsb.pack(side="bottom", fill="x", before=self.wrap)
        self.inner = tk.Frame(self.canvas, bg=C["card"])
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda _e: self._sync_scrollregion())
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        # 结果表所在页签切回来时会重新 Map，这时候要把视口里的行补上
        self.canvas.bind("<Map>", lambda _e: self._ensure_window())
        for w in (self.canvas, self.inner, self.vsb, self.hsb):
            w.bind("<MouseWheel>", self._on_wheel)

        self.empty = tk.Label(self.inner, text=tr("还没有结果：勾选稿件后点「扫描选中稿件」"),
                              bg=C["card"], fg=C["text3"], font=theme.F["base"])

    # ------------------------------------------------------------------ 滚动
    def _sync_scrollregion(self) -> None:
        """按行数直接算滚动区：别用 bbox('all')，几千个子控件时它很贵，会卡住滚动。"""
        h = max(len(self._order) * ROW_H, 1)
        try:
            view_w = max(self.canvas.winfo_width(), 1)
        except Exception:
            view_w = 1
        # 整表比视口宽就按整表宽算滚动区；否则铺满视口，不留白边
        w = max(self._total_w(), view_w)
        # 滚动时行数/宽度没变就别重复设：每次设 scrollregion / 窗口高度，
        # Tk 都要把画布窗口里的几十个子控件重算一遍布局，滚动会一顿一顿的
        sig = (w, h)
        if getattr(self, "_scroll_sig", None) == sig:
            return
        self._scroll_sig = sig
        self.canvas.configure(scrollregion=(0, 0, w, h))
        # inner 的高度必须显式给：行改成 place 定位后它自己撑不开，
        # 不给高度的话画布窗口只有 0 高，滚出去的行会被直接裁掉
        try:
            self.canvas.itemconfigure(self._win, width=w, height=h)
        except Exception:
            pass
        # 表头宽度跟着整表走，横向偏移跟着画布
        try:
            self.head_inner.place_configure(width=w, height=HEAD_H,
                                            x=-self.canvas.canvasx(0))
        except Exception:
            pass
        self._sync_hscroll_visibility()

    def _sync_hscroll_visibility(self) -> None:
        """只有真的要横向拖（有行、且整表比视口宽）时才把底部滑块放出来。"""
        need = bool(self._rows) and self._total_w() > max(self.canvas.winfo_width(), 1)
        shown = bool(getattr(self, "_hsb_shown", False))
        if need and not shown:
            self.hsb.pack(side="bottom", fill="x", before=self.wrap)
            self._hsb_shown = True
        elif not need and shown:
            self.hsb.pack_forget()
            self._hsb_shown = False

    def _on_xscroll(self, first: str, last: str) -> None:
        """画布横向一动：同步底部滑块，并把表头一起平移，别让表头和内容错位。"""
        try:
            self.hsb.set(first, last)
        except Exception:
            pass
        try:
            self.head_inner.place_configure(x=-self.canvas.canvasx(0))
        except Exception:
            pass

    def _on_canvas_configure(self, event: tk.Event) -> None:
        self.canvas.itemconfigure(self._win, width=max(event.width, self._total_w()))
        self._sync_scrollregion()
        self._ensure_window()

    def _on_yscroll(self, first: str, last: str) -> None:
        """滚动条一动就补画新露出来的行。"""
        self.vsb.set(first, last)
        self._ensure_window()

    # ------------------------------------------------------- 视口内按需渲染
    def _mark_dirty(self) -> None:
        """结构变了（增删行）先记账，等这一帧空闲再一次算布局，别每行都算。"""
        if self._dirty:
            return
        self._dirty = True
        try:
            self.after_idle(self._flush)
        except Exception:
            self._dirty = False

    def _flush(self) -> None:
        self._dirty = False
        try:
            self._sync_scrollregion()
            self._ensure_window()
        except Exception:
            pass

    def _index_of(self, iid: str) -> int:
        if self._pos is None:
            self._pos = {k: i for i, k in enumerate(self._order)}
        return self._pos.get(iid, -1)

    def _invalidate(self) -> None:
        self._pos = None

    def _visible(self) -> tuple[int, int]:
        """当前视口覆盖的行号区间 [lo, hi)，外加 OVERSCAN。"""
        n = len(self._order)
        if n <= 0:
            return 0, 0
        try:
            h = max(self.canvas.winfo_height(), 1)
            top = max(self.canvas.canvasy(0), 0.0)
        except Exception:
            return 0, min(n, 40)
        first = int(top // ROW_H)
        last = int((top + h) // ROW_H) + 2
        lo = max(0, first - OVERSCAN)
        hi = min(n, max(last, first + 1) + OVERSCAN)
        return lo, hi

    def _ensure_window(self) -> None:
        """只保证视口内的行有控件；远处的拆掉，避免几千个 Frame 拖慢滚动。"""
        if self._in_ensure:
            return
        self._in_ensure = True
        try:
            lo, hi = self._visible()
            if hi > lo:
                # 离得远的（超过三倍 overscan）拆掉，中间地带留着，来回滚不闪
                far_lo = max(0, lo - 3 * OVERSCAN)
                far_hi = hi + 3 * OVERSCAN
                for iid in list(self._live):
                    idx = self._index_of(iid)
                    if idx < far_lo or idx >= far_hi or iid not in self._rows:
                        self._drop(iid)
                for i in range(lo, hi):
                    iid = self._order[i]
                    if iid not in self._live:
                        self._render(iid)
        finally:
            self._in_ensure = False

    def _drop(self, iid: str) -> None:
        data = self._rows.get(iid)
        self._live.discard(iid)
        if not data:
            return
        fr = data.get("frame")
        data["frame"] = None
        data["cells"] = {}
        data["_paint"] = None
        data.pop("photos", None)
        if fr is not None:
            try:
                fr.place_forget()       # 只是挪出视口，骨架留着下一条行接着用
            except Exception:
                pass
            if len(self._pool) < 90:
                self._pool.append(fr)
            else:
                try:
                    fr.destroy()
                except Exception:
                    pass

    # ------------------------------------------------------------------ 基础 API
    def insert(self, parent: str, index: Any, text: str = "", image: Any = "",
               values: tuple | list = (), tags: tuple | list = (), row: Any = None) -> str:
        self._seq += 1
        iid = f"r{self._seq}"
        data = {"text": text or "☐", "values": list(values), "tags": tuple(tags),
                "row": row, "frame": None, "cells": {}}
        self._rows[iid] = data
        self._order.append(iid)
        if self._pos is not None:
            self._pos[iid] = len(self._order) - 1
        if self._vacant:
            self.empty.pack_forget()
            self._vacant = False
        # 行控件不在这里建：等这一帧空闲时只补画视口里的那几十行
        self._mark_dirty()
        return iid

    def item(self, iid: str, option: str | None = None, **kw: Any) -> Any:
        data = self._rows.get(iid)
        if data is None:
            return None if option else ""
        if option and not kw:
            if option == "text":
                return data["text"]
            if option == "values":
                return tuple(data["values"])
            if option == "tags":
                return data["tags"]
            return ""
        if "text" in kw:
            data["text"] = kw["text"]
            self._fill_check(iid)
        if "values" in kw:
            data["values"] = list(kw["values"])
            for col in self._shown:
                cell = data["cells"].get(col)
                if cell is not None and col != "content":
                    idx = self.data_cols.index(col)
                    cell.configure(text=kw["values"][idx] if idx < len(kw["values"]) else "")
        if "tags" in kw:
            data["tags"] = tuple(kw["tags"])
            self._restyle(iid)
        return ""

    def get_children(self, parent: str = "") -> tuple[str, ...]:
        return tuple(self._order)

    def delete(self, *iids: str) -> None:
        dropped = {iid for iid in iids if iid in self._rows}
        if not dropped:
            return
        for iid in dropped:
            data = self._rows.pop(iid, None)
            fr = data.get("frame") if data else None
            if fr is not None:
                try:
                    fr.destroy()
                except Exception:
                    pass
            self._live.discard(iid)
            if self._sel == iid:
                self._sel = None
        # 一次过滤完，别在循环里 list.remove：整表清空时那是 O(n²)
        self._order = [iid for iid in self._order if iid not in dropped]
        self._invalidate()          # 行号整体前移，缓存作废
        self._mark_dirty()
        if not self._order:
            self.empty.pack(pady=40)
            self._vacant = True

    def exists(self, iid: str) -> bool:
        return iid in self._rows

    def heading(self, col: str, text: str | None = None, command: Callable[[], None] | None = None) -> None:
        if command is not None:
            self._cmd[col] = command
        if text is not None and col in self._head:
            self._head[col].configure(text=trc(text))

    def row_of(self, iid: str) -> Any:
        """这一行背后挂的数据（翻译完成后按它重算显示值）。"""
        data = self._rows.get(iid)
        return data.get("row") if data else None

    def column(self, col: str, width: int | None = None, **kw: Any) -> None:
        if width:
            self._widths[col] = int(width)
            self._relayout_columns()

    def tag_configure(self, tag: str, **kw: Any) -> None:
        self._tags[tag] = {k: v for k, v in kw.items()}
        for iid, data in self._rows.items():
            if tag in data["tags"]:
                data.pop("_paint", None)
                self._restyle(iid)

    def bind(self, seq: str, func: Callable[[tk.Event], Any], add: str = "") -> str:  # type: ignore[override]
        self._bindings[seq] = func
        return super().bind(seq, func, add)

    def selection(self) -> tuple[str, ...]:
        return (self._sel,) if self._sel else ()

    def selection_set(self, iid: str) -> None:
        self._select(iid, notify=False)

    def current(self) -> str:
        return self._sel or ""

    def move_sel(self, step: int) -> str:
        """键盘 ↑/↓：移动选中行并保证它在可视区里。"""
        if not self._order:
            return ""
        if self._sel in self._order:
            i = self._order.index(self._sel)
        else:
            i = -1 if step > 0 else len(self._order)
        i = max(0, min(len(self._order) - 1, i + step))
        iid = self._order[i]
        self._select(iid, notify=True)
        self.see(iid)
        return iid

    def see(self, iid: str) -> None:
        """把某行滚进可视区（按行号算，不做全量测量）。"""
        if iid not in self._order or not self._order:
            return
        idx = self._index_of(iid)
        if idx < 0:
            return
        total = len(self._order)
        height = max(self.canvas.winfo_height(), 1)
        view_frac = min(1.0, height / (total * ROW_H))
        top = self.canvas.yview()[0]
        pos = idx / total
        if pos < top:
            self.canvas.yview_moveto(pos)
        elif pos + 1.0 / total > top + view_frac:
            self.canvas.yview_moveto(max(0.0, min(1.0, pos + 1.0 / total - view_frac)))
        self._ensure_window()

    def toggle(self, iid: str | None = None) -> None:
        iid = iid or self._sel
        if iid:
            self._toggle(iid)

    def yview(self, *args: Any) -> Any:
        return self.canvas.yview(*args)

    # ------------------------------------------------------------------ 绘制
    def _bg_of(self, tags: tuple) -> str:
        for tag in tags:
            cfg = self._tags.get(tag) or {}
            bg = cfg.get("background")
            if bg:
                return bg
        return theme.C["card"]

    def _fg_of(self, tags: tuple) -> str:
        for tag in tags:
            cfg = self._tags.get(tag) or {}
            fg = cfg.get("foreground")
            if fg:
                return fg
        return theme.C["text"]

    def _make_frame(self) -> tk.Frame:
        """建一行控件的骨架：列宽、勾选格、各列 Label、底部分隔线。

        骨架只建一次，之后滚动时复用（只改文字/颜色），
        所以滚一屏不用再把几十个 Label 拆了重建。
        """
        C = theme.C
        fr = tk.Frame(self.inner, bg=C["card"], height=ROW_H)
        fr.grid_propagate(False)      # 行内是 grid 布局，必须禁掉 grid 传播，行高才真的是 ROW_H
        fr.rowconfigure(0, weight=1)  # 让内容格撑满整行高度，表情才能垂直居中而不是顶在上边
        cells: dict[str, Any] = {}
        for i, col in enumerate(self.all_cols):
            w = CONTENT_W if col == "content" else (
                self._widths["#0"] if col == "#0" else self._widths.get(col, 90))
            fr.columnconfigure(i, weight=0, minsize=w)
            if col == "#0":
                box = tk.Frame(fr, bg=C["card"], width=w, height=ROW_H)
                box.grid(row=0, column=i, sticky="nsew")
                box.grid_propagate(False)
                lbl = tk.Label(box, bg=C["card"], fg=C["text3"],
                               font=(theme.F["base"][0], 12), cursor="hand2")
                lbl.place(x=0, y=0, width=w, relheight=1)
                lbl._col = col  # type: ignore[attr-defined]
                cells["#0"] = lbl
                self._bind_widget(lbl)
                continue
            # 每格都套一层固定尺寸的框：文字再长也撑不开列宽，
            # 列宽只认 COL_W，这样表头和行严格对齐，横向滚动才可预测
            box = tk.Frame(fr, bg=C["card"], width=w, height=ROW_H)
            box.grid(row=0, column=i, sticky="nsew")
            box.grid_propagate(False)
            if col == "content":
                cell = tk.Frame(box, bg=C["card"])
                cell.place(x=6, y=0, width=max(1, w - 12), relheight=1)
                cell._col = col  # type: ignore[attr-defined]
                cell._txt = None  # type: ignore[attr-defined]
                self._bind_widget(cell)
                fr._content = cell  # type: ignore[attr-defined]
            else:
                lbl = tk.Label(box, bg=C["card"], fg=C["text"], font=theme.F["base"],
                               anchor="center" if col not in ("hits", "uname", "vtitle") else "w",
                               justify="left")
                lbl.place(x=4, y=0, width=max(1, w - 8), relheight=1)
                lbl._col = col  # type: ignore[attr-defined]
                cells[col] = lbl
                self._bind_widget(lbl)
        fr._cells = cells  # type: ignore[attr-defined]
        fr._sep = tk.Frame(fr, bg=C["line_soft"], height=1)  # type: ignore[attr-defined]
        fr._sep.place(relx=0, rely=1.0, relwidth=1.0, y=-1)
        self._bind_widget(fr)
        return fr

    def _apply(self, iid: str) -> None:
        """把某一行的数据写进它现在占用的那套控件里。"""
        data = self._rows[iid]
        fr = data.get("frame")
        if fr is None:
            return
        cells = fr._cells  # type: ignore[attr-defined]
        cells["#0"].configure(text=data["text"])
        for col, w in cells.items():
            if col == "#0":
                continue
            try:
                idx = self.data_cols.index(col)
            except ValueError:
                continue
            txt = data["values"][idx] if idx < len(data["values"]) else ""
            if col == "vtitle":
                # 稿件标题按列宽截断，别让长标题糊出格子
                txt = self._fit(str(txt), max(1, self._col_w(col) - 10))
            w.configure(text=txt)
        bg = theme.C["brand_soft"] if iid == self._sel else self._bg_of(data["tags"])
        fg = self._fg_of(data["tags"])
        cell = getattr(fr, "_content", None)
        if cell is not None:
            self._fill_content(iid, cell, bg, fg)
        data["_paint"] = None
        self._restyle(iid)

    def _render(self, iid: str) -> None:
        data = self._rows[iid]
        fr = self._pool.pop() if self._pool else self._make_frame()
        data["frame"] = fr
        data["cells"] = fr._cells  # type: ignore[attr-defined]
        fr._iid = iid  # type: ignore[attr-defined]
        for w in fr._cells.values():  # type: ignore[attr-defined]
            w._iid = iid  # type: ignore[attr-defined]
        cell = getattr(fr, "_content", None)
        if cell is not None:
            cell._iid = iid  # type: ignore[attr-defined]
        # 行高固定，直接按行号放到画布坐标上，不用 pack 排队
        fr.place(x=0, y=max(self._index_of(iid), 0) * ROW_H, relwidth=1, height=ROW_H)
        self._live.add(iid)
        self._apply(iid)

    def _fill_content(self, iid: str, cell: tk.Frame, bg: str, fg: str) -> None:
        C = theme.C
        data = self._rows[iid]
        row = data.get("row")
        photo_box = data.setdefault("photos", [])
        photo_box.clear()
        kids = cell.winfo_children()
        has_emote = bool(getattr(row, "emots", None))
        if row is None or not has_emote:
            # 纯文字：复用上一次留下的那个 Label，只改文字，别重建控件
            txt = (data["values"][4] if len(data["values"]) > 4 else "") if row is None \
                else row.display_text
            lbl = getattr(cell, "_txt", None)
            if lbl is not None and len(kids) == 1 and kids[0] is lbl:
                lbl.configure(text=txt, bg=bg, fg=fg)
                lbl._iid = iid  # type: ignore[attr-defined]
                return
            for w in kids:
                w.destroy()
            lbl = tk.Label(cell, text=txt, bg=bg, fg=fg, font=theme.F["base"], anchor="w")
            lbl.pack(side="left")
            lbl._col = "content"  # type: ignore[attr-defined]
            lbl._iid = iid  # type: ignore[attr-defined]
            self._bind_widget(lbl)
            cell._txt = lbl  # type: ignore[attr-defined]
            return
        # 带表情：分段拼图，控件数量不固定，只能重建
        for w in kids:
            w.destroy()
        cell._txt = None  # type: ignore[attr-defined]
        tag = getattr(row, "tag_text", "")
        if tag:
            lbl = tk.Label(cell, text=tag, bg=bg, fg=C["warn"],
                           font=theme.F["base"], anchor="w")
            lbl.pack(side="left")
            lbl._col = "content"  # type: ignore[attr-defined]
            lbl._iid = iid  # type: ignore[attr-defined]
            self._bind_widget(lbl)
        for seg in media.segments(row.display_raw, row.emots):
            if seg["kind"] == "text":
                lbl = tk.Label(cell, text=seg["value"], bg=bg, fg=fg,
                               font=theme.F["base"], anchor="w")
                lbl.pack(side="left")
                lbl._col = "content"  # type: ignore[attr-defined]
                lbl._iid = iid  # type: ignore[attr-defined]
                self._bind_widget(lbl)
            else:
                photo = self._emote_photo(seg["url"], bg)
                if photo is None:
                    lbl = tk.Label(cell, text=seg["value"], bg=bg, fg=C["blue"],
                                   font=theme.F["base"], anchor="w")
                    lbl.pack(side="left")
                    lbl._col = "content"  # type: ignore[attr-defined]
                    lbl._iid = iid  # type: ignore[attr-defined]
                    self._bind_widget(lbl)
                else:
                    pic = tk.Label(cell, image=photo, bg=bg, bd=0)
                    pic.image = photo  # type: ignore[attr-defined]
                    pic.pack(side="left", padx=1)
                    pic._col = "content"  # type: ignore[attr-defined]
                    pic._iid = iid  # type: ignore[attr-defined]
                    photo_box.append(photo)
                    self._bind_widget(pic)

    def _emote_photo(self, url: str, bg: str) -> Any:
        key = media.normalize_url(url)
        if key in self._photo_cache:
            return self._photo_cache[key]
        photo = None
        try:
            path = media.cache_path(key)
            if path is not None and path.exists():
                im = _Image.open(path).convert("RGBA")
                k = EMOTE_H / max(1, im.height)
                im = im.resize((max(1, int(im.width * k)), EMOTE_H), _Image.LANCZOS)
                photo = ImageTk.PhotoImage(im, master=self)
        except Exception:
            photo = None
        self._photo_cache[key] = photo
        return photo

    def _fill_check(self, iid: str) -> None:
        data = self._rows.get(iid)
        if not data:
            return
        lbl = data["cells"].get("#0")
        if lbl is not None:
            lbl.configure(text=data["text"],
                          fg=theme.C["ok"] if data["text"] == "☑" else theme.C["text3"])

    def _restyle(self, iid: str) -> None:
        data = self._rows.get(iid)
        if not data:
            return
        bg = self._bg_of(data["tags"])
        fg = self._fg_of(data["tags"])
        fr = data.get("frame")
        if fr is None:
            return
        if iid == self._sel:
            bg = theme.C["brand_soft"]
        if data.get("_paint") == (bg, fg):
            return                       # 颜色没变就别重复 configure，批量删除时省一半开销
        data["_paint"] = (bg, fg)
        fr.configure(bg=bg)
        for col, w in data["cells"].items():
            if w is None:
                for child in fr.winfo_children():
                    if getattr(child, "_col", None) == "content":
                        child.configure(bg=bg)
                        for sub in child.winfo_children():
                            sub.configure(bg=bg)
                continue
            w.configure(bg=bg)
            if col != "#0":
                w.configure(fg=fg)

    def _relayout_columns(self) -> None:
        for i, col in enumerate(self.all_cols):
            self.head_inner.columnconfigure(i, minsize=self._col_w(col))
        self._scroll_sig = None          # 列宽变了，滚动区要重算
        self._sync_scrollregion()

    # ------------------------------------------------------------------ 列设置
    def column_order(self) -> list[str]:
        """当前显示顺序（不含勾选列），存配置用。"""
        return list(self._shown)

    def set_columns(self, order: list[str] | None = None,
                    hidden: list[str] | None = None) -> None:
        """按外部给的顺序/显隐重排列：已经显示的列永远保留，不认识的键忽略。"""
        base = resolve_columns(self.data_cols, order, hidden)
        if base == self._shown:
            return
        self._shown = base
        self._rebuild_columns()

    def show_column(self, col: str, on: bool) -> None:
        """单列开关：关掉就从表里拿掉，打开就补回去（位置按原顺序）。"""
        if on and col not in self._shown:
            idx = self.data_cols.index(col) if col in self.data_cols else len(self._shown)
            pos = sum(1 for c in self._shown if self.data_cols.index(c) < idx)
            self._shown.insert(min(pos, len(self._shown)), col)
        elif not on and col in self._shown:
            if len(self._shown) <= 1:
                return                    # 最后一列不许关，否则整表看不见内容
            self._shown.remove(col)
        else:
            return
        self._rebuild_columns()

    def move_column(self, col: str, delta: int) -> None:
        """手动调位置：往前/往后挪一格。"""
        if col not in self._shown:
            return
        i = self._shown.index(col)
        j = max(0, min(len(self._shown) - 1, i + delta))
        if i == j:
            return
        self._shown.insert(j, self._shown.pop(i))
        self._rebuild_columns()

    def _move_column_to(self, col: str, target: str) -> None:
        if col not in self._shown or target not in self._shown or col == target:
            return
        self._shown.remove(col)
        self._shown.insert(self._shown.index(target), col)
        self._rebuild_columns()

    def _rebuild_columns(self) -> None:
        """列变了：表头重画、行骨架全丢（列数都可能变了，骨架不能复用）。"""
        for iid in list(self._live):
            self._drop(iid)
        for fr in self._pool:
            try:
                fr.destroy()
            except Exception:
                pass
        self._pool.clear()
        self._build_head()
        self._relayout_columns()
        self._ensure_window()
        cb = self.on_columns_changed
        if cb is not None:
            try:
                cb(self.column_order())
            except Exception:
                pass

    # ------------------------------------------------------------------ 交互
    def _make_tag(self) -> str:
        """所有行内控件共用一个 bind 标签：3 个事件只绑一次，不用每格绑 3 遍。"""
        CommentList._tag_seq = getattr(CommentList, "_tag_seq", 0) + 1
        tag = f"CommentList{CommentList._tag_seq}"
        try:
            self.bind_class(tag, "<Button-1>", self._on_click)
            self.bind_class(tag, "<Double-1>", self._on_double)
            self.bind_class(tag, "<MouseWheel>", self._on_wheel)
        except Exception:
            pass
        return tag

    def _bind_widget(self, widget: tk.Misc, iid: str = "") -> None:
        try:
            widget.bindtags((self._tag,) + tuple(widget.bindtags()))
        except Exception:
            widget.bind("<Button-1>", self._on_click)
            widget.bind("<Double-1>", self._on_double)
            widget.bind("<MouseWheel>", self._on_wheel)

    def _iid_of(self, widget: tk.Misc) -> str:
        w = widget
        while w is not None and not hasattr(w, "_iid"):
            w = getattr(w, "master", None)
        return getattr(w, "_iid", "") if w is not None else ""

    def _col_of(self, widget: tk.Misc) -> str:
        w = widget
        while w is not None and not hasattr(w, "_col"):
            w = getattr(w, "master", None)
        return getattr(w, "_col", "") if w is not None else ""

    def _on_click(self, event: tk.Event) -> None:
        iid = self._iid_of(event.widget)
        if not iid:
            return
        try:                      # 点一下就把键盘焦点收过来，w/s/空格 才能接着用
            self.canvas.focus_set()
        except Exception:
            pass
        if self._col_of(event.widget) == "#0":
            self._toggle(iid)
            return
        if event.state & 0x0004:
            # 按住 Ctrl 点行 = 像文件管理器一样只切这一条的勾，不动别的
            self._select(iid, notify=True)
            self._toggle(iid)
            return
        self._select(iid, notify=True)

    def _on_double(self, event: tk.Event) -> None:
        iid = self._iid_of(event.widget)
        if iid:
            self._toggle(iid)

    def _toggle(self, iid: str) -> None:
        data = self._rows.get(iid)
        if not data:
            return
        data["text"] = "☐" if data["text"] == "☑" else "☑"
        self._fill_check(iid)

    def _select(self, iid: str, notify: bool) -> None:
        old = self._sel
        self._sel = iid
        if old and old in self._rows:
            self._restyle(old)
        self._restyle(iid)
        if notify:
            self.event_generate("<<TreeviewSelect>>")

    def _head_click(self, col: str) -> None:
        cmd = self._cmd.get(col)
        if cmd:
            cmd()

    def _head_press(self, col: str, event: tk.Event) -> None:
        """按下表头只记账：拖了就是调位置，没拖才算点排序。"""
        if col == "#0":
            return
        self._drag = (col, event.x_root)

    def _head_drag(self, event: tk.Event) -> None:
        if self._drag is None:
            return
        try:
            self.configure(cursor="fleur")
        except Exception:
            pass

    def _col_at_x(self, x_root: int) -> str:
        """鼠标横坐标落在哪一列上（表头坐标从勾选列开始算）。"""
        try:
            x = x_root - self.head_inner.winfo_rootx()
        except Exception:
            return ""
        acc = 0
        for col in self.all_cols:
            acc += self._col_w(col)
            if x < acc:
                return col
        return self.all_cols[-1] if self.all_cols else ""

    def _head_release(self, col: str, event: tk.Event) -> None:
        drag, self._drag = self._drag, None
        try:
            self.configure(cursor="")
        except Exception:
            pass
        if drag is None:
            return
        moved = abs(event.x_root - drag[1])
        if moved < 16:
            self._head_click(col)          # 只是点了一下 → 排序
            return
        target = self._col_at_x(event.x_root)
        if target and target != "#0":
            self._move_column_to(col, target)

    def _on_wheel(self, event: tk.Event) -> None:
        try:
            raw = int(-event.delta / 120)
            if raw == 0:                     # 高精度滚轮/触控板常给出 <120 的 delta
                raw = -1 if event.delta > 0 else 1
            # 按住 Shift 滚轮 = 横向滚（触控板横向拖动也走这里）
            if getattr(event, "state", 0) & 0x0001:
                self.canvas.xview_scroll(raw * 3, "units")
            else:
                self.canvas.yview_scroll(raw * 3, "units")
        except Exception:
            pass
        self._ensure_window()

    def identify_row(self, y: int) -> str:
        """行高固定，直接除一下就知道点在哪一行，不用遍历控件。"""
        try:
            top = self.canvas.winfo_rooty() - self.winfo_rooty()
            y0 = self.canvas.canvasy(y - top)
        except Exception:
            return ""
        idx = int(y0 // ROW_H)
        if 0 <= idx < len(self._order):
            return self._order[idx]
        return ""

    def identify_column(self, x: int) -> str:
        return "#0" if x < self._widths.get("#0", 96) else "#1"

    def refresh_emotes(self) -> None:
        """表情图下到本地后，重画有表情的那几行。

        原来是无条件全表重建，删除/扫描时只要有一张表情落地就整表重绘一次，
        表一长就卡成幻灯片；现在只碰真有表情的行，并且分批做。
        """
        self._photo_cache.clear()
        queue = getattr(self, "_emote_queue", [])
        for iid in self._order:
            data = self._rows.get(iid)
            if not data or data.get("row") is None:
                continue
            if not getattr(data["row"], "emots", None):
                continue
            if iid not in queue:
                queue.append(iid)
        self._emote_queue = queue
        self._drain_emote_queue()

    def _drain_emote_queue(self, budget: int = 12) -> None:
        """一次最多重画 12 行，剩下的排到下一帧，别让主线程一口气干完。"""
        queue = getattr(self, "_emote_queue", [])
        while queue and budget > 0:
            iid = queue.pop(0)
            data = self._rows.get(iid)
            if not data or data.get("frame") is None:
                continue
            fr = data["frame"]
            bg = theme.C["brand_soft"] if iid == self._sel else self._bg_of(data["tags"])
            fg = self._fg_of(data["tags"])
            for child in fr.winfo_children():
                if getattr(child, "_col", None) == "content":
                    for sub in child.winfo_children():
                        sub.destroy()
                    self._fill_content(iid, child, bg, fg)
            budget -= 1
        if queue:
            self.after(16, self._drain_emote_queue)
