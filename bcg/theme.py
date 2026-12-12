"""界面主题：一套颜色 / 字号 / 间距，加几个自绘容器（卡片、页签、状态条）。

只做外观，不碰业务。gui.py 里所有控件都从这里取色取值，改风格只改这一个文件。

为什么不用 ttk 自带主题：
- 'vista' 的按钮/输入框由系统画，颜色改不动；
- 'clam' 能改颜色，但勾选框的「勾」是按 96dpi 画的图，175% 缩放下会糊成一团 ✗。
所以这里用 clam 打底，勾选框指示器自己用 Pillow 画一套按实际 DPI 出图的位图。
"""

from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path
from tkinter import font as tkfont
from tkinter import ttk
from typing import Any

# ----------------------------------------------------------------------
# 颜色：同类后台那套灰底 + 白卡 + 粉色主色
# ----------------------------------------------------------------------
LIGHT = {
    "canvas": "#F4F5F7",     # 页面底色
    "card": "#FFFFFF",       # 卡片
    "line": "#E3E5E7",       # 卡片描边 / 分隔线
    "line_soft": "#EEF0F2",  # 更淡的分隔
    "text": "#18191C",       # 主文字
    "text2": "#61666D",      # 次要文字
    "text3": "#9499A0",      # 说明文字
    "brand": "#FB7299",      # 主色（粉色）
    "brand_hover": "#FC8CAB",
    "brand_press": "#E45C86",
    "brand_soft": "#FFF1F5",  # 选中行、标签底色
    "blue": "#00AEEC",
    "ok": "#2BA471",
    "warn": "#C77700",
    "bad": "#F5394A",
    "head": "#F1F2F3",       # 表头
    "head_hover": "#E9EBEE",
    "row_alt": "#FAFBFC",    # 斑马纹
    "hit": "#C0303A",        # 命中行文字
    "hit_bg": "#FFF3F4",
    "skip": "#9499A0",
    "done": "#1E8E5A",
    "bar": "#D6D9DD",        # 滚动条滑块
    "field": "#FFFFFF",      # 输入框内部
    "btn_hover": "#F5F6F8",
    "btn_press": "#EDEFF2",
    "disabled_bg": "#F2F3F5",
    "disabled_border": "#E8EAEC",
    "field_disabled": "#F7F8FA",
    "scroll_hover": "#C2C6CB",
    "scroll_press": "#B4B9BF",
    "ind_off": "#FFFFFF",        # 勾选框底
    "ind_off_border": "#C9CCD0",
    "ind_disabled_bg": "#F2F3F5",
    "ind_disabled_border": "#DCDEE1",
}

DARK = {
    "canvas": "#161719",     # 页面底色（比卡片更深，卡才浮得起来）
    "card": "#1F2126",
    "line": "#2F3237",
    "line_soft": "#292C31",
    "text": "#E6E7EA",
    "text2": "#A2A7AF",
    "text3": "#737981",
    "brand": "#FB7299",      # 主色不变，暗底上依然够亮
    "brand_hover": "#FF8AAC",
    "brand_press": "#E45C86",
    "brand_soft": "#3A2530",  # 选中的淡粉底，暗色下要压深
    "blue": "#3EC1F0",
    "ok": "#45C98A",
    "warn": "#E3A33F",
    "bad": "#FF6E7B",
    "head": "#282C31",
    "head_hover": "#2E323A",
    "row_alt": "#23262B",
    "hit": "#FF8791",
    "hit_bg": "#3B242A",
    "skip": "#737981",
    "done": "#45C98A",
    "bar": "#3B4046",
    "field": "#262A2F",      # 深色下输入框比卡片略亮，才看得出是个框
    "btn_hover": "#26292E",
    "btn_press": "#2C3036",
    "disabled_bg": "#24272C",
    "disabled_border": "#2F3237",
    "field_disabled": "#202329",
    "scroll_hover": "#4A5058",
    "scroll_press": "#565D66",
    "ind_off": "#2A2D33",
    "ind_off_border": "#5A6068",
    "ind_disabled_bg": "#24272C",
    "ind_disabled_border": "#33373D",
}

C: dict[str, str] = dict(LIGHT)      # 当前生效的调色板；其他模块 import 的是同一个对象
_DARK = False


def set_dark(dark: bool) -> None:
    """切调色板。原地改 C，别处持有的引用也跟着变。"""
    global _DARK
    _DARK = bool(dark)
    C.clear()
    C.update(DARK if _DARK else LIGHT)


def is_dark() -> bool:
    return _DARK

