"""本地存储：配置、审计日志、增量断点。

全部落在本地 json / csv / sqlite，不上传任何数据。

数据目录怎么找（从上往下，第一个命中就用）：

1. 环境变量 ``BCG_HOME``：排程脚本、多实例、单元测试都用它
2. 程序目录下的 ``bcg.home`` 指针：一行文本，换盘符 / 换设备只改这一行
3. 程序目录里已经有 ``data/bcg.db``：便携模式，整个文件夹拷走就能用
4. 这台机器上次用过的目录：exe 被挪走时靠它找回老库，不静默新建空库
5. 安装目录（默认）：程序目录下的 ``data/``，打包后就是 exe 旁边的 data 文件夹

硬性规定：所有数据只允许放非 C 盘。默认目录若落到 C 盘会自动改到有空间
的非 C 盘；手动指定 C 盘的数据目录/数据库/缓存会被直接拒绝。

第 4 条是「搬了 exe 数据也不能丢」的关键：程序目录变了，但上次位置记录
还记着老库，启动时能发现「新位置没有库、旧位置有」，交给 homepick 去问用户。
"""

from __future__ import annotations

import csv
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

APP_DIR_NAME = "bili_comment_guard"   # 老名字，留着给外部脚本认
DATA_DIR_NAME = "data"
DB_NAME = "bcg.db"
POINTER_NAME = "bcg.home"             # 程序目录里的指针文件
LAST_HOME_NAME = "last_home.txt"      # 机器级「上次用的目录」
APP_ROOT_ENV = "BCG_APP_ROOT"         # 覆盖「程序目录」，便携部署和测试用
NO_LAST_ENV = "BCG_NO_LAST_HOME"      # 置 1 就不写上次位置记录（测试用）
ALLOW_C_ENV = "BCG_ALLOW_C_DRIVE"     # 仅单元测试用：C 盘临时目录豁免，正常绝不设置
CONFIG_NAME = "config.json"

_LOCK = threading.Lock()
_resolved: tuple[Path, Path, str] | None = None
_resolved_key: tuple[str, str] | None = None


def _cache_key() -> tuple[str, str]:
    """缓存键。环境变了必须重算 —— 测试、多实例、运行时切目录都靠这个。"""
    return (os.environ.get("BCG_HOME", ""),
            os.environ.get(APP_ROOT_ENV, ""),
            os.environ.get(ALLOW_C_ENV, ""))


def program_root() -> Path:
    """程序目录：打包后是 exe 所在地，源码运行是仓库根。"""
    override = os.environ.get(APP_ROOT_ENV)
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def is_c_path(path: Path | str) -> bool:
    """是否为 C 盘路径（Windows）。"""
    if os.name != "nt":
        return False
    try:
        p = Path(path).expanduser()
        drive, _rest = os.path.splitdrive(os.path.abspath(str(p)))
    except (OSError, ValueError):
        return False
    return drive.rstrip(":\\/").upper() == "C"


def c_guard_enabled() -> bool:
    return os.environ.get(ALLOW_C_ENV) != "1"


def ensure_not_c(path: Path | str, what: str = "数据") -> Path:
    """硬性规定：任何数据不许写到 C 盘。"""
    p = Path(path).expanduser()
    if c_guard_enabled() and is_c_path(p):
        raise ValueError(f"{what}禁止放在 C 盘（硬性规定，所有数据只允许放非 C 盘）：{p}")
    return p


def default_root() -> Path:
    """默认家目录：安装目录本身（打包后是 exe 所在目录，源码运行是仓库根）。

    默认数据放 ``<安装目录>/data``；如果程序装在 C 盘，则自动改到空间最大的
    非 C 盘下的 ``BiliCommentGuard``，绝不让数据落到 C 盘。
    """
    root = program_root()
    if not c_guard_enabled() or not is_c_path(root):
        return root
    import shutil
    import string
    best: Path | None = None
    best_free = -1
    for letter in string.ascii_uppercase:
        if letter == "C":
            continue
        d = Path(f"{letter}:\\")
        try:
            if not d.exists():
                continue
            free = shutil.disk_usage(d).free
        except OSError:
            continue
        if free > best_free:
            best_free = free
            best = d
    if best is None:
        raise OSError("C 盘禁止写入数据，但系统里没有可用的非 C 盘；"
                      "请把程序放到非 C 盘，或设置 BCG_HOME 指向非 C 盘目录。")
    return best / "BiliCommentGuard"


