# -*- coding: utf-8 -*-
"""提交前隐私自检：扫仓库里有没有不该公开的东西。

用法（在仓库根目录）：
    python tools/check_privacy.py            # 扫工作区
    python tools/check_privacy.py --staged   # 只扫 git 已暂存的文件

退出码 0 = 没发现问题；1 = 有命中，先处理再提交。
不读 data/、dist/、build/、shots/ —— 这些本来就被 .gitignore 挡住了。
"""
from __future__ import annotations

import io
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {"__pycache__", "build", "dist", "data", "shots", ".git", ".venv"}

PATTERNS = [
    ("疑似 Cookie 值", re.compile(r"SESSDATA\s*[=:]\s*[A-Za-z0-9%]{10,}|bili_jct\s*[=:]\s*[0-9a-f]{20,}", re.I)),
    ("疑似密钥", re.compile(r"sk-[A-Za-z0-9]{16,}")),
    ("私有绝对路径", re.compile(r"[A-Za-z]:\\\\?(?:Users|DevTools)\\\\?[A-Za-z0-9_.-]+")),
    ("飞书/内网文档", re.compile(r"[\w-]+\.feishu\.cn|[\w-]+\.larksuite\.com")),
    ("内网 IP", re.compile(r"\b(?:10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b")),
    ("手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("疑似真实 BV 号", re.compile(r"BV1(?=[A-Za-z0-9]{9})(?![xX]{2}411c7mD)[A-Za-z0-9]{9}")),
]

# 这些是明确写成占位的假值，扫描时跳过；别往里加真实数据。
ALLOW = (
    "BV1xxxxxxxxx",          # 全 x 占位
    "BV1xx411c7mD",          # 统一占位稿件
    "SESSDATA=abc",          # 假 Cookie，测解析用
    "13900001111",           # 占位手机号，测「联系方式」规则
    "13800001111",
    "13800138000",
    # 作者主动公开的在线说明地址（人像图标跳转用），不是私有文档；别往里加别的
    "ecnv48v1cvx6.feishu.cn/wiki/Fa1KwwTPtiZVVTkm7wFcoO3Vnpg",
)

TEXT_EXT = (".py", ".md", ".json", ".txt", ".bat", ".vbs", ".spec", ".toml", ".cfg", ".ini", ".yml", ".yaml")


def staged_files() -> list[str]:
    out = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
                         cwd=ROOT, capture_output=True, text=True).stdout
    return [x.strip() for x in out.splitlines() if x.strip()]


def walk_files() -> list[str]:
    got = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if fn.endswith(TEXT_EXT):
                got.append(os.path.relpath(os.path.join(dirpath, fn), ROOT))
    return got


def main() -> int:
    files = staged_files() if "--staged" in sys.argv else walk_files()
    total = 0
    for rel in files:
        if not rel.endswith(TEXT_EXT):
            continue
        try:
            src = io.open(os.path.join(ROOT, rel), encoding="utf-8", errors="replace").read()
        except Exception:
            continue
        for i, line in enumerate(src.splitlines(), 1):
            if any(a in line for a in ALLOW):
                continue
            for name, pat in PATTERNS:
                if pat.search(line):
                    print(f"[{name}] {rel}:{i}\n    {line.strip()[:160]}")
                    total += 1
    print(f"\n合计命中: {total}")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