FAMILY_FALLBACK = ("Microsoft YaHei UI", "微软雅黑", "PingFang SC",
                   "Noto Sans CJK SC", "SimHei")

F: dict[str, tuple] = {}      # 由 install() 填好：字体元组
_SCALE = 1.0                  # 像素/96dpi


# ----------------------------------------------------------------------
# 资源路径（源码运行 / PyInstaller 打包都找得到）
# ----------------------------------------------------------------------
def asset(name: str) -> Path:
    base = Path(__file__).resolve().parent / "assets"
    if not base.exists() and getattr(sys, "_MEIPASS", ""):
        base = Path(sys._MEIPASS) / "bcg" / "assets"      # type: ignore[attr-defined]
    return base / name


# ----------------------------------------------------------------------
# 字体
# ----------------------------------------------------------------------
def pick_family(root: tk.Misc) -> str:
    try:
        available = set(tkfont.families(root))
    except Exception:
        available = set()
    for name in FAMILY_FALLBACK:
        if name in available:
            return name
    return "TkDefaultFont"


def _build_fonts(root: tk.Misc, family: str) -> None:
    F.clear()
    F.update({
        "base": (family, 10),
        "small": (family, 9),
        "tiny": (family, 8),
        "bold": (family, 10, "bold"),
        "h1": (family, 16, "bold"),      # 页头品牌名
        "h2": (family, 11, "bold"),      # 卡片标题
        "h3": (family, 10, "bold"),      # 小标题
        "num": (family, 18, "bold"),      # 大数字
        "mono": ("Consolas", 9),
    })
    # 让没显式设字体的控件（菜单、消息框、Text）也跟着走
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        try:
            tkfont.nametofont(name).configure(family=family, size=10)
        except Exception:
            pass


