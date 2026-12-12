"""平台接口封装（只依赖 HTTP 层，不依赖第三方 SDK）。

覆盖本工具需要的全部动作：
- 账号信息 / 稿件列表
- 视频信息（含 UP 主 mid，用于归属校验）
- 评论游标分页（一级 + 楼中楼）
- 删除评论 / 举报评论
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from .http import API_ROOT, MEMBER_REFERER, BiliError, Session


# 评论区类型代码：1=视频稿件 11=相簿 12=专栏 17=动态
TYPE_VIDEO = 1
TYPE_ARTICLE = 12
TYPE_DYNAMIC = 17

# ----------------------------------------------------------------------
# 旧版「公共页码分页接口」的阶梯冷却已随公共通道一起删除。
# 保留这个空函数只是因为界面在换号 / 登录成功后还会调它。
# ----------------------------------------------------------------------
def reset_paged_channel() -> None:
    """兼容旧调用：现在只有一条读取通道，没有冷却需要清。"""
    return None


# ----------------------------------------------------------------------
# 全局限流闸门：两条通道都吃 412 时，说明是这个 IP 打太密了，
# 不能继续硬打——越打越久，最后什么都拉不到。
# ----------------------------------------------------------------------
_RISK_HITS = 0
_RISK_RESET_AT = 0.0
_RISK_WAITS = (45, 90, 180)          # 第 1/2/3 次撞墙的等待秒数
_RISK_FORGET_SEC = 900               # 15 分钟没再撞墙就清零计数


def note_risk() -> int:
    """记一次被拒，返回这次该停多少秒（0 = 本轮该放弃）。"""
    global _RISK_HITS, _RISK_RESET_AT
    now = time.time()
    if now > _RISK_RESET_AT:
        _RISK_HITS = 0
    _RISK_HITS += 1
    _RISK_RESET_AT = now + _RISK_FORGET_SEC
    if _RISK_HITS > len(_RISK_WAITS):
        return 0
    return _RISK_WAITS[_RISK_HITS - 1]


def risk_hits() -> int:
    if time.time() > _RISK_RESET_AT:
        return 0
    return _RISK_HITS


def clear_risk() -> None:
    global _RISK_HITS, _RISK_RESET_AT
    _RISK_HITS = 0
    _RISK_RESET_AT = 0.0


@dataclass
class Comment:
    rpid: int
    oid: int
    uid: int
    uname: str
    content: str
    ctime: int = 0
    likes: int = 0
    parent: int = 0
    root: int = 0
    rcount: int = 0
    level: int = 0
    is_top: bool = False
    replies: list["Comment"] = field(default_factory=list)
    # 媒体：平台表情（代码 -> 图片地址）与评论配图（图片地址列表）
    emots: dict[str, str] = field(default_factory=dict)
    pictures: list[str] = field(default_factory=list)
    # 只有管理端通道才带：这条评论属于哪条稿件
    bvid: str = ""
    title: str = ""
    # 楼中楼层级：root 是这一串的根评论，parent 是被直接回复的那条，
    # dialog 是会话串 id（直接回根时等于 root）。floor 是楼层号。
    floor: int = 0
    root_text: str = ""          # 根评论正文（显示「回复谁」用）
    root_uname: str = ""         # 根评论作者
    parent_uname: str = ""       # 被直接回复的人（楼中楼里「回复 @xx」就是他）

    @property
    def is_sub(self) -> bool:
        return self.parent != 0 and self.parent != self.rpid

    @property
    def reply_to(self) -> str:
        """这一条是在回谁：楼中楼返回被回复者昵称，一级评论返回空串。"""
        if not self.is_sub:
            return ""
        return self.parent_uname or self.root_uname


@dataclass
class VideoInfo:
    bvid: str
    aid: int
    title: str = ""
    owner_mid: int = 0
    owner_name: str = ""
    reply_count: int = 0
    pubdate: int = 0
    danmaku_count: int = 0      # stat.danmaku：导出 CSV 的「弹幕」列用


# ----------------------------------------------------------------------
# 账号
# ----------------------------------------------------------------------
def get_nav(session: Session) -> dict[str, Any]:
    """登录态与账号信息。未登录时 code=-101 会抛 BiliError。"""
    data = session.request(f"{API_ROOT}/x/web-interface/nav", retries=2, expect=0)
    if not data.get("isLogin"):
        raise BiliError(-101, "未登录或 Cookie 已失效")
    return {
        "mid": int(data.get("mid", 0)),
        "uname": data.get("uname", ""),
        "level": data.get("level_info", {}).get("current_level", 0),
        "vip": bool(data.get("vipStatus")),
        "money": data.get("money", 0),
    }


def get_video_info(session: Session, bvid: str) -> VideoInfo:
    data = session.request(
        f"{API_ROOT}/x/web-interface/view", params={"bvid": bvid}, retries=3
    )
    owner = data.get("owner") or {}
    stat = data.get("stat") or {}
    return VideoInfo(
        bvid=data.get("bvid", bvid),
        aid=int(data.get("aid", 0)),
        title=data.get("title", ""),
        owner_mid=int(owner.get("mid", 0)),
        owner_name=owner.get("name", ""),
        reply_count=int(stat.get("reply", 0)),
        pubdate=int(data.get("pubdate", 0)),
        danmaku_count=int(stat.get("danmaku", 0)),
    )


def list_own_videos(session: Session, mid: int, page: int = 1,
                    page_size: int = 30) -> list[dict[str, Any]]:
    """自己账号的投稿列表。"""
    params = {
        "mid": mid,
        "ps": page_size,
        "pn": page,
        "order": "pubdate",
        "index": 0,
        "platform": "web",
        # 以下几个空占位是接口要求的固定参数
        "dm_img_list": "[]",
        "dm_img_str": "V2ViR0wgMS4wIChPcGVuR0wgRVMgMi4wKVNXR0wgMS4wIChDaHJvbWl1bSAxMjQuMC4wLjAp",
        "dm_cover_img_str": "QU5HTEUgKE5WSURJQSwgTlZJRElBIEdlRm9yY2UgUlRYIDMwNjAgTGFwdG9wIEdQVS",
        "dm_img_inter": '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}',
    }
    data = None
    # 该接口偶尔返回空包，重试两次通常就好
    last: Exception | None = None
    for attempt in range(3):
        try:
            data = session.signed_get(f"{API_ROOT}/x/space/wbi/arc/search", params)
            break
        except BiliError as exc:
            last = exc
            if exc.code not in (-1, -352, -509):
                raise
            time.sleep(1.2 * (attempt + 1))
    if data is None:
        raise last or BiliError(-1, "稿件列表拉取失败")
    vlist = ((data.get("list") or {}).get("vlist")) or []
    out: list[dict[str, Any]] = []
    for item in vlist:
        out.append({
            "bvid": item.get("bvid", ""),
            "aid": int(item.get("aid", 0)),
            "title": item.get("title", ""),
            "comment": int(item.get("comment", 0)),
            # 列表里弹幕数字段名与稿件管理页不同（
            # 逐条一致，50/50），排行直接用它，不额外发请求
            "danmaku": int(item.get("video_review", 0)),
            "play": int(item.get("play", 0)),
            "created": int(item.get("created", 0)),
            "length": item.get("length", ""),
            "pic": item.get("pic", ""),          # 封面原图，界面裁成缩略图用
        })
    return out


# ----------------------------------------------------------------------
# 评论
# ----------------------------------------------------------------------
# 评论 attr 是位掩码（实测置顶评论 attr=2）。不同接口给的位不一致，
# 所以置顶这条同时认 attr 位和 reply_control.is_top，两个有一个就算。
COMMENT_ATTR_TOP = 2


def _parse_comment(raw: dict[str, Any], oid: int,
                   parent: int = 0, root: int = 0) -> Comment:
    member = raw.get("member") or {}
    content = raw.get("content") or {}
    control = raw.get("reply_control") or {}
    attr = _to_int(raw.get("attr"))
    is_top = bool(control.get("is_top")) or bool(attr & COMMENT_ATTR_TOP)
    return Comment(
        rpid=int(raw.get("rpid", 0)),
        oid=oid,
        uid=int(raw.get("mid", 0)),
        uname=str(member.get("uname", "")),
        content=str(content.get("message", "")),
        ctime=int(raw.get("ctime", 0)),
        likes=int(raw.get("like", 0)),
        parent=int(raw.get("parent", 0) or parent),
        root=int(raw.get("root", 0) or root),
        rcount=int(raw.get("rcount", 0)),
        level=int((member.get("level_info") or {}).get("current_level", 0)),
        is_top=is_top,
        floor=_to_int(raw.get("floor")),
        emots=_parse_emots(content),
        pictures=_parse_pictures(content),
    )


def _parse_emots(content: dict[str, Any]) -> dict[str, str]:
    """评论里的平台表情：{"[doge]": "https://i0.hdslb.com/...png"}。"""
    raw = content.get("emote") or content.get("emots") or {}
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for code, item in raw.items():
            url = ""
            if isinstance(item, dict):
                url = str(item.get("url") or item.get("gif_url") or "")
            elif isinstance(item, str):
                url = item
            if code and url:
                out[str(code)] = url
    return out


def _parse_pictures(content: dict[str, Any]) -> list[str]:
    """评论配图：只留图片地址，顺序保持原样。"""
    out: list[str] = []
    for item in content.get("pictures") or []:
        if isinstance(item, dict):
            src = item.get("img_src") or item.get("img_src_min") or ""
        else:
            src = str(item or "")
        if src:
            out.append(str(src))
    return out


# ----------------------------------------------------------------------
# 评论读取：走账号自己的评论管理通道
# ----------------------------------------------------------------------
# 2026-12-09 起不再碰公共评论区接口（/x/v2/reply、/x/v2/reply/main、
# /x/v2/reply/reply）。实测理由：
# - 另一条通道在部分网络环境下不稳定，且翻页有硬上限
# - 公共楼中楼接口 /x/v2/reply/reply 对「评论区已关闭」的老稿件返回 12002
# - 公共接口拿不到「根评论已被删、但回复还在」的孤儿回复：
#   同一稿件实测 21 条楼中楼里，公共接口只给 11 条（另外 10 条的 root 已删，查它返回 12006）
# 评论管理通道：
# - order=1 严格时间倒序（实测 75 条 74/74 对降序，跨页无重复 rpid）
# - total 是精确总数（一级 + 楼中楼混合），ps 上限 50（ps>=60 直接返回非 JSON 错误体）
# - 只返回当前登录账号自己的稿件；别人的稿件 total=0（这类稿件本来就被归属校验跳过）
# - 每条自带 bvid / title / oid
UP_MODE_ORDER = {2: 1, 3: 2, 4: 3}     # 旧 mode 语义 → 通道的排序值


def list_comments(session: Session, oid: int, cursor: Any = 0, page_size: int = 20,
                  type_code: int = TYPE_VIDEO, mode: int = 2,
                  with_top: bool = True,
                  include_sub: bool = True) -> tuple[list[Comment], Any, int]:
    """拉一页评论：一级评论和楼中楼一起返回。

    Returns:
        (comments, next_cursor, total)
        next_cursor 是「已翻过的页数」，0 表示到底了。

    cursor 沿用旧语义：正整数 = 已翻页数；0 / 空串 = 从第一页开始。
    with_top 只是为了兼容旧调用签名——通道不区分置顶（置顶评论不在列表里）。
    include_sub=False 时把楼中楼过滤掉，只留一级评论。
    """
    page_no = int(cursor) + 1 if isinstance(cursor, int) and cursor > 0 else 1
    ps = max(1, min(int(page_size), UP_COMMENT_PS_MAX))
    params: dict[str, Any] = {
        "pn": page_no,
        "ps": ps,
        "order": UP_MODE_ORDER.get(int(mode), UP_ORDER_TIME),
        "oid": oid,
        "type": type_code,
    }
    data = session.request(f"{API_ROOT}/x/v2/reply/up/fulllist", params=params,
                           retries=2, fast_fail=True,
                           headers={"Referer": MEMBER_REFERER})
    page = data.get("page") or {}
    total = int(page.get("total", 0) or 0)
    raw_list = data.get("list") or []

    seen: set[int] = set()
    comments: list[Comment] = []
    for raw in raw_list:
        rpid = int(raw.get("rpid", 0) or 0)
        if not rpid or rpid in seen:
            continue
        if not include_sub and int(raw.get("root", 0) or 0) > 0:
            continue                      # 楼中楼（root>0），按调用方要求过滤掉
        seen.add(rpid)
        comments.append(_parse_up_comment(raw))

    next_cursor: Any = page_no
    if not raw_list or (total and page_no * ps >= total):
        next_cursor = 0
    return comments, next_cursor, total



# ----------------------------------------------------------------------
# 评论管理通道
# ----------------------------------------------------------------------
# 实测（2026-12）：
# - GET /x/v2/reply/up/mainlist  只返回一级评论，total 精确
# - GET /x/v2/reply/up/fulllist  一级 + 楼中楼一起返回，是 mainlist 的超集
#   实测 mainlist 577 条 ⊂ fulllist 936 条（577 一级 + 359 楼中楼），跨 249 个稿件
# - ps 上限 50（ps>=60 直接返回非 JSON 错误体），单页 50 条、19 页 7.8 秒拉完
# - 每条都带 bvid / title / oid，不需要先拉稿件列表，也不用逐个稿件翻页
# - 评论区已被关闭的老稿件（公共接口 /x/v2/reply/reply 返回 12002）这里照样能拿到
# - order：1=按发布时间倒序（增量扫描用）2=按点赞倒序 3=按回复数倒序
# - 生效的筛选：type（1 视频 / 12 专栏 / 14 音频）、oid、bvid、keyword（内容搜索）、
#   is_garbage=1（隐藏/垃圾评论）；is_hidden / elec / sort 等参数实测无效
UP_COMMENT_PS_MAX = 50
UP_ORDER_TIME = 1
UP_ORDER_LIKE = 2
UP_ORDER_REPLY = 3


def _parse_up_comment(raw: dict[str, Any]) -> Comment:
    com = _parse_comment(raw, int(raw.get("oid", 0) or 0))
    com.bvid = str(raw.get("bvid", "") or "")
    com.title = str(raw.get("title", "") or "")
    # 楼中楼层级：root_info 是这串的根评论，parent_info 是被直接回复的那条
    for key, uname_attr, text_attr in (
        ("root_info", "root_uname", "root_text"),
        ("parent_info", "parent_uname", ""),
    ):
        info = raw.get(key) or {}
        if not isinstance(info, dict):
            continue
        uname = str((info.get("member") or {}).get("uname", "") or "")
        if uname:
            setattr(com, uname_attr, uname)
        if text_attr:
            text = str((info.get("content") or {}).get("message", "") or "")
            if text:
                setattr(com, text_attr, text)
    # 直接回根评论时 parent_info 就是根，两者同名，没区别
    return com


def list_up_comments(session: Session, pn: int = 1, ps: int = UP_COMMENT_PS_MAX,
                     order: int = UP_ORDER_TIME, type_code: int | None = None,
                     oid: int | None = None, bvid: str = "", keyword: str = "",
                     is_garbage: int = 0,
                     root: int | None = None) -> tuple[list[Comment], int, int]:
    """账号自己的评论列表（一次跨全部稿件）。

    Returns:
        (comments, total, 当前页号)

    传 oid + root 就是取某条评论下的楼中楼（实测 total 正好等于 rcount）。
    """
    params: dict[str, Any] = {"pn": pn, "ps": min(int(ps), UP_COMMENT_PS_MAX),
                              "order": order}
    if type_code:
        params["type"] = type_code
    if oid:
        params["oid"] = oid
    if bvid:
        params["bvid"] = bvid
    if keyword:
        params["keyword"] = keyword
    if is_garbage:
        params["is_garbage"] = is_garbage
    if root:
        params["root"] = root

    data = session.request(f"{API_ROOT}/x/v2/reply/up/fulllist", params=params,
                           retries=2, fast_fail=True,
                           headers={"Referer": MEMBER_REFERER})
    page = data.get("page") or {}
    total = int(page.get("total", 0) or 0)
    out: list[Comment] = []
    seen: set[int] = set()
    for raw in data.get("list") or []:
        rpid = int(raw.get("rpid", 0))
        if not rpid or rpid in seen:
            continue
        seen.add(rpid)
        out.append(_parse_up_comment(raw))
    return out, total, int(page.get("num", pn) or pn)


# ----------------------------------------------------------------------
# 弹幕（弹幕管理通道）
# ----------------------------------------------------------------------
# 实测（2026-12）：
#
# 主力：弹幕管理页自己的接口
#   - 必须同时传 oid（cid，不是 aid）+ type，否则 -400「请求错误」
#   - page.total 是精确总数，深翻 pn 到 1000 也不撞墙（没有评论那种 5000 硬限）
#   - ps 上限 1000（ps=2000 直接 -400），实测 ps=50/100/500/1000 都能用
#   - 只能查自己的稿件：查别人的 cid 返回 -403「访问权限不足」
#   - 每条带 aid / bvid / title / uname / ctime / progress / mode / color
#
# 跨稿件：弹幕管理页的「最近弹幕」接口
#   - 不用传 oid，一次跨全部稿件；data.total_items 是精确总数
#   - ps 上限 200（ps>=500 直接返回空 data）
#   - 字段比 dm/search 多了 cover / uface / relation / is_elec
#
# 不要用的两条（实测有硬顶，会漏数据）：
#   - /x/v1/dm/list.so      XML 老接口，head 里写死 maxlimit，实测单视频最多给
#                           3,600 条（弹幕 16.9 万的视频只给 3,600 = 2.1%）
#   - /x/v2/dm/web/seg.so   播放器分段接口（protobuf，每段 360 秒），服务端会按
#                           热度裁剪：同一批视频覆盖率 37.2% / 49.7% / 81.9% / 90.6%
#                           不等，另一条签名版通道结果完全一样
#   这两条只适合做兜底，拿不到全量。
DM_SEARCH_PS_MAX = 1000
DM_RECENT_PS_MAX = 200
DM_REFERER = "https://member.bilibili.com/platform/danmaku/manage"

# /x/v2/dm/edit/state 的 state 字段：不是「动作」而是状态机
DM_STATE_DELETE = 1
DM_STATE_PROTECT = 2
DM_STATE_NORMAL = 3


@dataclass
class Danmaku:
    """一条弹幕。dmid 是弹幕自己的 id（删除时用它），oid 是分 P 的 cid。"""
    dmid: int
    oid: int                 # cid（分 P），删除接口要这个
    aid: int = 0             # 稿件 aid
    bvid: str = ""
    title: str = ""
    uid: int = 0
    uname: str = ""
    content: str = ""
    ctime: int = 0
    progress: int = 0        # 出现时间点（毫秒）
    mode: int = 0            # 1=滚动 4=底部 5=顶部
    color: int = 0
    fontsize: int = 0
    pool: int = 0
    state: int = 0
    like_count: int = 0
    # 属性位集合（dm/search 给的是 "16,21" 这种逗号串）。
    # 位 1 = 保护弹幕：平台官方「UP主管控工具手册」写明「被保护弹幕会被置顶
    # 不会被其它弹幕覆盖」——所以保护就是置顶，删掉等于删 UP 主自己的置顶。
    attrs: tuple[int, ...] = ()

    @property
    def protected(self) -> bool:
        return DM_ATTR_PROTECT in self.attrs


# 实测（2026-12-08）：把一条弹幕 state 改成 2（保护）后，dm/search 里它的
# attrs 从 "16,21" 变成 "1,16,21"；改回 3（普通）又变回 "16,21"。
DM_ATTR_PROTECT = 1


def _parse_attrs(value: Any) -> tuple[int, ...]:
    """弹幕 attrs 可能是 "16,21" / [16, 21] / 16，统一成 int 元组。"""
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",") if p.strip()]
    elif isinstance(value, (list, tuple, set)):
        parts = list(value)
    elif value is None:
        return ()
    else:
        parts = [value]
    out: list[int] = []
    for p in parts:
        try:
            out.append(int(p))
        except (TypeError, ValueError):
            continue
    return tuple(out)


def _to_int(value: Any, default: int = 0) -> int:
    """宽松转 int：平台有些字段会混着给字符串 / 浮点 / None。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_color(value: Any) -> int:
    """弹幕颜色两条通道给的形式不一样：

    - /x/v2/dm/search（api 域）给十进制整数，如 16777215
    - /x/web/danmu/recent（member 域）给十六进制字符串，如 "ffffff"

    统一成十进制整数。实测踩过：直接 int("ffffff") 会 ValueError。
    """
    if isinstance(value, str):
        text = value.strip().lstrip("#")
        if not text:
            return 0
        try:
            return int(text, 16)
        except ValueError:
            return 0
    return _to_int(value)


