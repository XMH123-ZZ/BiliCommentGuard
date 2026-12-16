# -*- coding: utf-8 -*-
"""数据目录的「先看我」说明。

每次启动都在数据目录根下维护一份 `00_先看我_数据目录说明.txt`：
- 文件被用户误删，下次启动自动补回；
- 数据库 / 缓存目录被移到别处时，说明文件里的实际位置跟着更新；
- 软件自带的缓存 / 旧审计清理不会碰这个文件，也不会碰核心文件。
"""
from __future__ import annotations

from pathlib import Path

from . import store

GUIDE_NAME = "00_先看我_数据目录说明.txt"
GUIDE_VERSION = "v2"

# 不能删的核心文件（只用于提示和测试，软件不会去动它们）
CORE_FILES = ("bcg.db", "config.json", "keywords.txt")
# 缓存目录：删了会自动重建
CACHE_DIRS = ("covers", "emotes", "pictures")
# 过程文件 / 目录：可以清旧，但正在用的不能删
PROCESS_ITEMS = ("review", "cli", "reports", "audit_*.csv")


def guide_text(data_dir: Path | str | None = None) -> str:
    data = Path(data_dir) if data_dir is not None else store.app_dir()
    try:
        db_dir = store.db_dir()
    except Exception:
        db_dir = data
    try:
        cache_dir = store.cache_dir()
    except Exception:
        cache_dir = data
    lines = [
        "评论区管家 · 数据目录说明",
        "=" * 44,
        f"说明版本：{GUIDE_VERSION}（软件每次启动自动检查，删了会自动补回）",
        "",
        f"当前数据目录：{data}",
    ]
    if db_dir != data:
        lines.append(f"数据库实际位置：{db_dir}")
    if cache_dir != data:
        lines.append(f"缓存实际位置：{cache_dir}")
    lines += [
        "",
        "【核心 · 勿删】删了会丢记录、丢词库或要重新登录：",
        "  bcg.db           主数据库：评论/弹幕、判定、白名单、删除记录都在里面",
        "  config.json      软件设置和登录 Cookie（明文保存，千万别发给别人）",
        "  keywords.txt     自定义关键词词库，删了自加的词就没了",
        "",
        "【过程文件 · 可清旧，正在用的别删】",
        "  review\\          AI 复核交换区（手动/自动分开，互不覆盖）：",
        "    manual\\        手动分片 in_manual_*.jsonl → *_out.jsonl（数据页手动导出全部未处理行）",
        "    auto\\          自动分片 in_auto_*.jsonl → *_out.jsonl（按扫描先后逐片跑完）",
        "                   doubao_status.json / ai_review_status.json 是进度标记；",
        "                   已回采的旧分片可以清，等待回采的不能删",
        "  cli\\last.json    最近一次命令行/自动化运行结果，下次运行会重写",
        "  reports\\         自动生成的日报/周报，删了会重新生成",
        "  audit_YYYYMM.csv 删除审计流水，按月一个；建议保留，可按天数清旧",
        "",
        "【缓存与备份 · 可删，缓存会自动重建】",
        "  covers\\          稿件封面缓存",
        "  emotes\\          表情缓存",
        "  pictures\\        评论配图缓存",
        "  bcg.db.bak-*     移动/切换数据库时自动留的旧库备份；确认主库正常后可删",
        "",
        "【软件自带清理会动什么】",
        "  「立即清理缓存」只清 covers / emotes / pictures；",
        "  「清理旧审计」只清超过保留天数的 audit_*.csv；",
        "  bcg.db、config.json、keywords.txt、review 目录、本说明文件都不会被清理。",
        "",
        "整个 data 文件夹拷走就能换机器；里面含 Cookie 和真实评论，别上传网盘或仓库。",
        "",
    ]
    return "\n".join(lines)


def ensure_guide(data_dir: Path | str | None = None,
                 force: bool = False) -> Path | None:
    """确保数据目录里有最新的说明文件；失败不影响主流程，返回路径或 None。"""
    try:
        data = Path(data_dir) if data_dir is not None else store.app_dir()
        data.mkdir(parents=True, exist_ok=True)
        path = data / GUIDE_NAME
        text = guide_text(data)
        if not force and path.exists():
            try:
                if path.read_text(encoding="utf-8-sig").replace("\r\n", "\n") == text:
                    return path
            except OSError:
                pass
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8-sig", newline="\r\n") as fh:
            fh.write(text)
        tmp.replace(path)
        return path
    except OSError:
        return None


def core_status(data_dir: Path | str | None = None) -> dict[str, bool]:
    """核心文件是否都在（界面可用来提示用户别误删）。"""
    data = Path(data_dir) if data_dir is not None else store.app_dir()
    return {name: (data / name).exists() for name in CORE_FILES}