def _split_home(base: Path | str) -> tuple[Path, Path]:
    """家目录 -> (家目录, 数据目录)。

    末尾一级就叫 data 时，认成数据目录本身（很多人习惯直接指到 data），
    别再拼一层 data/data。
    """
    p = Path(base).expanduser()
    if not p.is_absolute():
        p = (program_root() / p)
    p = Path(os.path.abspath(str(p)))
    ensure_not_c(p, "数据目录")
    if p.name.lower() == DATA_DIR_NAME:
        return p.parent, p
    return p, p / DATA_DIR_NAME


def pointer_path() -> Path:
    return program_root() / POINTER_NAME


def read_pointer() -> Path | None:
    """读 bcg.home。不存在、读不出、或指向的目录已经没了，都返回 None。"""
    p = pointer_path()
    if not p.exists():
        return None
    try:
        raw = p.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return None
    for line in raw.splitlines():
        line = line.strip().strip('"')
        if not line or line.startswith("#"):
            continue
        try:
            home, _data = _split_home(line)
        except (OSError, ValueError):
            return None
        return home if home.exists() else None
    return None


def write_pointer(home: Path | str) -> Path:
    """把家目录写进程序目录的 bcg.home（绝对路径，换机器后改这一行）。"""
    home_path, _data = _split_home(home)
    p = ensure_not_c(pointer_path(), "指针文件")
    try:
        home_path.mkdir(parents=True, exist_ok=True)   # 指过去之前先建好，别指向空气
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(home_path) + "\n", encoding="utf-8")
    except OSError as exc:      # Program Files 这类不可写目录
        raise OSError(f"写不了指针文件 {p}：{exc}") from exc
    reset_home_cache()
    return p


def clear_pointer() -> bool:
    p = pointer_path()
    if not p.exists():
        return False
    try:
        p.unlink()
    except OSError:
        return False
    reset_home_cache()
    return True


def _last_home_path() -> Path:
    # 上次位置记录也绝不写 C 盘：放程序目录的上一级（驱动根目录时放默认目录内）
    base = default_root()
    parent = base.parent
    if parent == Path(parent.anchor):
        return base / LAST_HOME_NAME
    return parent / LAST_HOME_NAME


def read_last_home() -> Path | None:
    p = _last_home_path()
    if not p.exists():
        return None
    try:
        line = p.read_text(encoding="utf-8-sig", errors="ignore").strip().strip('"')
    except OSError:
        return None
    if not line:
        return None
    home, _data = _split_home(line)
    return home if home.exists() else None


def remember_home(home: Path) -> None:
    """记下这台机器上次用的目录。测试和 BCG_HOME 模式不写，免得污染真实环境。"""
    if os.environ.get(NO_LAST_ENV) == "1":
        return
    if os.environ.get("BCG_HOME"):
        return
    try:
        p = ensure_not_c(_last_home_path(), "上次位置记录")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(home) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        pass        # 记不住就算了，不能因为它启动失败


def candidates() -> list[dict[str, Any]]:
    """所有候选目录，按优先级排列，带「有没有库」。"""
    out: list[dict[str, Any]] = []

    def add(source: str, home: Path | None, note: str) -> None:
        if home is None:
            return
        home, data = _split_home(home)
        if any(c["home"] == home for c in out):
            return
        out.append({
            "source": source,
            "home": home,
            "data": data,
            "has_db": (data / DB_NAME).exists(),
            "has_config": (data / CONFIG_NAME).exists(),
            "note": note,
        })

    env = os.environ.get("BCG_HOME")
    if env:
        add("env", Path(env), "环境变量 BCG_HOME")
    add("pointer", read_pointer(), "程序目录里的 bcg.home 指针")
    root = program_root()
    if (root / DATA_DIR_NAME / DB_NAME).exists():
        add("portable", root, "程序目录里的 data/bcg.db（便携模式）")
    add("last", read_last_home(), "这台机器上次用过的目录")
    add("default", default_root(), "安装目录 / 非 C 盘默认位置")
    return out


