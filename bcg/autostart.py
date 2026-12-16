"""Windows 任务计划程序集成：让「自动化」在软件关闭后也能跑。

设计参考了 GitHub 上 sftp-pilot / FluentTaskScheduler 的通行做法：
系统计划任务负责到点拉起，软件以 ``--auto`` 无头跑完一次自动化周期就退出，
不在后台常驻进程。这里直接调用 Windows 自带的 ``schtasks.exe``，
通过完整任务 XML 注册，不依赖任何第三方 Python 包。

关键设置：
- 每天 HH:MM 触发；
- 当前用户交互令牌运行（不需要管理员权限、不保存密码）；
- StartWhenAvailable：错过时间（关机 / 睡眠）时开机或唤醒后补跑；
- MultipleInstancesPolicy=IgnoreNew：上一次没跑完时忽略新实例；
- ExecutionTimeLimit：卡死时由系统兜底结束；
- 电池供电也运行。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from . import store

TASK_NAME = "BiliCommentGuard 每日扫描"
DESCRIPTION = "BiliCommentGuard 每天自动执行：扫描评论与弹幕、生成日报、导出 AI 复核分片，并按设置回采与删除。"
EXECUTION_TIME_LIMIT = "PT4H"

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def supported() -> bool:
    """当前系统能不能用任务计划程序。"""
    return os.name == "nt" and bool(shutil.which("schtasks"))


def _parse_hhmm(text: str) -> tuple[int, int]:
    try:
        hh, mm = str(text).strip().replace("：", ":").split(":")
        h, m = int(hh), int(mm)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"扫描时间格式不对：{text!r}，要 HH:MM") from exc
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"扫描时间超出范围：{text!r}")
    return h, m


def _current_user() -> str:
    """任务计划里用的当前用户。"""
    user = os.environ.get("USERNAME") or ""
    domain = os.environ.get("USERDOMAIN") or ""
    if user and domain:
        return f"{domain}\\{user}"
    if user:
        return user
    try:
        import getpass
        return getpass.getuser()
    except Exception:
        return ""


def launch_spec() -> tuple[str, str, str]:
    """返回 (Command, Arguments, WorkingDirectory)。

    打包后直接启动 GUI exe（console=False，不会闪黑框）；源码运行时用
    当前 Python 解释器跑 run.py，方便开发验证。计划任务执行 ``--auto``，
    跑完整自动化周期（扫描 / 日报 / 分片 / 回采 / 删除）。
    """
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        return str(exe), "--auto", str(exe.parent)
    root = Path(__file__).resolve().parent.parent
    script = root / "run.py"
    args = f'"{script}" --auto' if " " in str(script) else f"{script} --auto"
    return sys.executable, args, str(root)


def build_xml(hhmm: str, command: str | None = None,
              arguments: str | None = None,
              working_dir: str | None = None,
              start_day: str | None = None,
              user_id: str | None = None) -> str:
    """生成 Windows Task Scheduler 任务 XML（UTF-16 文件写盘后再注册）。"""
    h, m = _parse_hhmm(hhmm)
    if command is None or arguments is None or working_dir is None:
        c, a, wd = launch_spec()
        command = command if command is not None else c
        arguments = arguments if arguments is not None else a
        working_dir = working_dir if working_dir is not None else wd
    day = start_day or date.today().isoformat()
    user = user_id if user_id is not None else _current_user()
    boundary = f"{day}T{h:02d}:{m:02d}:00"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{escape(DESCRIPTION)}</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{escape(boundary)}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{EXECUTION_TIME_LIMIT}</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(command))}</Command>
      <Arguments>{escape(str(arguments))}</Arguments>
      <WorkingDirectory>{escape(str(working_dir))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _run(args: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["schtasks", *args],
        capture_output=True, text=True, errors="replace",
        timeout=timeout, creationflags=_CREATE_NO_WINDOW,
    )


def _err_text(proc: subprocess.CompletedProcess[str]) -> str:
    text = (proc.stderr or proc.stdout or "").strip()
    return text or f"schtasks 返回 {proc.returncode}"


def task_exists(name: str = TASK_NAME) -> bool:
    if not supported():
        return False
    try:
        return _run(["/Query", "/TN", name]).returncode == 0
    except Exception:
        return False


def install(hhmm: str, name: str = TASK_NAME, *, command: str | None = None,
            arguments: str | None = None, working_dir: str | None = None) -> dict[str, Any]:
    """创建或覆盖每日计划任务。成功返回 {'ok': True, ...}。"""
    if not supported():
        return {"ok": False, "supported": False, "error": "仅 Windows 支持后台计划任务"}
    try:
        h, m = _parse_hhmm(hhmm)
        xml = build_xml(f"{h:02d}:{m:02d}", command=command,
                        arguments=arguments, working_dir=working_dir)
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "supported": True, "error": f"{type(exc).__name__}: {exc}"}
    # 临时 XML 也只放软件自己的非 C 盘数据目录，不写系统 TEMP
    fd, tmp = tempfile.mkstemp(prefix="bcg_task_", suffix=".xml",
                               dir=str(store.app_dir()))
    path = Path(tmp)
    try:
        os.close(fd)
        path.write_text(xml, encoding="utf-16")
        proc = _run(["/Create", "/TN", name, "/XML", str(path), "/F"])
        if proc.returncode != 0:
            return {"ok": False, "supported": True, "error": _err_text(proc),
                    "name": name, "time": f"{h:02d}:{m:02d}"}
        return {"ok": True, "supported": True, "name": name,
                "time": f"{h:02d}:{m:02d}", "message": (proc.stdout or "").strip()}
    except subprocess.TimeoutExpired:
        return {"ok": False, "supported": True, "error": "schtasks 超时", "name": name}
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "supported": True, "error": f"{type(exc).__name__}: {exc}",
                "name": name}
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def remove(name: str = TASK_NAME) -> dict[str, Any]:
    """删除计划任务；本来就不存在也视为成功。"""
    if not supported():
        return {"ok": False, "supported": False, "error": "仅 Windows 支持后台计划任务"}
    try:
        proc = _run(["/Delete", "/TN", name, "/F"])
        if proc.returncode == 0:
            return {"ok": True, "supported": True, "name": name, "removed": True}
        if not task_exists(name):
            return {"ok": True, "supported": True, "name": name, "removed": False}
        return {"ok": False, "supported": True, "name": name, "error": _err_text(proc)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "supported": True, "name": name, "error": "schtasks 超时"}
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "supported": True, "name": name,
                "error": f"{type(exc).__name__}: {exc}"}


def run_now(name: str = TASK_NAME) -> dict[str, Any]:
    """立刻让计划任务按系统方式启动一次。"""
    if not supported():
        return {"ok": False, "supported": False, "error": "仅 Windows 支持后台计划任务"}
    try:
        proc = _run(["/Run", "/TN", name])
        if proc.returncode == 0:
            return {"ok": True, "supported": True, "name": name}
        return {"ok": False, "supported": True, "name": name, "error": _err_text(proc)}
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "supported": True, "name": name,
                "error": f"{type(exc).__name__}: {exc}"}


def sync(enabled: bool, hhmm: str = "03:00", name: str = TASK_NAME) -> dict[str, Any]:
    """把「自动化」开关同步到系统计划任务。"""
    if not supported():
        return {"ok": False, "supported": False, "registered": False,
                "error": "仅 Windows 支持后台计划任务"}
    if enabled:
        res = install(hhmm, name=name)
        res["registered"] = bool(res.get("ok"))
        return res
    res = remove(name=name)
    res["registered"] = False
    return res


def status(name: str = TASK_NAME) -> dict[str, Any]:
    """查询计划任务当前是否已注册。"""
    ok = supported()
    exists = task_exists(name) if ok else False
    return {"ok": ok, "supported": ok, "registered": exists, "name": name}