def _parse_danmaku(raw: dict[str, Any]) -> Danmaku:
    """dm/search 与 recent 的字段名基本一致，个别差异在这里抹平。"""
    dmid = raw.get("id_str") or raw.get("id") or 0
    try:
        dmid = int(dmid)
    except (TypeError, ValueError):
        dmid = 0
    # recent 用 playtime（秒，浮点），dm/search 用 progress（毫秒）
    progress = raw.get("progress")
    if progress is None:
        playtime = raw.get("playtime") or 0
        try:
            progress = int(float(playtime) * 1000)
        except (TypeError, ValueError):
            progress = 0
    return Danmaku(
        dmid=dmid,
        oid=_to_int(raw.get("oid")),
        aid=_to_int(raw.get("aid")),
        bvid=str(raw.get("bvid", "") or ""),
        title=str(raw.get("title", "") or raw.get("p_title", "") or ""),
        uid=_to_int(raw.get("mid")),
        uname=str(raw.get("uname", "") or ""),
        content=str(raw.get("msg", "") or ""),
        ctime=_to_int(raw.get("ctime")),
        progress=_to_int(progress),
        mode=_to_int(raw.get("mode")),
        color=_to_color(raw.get("color")),
        fontsize=_to_int(raw.get("fontsize", raw.get("font_size", 0))),
        pool=_to_int(raw.get("pool")),
        state=_to_int(raw.get("state")),
        like_count=_to_int(raw.get("like_count")),
        attrs=_parse_attrs(raw.get("attrs")),
    )


