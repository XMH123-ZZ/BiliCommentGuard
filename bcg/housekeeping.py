"""缓存与垃圾清理：算占用、按天数删缓存、删旧审计。

只动 data 目录下我们自己生成的东西：
- data/covers     稿件封面缩略图的原图缓存
- data/emotes     评论表情缓存
- data/pictures   评论配图缓存
- data/audit_YYYYMM.csv  每次删除动作的审计流水

配置、断点、白名单这些不动。全是纯函数，方便单测。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .store import cache_dir

CACHE_DIRS = ("covers", "emotes", "pictures")
AUDIT_GLOB = "audit_*.csv"


def human_size(size: float) -> str:
    """1234567 → "1.2 MB"。"""
    size = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def dir_size(path: Path) -> int:
    """目录里所有文件的总字节数；目录不存在算 0。"""
    total = 0
    try:
        for item in Path(path).rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def count_files(path: Path) -> int:
    try:
        return sum(1 for item in Path(path).rglob("*") if item.is_file())
    except OSError:
        return 0


def age_days(path: Path, now: float | None = None) -> float:
    """这个文件多久没动过（天）。拿不到 mtime 就当很老，方便被清掉。"""
    now = time.time() if now is None else now
    try:
        return (now - Path(path).stat().st_mtime) / 86400
    except OSError:
        return 9999.0


def cache_usage() -> dict[str, Any]:
    """各缓存目录占了多少：{"covers": {"files": n, "bytes": b}, ..., "total_bytes": b}。"""
    out: dict[str, Any] = {}
    total = 0
    for name in CACHE_DIRS:
        path = cache_dir() / name
        size = dir_size(path)
        out[name] = {"files": count_files(path), "bytes": size}
        total += size
    out["total_bytes"] = total
    return out


def audit_usage() -> dict[str, Any]:
    """审计 CSV 有几个、多大、最老的一份多久了。"""
    folder = cache_dir()
    files = sorted(folder.glob(AUDIT_GLOB))
    total = 0
    oldest = 0.0
    for path in files:
        try:
            total += path.stat().st_size
        except OSError:
            continue
        oldest = max(oldest, age_days(path))
    return {"files": len(files), "bytes": total, "oldest_days": oldest}


def _clean_folder(path: Path, keep_days: float | None, now: float) -> tuple[int, int, int]:
    """删一个目录里的文件，返回 (删掉几个, 释放字节, 失败几个)。"""
    removed = freed = failed = 0
    folder = Path(path)
    if not folder.exists():
        return 0, 0, 0
    for item in list(folder.rglob("*")):
        if not item.is_file():
            continue
        if keep_days is not None and age_days(item, now) < keep_days:
            continue
        try:
            size = item.stat().st_size
            item.unlink()
            removed += 1
            freed += size
        except OSError:
            failed += 1
    return removed, freed, failed


def clean_cache(keep_days: float | None = None, now: float | None = None) -> dict[str, Any]:
    """清缓存。keep_days=None 表示全清，给数字表示只清那么久没动过的。"""
    now = time.time() if now is None else now
    removed = freed = failed = 0
    detail: dict[str, Any] = {}
    for name in CACHE_DIRS:
        r, f, x = _clean_folder(cache_dir() / name, keep_days, now)
        detail[name] = {"files": r, "bytes": f}
        removed += r
        freed += f
        failed += x
    return {"files": removed, "bytes": freed, "failed": failed, "detail": detail}


def clean_audit(keep_days: int, now: float | None = None) -> dict[str, Any]:
    """删掉超过 keep_days 天的审计 CSV；keep_days<=0 表示不删。"""
    now = time.time() if now is None else now
    if not keep_days or keep_days <= 0:
        return {"files": 0, "bytes": 0, "failed": 0}
    folder = cache_dir()
    removed = freed = failed = 0
    for path in sorted(folder.glob(AUDIT_GLOB)):
        if age_days(path, now) < keep_days:
            continue
        try:
            size = path.stat().st_size
            path.unlink()
            removed += 1
            freed += size
        except OSError:
            failed += 1
    return {"files": removed, "bytes": freed, "failed": failed}


def clean_all(keep_days: float | None = None, audit_days: int = 0,
              now: float | None = None) -> dict[str, Any]:
    """一次清干净：缓存 + （可选）旧审计，返回给界面显示的一句话。"""
    cache = clean_cache(keep_days=keep_days, now=now)
    audit = clean_audit(audit_days, now=now) if audit_days else {"files": 0, "bytes": 0, "failed": 0}
    files = cache["files"] + audit["files"]
    freed = cache["bytes"] + audit["bytes"]
    if not files:
        text = "没有需要清理的垃圾"
    else:
        text = f"清掉 {files} 个文件，释放 {human_size(freed)}"
    if cache["failed"] or audit["failed"]:
        text += f"（{cache['failed'] + audit['failed']} 个文件被占用，跳过）"
    return {"files": files, "bytes": freed, "cache": cache, "audit": audit, "text": text}
