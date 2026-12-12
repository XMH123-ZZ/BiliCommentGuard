"""主题化对话框：顶替 tkinter.messagebox / simpledialog。

系统自带的那两个有两个毛病：
- 颜色跟系统走 —— 深色界面里弹出一个白底框，标题栏也是白的；
- 按钮文案是系统语言的 —— 英文界面里冒出「确定」。

这里按 bcg.theme 的调色板自己画一套，函数名、参数、返回值都跟
messagebox / simpledialog 保持一致，调用点一行都不用改。
拿不到主窗口（极少见）时退回系统自带的那套，保证不崩。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any

from . import theme
from .i18n import tr

# 按钮文案（中文原文，交给 tr 翻）
_OK = "确定"
_CANCEL = "取消"
_YES = "是"
_NO = "否"
_RETRY = "重试"

_KIND_COLOR = {"info": "blue", "warning": "warn", "error": "bad", "question": "blue"}
_KIND_GLYPH = {"info": "i", "warning": "!", "error": "×", "question": "?"}

_ICON_CACHE: dict[tuple[str, int, str], Any] = {}


# ---------------------------------------------------------------- 基础设施
def _root(parent: Any = None) -> Any:
    if parent is not None:
        try:
            return parent.winfo_toplevel()
        except Exception:
            return parent
    getter = getattr(tk, "_get_default_root", None)
    if getter is not None:
        try:
            root = getter()
            if root is not None:
                return root
        except Exception:
            pass
    return getattr(tk, "_default_root", None)


def _font(key: str) -> Any:
    f = theme.F.get(key) if isinstance(theme.F, dict) else None
    return f or ("TkDefaultFont", 10)


def _dpi(root: Any) -> float:
    try:
        return max(1.0, root.winfo_fpixels("1i") / 96.0)
    except Exception:
        return 1.0


def _icon(master: Any, kind: str, px: int) -> Any:
    """圆底一个符号：信息蓝、警告橙、错误红、询问蓝。没 Pillow 就不要图标。"""
    color = theme.C.get(_KIND_COLOR.get(kind, "blue"), "#00AEEC")
    key = (kind, px, color)
    hit = _ICON_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    try:
        ss = 4
        n = px * ss
        im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.ellipse((0, 0, n - 1, n - 1), fill=color)
        font = None
        for name in ("segoeuib.ttf", "arialbd.ttf", "msyhbd.ttc", "msyh.ttc",
                     "segoeui.ttf", "arial.ttf"):
            try:
                font = ImageFont.truetype(name, int(n * 0.62))
                break
            except Exception:
                continue
        if font is None:
            return None
        d.text((n / 2, n / 2), _KIND_GLYPH.get(kind, "i"), font=font,
               fill="#FFFFFF", anchor="mm")
        img = tk.PhotoImage(master=master, data=theme._png_b64(
            im.resize((px, px), Image.LANCZOS)))
    except Exception:
        return None
    _ICON_CACHE[key] = img
    return img


def _message_widget(parent: Any, message: str, wrap: int) -> tuple[Any, Any]:
    """短文案用 Label；长文案（导出路径、报错堆栈那种）用可复制的 Text。"""
    C = theme.C
    lines = message.count("\n") + 1
    if lines > 12 or len(message) > 700:
        box = tk.Frame(parent, bg=C["card"], highlightbackground=C["line"],
                       highlightthickness=1)
        txt = tk.Text(box, width=56, height=min(12, max(4, lines)), wrap="word",
                      relief="flat", bd=0, padx=10, pady=8,
                      bg=C["card"], fg=C["text"], font=_font("base"),
                      selectbackground=C["brand_soft"], selectforeground=C["text"],
                      highlightthickness=0, spacing1=2, spacing3=2)
        sb = ttk.Scrollbar(box, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        txt.insert("1.0", message)
        txt.configure(state="disabled")
        return box, txt
    lbl = tk.Label(parent, text=message, bg=C["canvas"], fg=C["text"],
                   font=_font("base"), justify="left", anchor="w", wraplength=wrap)
    return lbl, None


def _dialog(kind: str, title: str, message: str, buttons: list[tuple[str, str, str]],
            default: str | None = None, parent: Any = None,
            entry: bool = False, initial: str = "") -> tuple[str | None, str]:
    """画一个模态框并等它关掉。返回 (按下的键, 输入框里的字)。"""
    root = _root(parent)
    if root is None:
        raise RuntimeError("no root window")
    C = theme.C
    dpi = _dpi(root)
    win = tk.Toplevel(root)
    win.withdraw()
    win.title(tr(title))
    win.configure(bg=C["canvas"])
    win.resizable(False, False)
    # 不用 transient()：实测一旦设成「从属窗口」，DWM 的深色标题栏就失效，
    # 弹窗会顶着一条白标题栏。改成置顶 + grab，模态和层级都在，标题栏也能跟着主题走。
    try:
        win.attributes("-topmost", True)
    except Exception:
        pass

    outer = tk.Frame(win, bg=C["canvas"], padx=int(18 * dpi), pady=int(16 * dpi))
    outer.pack(fill="both", expand=True)
    row = tk.Frame(outer, bg=C["canvas"])
    row.pack(fill="both", expand=True)

    img = _icon(win, kind, max(20, int(round(30 * dpi))))
    if img is not None:
        tk.Label(row, image=img, bg=C["canvas"]).pack(side="left", anchor="n",
                                                      padx=(0, int(12 * dpi)))
        win._bcg_icon_img = img          # type: ignore[attr-defined]

    col = tk.Frame(row, bg=C["canvas"])
    col.pack(side="left", fill="both", expand=True)
    wrap = int(430 * dpi)
    msg, _txt = _message_widget(col, message, wrap)
    msg.pack(fill="both", expand=True, anchor="w")

    var = tk.StringVar(value=initial)
    ent = None
    if entry:
        ent = ttk.Entry(col, textvariable=var, width=38)
        ent.pack(fill="x", pady=(int(10 * dpi), 0))

    result: dict[str, Any] = {"key": None}

    def close(key: str | None) -> None:
        result["key"] = key
        try:
            win.destroy()
        except Exception:
            pass

    bar = tk.Frame(outer, bg=C["canvas"])
    bar.pack(fill="x", pady=(int(16 * dpi), 0))
    made: dict[str, Any] = {}
    for key, label, style in reversed(buttons):
        btn = ttk.Button(bar, text=tr(label), style=style, command=lambda k=key: close(k))
        btn.pack(side="right", padx=(int(8 * dpi), 0))
        made[key] = btn
    if default and default in made:
        try:
            made[default].focus_set()
        except Exception:
            pass

    cancel_key = next((k for k, _l, _s in buttons if k in ("cancel", "no")), None)
    win.protocol("WM_DELETE_WINDOW", lambda: close(cancel_key or buttons[-1][0]))
    win.bind("<Escape>", lambda _e: close(cancel_key or buttons[-1][0]))
    win.bind("<Return>", lambda _e: close(default or buttons[0][0]))
    if ent is not None:
        ent.bind("<Return>", lambda _e: close(default or buttons[0][0]))
        try:
            ent.focus_set()
            ent.selection_range(0, "end")
        except Exception:
            pass

    # 尺寸：按内容算，再夹到屏幕里，最后居中到主窗口
    win.update_idletasks()
    w = min(win.winfo_reqwidth(), max(240, root.winfo_screenwidth() - 80))
    h = min(win.winfo_reqheight(), max(160, root.winfo_screenheight() - 140))
    try:
        x = root.winfo_rootx() + max(0, (root.winfo_width() - w) // 2)
        y = root.winfo_rooty() + max(0, (root.winfo_height() - h) // 3)
    except Exception:
        x = y = 0
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    x = max(0, min(int(x), max(0, sw - w)))
    y = max(0, min(int(y), max(0, sh - h)))
    win.geometry(f"{int(w)}x{int(h)}+{int(x)}+{int(y)}")

    try:
        theme.set_titlebar_dark(win, theme.is_dark(), True)
    except Exception:
        pass
    win.deiconify()
    try:
        win.lift()
        theme.set_titlebar_dark(win, theme.is_dark(), True)
    except Exception:
        pass
    try:
        win.grab_set()
    except Exception:
        pass
    try:
        win.wait_window()
    finally:
        try:
            win.grab_release()
        except Exception:
            pass
    return result["key"], var.get()


def _fallback(kind: str, title: str, message: str, **kw: Any) -> Any:
    from tkinter import messagebox as native
    fn = {"info": native.showinfo, "warning": native.showwarning,
          "error": native.showerror}.get(kind, native.showinfo)
    return fn(title, message, **kw)


# ---------------------------------------------------------------- messagebox
def showinfo(title: str, message: str, **kw: Any) -> str:
    try:
        return _dialog("info", title, message, [("ok", _OK, "Primary.TButton")],
                       default="ok", parent=kw.get("parent"))[0] or "ok"
    except Exception:
        return _fallback("info", title, message, **kw)


def showwarning(title: str, message: str, **kw: Any) -> str:
    try:
        return _dialog("warning", title, message, [("ok", _OK, "Primary.TButton")],
                       default="ok", parent=kw.get("parent"))[0] or "ok"
    except Exception:
        return _fallback("warning", title, message, **kw)


def showerror(title: str, message: str, **kw: Any) -> str:
    try:
        return _dialog("error", title, message, [("ok", _OK, "Primary.TButton")],
                       default="ok", parent=kw.get("parent"))[0] or "ok"
    except Exception:
        return _fallback("error", title, message, **kw)


def askyesno(title: str, message: str, **kw: Any) -> bool:
    try:
        key = _dialog("question", title, message,
                      [("no", _NO, "TButton"), ("yes", _YES, "Primary.TButton")],
                      default="yes", parent=kw.get("parent"))[0]
    except Exception:
        from tkinter import messagebox as native
        return bool(native.askyesno(title, message, **kw))
    return key == "yes"


def askokcancel(title: str, message: str, **kw: Any) -> bool:
    try:
        key = _dialog("question", title, message,
                      [("cancel", _CANCEL, "TButton"), ("ok", _OK, "Primary.TButton")],
                      default="ok", parent=kw.get("parent"))[0]
    except Exception:
        from tkinter import messagebox as native
        return bool(native.askokcancel(title, message, **kw))
    return key == "ok"


def askretrycancel(title: str, message: str, **kw: Any) -> bool:
    try:
        key = _dialog("warning", title, message,
                      [("cancel", _CANCEL, "TButton"), ("retry", _RETRY, "Primary.TButton")],
                      default="retry", parent=kw.get("parent"))[0]
    except Exception:
        from tkinter import messagebox as native
        return bool(native.askretrycancel(title, message, **kw))
    return key == "retry"


def askyesnocancel(title: str, message: str, **kw: Any) -> bool | None:
    try:
        key = _dialog("question", title, message,
                      [("cancel", _CANCEL, "TButton"), ("no", _NO, "TButton"),
                       ("yes", _YES, "Primary.TButton")],
                      default="yes", parent=kw.get("parent"))[0]
    except Exception:
        from tkinter import messagebox as native
        return native.askyesnocancel(title, message, **kw)
    if key == "yes":
        return True
    if key == "no":
        return False
    return None


def askquestion(title: str, message: str, **kw: Any) -> str:
    return "yes" if askyesno(title, message, **kw) else "no"


# ---------------------------------------------------------------- simpledialog
def askstring(title: str, prompt: str, **kw: Any) -> str | None:
    try:
        key, value = _dialog("question", title, prompt,
                             [("cancel", _CANCEL, "TButton"), ("ok", _OK, "Primary.TButton")],
                             default="ok", parent=kw.get("parent"), entry=True,
                             initial=str(kw.get("initialvalue") or ""))
    except Exception:
        from tkinter import simpledialog as native
        return native.askstring(title, prompt, **kw)
    if key != "ok":
        return None
    return value.strip() or None