def list_video_danmaku(session: Session, oid: int, pn: int = 1,
                       ps: int = DM_SEARCH_PS_MAX,
                       keyword: str = "") -> tuple[list[Danmaku], int, int]:
    """某个分 P（cid）下的弹幕——弹幕管理页那条接口。

    Returns:
        (danmaku, total, 当前页号)

    oid 传的是 cid（分 P id），不是 aid。查别人的稿件会返回 -403。
    """
    params: dict[str, Any] = {
        "oid": oid,
        "type": TYPE_VIDEO,
        "pn": pn,
        "ps": min(int(ps), DM_SEARCH_PS_MAX),
    }
    if keyword:
        params["keyword"] = keyword
    data = session.request(f"{API_ROOT}/x/v2/dm/search", params=params,
                           retries=2, fast_fail=True,
                           headers={"Referer": DM_REFERER})
    page = data.get("page") or {}
    total = int(page.get("total", 0) or 0)
    out: list[Danmaku] = []
    seen: set[int] = set()
    for raw in data.get("result") or []:
        dm = _parse_danmaku(raw)
        if not dm.dmid or dm.dmid in seen:
            continue
        seen.add(dm.dmid)
        out.append(dm)
    return out, total, int(page.get("num", pn) or pn)


def list_recent_danmaku(session: Session, pn: int = 1,
                        ps: int = DM_RECENT_PS_MAX) -> tuple[list[Danmaku], int, int]:
    """跨全部稿件的最近弹幕（member 域）。

    Returns:
        (danmaku, total_items, 当前页号)

    ps 上限 200，超过直接返回空 data。total_items 是精确总数。
    """
    from .http import MEMBER_ROOT

    params = {"pn": pn, "ps": min(int(ps), DM_RECENT_PS_MAX)}
    data = session.request(f"{MEMBER_ROOT}/x/web/danmu/recent", params=params,
                           retries=2, fast_fail=True,
                           headers={"Referer": DM_REFERER})
    total = int(data.get("total_items", 0) or 0)
    out: list[Danmaku] = []
    seen: set[int] = set()
    for raw in data.get("list") or []:
        dm = _parse_danmaku(raw)
        if not dm.dmid or dm.dmid in seen:
            continue
        seen.add(dm.dmid)
        out.append(dm)
    return out, total, int(data.get("page", pn) or pn)


