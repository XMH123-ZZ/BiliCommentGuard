"""界面语言：中文为母版，英文以「中文原文」为 key 查表。

为什么拿中文原文当 key，而不是起一堆 `ui.scan.button` 这种键：
这个工具的界面文案本来就是中文写的，起键等于要把 700 多处调用点全改一遍，
改错一处就是空按钮。以原文为 key 的好处是——查不到就原样返回中文，
英文表可以一点点补，漏了也不会崩、也不会出现 `<key not found>`。

语言模式：
  auto  跟系统走（Windows 看 GetUserDefaultUILanguage，其它看 LANG/LC_ALL）
  zh    强制中文
  en    强制英文

`localize(widget)` 在界面构建完扫一遍控件树，把静态文案换掉；
运行中才写入的文案（状态栏、日志、对话框、表格单元格）得在写入处调 tr()/trf()。
"""
from __future__ import annotations

import locale
import os
import sys
from typing import Any

from ._i18n_en import EN

AUTO = "auto"
ZH = "zh"
EN_CODE = "en"

_PREF = AUTO          # 用户选的模式
_LANG = "zh"          # 实际生效的语言


# ---------------------------------------------------------------- 语言判定
def system_language() -> str:
    """系统界面语言是中文就 zh，其余一律 en。

    Windows 用 GetUserDefaultUILanguage：低 10 位是主语言 ID，
    0x04 是中文（简/繁/港都算）。这样简体系统 -> zh，英文系统 -> en，
    日文系统 -> en（我们只做中英两版）。
    """
    if sys.platform.startswith("win"):
        try:
            import ctypes
            langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return ZH if (langid & 0x03FF) == 0x04 else EN_CODE
        except Exception:
            pass
    for env in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        val = os.environ.get(env, "").strip().lower()
        if val:
            return ZH if val.startswith("zh") else EN_CODE
    try:
        name = locale.getlocale()[0] or ""
        if name:
            return ZH if name.lower().startswith("zh") else EN_CODE
    except Exception:
        pass
    return ZH


def resolve(pref: str | None) -> str:
    pref = (pref or AUTO).strip().lower()
    if pref in (ZH, "zh-cn", "zh_cn", "cn", "chinese"):
        return ZH
    if pref in (EN_CODE, "en-us", "en_us", "english"):
        return EN_CODE
    return system_language()


def set_language(pref: str | None) -> str:
    global _PREF, _LANG
    _PREF = (pref or AUTO).strip().lower() or AUTO
    _LANG = resolve(_PREF)
    return _LANG


def current() -> str:
    return _LANG


def preference() -> str:
    return _PREF


def is_en() -> bool:
    return _LANG == EN_CODE


# ---------------------------------------------------------------- 取词
def tr(text: str) -> str:
    """中文原文 -> 当前语言的文案。英文模式查不到就原样返回中文。"""
    if not text or _LANG != EN_CODE:
        return text
    return EN.get(text, text)


def trf(template: str, **kw: Any) -> str:
    """带占位的文案：先按模板查表，再 format。

    format 失败（英文表和中文占位名对不上）时退回中文模板自己 format，
    宁可显示中文也别抛异常把界面炸了。
    """
    if _LANG != EN_CODE:
        try:
            return template.format(**kw)
        except Exception:
            return template
    out = EN.get(template)
    if out is None:
        try:
            return template.format(**kw)
        except Exception:
            return template
    try:
        return out.format(**kw)
    except Exception:
        try:
            return template.format(**kw)
        except Exception:
            return out


# 表格列头在英文下要单数：导航页签的「账号」是 Accounts（一个列表），
# 而表头那一格指的是「这条记录的账号」，用 Account。
COL_EN = {"账号": "Account", "用户名": "User", "内容": "Content",
          "评论内容": "Comment text", "弹幕内容": "Danmaku text",
          "评论数": "Comments", "弹幕数": "Danmaku",
          "AI判定": "AI verdict", "AI理由": "AI reason",
          "ctime": "Time",
          "ctime（本地时间）": "Created (local)", "ctime（原始）": "Created (raw)",
          # 规则表：列窄，用短词，别被裁成「Commen|」
          "名称": "Name", "类型": "Kind", "规则内容": "Pattern",
          "条件": "Condition", "评论": "Reply", "弹幕": "Danmaku",
          "说明": "Notes"}


def trc(text: str) -> str:
    """列头专用翻译：英文下一律单数，别把 Accounts 塞进表头。"""
    if _LANG != EN_CODE or not text:
        return text
    return COL_EN.get(text) or EN.get(text, text)


def arrow(down: bool) -> str:
    """排序箭头。英文界面用 v / ^：Segoe UI 没有 ▼▲，Tk 也不做字形回退，会画成小方块。"""
    if _LANG == EN_CODE:
        return " v" if down else " ^"
    return " ▼" if down else " ▲"


# ---------------------------------------------------------------- 扫控件树
def _try_text(widget: Any) -> None:
    """控件有 text 选项且命中词表就换掉；命中不了就留着中文。"""
    try:
        cur = widget.cget("text")
    except Exception:
        return
    if not isinstance(cur, str) or not cur:
        return
    new = EN.get(cur)
    if new is None:
        return
    try:
        widget.configure(text=new)
    except Exception:
        pass


def localize(root: Any) -> None:
    """把已经构建好的界面按当前语言翻一遍（只动静态文案）。

    Notebook 的页签、Treeview 的列标题、Combobox 的候选值这些不是 text 选项，
    得单独处理。
    """
    if _LANG != EN_CODE:
        return
    try:
        _walk(root)
    except Exception:
        pass


def _walk(widget: Any) -> None:
    _try_text(widget)
    _localize_special(widget)
    try:
        kids = widget.winfo_children()
    except Exception:
        return
    for kid in kids:
        _walk(kid)


def _localize_special(widget: Any) -> None:
    cls = ""
    try:
        cls = widget.winfo_class()
    except Exception:
        return

    if cls == "TNotebook":
        try:
            for tab_id in widget.tabs():
                txt = widget.tab(tab_id, "text")
                new = EN.get(txt)
                if new:
                    widget.tab(tab_id, text=new)
        except Exception:
            pass

    if cls == "Treeview":
        # 列标题
        try:
            cols = widget.cget("columns")
            for col in (cols or "").split():
                head = widget.heading(col, "text")
                new = EN.get(head)
                if new:
                    widget.heading(col, text=new)
        except Exception:
            pass

    if cls == "TCombobox":
        try:
            vals = list(widget.cget("values") or ())
            mapped = []
            hit = False
            for v in vals:
                nv = EN.get(str(v))
                if nv:
                    hit = True
                    mapped.append(nv)
                else:
                    mapped.append(v)
            if hit:
                widget.configure(values=mapped)
        except Exception:
            pass

    if cls == "Listbox":
        try:
            n = widget.size()
            hit = False
            items = []
            for i in range(n):
                v = widget.get(i)
                nv = EN.get(v)
                if nv:
                    hit = True
                    items.append((i, nv))
            for i, nv in items:
                widget.delete(i)
                widget.insert(i, nv)
            if hit:
                pass
        except Exception:
            pass

    if cls in ("Tk", "Toplevel"):
        try:
            title = widget.title()
            new = EN.get(title)
            if new:
                widget.title(new)
        except Exception:
            pass