def resolve_home() -> tuple[Path, Path, str]:
    """返回 (家目录, 数据目录, 来源)。结果缓存，但环境变量一变就重算。"""
    global _resolved, _resolved_key
    key = _cache_key()
    if _resolved is not None and _resolved_key == key:
        return _resolved
    with _LOCK:
        if _resolved is not None and _resolved_key == key:
            return _resolved
        env = os.environ.get("BCG_HOME")
        if env:
            home, data = _split_home(env)
            src = "env"
        else:
            ptr = read_pointer()
            if ptr is not None:
                home, data = _split_home(ptr)
                src = "pointer"
            elif (program_root() / DATA_DIR_NAME / DB_NAME).exists():
                home, data = _split_home(program_root())
                src = "portable"
            else:
                home, data = _split_home(default_root())
                src = "default"
        _resolved = (home, data, src)
        _resolved_key = key
        return _resolved


def reset_home_cache() -> None:
    """改完 BCG_HOME / 指针之后调；环境变量本身变了会自动失效，调它更稳。"""
    global _resolved, _resolved_key
    with _LOCK:
        _resolved = None
        _resolved_key = None


def app_dir() -> Path:
    """数据目录。按定位规则解析的结果，进程内缓存。"""
    _home, data, _src = resolve_home()
    try:
        data.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(
            f"数据目录不可写：{data}\n"
            f"C 盘禁止写入任何数据；请把程序放在非 C 盘，或在程序目录放一个 "
            f"{POINTER_NAME} 写上新路径。原始错误：{exc}") from exc
    return data


# 数据库 / 缓存垃圾分开存放时，指针文件放在数据目录里（数据目录本身不变）
DB_DIR_FILE = "db.path"
CACHE_DIR_FILE = "cache.path"


def _read_dir_pointer(name: str) -> Path | None:
    p = app_dir() / name
    if not p.exists():
        return None
    try:
        raw = p.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return None
    for line in raw.splitlines():
        line = line.strip().strip('"')
        if line and not line.startswith("#"):
            try:
                cand = Path(line).expanduser().resolve()
            except OSError:
                cand = Path(line).expanduser()
            try:
                return ensure_not_c(cand, "数据库/缓存目录")
            except ValueError:
                return None
    return None


def _write_dir_pointer(name: str, folder: Path) -> None:
    """写入位置指针；指回默认数据目录时删掉指针，保持默认布局。"""
    default = app_dir().resolve()
    try:
        target = Path(folder).expanduser().resolve()
    except OSError:
        target = Path(folder).expanduser()
    target = ensure_not_c(target, "数据库/缓存目录")
    target.mkdir(parents=True, exist_ok=True)
    p = app_dir() / name
    if target == default:
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
        return
    p.write_text(str(target) + "\n", encoding="utf-8")


def db_dir() -> Path:
    """数据库所在目录：默认数据目录；在设置里移动过就用指针指向的新位置。"""
    p = _read_dir_pointer(DB_DIR_FILE)
    if p is None:
        return app_dir()
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(f"数据库位置不可用：{p}\n{exc}") from exc
    return p


def cache_dir() -> Path:
    """缓存与垃圾（封面/表情/配图/审计 CSV）所在目录；不可用时退回数据目录。"""
    p = _read_dir_pointer(CACHE_DIR_FILE)
    if p is None:
        return app_dir()
    try:
        p.mkdir(parents=True, exist_ok=True)
        return p
    except OSError:
        return app_dir()


def set_db_dir(folder: Path | str) -> None:
    _write_dir_pointer(DB_DIR_FILE, Path(folder))


def set_cache_dir(folder: Path | str) -> None:
    _write_dir_pointer(CACHE_DIR_FILE, Path(folder))