def get_video_cids(session: Session, bvid: str) -> tuple[int, list[int], int]:
    """拿稿件的 aid / 全部分 P 的 cid / 时长（秒）。拉弹幕前要用它枚举分 P。

    走管理端自己的分 P 接口，**不用**公开的
    /x/web-interface/view——用户明确要求只走 UP 主专用接口。

    实测（2026-12-08）返回结构：
        data.archive = {aid, bvid, title, state, mid, videos, ...}
        data.part_list = [{cid, part_id, part_name, status, dm_active,
                           dm_modified, duration}, ...]

    cid 与公开 view 接口的 pages[].cid 完全一致（单分 P 1 个、5 分 P 5 个已核对），
    另外多了 dm_active（该分 P 弹幕是否开启）。
    """
    from .http import MEMBER_ROOT

    data = session.request(f"{MEMBER_ROOT}/x/web/archive/parts",
                           params={"bvid": bvid}, retries=3,
                           headers={"Referer": DM_REFERER})
    archive = data.get("archive") or {}
    parts = data.get("part_list") or []
    # part_list 实测可能给出公开 view 接口没有的分 P（剪辑合并过的稿件，
    # view 只给 1 个 cid 而这里给 2 个），所以这条比公开接口全。
    # 顺手去重：真重复了会白扫一遍同一批弹幕。
    cids: list[int] = []
    for p in parts:
        cid = int(p.get("cid", 0) or 0)
        if cid and cid not in cids:
            cids.append(cid)
    # duration 取各分 P 之和，archive 里没有总时长字段
    duration = sum(int(p.get("duration", 0) or 0) for p in parts)
    return int(archive.get("aid", 0) or 0), cids, duration


