"""本地存储：配置、审计日志、增量断点。

全部落在本地 json / csv，不上传任何数据。
"""

from __future__ import annotations

import csv
import json
import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

APP_DIR_NAME = "bili_comment_guard"


def app_dir() -> Path:
    """数据目录。

    - 源码运行：程序目录下的 data/
    - 打包成 exe：exe 同级的 data/（拷走整个文件夹就能换机器）
    - 环境变量 BCG_HOME 可强制指定
    """
    if os.environ.get("BCG_HOME"):
        base = Path(os.environ["BCG_HOME"])
    elif getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent.parent
    target = base / "data"
    target.mkdir(parents=True, exist_ok=True)
    return target


DEFAULT_CONFIG: dict[str, Any] = {
    "account": {
        "sessdata": "",
        "bili_jct": "",
        "buvid3": "",
        "buvid4": "",
        "mid": 0,
        "uname": "",
        "current": 0,             # 当前号 mid；accounts 里认这个
        "auto_verify": True,      # 启动时 + 定时自动校验登录状态
        "verify_interval": 10,    # 定时校验间隔（分钟）
    },
    # 多账号：每项 {mid, uname, sessdata, bili_jct, buvid3, buvid4, last_verify}
    "accounts": [],
    "scan": {
        "page_size": 20,
        "delay_base": 0.6,
        "delay_jitter": 0.4,
        "page_delay": 0.25,      # 页间停顿：游标接口单次只要 100~130ms，0.25 足够稳
        "max_pages": 0,          # 0 = 不限
        "max_retries": 3,
        "include_sub": True,     # 是否连楼中楼一起扫
        "sub_page_size": 20,
        "incremental": True,     # 只扫断点之后的新评论；GUI 可临时全量重扫
    },
    "maintenance": {
        "auto_clean": True,        # 启动时 + 每小时清一次垃圾
        "cache_keep_days": 7,      # 封面/表情/配图缓存留几天
        "audit_keep_days": 90,     # 审计 CSV 留几天（clean_audit 打开才生效）
        "clean_audit": False,      # 默认不动审计，要清自己勾
    },
    "rules": {
        "logic": "any",
        "case_sensitive": False,
        "items": [],
    },
    "whitelist": {
        "uids": [],
        "names": [],
        "rpids": [],
        "case_sensitive": False,
    },
    "delete": {
        "rate_per_minute": 10,
        "daily_limit": 100,
        "dry_run": True,         # 默认只演练，不真删
        "skip_top": True,        # 置顶评论默认不动
        "auto_report_not_owned": False,
    },
    "llm": {
        "enabled": False,
        "provider": "deepseek",  # deepseek/openai/ollama/lmstudio/llamacpp/custom
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "api_key": "",
        "only_when_rule_miss": True,   # 规则没命中时才让 AI 复查
        "batch_size": 30,
    },
    "ui": {
        "window": "1200x920",
        "auto_load_videos": True,
        "language": "auto",      # auto = 跟着系统语言走；也可固定 zh / en
        "show_cover": True,      # 稿件列表是否显示封面缩略图
        "result_columns": [],    # 结果表列顺序（空 = 用代码里的默认顺序）
        "result_hidden": [],     # 结果表被关掉的列
        "auto_translate": False,  # 自动把标题/用户名/评论翻成界面语言
    },
}


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (app_dir() / "config.json")
        self.data: dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self.data = _deep_merge(DEFAULT_CONFIG, raw)
            except Exception:
                # 配置被写坏时先把原文留一份，再退回默认值，
                # 否则用户 Cookie / 规则会悄无声息地没掉
                try:
                    bad = self.path.with_name(
                        f"config.bad_{datetime.now():%Y%m%d_%H%M%S}.json")
                    bad.write_text(self.path.read_text(encoding="utf-8", errors="ignore"),
                                   encoding="utf-8")
                except Exception:
                    pass
                self.data = json.loads(json.dumps(DEFAULT_CONFIG))

        # 首次运行填充内置规则
        if not self.data["rules"]["items"]:
            from .rules import default_rules
            self.data["rules"]["items"] = [r.to_dict() for r in default_rules()]

        # 老配置（单账号 account.*）补成 accounts 列表，凭证不丢
        try:
            from .accounts import migrate_from_single
            if migrate_from_single(self):
                self.save()
        except Exception:
            pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)

    def get(self, path: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, path: str, value: Any) -> None:
        parts = path.split(".")
        node = self.data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value


class AuditLog:
    """CSV 审计日志。每行一条动作，便于事后回溯「为什么删了它」。"""

    HEADER = [
        "时间", "BV号", "oid", "rpid", "UID", "用户名", "评论内容",
        "命中规则", "AI判定", "AI理由", "动作", "结果", "备注",
    ]

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (app_dir() / f"audit_{datetime.now():%Y%m}.csv")
        self._lock = threading.Lock()
        self._ensure_header()

    def _ensure_header(self) -> None:
        if not self.path.exists():
            with self._lock:
                if not self.path.exists():
                    with self.path.open("w", newline="", encoding="utf-8-sig") as fp:
                        csv.writer(fp).writerow(self.HEADER)

    def write(self, row: dict[str, Any]) -> None:
        line = [str(row.get(col, "")) for col in self.HEADER]
        line[0] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            with self.path.open("a", newline="", encoding="utf-8-sig") as fp:
                csv.writer(fp).writerow(line)

    def stats_today(self, action: str = "delete") -> int:
        """统计今天某类动作已执行多少条（用于每日上限）。"""
        today = datetime.now().strftime("%Y-%m-%d")
        count = 0
        if not self.path.exists():
            return 0
        with self.path.open("r", encoding="utf-8-sig") as fp:
            for row in csv.DictReader(fp):
                if not row.get("时间", "").startswith(today):
                    continue
                if action and row.get("动作", "") != action:
                    continue
                if row.get("结果", "") in ("ok", ""):
                    count += 1
        return count


class Checkpoint:
    """增量断点：记录每个 BV 已扫到的位置，避免每次从头拉。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (app_dir() / "checkpoint.json")
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                self.data = {}

    def get(self, key: str) -> dict[str, Any]:
        return self.data.get(key, {})

    def update(self, key: str, **kwargs: Any) -> None:
        with self._lock:
            item = self.data.setdefault(key, {})
            # 值没变就别整文件重写：几百个稿件的增量扫描下，
            # 每页一次全量 JSON 落盘是纯浪费，还会放大坏文件概率
            if all(item.get(k) == v for k, v in kwargs.items()):
                item["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                return
            item.update(kwargs)
            item["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)

    def clear(self, key: str | None = None) -> None:
        with self._lock:
            if key:
                self.data.pop(key, None)
            else:
                self.data = {}
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)

