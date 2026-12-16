"""统计页：日 / 周 / 月的稿件数、新评论、新弹幕，各有多少人。

这张页只读库，不跑网络 —— 「立即扫描」按钮把活交给主界面（它管线程和登录态），
扫完再回调 refresh()。这样这张页在没登录、没网的时候也能正常显示历史数字。

周期口径：日=当天，周=自然周（周一到周日），月=自然月。默认日。
"""

from __future__ import annotations

import tkinter as tk
from datetime import date
from tkinter import ttk
from typing import Any, Callable

from . import report, theme
from .i18n import tr, trf


class ReportPage(tk.Frame):
    def __init__(self, parent: tk.Misc, db: Any, cfg: Any = None,
                 host: Any = None, on_scan: Callable[[], None] | None = None) -> None:
        C = theme.C
        super().__init__(parent, bg=C["canvas"])
        self.db = db
        self.cfg = cfg
        self.host = host
        self._on_scan = on_scan
        self._day = date.today()
        self._period = "day"

        self._build()
        self.refresh()

    # ---------------- 界面 ----------------

    def _build(self) -> None:
        C = theme.C
        bar = tk.Frame(self, bg=C["canvas"])
        bar.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(bar, text=tr("统计"), bg=C["canvas"], fg=C["text"],
                 font=theme.F["h2"]).pack(side="left")
        self.lbl_day = tk.Label(bar, text="", bg=C["canvas"], fg=C["text3"],
                                font=theme.F["base"])
        self.lbl_day.pack(side="left", padx=10)
        ttk.Button(bar, text=tr("刷新"), command=self.refresh).pack(side="right")
        ttk.Button(bar, text=tr("导出 Markdown"),
                   command=self._export).pack(side="right", padx=(0, 6))
        if self._on_scan is not None:
            ttk.Button(bar, text=tr("立即扫描"),
                       command=self._on_scan).pack(side="right", padx=(0, 6))

        # 周期切换：日 / 周 / 月，默认日
        self._period_show = {p: tr(report.PERIOD_LABEL[p]) for p in report.PERIODS}
        self.var_period = tk.StringVar(value=self._period_show["day"])
        period_box = ttk.Combobox(bar, textvariable=self.var_period,
                                  values=[self._period_show[p] for p in report.PERIODS],
                                  state="readonly", width=5)
        period_box.pack(side="right", padx=(0, 10))
        period_box.bind("<<ComboboxSelected>>", lambda _e: self._on_period())
        tk.Label(bar, text=tr("周期"), bg=C["canvas"], fg=C["text3"],
                 font=theme.F["small"]).pack(side="right", padx=(0, 4))

        # 翻历史：数字都从库里按 ctime 现算，翻到哪一段都一样准（不靠导出文件）
        nav = tk.Frame(self, bg=C["canvas"])
        nav.pack(fill="x", padx=14, pady=(0, 8))
        ttk.Button(nav, text=tr("‹ 上一期"),
                   command=lambda: self._shift(-1)).pack(side="left")
        ttk.Button(nav, text=tr("下一期 ›"),
                   command=lambda: self._shift(1)).pack(side="left", padx=6)
        ttk.Button(nav, text=tr("回到本期"),
                   command=self._jump_today).pack(side="left")
        self.lbl_hist = tk.Label(nav, text="", bg=C["canvas"], fg=theme.C["text3"],
                                 font=theme.F["small"])
        self.lbl_hist.pack(side="left", padx=10)

        jump = tk.Frame(nav, bg=C["canvas"])
        jump.pack(side="right")
        tk.Label(jump, text=tr("跳到"), bg=C["canvas"], fg=C["text3"],
                 font=theme.F["small"]).pack(side="left")
        self.var_jump = tk.StringVar()
        ent = ttk.Entry(jump, textvariable=self.var_jump, width=11)
        ent.pack(side="left", padx=(4, 4))
        ent.bind("<Return>", lambda _e: self._jump())
        ttk.Button(jump, text=tr("看"), command=self._jump).pack(side="left")

        # 五个数字：稿件 / 评论 / 评论人数 / 弹幕 / 弹幕人数
        cards = tk.Frame(self, bg=C["canvas"])
        cards.pack(fill="x", padx=14)
        self._nums: dict[str, tk.Label] = {}
        specs = (("videos", "有新内容的稿件"), ("comments", "新评论"),
                 ("comment_people", "评论人数"), ("danmaku", "新弹幕"),
                 ("danmaku_people", "弹幕人数"))
        for i, (key, caption) in enumerate(specs):
            box = tk.Frame(cards, bg=C["card"])
            box.pack(side="left", fill="both", expand=True,
                     padx=(0 if i == 0 else 8, 0))
            num = tk.Label(box, text="0", bg=C["card"], fg=C["text"],
                           font=(theme.F["h1"][0], theme.F["h1"][1], "bold"))
            num.pack(anchor="w", padx=12, pady=(10, 0))
            tk.Label(box, text=tr(caption), bg=C["card"], fg=C["text3"],
                     font=theme.F["small"]).pack(anchor="w", padx=12, pady=(0, 10))
            self._nums[key] = num

        tk.Label(self, text=tr("口径：按内容发布时间算（不是扫描时间）；周=自然周（周一到周日），"
                               "月=自然月；人数按 UID 去重，不含注销账号；评论和弹幕分开算。"),
                 bg=C["canvas"], fg=C["text3"], font=theme.F["small"],
                 anchor="w", justify="left", wraplength=980).pack(
            fill="x", padx=14, pady=(8, 4))

        cols = ("video", "comments", "cp", "danmaku", "dp")
        self.tv = ttk.Treeview(self, columns=cols, show="headings", height=12)
        for col, text, width, anchor in (
                ("video", "稿件", 420, "w"),
                ("comments", "评论", 90, "center"),
                ("cp", "评论人数", 90, "center"),
                ("danmaku", "弹幕", 90, "center"),
                ("dp", "弹幕人数", 90, "center")):
            self.tv.heading(col, text=tr(text))
            self.tv.column(col, width=width, anchor=anchor)
        self.tv.pack(fill="both", expand=True, padx=14, pady=(0, 6))

        self.lbl_last = tk.Label(self, text="", bg=C["canvas"], fg=C["text3"],
                                 font=theme.F["small"], anchor="w",
                                 justify="left", wraplength=980)
        self.lbl_last.pack(fill="x", padx=14, pady=(0, 10))

    # ---------------- 数据 ----------------

    def _period_key(self) -> str:
        shown = self.var_period.get()
        for key, text in self._period_show.items():
            if text == shown:
                return key
        return "day"

    def _on_period(self) -> None:
        was_current = self._is_current()
        self._period = self._period_key()
        # 本来停在「本期」的，切周期后还看本期；正翻历史就留在原来的锚点
        if was_current:
            self._day = date.today()
        self.refresh()

    # ---- 翻历史（全部从库里现算，不读导出文件） ----

    def _cur_bounds(self) -> tuple[int, int]:
        s, e, _a, _b = report.period_bounds(self._day, self._period)
        return s, e

    def _is_current(self) -> bool:
        today = date.today()
        s1, e1, _a1, _b1 = report.period_bounds(today, self._period)
        return self._cur_bounds() == (s1, e1)

    def _shift(self, n: int) -> None:
        self._day = report.shift(self._day, self._period, n)
        self.refresh()

    def _jump_today(self) -> None:
        self._day = date.today()
        self.var_jump.set("")
        self.refresh()

    def _jump(self) -> None:
        text = self.var_jump.get().strip()
        if not text:
            return
        try:
            self._day = date.fromisoformat(text)
        except ValueError:
            self.lbl_last.config(text=trf("日期格式不对：{d}（要 YYYY-MM-DD）", d=text))
            return
        self.refresh()

    def refresh(self) -> None:
        self._period = self._period_key()
        try:
            r = report.collect(self.db, self._day, self._period)
        except Exception as exc:                    # noqa: BLE001
            self.lbl_last.config(text=trf("读取统计失败：{e}", e=exc))
            return
        self.lbl_day.config(text=r["label"])
        self.lbl_hist.config(text="" if self._is_current() else tr("正在看历史"))
        for key, label in self._nums.items():
            label.config(text=str(r.get(key, 0)))

        self.tv.delete(*self.tv.get_children())
        for v in r["videos_hit"]:
            name = v["title"] or v["bvid"]
            self.tv.insert("", "end", values=(
                f"{name}（{v['bvid']}）", v["comments"],
                v["comment_people"], v["danmaku"], v["danmaku_people"]))
        if not r["videos_hit"]:
            self.tv.insert("", "end", values=(tr("这一段时间里没有新评论或新弹幕"),
                                              "", "", "", ""))
        self._refresh_last()

    def _refresh_last(self) -> None:
        from . import daily

        last = daily.last_run(self.db) or {}
        if not last:
            self.lbl_last.config(text=tr("自动扫描：还没跑过"))
            return
        verdict = tr("成功") if last.get("ok") else tr("失败")
        tail = f"：{last.get('error')}" if not last.get("ok") and last.get("error") else ""
        self.lbl_last.config(text=trf(
            "自动扫描：上次 {t}（{v}，评论 {c} 条 / 弹幕 {d} 条，用时 {s} 秒）{tail}",
            t=last.get("started", "?"), v=verdict,
            c=last.get("comments", 0), d=last.get("danmaku", 0),
            s=last.get("elapsed", 0), tail=tail))

    def _export(self) -> None:
        try:
            _jp, mp, _r = report.save(self.db, self._day, self._period)
        except Exception as exc:                    # noqa: BLE001
            self.lbl_last.config(text=trf("导出失败：{e}", e=exc))
            return
        self.lbl_last.config(text=trf("已导出：{p}（同时写了同名 json）", p=mp))