# ----------------------------------------------------------------------
# 稿件管理通道
# ----------------------------------------------------------------------
ARCHIVE_REFERER = "https://member.bilibili.com/platform/upload/video/frame"
ARCHIVE_PS_MAX = 50          # 实测 ps=100 会被服务端压回 10 条，按 50 翻页最稳


def list_own_archives(session: Session, pn: int = 1, ps: int = ARCHIVE_PS_MAX,
                      status: str = "pubed", keyword: str = ""
                      ) -> tuple[list[dict[str, Any]], int]:
    """稿件管理列表：一次给出每个稿件的互动数据。

    实测（2026-12-08）返回结构：
        data.arc_audits = [{Archive:{aid,bvid,title,duration,ptime,cover,...},
                            stat:{view,danmaku,reply,favorite,coin,share,like,...},
                            cid_list:[...], Videos:[...]}, ...]
        data.page = {pn, ps, count}      # count 是该状态下的稿件总数

    和公开列表接口的差别：
    - 这条是 member 域的 UP 主接口，能按状态筛（pubed 已发布 / is_pubing 进行中 /
      not_pubed 未通过 / all 全部）
    - 互动数据更全：弹幕、评论、播放、点赞、投币、收藏、分享都有
    - 弹幕数 stat.danmaku 与公开列表的 video_review 逐条核对过，50/50 一致

    Returns:
        (稿件列表, 该状态下的稿件总数)
    """
    from .http import MEMBER_ROOT

    params: dict[str, Any] = {
        "status": status,
        "pn": max(1, int(pn)),
        "ps": max(1, min(int(ps), ARCHIVE_PS_MAX)),
    }
    if keyword:
        params["keyword"] = keyword
    data = session.request(f"{MEMBER_ROOT}/x/web/archives", params=params,
                           retries=2, headers={"Referer": ARCHIVE_REFERER})
    page = data.get("page") or {}
    out: list[dict[str, Any]] = []
    for item in data.get("arc_audits") or []:
        arc = item.get("Archive") or {}
        stat = item.get("stat") or {}
        out.append({
            "bvid": arc.get("bvid", ""),
            "aid": int(arc.get("aid", 0) or 0),
            "title": arc.get("title", ""),
            "cover": arc.get("cover", ""),
            "duration": int(arc.get("duration", 0) or 0),
            "ptime": int(arc.get("ptime", 0) or 0),
            "danmaku": int(stat.get("danmaku", 0) or 0),
            "comment": int(stat.get("reply", 0) or 0),
            "play": int(stat.get("view", 0) or 0),
            "like": int(stat.get("like", 0) or 0),
            "coin": int(stat.get("coin", 0) or 0),
            "favorite": int(stat.get("favorite", 0) or 0),
            "share": int(stat.get("share", 0) or 0),
            "cids": [int(c) for c in (item.get("cid_list") or []) if c],
        })
    return out, int(page.get("count", 0) or 0)


