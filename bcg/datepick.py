"""日期选择弹层：点日期框弹出日历，年月下拉 + 点日期，不用手敲。

只依赖 tkinter + calendar，不引第三方库（打包体积不变）。
"""
from __future__ import annotations

import calendar
import time
import tkinter as tk
from tkinter import ttk
from typing import Any

from . import theme
from .i18n import tr

WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")
YEARS = [str(y) for y in range(2018, 2036)]


def parse_ymd(text: Any) -> tuple[int, int, int] | None:
    """'2026-11-01' -> (2026, 11, 1)；不是这个格式就返回 None。"""
    try:
        t = time.strptime(str(text or "").strip(), "%Y-%m-%d")
    except ValueError:
        return None
    return t.tm_year, t.tm_mon, t.tm_mday


class CalendarPopup(tk.Toplevel):
    """一个下拉式日历。选中日期写回 var，然后自己关掉。"""

    def __init__(self, master: tk.Misc, var: tk.StringVar) -> None:
        super().__init__(master)
        self.var = var
        self.withdraw()
        self.overrideredirect(True)
        self.configure(bg=theme.C["line"])

        today = time.localtime()
        got = parse_ymd(var.get())
        self.year, self.month = (got[0], got[1]) if got else (today.tm_year, today.tm_mon)
        self.picked = got[2] if got else 0

        C = theme.C
        body = tk.Frame(self, bg=C["card"])
        body.pack(fill="both", expand=True, padx=1, pady=1)

        head = tk.Frame(body, bg=C["card"])
        head.pack(fill="x", padx=8, pady=(8, 4))

        self._btn(head, "‹", self._prev_month).pack(side="left")
        self.var_year = tk.StringVar(value=str(self.year))
        cb_y = ttk.Combobox(head, textvariable=self.var_year, values=YEARS,
                            width=6, state="readonly")
        cb_y.pack(side="left", padx=(6, 2))
        cb_y.bind("<<ComboboxSelected>>", self._on_year)
        self.var_month = tk.StringVar(value=f"{self.month} 月")
        cb_m = ttk.Combobox(head, textvariable=self.var_month,
                            values=[f"{m} 月" for m in range(1, 13)],
                            width=5, state="readonly")
        cb_m.pack(side="left", padx=(0, 6))
        cb_m.bind("<<ComboboxSelected>>", self._on_month)
        self._btn(head, "›", self._next_month).pack(side="left")

        self._btn(head, "×", self.destroy).pack(side="right")

        cal = tk.Frame(body, bg=C["card"])
        cal.pack(padx=8, pady=(0, 6))
        for i, w in enumerate(WEEKDAYS):
            fg = C["text3"]
            tk.Label(cal, text=w, width=3, bg=C["card"], fg=fg,
                     font=theme.F["small"]).grid(row=0, column=i, pady=(0, 2))
        self.grid_frame = tk.Frame(cal, bg=C["card"])
        self.grid_frame.grid(row=1, column=0, columnspan=7)

        foot = tk.Frame(body, bg=C["card"])
        foot.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(foot, text=tr("今天"), style="Tool.TButton",
                   command=self._pick_today).pack(side="left")
        ttk.Button(foot, text=tr("清空"), style="Tool.TButton",
                   command=self._clear).pack(side="left", padx=(6, 0))

        self.bind("<Escape>", lambda _e: self.destroy())
        self._render()

    # ---------------------------------------------------------- 小工具
    def _btn(self, master: tk.Misc, text: str, cmd) -> tk.Label:
        C = theme.C
        lb = tk.Label(master, text=text, bg=C["card"], fg=C["text2"],
                      font=(theme.F["base"][0], 11), cursor="hand2", width=2)
        lb.bind("<Button-1>", lambda _e: cmd())
        lb.bind("<Enter>", lambda _e: lb.configure(fg=C["brand"]))
        lb.bind("<Leave>", lambda _e: lb.configure(fg=C["text2"]))
        return lb

    def _prev_month(self) -> None:
        self.month -= 1
        if self.month < 1:
            self.month = 12
            self.year -= 1
        self._sync_head()
        self._render()

    def _next_month(self) -> None:
        self.month += 1
        if self.month > 12:
            self.month = 1
            self.year += 1
        self._sync_head()
        self._render()

    def _on_year(self, _e=None) -> None:
        try:
            self.year = int(self.var_year.get())
        except ValueError:
            return
        self._render()

    def _on_month(self, _e=None) -> None:
        txt = self.var_month.get().replace("月", "").strip()
        try:
            self.month = int(txt)
        except ValueError:
            return
        self._render()

    def _sync_head(self) -> None:
        self.var_year.set(str(self.year))
        self.var_month.set(f"{self.month} 月")

    # ---------------------------------------------------------- 画
    def _render(self) -> None:
        C = theme.C
        for w in self.grid_frame.winfo_children():
            w.destroy()
        first_wd, days = calendar.monthrange(self.year, self.month)
        # monthrange 里 0=周一
        row = col = 0
        col = first_wd
        today = time.localtime()
        for day in range(1, days + 1):
            is_today = (today.tm_year == self.year and today.tm_mon == self.month
                        and today.tm_mday == day)
            is_pick = (self.picked == day)
            fg = C["brand"] if (is_pick or is_today) else C["text"]
            bg = C["brand_soft"] if is_pick else C["card"]
            lb = tk.Label(self.grid_frame, text=str(day), width=3, height=1,
                          bg=bg, fg=fg, cursor="hand2",
                          font=(theme.F["base"][0], 10, "bold" if is_pick else "normal"))
            lb.grid(row=row, column=col, padx=1, pady=1)
            lb.bind("<Button-1>", lambda _e, d=day: self._pick(d))
            lb.bind("<Enter>", lambda _e, w=lb: w.configure(bg=C["btn_hover"]))
            lb.bind("<Leave>", lambda _e, w=lb, b=bg: w.configure(bg=b))
            col += 1
            if col > 6:
                col = 0
                row += 1

    # ---------------------------------------------------------- 选
    def _pick(self, day: int) -> None:
        self.var.set(f"{self.year:04d}-{self.month:02d}-{day:02d}")
        self.destroy()

    def _pick_today(self) -> None:
        t = time.localtime()
        self.var.set(time.strftime("%Y-%m-%d", t))
        self.destroy()

    def _clear(self) -> None:
        self.var.set("")
        self.destroy()

    # ---------------------------------------------------------- 摆
    def show_at(self, widget: tk.Misc) -> None:
        self.deiconify()
        # 先设 topmost 再定位：反过来的话 Windows 会重建句柄，把位置重置成 (0,0)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.update_idletasks()
        w = max(self.winfo_reqwidth(), self.winfo_width())
        h = max(self.winfo_reqheight(), self.winfo_height())
        x = widget.winfo_rootx()
        y = widget.winfo_rooty() + widget.winfo_height() + 6
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        x = max(0, min(x, sw - w - 8))
        if y + h > sh - 8:
            y = max(0, widget.winfo_rooty() - h - 2)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.update_idletasks()
        self.lift()
        try:
            self.grab_set()
            self.focus_force()
        except tk.TclError:
            pass


def attach_date_picker(entry: ttk.Entry, var: tk.StringVar) -> None:
    """点输入框就弹日历；输入框被 disable 时不弹。"""

    def on_click(_e=None):
        try:
            if str(entry.cget("state")) == "disabled":
                return None
        except Exception:
            pass
        CalendarPopup(entry, var).show_at(entry)
        return "break"

    entry.bind("<Button-1>", on_click)