def migrate_data(src_home: Path | str, dst_home: Path | str) -> dict[str, Any]:
    """把老库搬到新位置：拷库 + 拷配置，老库改名留底，绝不直接删。

    用 sqlite3 的 backup API 拷，不复制 .wal/.shm —— 那些是运行中的临时文件，
    直接拷反而可能拼出一个坏库。拷完老库改名成 bcg.db.bak-时间戳。
    """
    import shutil
    import sqlite3
    from contextlib import closing

    _src_home, src = _split_home(src_home)
    _dst_home, dst = _split_home(dst_home)
    src_db, dst_db = src / DB_NAME, dst / DB_NAME
    if not src_db.exists():
        raise FileNotFoundError(f"源目录没有数据库：{src_db}")
    dst.mkdir(parents=True, exist_ok=True)

    copied_bytes = src_db.stat().st_size
    # closing 是必须的：with sqlite3.connect() 只提交事务，不关连接，
    # Windows 下句柄还开着，后面改名 / 删目录会直接报「文件被占用」
    with closing(sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)) as s:
        with closing(sqlite3.connect(dst_db)) as d:
            s.backup(d)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = src_db.with_name(f"{DB_NAME}.bak-{stamp}")
    try:
        src_db.replace(backup)
        for suffix in ("-wal", "-shm"):
            side = src / f"{DB_NAME}{suffix}"
            if side.exists():
                side.unlink()
    except OSError:
        backup = Path("")

    config_copied = False
    src_cfg, dst_cfg = src / CONFIG_NAME, dst / CONFIG_NAME
    if src_cfg.exists() and not dst_cfg.exists():
        try:
            shutil.copy2(src_cfg, dst_cfg)
            config_copied = True
        except OSError:
            config_copied = False

    return {
        "src": str(src),
        "dst": str(dst),
        "bytes": copied_bytes,
        "backup": str(backup) if backup else "",
        "config_copied": config_copied,
    }


def describe_home() -> dict[str, Any]:
    """给界面 / CLI 看的一份说明：现在用哪个、为什么、还有哪些候选。"""
    home, data, src = resolve_home()
    return {
        "home": str(home),
        "data": str(data),
        "source": src,
        "db": str(data / DB_NAME),
        "db_exists": (data / DB_NAME).exists(),
        "pointer": str(pointer_path()),
        "candidates": [
            {k: (str(v) if isinstance(v, Path) else v) for k, v in c.items()}
            for c in candidates()
        ],
    }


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
        "daily_enabled": False,  # 每天自动扫一遍（评论 + 可选弹幕），完事出日报
        "daily_time": "03:00",   # 本地时间 HH:MM
        "daily_danmaku": True,   # 自动扫描时连弹幕一起拉
    },
    # 自动化闭环：扫描/日报由 scan.daily_* 控制，这里控制扫描之后的处理
    "auto": {
        "export_enabled": True,   # 自动分片，导出 AI 复核批次
        "collect_enabled": True,  # 自动回采 AI 回稿并采纳入库
        "delete_enabled": True,   # 自动删除判定不正常的待删行（仍遵守 delete.dry_run）
        "ai_direct": False,       # True=内置 AI 接口直接判定；False=分片等外部 AI 工具
        "ai_tool": "doubao",      # doubao/chatgpt/claude/kimi/qwen/custom
        "ai_tool_name": "",       # 选 custom 时显示的工具名
        "prompt_mode": "full",    # full=全能版；compact=省 token 版
        "batch_size": 200,        # 每个复核分片最多多少条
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

        # 内置规则的正则后来扩过词（如「导流关键词」补了 加主页/➕主页）：
        # 配置里存的如果正是旧版原文（说明用户没自己改过），静默升级并落盘。
        try:
            from .rules import upgrade_pattern
            changed = False
            for item in self.data["rules"].get("items") or []:
                if not isinstance(item, dict):
                    continue
                old_pat = str(item.get("pattern", ""))
                new_pat = upgrade_pattern(str(item.get("name", "")), old_pat)
                if new_pat and new_pat != old_pat:
                    item["pattern"] = new_pat
                    changed = True
            if changed:
                self.save()
        except Exception:
            pass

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
        self.path = path or (cache_dir() / f"audit_{datetime.now():%Y%m}.csv")
        self._lock = threading.Lock()
        self._ensure_header()

    def _ensure_header(self) -> None:
        if not self.path.exists():
            with self._lock:
                if not self.path.exists():
                    try:
                        self.path.parent.mkdir(parents=True, exist_ok=True)
                    except OSError:
                        pass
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