def list_all_archives(session: Session, status: str = "pubed"
                      ) -> tuple[list[dict[str, Any]], int, str]:
    """一次把全部已发布稿件拉完，字段直接对齐稿件表要用的那套键名。

    稿件表原来走公开列表接口：ps 上限 30、344 个稿件要翻
    12 页，页间还要 sleep，实测 20 秒以上。这里改走稿件管理接口：
    ps 上限 50，344 个稿件 7 页，**实测 3.36 秒**。

    字段映射（稿件表 / 排行 / 导出共用的键名）：
        cover  -> pic       封面地址（缩略图由 cover.py 加 CDN 参数）
        duration -> length  秒数；cover.parse_duration 认整数
        ptime  -> created   发布时间戳
        stat.reply -> comment，其余互动数据原样保留

    Returns:
        (稿件列表, 接口给的总数, 备注)。备注非空表示中途被拒，只拿到一部分。
    """
    items: list[dict[str, Any]] = []
    note = ""
    count = 0
    pn = 1
    try:
        while pn <= 60:
            page, count = list_own_archives(session, pn=pn, ps=ARCHIVE_PS_MAX,
                                            status=status)
            if not page:
                break
            items.extend(page)
            if len(items) >= count or len(page) < ARCHIVE_PS_MAX:
                break
            pn += 1
            time.sleep(0.25)     # 页间喘一口，连发 7 页实测不会触发 412
    except BiliError as exc:
        if not items:
            raise
        # 拉了一半被拒：已拿到的照样用，只是榜单不全
        note = f"只拿到前 {len(items)} 个稿件（{exc.code} {exc.message}）"
    out: list[dict[str, Any]] = []
    for it in items:
        out.append({
            "bvid": it.get("bvid", ""),
            "aid": int(it.get("aid", 0) or 0),
            "title": it.get("title", ""),
            "comment": int(it.get("comment", 0) or 0),
            "danmaku": int(it.get("danmaku", 0) or 0),
            "play": int(it.get("play", 0) or 0),
            "like": int(it.get("like", 0) or 0),
            "coin": int(it.get("coin", 0) or 0),
            "favorite": int(it.get("favorite", 0) or 0),
            "share": int(it.get("share", 0) or 0),
            "created": int(it.get("ptime", 0) or 0),
            "length": int(it.get("duration", 0) or 0),
            "pic": it.get("cover", ""),
        })
    return out, count, note


