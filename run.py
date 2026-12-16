"""启动入口：双击本文件，或 `pythonw run.py`，或打包后的 exe。

Windows 上用 python.exe / py.exe 打开会先弹一个黑色控制台窗口，
这里会自动换成 pythonw.exe 重启（无控制台），黑框闪一下就没了。
想保留控制台看报错：先 set BCG_CONSOLE=1 再运行。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _relaunch_without_console() -> None:
    """把「带黑框的 python.exe」换成「无控制台的 pythonw.exe」。"""
    if os.name != "nt" or getattr(sys, "frozen", False):
        return
    if os.environ.get("BCG_CONSOLE") == "1":
        return
    exe = Path(sys.executable)
    if exe.name.lower() != "python.exe":
        return                      # 已经是 pythonw.exe 或别的解释器，别绕圈
    pyw = exe.with_name("pythonw.exe")
    if not pyw.exists():
        return
    try:
        subprocess.Popen(
            [str(pyw), str(Path(__file__).resolve())],
            cwd=str(Path(__file__).resolve().parent),
            creationflags=0x00000008,   # DETACHED_PROCESS：彻底脱离这个控制台
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return                      # 起不来就原地继续，别把程序弄没了
    sys.exit(0)


def _selftest() -> int:
    """`BiliCommentGuard.exe --selftest`：把运行环境写进 selftest.txt 后退出。

    打包后最怕 curl_cffi 没被收进包，HTTP 后端退化成 requests。
    这个开关就是用来一眼确认这件事的，不打开界面、不打任何接口。
    """
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) \
        else Path(__file__).resolve().parent
    import bcg.http as h

    h.load_impl()          # 自检要看真实实现，这里必须真的加载（平时是懒加载）
    lines = [
        f"frozen={bool(getattr(sys, 'frozen', False))}",
        f"HAS_CURL_CFFI={h.HAS_CURL_CFFI}",
        f"impl={h._impl.__name__}",
        f"python={sys.version.split()[0]}",
    ]
    if h.HAS_CURL_CFFI:
        try:
            import curl_cffi
            lines.append(f"curl_cffi={curl_cffi.__version__}")
        except Exception as exc:
            lines.append(f"curl_cffi_version_error={exc}")
    try:
        s = h.Session()
        s._s.get("https://api.bilibili.com/x/frontend/finger/spi", timeout=10)
        lines.append("network=ok")
    except Exception as exc:
        lines.append(f"network={type(exc).__name__}: {exc}")
    # 拖放导入靠 tkinterdnd2 带的 tkdnd：打包漏了它，拖拽就没反应（按钮还能用）
    try:
        import tkinterdnd2
        root = tkinterdnd2.TkinterDnD.Tk()
        tkinterdnd2.TkinterDnD._require(root)
        root.destroy()
        lines.append("tkdnd=ok")
    except Exception as exc:
        lines.append(f"tkdnd={type(exc).__name__}: {exc}")
    (base / "selftest.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


def _crash_log(exc: BaseException) -> None:
    """启动就崩时留证据。

    打包成 GUI 程序后没有控制台，sys.stdout 是 None，任何一句 print 都会
    变成 AttributeError；异常一路冒出来，用户看到的就是「双击没反应」。
    这里把栈写进 data/crash.log，并尽量弹一个框，别再让人干猜。
    """
    import traceback
    from datetime import datetime

    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    where = ""
    try:
        from bcg.store import app_dir
        p = app_dir() / "crash.log"
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} ===\n{text}")
        where = str(p)
    except Exception:
        pass
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "启动失败",
            f"{type(exc).__name__}: {exc}\n\n"
            + (f"详细栈已写入：\n{where}" if where else "详细信息写入失败"))
        root.destroy()
    except Exception:
        pass


def _attach_console() -> None:
    """打包成 GUI 程序后没有控制台，sys.stdout 是 None——跑命令行会直接崩。

    从 cmd / PowerShell 里启动时挂到父控制台，`--scan`、`home` 的输出才看得见。
    双击启动没有父控制台，AttachConsole 失败，静静跳过即可。
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        import ctypes
        if not ctypes.windll.kernel32.AttachConsole(-1):
            return
        sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
        sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
        sys.stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
    except Exception:
        pass


def _bootstrap_home(interactive: bool) -> None:
    """开界面之前先定数据目录：新位置空的、旧位置有库时，别静默新建空库。"""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from bcg import homepick
        info = homepick.bootstrap(interactive=interactive)
    except SystemExit:
        raise
    except BaseException as exc:      # noqa: BLE001
        # 定位失败不该拦着人用软件：继续按默认路径走，崩了有 crash.log
        try:
            if sys.stdout is not None:
                sys.stdout.write(f"[home] {type(exc).__name__}: {exc}\n")
        except Exception:
            pass
        return
    try:
        if sys.stdout is not None and info.get("action") not in (None, "none"):
            sys.stdout.write(f"[home] {info.get('action')} -> {info.get('home')}\n")
    except Exception:
        pass


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())

    # 带 -- 的命令行：不开界面、不换 pythonw（换了就没输出），
    # 交给 bcg.cli 处理。对话式 Agent 就靠这一条接管复核，不用配 Key。
    # home 是唯一一个不带 -- 的子命令，exe 上也得能敲（查/换数据目录）。
    if len(sys.argv) > 1 and (sys.argv[1].startswith("--") or sys.argv[1] == "home"):
        _attach_console()
        _bootstrap_home(interactive=False)
        try:
            from bcg.cli import main as cli_main
        except BaseException as exc:      # noqa: BLE001
            _crash_log(exc)
            raise SystemExit(2)
        raise SystemExit(cli_main(sys.argv))

    _relaunch_without_console()
    _bootstrap_home(interactive=True)

    try:
        from bcg.gui import main
        main()
    except SystemExit:
        raise
    except BaseException as exc:      # noqa: BLE001
        _crash_log(exc)
        raise
