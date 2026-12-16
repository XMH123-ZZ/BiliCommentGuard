"""数据库 / 缓存垃圾的位置选择与移动。

- 数据库：把当前 bcg.db 用 SQLite backup API 拷到新目录，老库改名留底
  （bcg.db.bak-时间戳），指针数据/库里记下新目录，运行中的 DB 实例切到新文件。
- 缓存与垃圾（covers / emotes / pictures 目录 + audit_*.csv）：搬到新目录，
  同样写位置指针；之后所有读写都走新位置。

移动前后都不用重启：调用方（设置页）负责先停掉正在跑的任务。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from . import housekeeping, store


def db_location() -> Path:
    """当前数据库目录（设置页展示用）。"""
    return store.db_dir()


def cache_location() -> Path:
    """当前缓存与垃圾目录（设置页展示用）。"""
    return store.cache_dir()


def _merge_move(src: Path, dst: Path) -> int:
    """把 src 目录里的内容挪到 dst（同名文件覆盖、目录递归合并），返回文件数。"""
    moved = 0
    dst.mkdir(parents=True, exist_ok=True)
    for child in list(src.iterdir()):
        target = dst / child.name
        if child.is_dir():
            moved += _merge_move(child, target)
        else:
            try:
                os.replace(child, target)
            except OSError:
                if target.exists():
                    try:
                        target.unlink()
                    except OSError:
                        pass
                shutil.move(str(child), str(target))
            moved += 1
    try:
        src.rmdir()
    except OSError:
        pass
    return moved


def move_cache(dst_folder: Path | str) -> dict[str, Any]:
    """把缓存/审计搬到新目录。返回 {from, to, files, dirs}。"""
    src = store.cache_dir()
    try:
        dst = Path(dst_folder).expanduser().resolve()
    except OSError:
        dst = Path(dst_folder).expanduser()
    dst = store.ensure_not_c(dst, "缓存与垃圾目录")
    if dst == src:
        return {"from": str(src), "to": str(dst), "files": 0, "dirs": 0, "same": True}
    # 不能把缓存搬进缓存自己里面
    inside = False
    try:
        if dst != src:
            dst.relative_to(src)
            inside = True
    except ValueError:
        inside = False
    if inside:
        raise ValueError(f"不能把缓存移动到它自己的子目录里：{dst}")
    dst.mkdir(parents=True, exist_ok=True)
    moved_files = 0
    moved_dirs = 0
    for name in housekeeping.CACHE_DIRS:
        s = src / name
        if not s.exists():
            continue
        d = dst / name
        if s.resolve() == d.resolve():
            continue
        moved_files += _merge_move(s, d)
        moved_dirs += 1
    for audit in sorted(src.glob(housekeeping.AUDIT_GLOB)):
        target = dst / audit.name
        if audit.resolve() == target.resolve():
            continue
        shutil.move(str(audit), str(target))
        moved_files += 1
    store.set_cache_dir(dst)
    return {"from": str(src), "to": str(dst), "files": moved_files,
            "dirs": moved_dirs, "same": False}


def move_database(db: Any, dst_folder: Path | str) -> dict[str, Any]:
    """把正在用的数据库搬到新目录并切过去。返回 {from, to, backup}。"""
    src = Path(db.path).expanduser()
    try:
        src = src.resolve()
    except OSError:
        pass
    try:
        dst_dir = Path(dst_folder).expanduser().resolve()
    except OSError:
        dst_dir = Path(dst_folder).expanduser()
    dst_dir = store.ensure_not_c(dst_dir, "数据库目录")
    dst = dst_dir / store.DB_NAME
    if dst == src:
        store.set_db_dir(dst_dir)
        return {"from": str(src), "to": str(dst), "backup": "", "same": True}
    if not src.exists():
        raise FileNotFoundError(f"当前数据库文件不存在：{src}")
    dst_dir.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(f"目标位置已经有 {store.DB_NAME}：{dst}")

    db.close()
    try:
        # SQLite backup API：把 WAL 里还没落盘的内容也一起带过去，不直接拷文件
        with closing(sqlite3.connect(str(src))) as s:
            with closing(sqlite3.connect(str(dst))) as d:
                s.backup(d)
    except Exception:
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        db.relocate(src)
        raise

    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = src.with_name(f"{src.name}.bak-{stamp}")
    try:
        os.replace(src, backup)
        # 老库的临时文件跟着改名，别留在原位置让人误会
        for suffix in ("-wal", "-shm"):
            side = src.with_name(src.name + suffix)
            if side.exists():
                try:
                    os.replace(side, backup.with_name(backup.name + suffix))
                except OSError:
                    pass
    except OSError:
        # 老库改不了名（可能还被别的进程占着）：撤回新文件，继续用老位置
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        db.relocate(src)
        raise

    db.relocate(dst)
    store.set_db_dir(dst_dir)
    return {"from": str(src), "to": str(dst), "backup": str(backup), "same": False}