# ----------------------------------------------------------------------
# 写操作
# ----------------------------------------------------------------------
def delete_comment(session: Session, oid: int, rpid: int,
                   type_code: int = TYPE_VIDEO) -> dict[str, Any]:
    """删除评论。

    合法范围只有两种：自己发的评论，或自己管理的评论区下的评论。
    无权限时平台返回 -403。
    """
    if not session.bili_jct:
        raise BiliError(-111, "缺少 bili_jct（csrf），无法执行删除")
    data = session.request(
        f"{API_ROOT}/x/v2/reply/del",
        data={
            "oid": oid,
            "type": type_code,
            "rpid": rpid,
            "csrf": session.bili_jct,
        },
        method="POST",
        retries=2,
        headers={"Referer": MEMBER_REFERER},
    )
    return data


def report_comment(session: Session, oid: int, rpid: int, reason: int = 1,
                   type_code: int = TYPE_VIDEO) -> dict[str, Any]:
    """举报评论。reason: 1=垃圾广告 2=色情 3=刷屏 4=引战 ...（平台枚举）"""
    if not session.bili_jct:
        raise BiliError(-111, "缺少 bili_jct（csrf），无法举报")
    return session.request(
        f"{API_ROOT}/x/v2/reply/report",
        data={
            "oid": oid,
            "type": type_code,
            "rpid": rpid,
            "reason": reason,
            "content": "",
            "csrf": session.bili_jct,
        },
        method="POST",
        retries=2,
    )


