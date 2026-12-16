"""无命中行的「可疑」判据 —— 决定哪一条值得送 AI 复核。

约束（照用户口径写死）：
- 不抽样。一条要么送、要么不送，理由必须能被人数出来。
- 只看正文和用户名两项，跨稿件刷屏要库内上下文，由 db.repeat_spam_keys 另算。
- 判据只负责「疑似」，判违规仍然是 AI 的活，所以宁可多送一点，也别漏。

命中任意一条即算可疑，reason 是中文标签，多个用 | 连。
"""

from __future__ import annotations

import re

# 平台自家图床：评论配图、GIF、平台表情都长这样（http://i0.hdslb.com/bfs/...），
# 它们不是「站外链接」，判外链之前先把这类地址抠掉，否则发图评论全被标成外链。
_PLATFORM_URL = re.compile(
    r"(?:https?:)?//(?:[\w-]+\.)*(?:hdslb|biliimg|bilivideo|bilibili)\.(?:com|cn)"
    r"(?:/[^\s]*)?",
    re.I)

# 正文判据：外链 / 拉人 / 换私域
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("联系方式", re.compile(
        r"加\s*[vV微]|微信|薇信|威信|[vV]\s*信|vx|wx|扣扣|企鹅|私聊|私信", re.I)),
    ("手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("二维码", re.compile(r"二维码|扫码|扫一扫")),
    ("群引流", re.compile(r"群号|进群|拉群|粉丝群|交流群|福利群")),
    ("站外引流", re.compile(
        r"看(我)?(的)?(主页|简介|置顶)|主页(有|看)|简介(里|有)|(主页|简介)(里)?有"
        r"|加(?:我|个)?主页|[➕＋]主页")),
)

# 外链判据单独拿：先剥平台图床，再判有没有真外链
_EXTERNAL_LINK = re.compile(
    r"https?://|www\.|\b[\w-]{2,}\.(com|cn|net|top|xyz|vip|cc|me|io|shop)\b",
    re.I)


# 用户名判据：广告号 / 黑产号的命名习惯
_NAME_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("用户名广告", re.compile(
        r"加\s*[vV微]|微信|薇信|vx|wx|扣扣|企鹅|公众号|"
        r"[a-zA-Z]{1,3}\d{6,}|^\d{6,}$", re.I)),
)


def scan(content: str, uname: str = "") -> str:
    """返回可疑标签，空串表示干净。最多留 3 个，够看就行。"""
    c = content or ""
    u = (uname or "").strip()
    out: list[str] = []
    if _EXTERNAL_LINK.search(_PLATFORM_URL.sub(" ", c)):
        out.append("外链")
    for tag, pat in _RULES:
        if pat.search(c):
            out.append(tag)
    for tag, pat in _NAME_RULES:
        if u and pat.search(u):
            out.append(tag)

    seen: set[str] = set()
    keep: list[str] = []
    for t in out:
        if t not in seen:
            seen.add(t)
            keep.append(t)
    return "|".join(keep[:3])


def is_suspect(content: str, uname: str = "") -> bool:
    return bool(scan(content, uname))
