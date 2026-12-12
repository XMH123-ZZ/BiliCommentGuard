"""全局请求闸门：所有账号共用一份节奏。

为什么必须全局：平台按「出口 IP + 账号」双维度限流，只要一个号撞了
-412，别的号继续猛打只会把这个 IP 一起送进去。所以限速不能写在每个
Job 里各 sleep 各的，得有一份全进程共享的节拍器。

语义：
- set_base()   用户配置的基准间隔（scan.delay 折算）
- wait()       每次真正发请求前调一次，挡住超速的那一发
- slow_down()  撞墙了就翻倍并强制冷却，冷静期过完自动放行
- relax()      连续成功够多就往基准收，避免一次抖动永久变慢
"""
from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_base = 0.0            # 基准间隔（用户配置决定）
_interval = 0.0        # 当前生效间隔，撞墙会被临时抬高
_last = 0.0            # 上一次放行的时刻（单调时钟）
_streak = 0            # 连续成功计数
_penalty_until = 0.0   # 撞墙后的强制冷却截止时刻

MAX_INTERVAL = 3.0
RECOVER_AFTER = 20


def set_base(seconds: float) -> None:
    """设置基准间隔；配置改小时立刻生效，改大时不打断当前节拍。"""
    global _base, _interval
    with _lock:
        _base = max(0.0, float(seconds or 0))
        if _interval < _base:
            _interval = _base


def base() -> float:
    with _lock:
        return _base


def current() -> float:
    with _lock:
        return _interval


def wait() -> None:
    """阻塞到允许发下一个请求。"""
    global _last
    while True:
        with _lock:
            now = time.monotonic()
            if now < _penalty_until:
                sleep_for = _penalty_until - now
            else:
                sleep_for = (_last + _interval) - now
                if sleep_for <= 0:
                    _last = now
                    return
        time.sleep(min(sleep_for, 0.5))


def slow_down(seconds: float = 0.0) -> float:
    """撞墙：间隔翻倍 + 可选强制冷却，返回新的间隔。"""
    global _interval, _streak, _penalty_until
    with _lock:
        _interval = min(MAX_INTERVAL, max(_interval * 2, _base + 0.2, 0.5))
        _streak = 0
        if seconds > 0:
            _penalty_until = time.monotonic() + float(seconds)
        return _interval


def relax() -> None:
    """顺利：连续成功够多就往基准收一档。"""
    global _interval, _streak
    with _lock:
        if _interval <= _base:
            return
        _streak += 1
        if _streak >= RECOVER_AFTER:
            _streak = 0
            _interval = max(_base, _interval * 0.7)


def reset() -> None:
    global _interval, _streak, _penalty_until, _last
    with _lock:
        _interval = _base
        _streak = 0
        _penalty_until = 0.0
        _last = 0.0


def snapshot() -> dict:
    """给界面/日志看的当前状态。"""
    with _lock:
        return {
            "base": _base,
            "interval": _interval,
            "streak": _streak,
            "penalty": max(0.0, _penalty_until - time.monotonic()),
        }