# ----------------------------------------------------------------------
# 勾选框指示器：自己画（16px 在 175% 下要 21px，按实际 DPI 出图）
# ----------------------------------------------------------------------
def _indicator_images(root: tk.Misc) -> dict[str, Any]:
    try:
        from PIL import Image, ImageDraw
    except Exception:                      # 没 Pillow 就退回 clam 自带
        return {}

    try:
        dpi_scale = root.winfo_fpixels("1i") / 96.0
    except Exception:
        dpi_scale = 1.0
    px = max(14, int(round(15 * dpi_scale)))
    ss = 4                                  # 4 倍超采样再缩小，边缘才干净
    n = px * ss
    out: dict[str, Any] = {}

    def rounded(box_size: int, radius: float, fill, outline, width: float):
        im = Image.new("RGBA", (box_size, box_size), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle((width / 2, width / 2, box_size - width / 2, box_size - width / 2),
                            radius=radius, fill=fill, outline=outline, width=int(round(width)))
        return im

    def checked():
        im = rounded(n, 4.0 * ss, C["brand"], C["brand"], 1.3 * ss)
        d = ImageDraw.Draw(im)
        w = max(2, int(1.8 * ss))
        d.line([(n * 0.26, n * 0.52), (n * 0.44, n * 0.70), (n * 0.75, n * 0.32)],
               fill="#FFFFFF", width=w, joint="curve")
        return im

    variants = {
        "off": rounded(n, 4.0 * ss, C["ind_off"], C["ind_off_border"], 1.3 * ss),
        "off_hover": rounded(n, 4.0 * ss, C["ind_off"], C["brand"], 1.6 * ss),
        "on": checked(),
        "on_hover": checked(),
        "off_disabled": rounded(n, 4.0 * ss, C["ind_disabled_bg"],
                                C["ind_disabled_border"], 1.3 * ss),
    }
    for key, im in variants.items():
        out[key] = tk.PhotoImage(master=root, data=_png_b64(im.resize((px, px), Image.LANCZOS)))
    return out


def _png_b64(image) -> str:
    import base64
    import io
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _arrow_image(root: tk.Misc) -> Any:
    """下拉箭头：透明底一个 V 形，色跟次要文字走（clam 自带的那个会露出一块浅底）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        dpi = root.winfo_fpixels("1i") / 96.0
    except Exception:
        dpi = 1.0
    px = max(9, int(round(11 * dpi)))
    ss = 4
    n = px * ss
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    w = max(2, int(round(1.7 * ss)))
    d.line([(n * 0.26, n * 0.40), (n * 0.50, n * 0.64), (n * 0.74, n * 0.40)],
           fill=C["text2"], width=w, joint="curve")
    try:
        return tk.PhotoImage(master=root, data=_png_b64(im.resize((px, px), Image.LANCZOS)))
    except Exception:
        return None


# ----------------------------------------------------------------------
# 安装主题
# ----------------------------------------------------------------------
def style_popdown(combo: tk.Misc) -> None:
    """下拉弹层（toplevel + frame + 滚动条 + listbox）跟着主题走。

    弹层是 Tk 在第一次打开时现建的，所以只能等它建好再补色；
    调用点放在打开动作之后、界面刷新之前，用户看不到中间态。
    """
    try:
        tcl = combo.tk
        pop = str(tcl.call("ttk::combobox::PopdownWindow", str(combo)))
        if not tcl.call("winfo", "exists", pop):
            return
        tcl.call(pop, "configure", "-background", C["card"])
        tcl.call(pop + ".f", "configure", "-style", "Popdown.TFrame")
        tcl.call(pop + ".f.sb", "configure", "-style", "Vertical.TScrollbar")
        tcl.call(pop + ".f.l", "configure",
                 "-background", C["card"], "-foreground", C["text"],
                 "-selectbackground", C["brand_soft"], "-selectforeground", C["text"],
                 "-borderwidth", 0, "-highlightthickness", 0)
    except Exception:
        pass


def install(root: tk.Misc) -> None:
    global _SCALE
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass

    family = pick_family(root)
    _build_fonts(root, family)
    root.configure(bg=C["canvas"])
    try:
        _SCALE = root.winfo_fpixels("1i") / 96.0
    except Exception:
        _SCALE = 1.0

    base_font = F["base"]
    style.configure(".", background=C["canvas"], foreground=C["text"],
                    font=base_font, borderwidth=0, focuscolor=C["canvas"])

    # ---- 容器 ----
    style.configure("TFrame", background=C["canvas"])
    style.configure("Card.TFrame", background=C["card"])
    style.configure("Bar.TFrame", background=C["card"])
    style.configure("TSeparator", background=C["line"])

    # ---- 文字 ----
    style.configure("TLabel", background=C["canvas"], foreground=C["text"])
    style.configure("Card.TLabel", background=C["card"], foreground=C["text"])
    style.configure("Muted.TLabel", background=C["canvas"], foreground=C["text2"])
    style.configure("CardMuted.TLabel", background=C["card"], foreground=C["text2"])
    style.configure("Hint.TLabel", background=C["card"], foreground=C["text3"],
                    font=F["small"])
    style.configure("H2.TLabel", background=C["card"], foreground=C["text"], font=F["h2"])
    style.configure("H1.TLabel", background=C["card"], foreground=C["text"], font=F["h1"])
    style.configure("Brand.TLabel", background=C["card"], foreground=C["brand"],
                    font=F["h3"])
    style.configure("Ok.TLabel", background=C["card"], foreground=C["ok"])
    style.configure("Bad.TLabel", background=C["card"], foreground=C["bad"])
    style.configure("Warn.TLabel", background=C["card"], foreground=C["warn"])

    # ---- 按钮 ----
    def button(name: str, bg: str, fg: str, border: str, hover: str, press: str,
               pad: tuple[int, int] = (11, 6)) -> None:
        style.configure(name, background=bg, foreground=fg, bordercolor=border,
                        lightcolor=bg, darkcolor=bg, relief="flat",
                        padding=pad, focusthickness=0, focuscolor=bg,
                        font=F["base"], anchor="center")
        style.map(name,
                  background=[("disabled", C["disabled_bg"]), ("pressed", press), ("active", hover)],
                  foreground=[("disabled", C["text3"])],
                  bordercolor=[("disabled", C["disabled_border"])])

    button("TButton", C["card"], C["text"], C["line"], C["btn_hover"], C["btn_press"])
    button("Primary.TButton", C["brand"], "#FFFFFF", C["brand"],
           C["brand_hover"], C["brand_press"])
    button("Danger.TButton", C["bad"], "#FFFFFF", C["bad"], C["brand_hover"], C["brand_press"])
    button("Ghost.TButton", C["card"], C["text2"], C["card"], C["btn_hover"], C["btn_press"])
    button("Icon.TButton", C["card"], C["text2"], C["line"], C["btn_hover"], C["btn_press"],
           pad=(8, 4))
    button("TabButton.TButton", C["card"], C["text2"], C["card"], C["card"], C["card"])
    # 工具栏专用：按钮多、一行放不下，横向内边距收紧（文字一样，只是不那么胖）
    button("Tool.TButton", C["card"], C["text"], C["line"], C["btn_hover"], C["btn_press"],
           pad=(10, 6))
    button("ToolPrimary.TButton", C["brand"], "#FFFFFF", C["brand"],
           C["brand_hover"], C["brand_press"], pad=(10, 6))
    button("ToolDanger.TButton", C["bad"], "#FFFFFF", C["bad"],
           C["brand_hover"], C["brand_press"], pad=(10, 6))

    # ---- 输入 ----
    for name in ("TEntry", "TSpinbox"):
        style.configure(name, fieldbackground=C["field"], background=C["card"],
                        foreground=C["text"], bordercolor=C["line"],
                        lightcolor=C["field"], darkcolor=C["field"],
                        insertcolor=C["brand"], padding=(8, 5), relief="flat",
                        arrowcolor=C["text2"])
        style.map(name,
                  bordercolor=[("focus", C["brand"])],
                  lightcolor=[("focus", C["card"])],
                  darkcolor=[("focus", C["card"])],
                  fieldbackground=[("disabled", C["field_disabled"])])

    style.configure("TCombobox", fieldbackground=C["field"], background=C["card"],
                    foreground=C["text"], bordercolor=C["line"], arrowcolor=C["text2"],
                    lightcolor=C["field"], darkcolor=C["field"],
                    padding=(8, 4), relief="flat")
    style.map("TCombobox",
              fieldbackground=[("readonly", C["field"])],
              bordercolor=[("focus", C["brand"])],
              arrowcolor=[("active", C["brand"])])
    try:
        root.option_add("*TCombobox*Listbox.font", base_font)
        root.option_add("*TCombobox*Listbox.background", C["card"], 90)
        root.option_add("*TCombobox*Listbox.foreground", C["text"], 90)
        root.option_add("*TCombobox*Listbox.selectBackground", C["brand_soft"], 90)
        root.option_add("*TCombobox*Listbox.selectForeground", C["text"], 90)
        root.option_add("*TCombobox*Listbox.borderWidth", 0, 90)
        root.option_add("*TCombobox*Listbox.highlightThickness", 1, 90)
        root.option_add("*TCombobox*Listbox.highlightColor", C["line"], 90)
    except Exception:
        pass

    style.configure("Popdown.TFrame", background=C["card"])

    # 下拉箭头换成透明底自绘图标：clam 自带的箭头会带一块浅底，深色下很扎眼
    _arrow = _arrow_image(root)
    if _arrow is not None:
        _aname = "BcgArrowDark" if _DARK else "BcgArrowLight"
        try:
            style.element_create(_aname, "image", _arrow, sticky="", padding=(4, 0, 8, 0))
        except tk.TclError:
            pass                                   # 本主题已注册过
        try:
            style.layout("TCombobox", [
                ("Combobox.field", {"sticky": "nswe", "children": [
                    (_aname, {"side": "right", "sticky": ""}),
                    ("Combobox.padding", {"expand": "1", "sticky": "nswe", "children": [
                        ("Combobox.textarea", {"sticky": "nswe"}),
                    ]}),
                ]}),
            ])
        except tk.TclError:
            pass
        _cache = getattr(root, "_bcg_imgs", None)
        if _cache is None:
            _cache = []
            root._bcg_imgs = _cache     # type: ignore[attr-defined]
        _cache.append(_arrow)
    # 下拉一打开就把弹层补成本主题的色：默认绑定先跑，这里排在它后面
    if not getattr(root, "_bcg_pop_hook", False):
        def _pop_hook(event) -> None:
            w = event.widget
            try:
                w.after_idle(lambda: style_popdown(w))
            except Exception:
                pass
        for seq in ("<ButtonPress-1>", "<KeyPress-Down>", "<F4>"):
            try:
                root.bind_class("TCombobox", seq, _pop_hook, add="+")
            except Exception:
                pass
        root._bcg_pop_hook = True      # type: ignore[attr-defined]

    # ---- 勾选框（自绘指示器）----
    # 两套主题各注册一个 element 名，切主题只是换 layout 指向谁。
    # 直接删元素再建会把 layout 指空（勾选框整个消失），所以不能那么干。
    ind_name = "BcgIndDark" if _DARK else "BcgIndLight"   # 名字里不能带点，Tk 会当成 library.element
    imgs = _indicator_images(root)
    if imgs:
        try:
            style.element_create(ind_name, "image", imgs["off"],
                                 ("selected", imgs["on"]),
                                 ("disabled", imgs["off_disabled"]),
                                 ("active", imgs["off_hover"]),
                                 ("selected", "active", imgs["on_hover"]),
                                 padding=(0, 0, 8, 0), sticky="")
        except tk.TclError:
            pass                                   # 本主题已注册过（重复 install）
        for name in ("TCheckbutton", "Checkbutton"):
            style.layout(name, [
                ("Checkbutton.padding", {"sticky": "nswe", "children": [
                    (ind_name, {"side": "left", "sticky": ""}),
                    ("Checkbutton.label", {"side": "left", "sticky": "nswe"}),
                ]}),
            ])
        # 每次 install 都会新建一批 PhotoImage；只增不覆盖，
        # 否则旧图被 GC 回收后已经绑在元素上的图片会消失，勾选框变成空白。
        cache = getattr(root, "_bcg_imgs", None)
        if not isinstance(cache, list):
            cache = []
        cache.extend(imgs.values())
        root._bcg_imgs = cache

    for name, bg in (("TCheckbutton", C["canvas"]), ("Card.TCheckbutton", C["card"])):
        style.configure(name, background=bg, foreground=C["text"], font=F["base"],
                        padding=(0, 2), indicatorcolor=bg)
        style.map(name,
                  background=[("active", bg)],
                  foreground=[("disabled", C["text3"])])

    # ---- 表格 ----
    style.configure("Treeview", background=C["card"], fieldbackground=C["card"],
                    foreground=C["text"], rowheight=30, font=F["base"],
                    borderwidth=0, relief="flat")
    style.map("Treeview",
              background=[("selected", C["brand_soft"])],
              foreground=[("selected", C["text"])])
    style.configure("Treeview.Heading", background=C["head"], foreground=C["text2"],
                    font=F["bold"], relief="flat", borderwidth=0, padding=(10, 9))
    style.map("Treeview.Heading",
              background=[("active", C["head_hover"])],
              foreground=[("active", C["text"])])
    style.configure("Video.Treeview", rowheight=72, font=F["base"])

    # ---- 滚动条 / 进度条 ----
    for orient in ("Vertical", "Horizontal"):
        style.configure(f"{orient}.TScrollbar", background=C["bar"], troughcolor=C["canvas"],
                        bordercolor=C["canvas"], arrowcolor=C["text3"],
                        lightcolor=C["bar"], darkcolor=C["bar"],
                        relief="flat", arrowsize=12, width=10)
        style.map(f"{orient}.TScrollbar",
                  background=[("active", C["scroll_hover"]), ("pressed", C["scroll_press"])])
    style.configure("Brand.Horizontal.TProgressbar", troughcolor=C["line_soft"],
                    background=C["brand"], bordercolor=C["line_soft"],
                    lightcolor=C["brand"], darkcolor=C["brand"], thickness=6)

    # ---- 面板（Panedwindow）----
    style.configure("TPanedwindow", background=C["canvas"])
    style.configure("Sash", sashthickness=8, gripcount=0, background=C["canvas"])


# ----------------------------------------------------------------------
# 自绘控件
# ----------------------------------------------------------------------
class Card(tk.Frame):
    """白底卡片：1px 描边 + 标题 + 内容区（tol(pad)）。"""

    def __init__(self, master: tk.Misc, title: str = "", hint: str = "",
                 pad: int = 14, **kw: Any) -> None:
        super().__init__(master, bg=C["card"],
                         highlightbackground=C["line"], highlightthickness=1,
                         bd=0, **kw)
        self._pad = pad
        if title:
            head = tk.Frame(self, bg=C["card"])
            head.pack(fill="x", padx=pad, pady=(11, 0))
            tk.Label(head, text=title, bg=C["card"], fg=C["text"],
                     font=F["h2"], anchor="w").pack(side="left")
            if hint:
                tk.Label(head, text=hint, bg=C["card"], fg=C["text3"],
                         font=F["small"], anchor="w").pack(side="left", padx=(10, 0))
            tk.Frame(self, bg=C["line_soft"], height=1).pack(fill="x", padx=pad, pady=(8, 0))
            self.body = tk.Frame(self, bg=C["card"])
            self.body.pack(fill="both", expand=True, padx=pad, pady=(9, pad))
        else:                      # 无标题也用一层带内边距的 body，别让内容贴描边
            self.body = tk.Frame(self, bg=C["card"])
            self.body.pack(fill="both", expand=True, padx=pad, pady=pad)

    # 让「往卡片里直接塞东西」的旧写法不至于把内容贴到描边上
    def inner(self) -> tk.Frame:
        return self.body


class TabView(tk.Frame):
    """自绘页签栏：选中项白底 + 粉色下划线，未选中灰字；下面挂内容区。"""

    def __init__(self, master: tk.Misc, on_change=None, on_theme=None,
                 on_help=None, on_user=None) -> None:
        super().__init__(master, bg=C["canvas"])
        self._on_change = on_change
        self._on_theme = on_theme
        self._on_help = on_help
        self._on_user = on_user
        self.bar = tk.Frame(self, bg=C["card"], height=46)
        self.bar.pack(fill="x")
        self.bar.pack_propagate(False)
        tk.Frame(self, bg=C["line"], height=1).pack(fill="x")
        self.holder = tk.Frame(self, bg=C["canvas"])
        self.holder.pack(fill="both", expand=True)
        self._tabs: list[dict[str, Any]] = []
        self._current: tk.Widget | None = None
        self._strip = tk.Frame(self.bar, bg=C["card"])
        self._strip.pack(side="left", padx=(10, 0))
        self._theme_btn = tk.Label(self.bar, bg=C["card"], cursor="hand2",
                                   padx=9, pady=6)
        self._theme_btn.pack(side="right", padx=(0, 14))
        self._theme_btn.bind("<Button-1>", lambda _e: self._on_theme and self._on_theme())
        self._theme_btn.bind("<Enter>", lambda _e: self._theme_btn.configure(bg=C["head"]))
        self._theme_btn.bind("<Leave>", lambda _e: self._theme_btn.configure(bg=C["card"]))

        self._help_btn = tk.Label(self.bar, bg=C["card"], cursor="hand2",
                                  padx=9, pady=6)
        self._help_btn.pack(side="right", padx=(0, 10))
        self._help_btn.bind("<Button-1>", lambda _e: self._on_help and self._on_help())
        self._help_btn.bind("<Enter>", lambda _e: self._help_btn.configure(bg=C["head"]))
        self._help_btn.bind("<Leave>", lambda _e: self._help_btn.configure(bg=C["card"]))

        self._user_btn = tk.Label(self.bar, bg=C["card"], cursor="hand2",
                                  padx=9, pady=6)
        self._user_btn.pack(side="right", padx=(0, 10))
        self._user_btn.bind("<Button-1>", lambda _e: self._on_user and self._on_user())
        self._user_btn.bind("<Enter>", lambda _e: self._user_btn.configure(bg=C["head"]))
        self._user_btn.bind("<Leave>", lambda _e: self._user_btn.configure(bg=C["card"]))
        self.paint_theme_button()

    def add(self, frame: tk.Widget, text: str = "") -> None:
        tab = tk.Frame(self._strip, bg=C["card"], cursor="hand2")
        label = tk.Label(tab, text=text, bg=C["card"], fg=C["text2"], font=F["base"],
                         padx=16, pady=12)
        label.pack()
        under = tk.Frame(tab, bg=C["brand"], height=3)
        under.pack(fill="x")
        under.pack_forget()
        tab.pack(side="left")
        record = {"frame": frame, "tab": tab, "label": label, "under": under, "text": text}

        def enter(_e=None):
            if self._current is not frame:
                label.configure(fg=C["text"])

        def leave(_e=None):
            if self._current is not frame:
                label.configure(fg=C["text2"])

        for w in (tab, label):
            w.bind("<Button-1>", lambda _e, f=frame: self.select(f))
            w.bind("<Enter>", enter)
            w.bind("<Leave>", leave)
        self._tabs.append(record)
        if self._current is None:
            self.select(frame)

    def select(self, frame: tk.Widget | None = None, index: int | None = None) -> None:
        if frame is None:
            if index is None:
                return
            frame = self._tabs[index]["frame"]
        for rec in self._tabs:
            active = rec["frame"] is frame
            rec["label"].configure(fg=C["text"] if active else C["text2"],
                                   font=F["bold"] if active else F["base"])
            if active:
                rec["under"].pack(fill="x")
                rec["frame"].pack(fill="both", expand=True)
            else:
                rec["under"].pack_forget()
                rec["frame"].pack_forget()
        self._current = frame
        if self._on_change:
            self._on_change(frame)

    def current(self) -> tk.Widget | None:
        return self._current

    def paint_theme_button(self) -> None:
        """按钮图标要跟着主题换：亮色显示月亮，深色显示太阳。"""
        img = _theme_icon(self, _DARK)
        if img is None:
            self._theme_btn.configure(text="☀" if _DARK else "☾",
                                      fg=C["text2"],
                                      font=(FAMILY_FALLBACK[0], 11))
            return
        self._theme_btn.configure(image=img, text="")
        self._theme_btn.image = img
        himg = _help_icon(self)
        if himg is not None:
            self._help_btn.configure(image=himg, text="")
            self._help_btn.image = himg
        uimg = _user_icon(self)
        if uimg is not None:
            self._user_btn.configure(image=uimg, text="")
            self._user_btn.image = uimg


def hairline(master: tk.Misc, color: str | None = None) -> tk.Frame:
    return tk.Frame(master, bg=color or C["line"], height=1)


def pill(master: tk.Misc, text: str = "", fg: str | None = None,
         bg: str | None = None) -> tk.Label:
    """状态胶囊：登录态、数量这类一眼要看到的东西。"""
    return tk.Label(master, text=text, bg=bg or C["brand_soft"],
                    fg=fg or C["brand"], font=F["small"], padx=10, pady=3)


def sync_bg(widget: tk.Misc, bg: str) -> None:
    """把还没显式着色的 tk 控件统一刷成卡片底色（tk 控件不吃 ttk.Style）。"""
    try:
        kids = widget.winfo_children()
    except Exception:
        return
    for child in kids:
        cls = child.winfo_class()
        try:
            if cls in ("Label", "Frame", "Checkbutton", "Canvas", "Message"):
                cur = str(child.cget("bg"))
                if cur in ("SystemButtonFace", "#f0f0f0", "#F0F0F0", ""):
                    child.configure(bg=bg)
        except Exception:
            pass
        sync_bg(child, bg)


def _theme_icon(root: tk.Misc, dark: bool) -> Any:
    """页签栏那个小按钮：亮色下画月亮（点了变深），深色下画太阳。"""
    try:
        import math
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        dpi = root.winfo_fpixels("1i") / 96.0
    except Exception:
        dpi = 1.0
    px = max(16, int(round(18 * dpi)))
    ss = 4
    n = px * ss
    col = C["text2"]
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))

    if dark:
        # 太阳：实心圆 + 八条射线
        d = ImageDraw.Draw(im)
        c, r = n / 2, n * 0.20
        d.ellipse((c - r, c - r, c + r, c + r), fill=col)
        for i in range(8):
            a = i * math.pi / 4
            d.line([(c + math.cos(a) * r * 1.42, c + math.sin(a) * r * 1.42),
                    (c + math.cos(a) * r * 1.95, c + math.sin(a) * r * 1.95)],
                   fill=col, width=max(2, int(n * 0.065)))
    else:
        # 月亮：一个圆挖掉偏右上的圆，出月牙
        mask = Image.new("L", (n, n), 0)
        md = ImageDraw.Draw(mask)
        pad = n * 0.13
        md.ellipse((pad, pad, n - pad, n - pad), fill=255)
        md.ellipse((n * 0.40, -n * 0.04, n * 1.04, n * 0.72), fill=0)
        im.paste(col, (0, 0), mask)

    try:
        return tk.PhotoImage(master=root, data=_png_b64(im.resize((px, px), Image.LANCZOS)))
    except Exception:
        return None


_TB_STATE: dict = {}      # hwnd -> 是否深色，主窗口和弹窗各记一份
_BTN_W: dict = {}         # (样式, 文案, 设计宽度) -> 实际要给的 width


def _user_icon(root: tk.Misc) -> Any:
    """人像：一个头 + 一段肩膀，线条风格跟问号保持一致。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        dpi = root.winfo_fpixels("1i") / 96.0
    except Exception:
        dpi = 1.0
    px = max(16, int(round(18 * dpi)))
    ss = 4
    n = px * ss
    col = C["text2"]
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    lw = max(2, int(n * 0.055))
    cx = n / 2
    rh = n * 0.185
    d.ellipse((cx - rh, n * 0.34 - rh, cx + rh, n * 0.34 + rh),
              outline=col, width=lw)
    d.arc((cx - n * 0.32, n * 0.55, cx + n * 0.32, n * 0.96),
          start=180, end=360, fill=col, width=lw)
    try:
        return tk.PhotoImage(master=root, data=_png_b64(im.resize((px, px), Image.LANCZOS)))
    except Exception:
        return None


def _help_icon(root: tk.Misc) -> Any:
    """圆圈里一个问号，跟系统标题栏那个「?」一个意思。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    try:
        dpi = root.winfo_fpixels("1i") / 96.0
    except Exception:
        dpi = 1.0
    px = max(16, int(round(18 * dpi)))
    ss = 4
    n = px * ss
    col = C["text2"]
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    ring = max(2, int(n * 0.055))
    d.ellipse((ring, ring, n - ring, n - ring), outline=col, width=ring)
    font = None
    for name in ("segoeui.ttf", "arial.ttf", "msyh.ttc"):
        try:
            font = ImageFont.truetype(name, int(n * 0.66))
            break
        except Exception:
            continue
    if font is None:
        return None
    d.text((n / 2, n / 2 + n * 0.045), "?", font=font, fill=col, anchor="mm")
    try:
        return tk.PhotoImage(master=root, data=_png_b64(im.resize((px, px), Image.LANCZOS)))
    except Exception:
        return None


def button_width(parent: tk.Misc, text: str, base: int,
                 style: str | None = None) -> int:
    """给 ttk.Button 算 width：中文用设计值 base，英文按实际文字撑开。

    ttk 的 width 单位是「平均字符宽」，英文文案比中文长得多，按中文宽度写死
    会被裁成「Delete selec」「Export deta」。这里拿一个临时按钮量实际像素和
    单个字符宽，不够宽就撑开；量不到（没 Tk、样式特殊）就退回 base。
    """
    key = (style, text, base)
    hit = _BTN_W.get(key)
    if hit is not None:
        return hit
    try:
        probe = ttk.Button(parent, text=text, style=style or "TButton")
        probe.pack()
        parent.update_idletasks()          # 不 update 量到的是 0，会全部退回 base
        need = probe.winfo_reqwidth()
        probe.configure(width=11)
        parent.update_idletasks()
        wide = probe.winfo_reqwidth()
        probe.configure(width=1)
        parent.update_idletasks()
        narrow = probe.winfo_reqwidth()
        probe.destroy()
        unit = (wide - narrow) / 10.0      # 每个「字符」占多少像素
        pad = narrow - unit
        if unit <= 0 or need <= 0:
            return base
        out = max(base, int((need - pad) / unit) + 2)   # +2 留一点余量
    except Exception:
        return base
    _BTN_W[key] = out
    return out


def text_units(text: str) -> int:
    """按「字符宽」估算一段文字的宽度：中文算 2，英文/数字算 1。"""
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in str(text))


def combo_width(base: int, *texts: str) -> int:
    """下拉框宽度：英文项比中文长得多，按最长的一项撑开，最短不小于设计值。"""
    longest = max((text_units(t) for t in texts), default=0)
    return max(base, longest + 2)


def set_titlebar_dark(root: tk.Misc, dark: bool, force: bool = False) -> bool:
    """Windows：让系统标题栏跟着变深或变浅。

    Win10 的 DWM 只在窗口重新显示时才重画标题栏，所以设完开关后要把
    窗口快速收起再放下（同一帧内完成，肉眼看不到中间态）。窗口还没上屏
    时设置不生效，留到 <Map> 之后再来。
    """
    if not sys.platform.startswith("win"):
        return False
    want = bool(dark)
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetAncestor(root.winfo_id(), 2)
        if not hwnd:
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        value = ctypes.c_int(1 if want else 0)
        ok = False
        for attr in (20, 19):        # 20 是新系统的属性号，19 给早期版本
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                ok = True
                break
        if not ok:
            return False
        if not force and _TB_STATE.get(hwnd) is want:
            return True
        if not root.winfo_ismapped():
            return False            # 还没上屏，等 Map 事件
        _TB_STATE[hwnd] = want
        # DWM 只在窗口重新显示时才重画标题栏。实测对「已经上屏」的窗口发一对
        # WM_NCACTIVATE 没用（标题栏照样是白的），收起再放下才一定重画。
        # 主窗口不这么干（会闪一下），它靠在 <Map> 时机设置，本来就正常。
        if str(root.winfo_class()) == "Toplevel":
            try:
                root.withdraw()
                root.update_idletasks()
                root.deiconify()
                root.lift()
                return True
            except Exception:
                pass
        # 兜底：发一对 WM_NCACTIVATE，先按非激活画一遍，再按真实激活状态画一遍
        user32 = ctypes.windll.user32
        active = user32.GetActiveWindow() == hwnd
        user32.SendMessageW(hwnd, 0x0086, 0, 0)
        user32.SendMessageW(hwnd, 0x0086, 1 if active else 0, 0)
        return True
    except Exception:
        return False


def set_window_icon(root: tk.Misc) -> None:
    """窗口 & 任务栏图标：优先 .ico（Windows 才认），退化到 png。"""
    ico, png = asset("app.ico"), asset("app.png")
    ok = False
    try:
        if ico.exists():
            root.iconbitmap(default=str(ico))       # type: ignore[attr-defined]
            ok = True
    except Exception:
        pass
    try:
        if png.exists():
            img = tk.PhotoImage(master=root, file=str(png))
            root.iconphoto(True, img)               # type: ignore[attr-defined]
            root._bcg_icon = img                    # 防 GC
            ok = True
    except Exception:
        pass
    return ok