def set_danmaku_state(session: Session, cid: int, dmids: list[int] | int,
                      state: int, type_code: int = TYPE_VIDEO) -> dict[str, Any]:
    """改弹幕状态——删除 / 保护 / 取消保护都走这一条。

    这是弹幕管理页自己用来删弹幕的那条通道。

    state 不是「动作」而是状态机：
        1 = 删除    2 = 保护（credit）    3 = 普通（normal，取消保护）

    dmids 支持逗号分隔批量。

    ⚠️ 返回 code=0 **不能**当作生效的证据：实测传一个完全不存在的 dmid
    （999999999999999）同样返回 {"code":0,"message":"OK"}——接口只校验 csrf，
    不校验 id 是否存在。所以调用方必须回查列表确认，参考 danmaku_exists()。
    """
    if not session.bili_jct:
        raise BiliError(-111, "缺少 bili_jct（csrf），无法操作弹幕")
    if isinstance(dmids, int):
        dmids = [dmids]
    ids = ",".join(str(int(x)) for x in dmids if int(x) > 0)
    if not ids:
        raise BiliError(-400, "没有可操作的弹幕 id")
    return session.request(
        f"{API_ROOT}/x/v2/dm/edit/state",
        data={
            "type": type_code,
            "oid": cid,                 # 注意是 cid（分 P），不是 aid
            "dmids": ids,
            "state": state,
            "csrf": session.bili_jct,
            "csrf_token": session.bili_jct,
        },
        method="POST",
        retries=2,
        headers={"Referer": DM_REFERER, "Origin": "https://member.bilibili.com"},
    )


def delete_danmaku(session: Session, cid: int, dmid: int,
                   type_code: int = TYPE_VIDEO) -> dict[str, Any]:
    """删除一条弹幕（state=1）。

    实测（2026-12-08）：不带 csrf 返回 -111「CSRF 校验失败」；带 csrf 返回
    code=0。用可逆的 state=2/3 交叉验证过接口确实写库——保护后
    `dm/search?select_type=2` 能筛出该 dmid，取消保护后 attrs 从
    "1,16,21" 变回 "16,21"。

    早先这里写的是 `/x/v2/dm/del` / `/x/dm/del`，实测两个都不存在（HTTP 404
    + HTML），交接文档第 4.5 节记的也是错的——删除不走独立接口。
    """
    return set_danmaku_state(session, cid, dmid, DM_STATE_DELETE, type_code)


def danmaku_exists(session: Session, cid: int, dmid: int,
                   max_pages: int = 20) -> bool:
    """回查某条弹幕是否还在——删除后必须用它确认，不能信 code=0。

    翻页找 dmid；找到就返回 True，翻完或超页数上限返回 False。
    """
    want = int(dmid)
    for pn in range(1, max_pages + 1):
        batch, total, _ = list_video_danmaku(session, cid, pn=pn,
                                             ps=DM_SEARCH_PS_MAX)
        if any(dm.dmid == want for dm in batch):
            return True
        if not batch or pn * DM_SEARCH_PS_MAX >= total:
            break
    return False


def confirm_danmaku_deleted(session: Session, cid: int, dmid: int,
                            attempts: int = 3, first_wait: float = 1.5) -> bool:
    """删除后确认弹幕真的没了。返回 True = 确认已删除。

    **删除是异步的**：实测请求返回 code=0 后约 1.1 秒弹幕才从列表消失，
    立刻回查必然误判成「没删掉」。所以这里先等再查，仍在就翻倍等待重试。

    为什么非要回查不可：接口只校验 csrf，不校验 dmid 是否存在——传一个
    完全不存在的 id 同样返回 {"code":0,"message":"OK"}。光看返回值会被骗。
    """
    wait = first_wait
    for _ in range(max(1, attempts)):
        time.sleep(wait)
        if not danmaku_exists(session, cid, dmid):
            return True
        wait *= 2
    return False

