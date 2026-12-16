"""启动时决定用哪个数据库：发现「新位置空的、旧位置有库」就停下来问用户。

为什么单独一个模块：store 只管路径规则，遇到冲突时它没法弹窗（CLI 里也没有
窗口）。这里做三件事——判断有没有冲突、弹窗让用户选、把选的结果落成指针文件。

三条底线：
1. 绝不静默新建空库：宁可退出，也不能让用户以为数据没了
2. 无人值守（计划任务）不弹窗：直接用已有的库，并把指针指过去
3. 迁移一定要留底：老库改名 bcg.db.bak-时间戳，不删
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from . import store

USE_EXISTING = "use_existing"
MIGRATE = "migrate"
FRESH = "fresh"
CANCEL = "cancel"


def _human(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} GB"


def _db_size(data: Path) -> int:
    p = data / store.DB_NAME
    try:
        return p.stat().st_size if p.exists() else 0
    except OSError:
        return 0


def find_conflict() -> dict[str, Any] | None:
    """当前选中的位置没有库，但别处有库 —— 返回冲突详情，否则 None。"""
    home, data, source = store.resolve_home()
    if source == "env":
        # BCG_HOME 是排程脚本显式指定，说明它就是要用这里，不去改它
        return None
    if (data / store.DB_NAME).exists():
        return None
    others = [c for c in store.candidates() if c["has_db"] and c["home"] != home]
    if not others:
        return None
    other = others[0]
    return {
        "chosen": {"home": home, "data": data, "source": source},
        "other": other,
        "others": others,
        "chosen_bytes": _db_size(data),
        "other_bytes": _db_size(other["data"]),
    }


def bootstrap(interactive: bool = True,
              log: Callable[[str], None] | None = None) -> dict[str, Any]:
    """在开界面 / 跑命令之前调一次。返回做了什么，方便写日志。"""
    say = log or (lambda _m: None)
    conflict = find_conflict()

    if conflict is None:
        home, _data, source = store.resolve_home()
        store.remember_home(home)
        return {"action": "none", "home": str(home), "source": source}

    other = conflict["other"]
    chosen = conflict["chosen"]
    say(f"新位置没有数据库：{chosen['data']}")
    say(f"但在 {other['home']} 里发现一个（{_human(conflict['other_bytes'])}）")

    if not interactive:
        # 计划任务 / 命令行：不问，直接用有库的那个，别新建空库
        result = _use(Path(other["home"]))
        result["action"] = USE_EXISTING
        result["reason"] = "无人值守，自动沿用已有数据库"
        return result

    choice = _ask(conflict)
    if choice == CANCEL:
        raise SystemExit(0)
    if choice == USE_EXISTING:
        result = _use(Path(other["home"]))
        result["action"] = USE_EXISTING
        return result
    if choice == MIGRATE:
        info = store.migrate_data(other["home"], chosen["home"])
        home, _data, source = store.resolve_home()
        store.remember_home(home)
        return {"action": MIGRATE, "home": str(home), "source": source, **info}
    home, _data, source = store.resolve_home()
    store.remember_home(home)
    return {"action": FRESH, "home": str(home), "source": source}


def _use(home: Path) -> dict[str, Any]:
    """沿用已有库：能写指针就写指针，写不了就本进程用环境变量顶上。"""
    written = ""
    try:
        written = str(store.write_pointer(home))
    except OSError:
        os.environ["BCG_HOME"] = str(home)
        store.reset_home_cache()
    store.reset_home_cache()
    real_home, _data, source = store.resolve_home()
    store.remember_home(real_home)
    return {"home": str(real_home), "source": source, "pointer": written}


# ---------------- 弹窗 ----------------

def _ask(conflict: dict[str, Any]) -> str:
    """三个选项的小窗口。没有图形环境时退回「沿用已有库」。"""
    built = _build(conflict)
    if built is None:
        return USE_EXISTING
    root, result = built
    try:
        root.protocol("WM_DELETE_WINDOW", lambda: _pick(root, result, CANCEL))
    except Exception:
        pass
    root.mainloop()
    return result["value"]


def _pick(root: Any, result: dict[str, str], value: str) -> None:
    result["value"] = value
    try:
        root.destroy()
    except Exception:
        pass


def _build(conflict: dict[str, Any]) -> tuple[Any, dict[str, str]] | None:
    """把窗口搭好但不进 mainloop —— 单独拆出来是为了能在测试里构造一次。"""
    try:
        import tkinter as tk
        from tkinter import font as tkfont
    except Exception:
        return None

    chosen, other = conflict["chosen"], conflict["other"]
    result = {"value": CANCEL}

    try:
        root = tk.Tk()
    except Exception:
        return None

    root.title("B 站评论区管家 · 数据目录")
    root.configure(bg="#1b1d21")
    root.minsize(620, 360)

    fam = "Microsoft YaHei UI"
    try:
        if fam not in tkfont.families():
            fam = tkfont.nametofont("TkDefaultFont").actual("family")
    except Exception:
        pass

    tk.Label(root, text="找到了两个数据位置，请选一个", bg="#1b1d21", fg="#f2f3f5",
             font=(fam, 13, "bold"), anchor="w").pack(fill="x", padx=22, pady=(20, 6))

    tk.Label(
        root,
        text=("新位置是空的，上一次的评论、判定、白名单都在旧位置里。\n"
              "直接新建空库等于「数据看起来全没了」，所以这里必须问一下。"),
        bg="#1b1d21", fg="#a9adb5", font=(fam, 10), justify="left",
        anchor="w").pack(fill="x", padx=22)

    box = tk.Frame(root, bg="#24272c")
    box.pack(fill="x", padx=22, pady=14)
    tk.Label(box, text=f"旧位置（有数据，{_human(conflict['other_bytes'])}）",
             bg="#24272c", fg="#8ad39a", font=(fam, 10, "bold"),
             anchor="w").pack(fill="x", padx=14, pady=(10, 0))
    tk.Label(box, text=str(other["data"]), bg="#24272c", fg="#d7d9de",
             font=(fam, 9), anchor="w", wraplength=560,
             justify="left").pack(fill="x", padx=14)
    tk.Label(box, text="新位置（现在是空的）", bg="#24272c", fg="#e0b04a",
             font=(fam, 10, "bold"), anchor="w").pack(fill="x", padx=14, pady=(10, 0))
    tk.Label(box, text=str(chosen["data"]), bg="#24272c", fg="#d7d9de",
             font=(fam, 9), anchor="w", wraplength=560,
             justify="left").pack(fill="x", padx=14, pady=(0, 12))

    btns = tk.Frame(root, bg="#1b1d21")
    btns.pack(fill="x", padx=22, pady=(0, 20))

    def button(parent, text, value, primary=False):
        return tk.Button(
            parent, text=text, command=lambda v=value: _pick(root, result, v),
            bg="#3a6df0" if primary else "#2c3037",
            fg="#ffffff" if primary else "#e6e8eb",
            activebackground="#4b7bf5" if primary else "#363b44",
            activeforeground="#ffffff", relief="flat", bd=0,
            font=(fam, 10), padx=16, pady=9, cursor="hand2")

    button(btns, "沿用旧位置（推荐）", USE_EXISTING, primary=True).pack(side="left")
    button(btns, "搬到新位置", MIGRATE).pack(side="left", padx=10)
    button(btns, "新建空库", FRESH).pack(side="left")

    tk.Label(root, text="搬过去会复制数据库和配置，旧库改名备份，不会删；"
                        "关掉这个窗口 = 先不启动。",
             bg="#1b1d21", fg="#7c818b", font=(fam, 9), anchor="w",
             justify="left").pack(fill="x", padx=22, pady=(0, 16))

    try:
        root.update_idletasks()
        w, h = root.winfo_width(), root.winfo_height()
        x = max(0, (root.winfo_screenwidth() - w) // 2)
        y = max(0, (root.winfo_screenheight() - h) // 3)
        root.geometry(f"+{x}+{y}")
    except Exception:
        pass
    return root, result