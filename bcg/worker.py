"""任务执行层：扫描与删除。

这一层做的事：
- 归属硬校验、dry-run、限速、指数退避、批量结果结构化
- 『规则 → 动作』闭环，动作是「删除」而不是「举报」

所有任务都跑在独立线程里，用 emit 回调把事件推给 GUI/CLI，
主线程不阻塞，可随时 cancel。
"""

from __future__ import annotations

import random
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from . import api, gate, i18n, translate
from .i18n import tr, trf
from .http import BiliError, Session
from .rules import (Rule, RuleEngine, RuleError, WhiteList, KEYWORD_FILE_NAME,
                    load_keyword_rules, KIND_COMMENT, KIND_DANMAKU)
from .store import AuditLog, Checkpoint, Config, app_dir

# 删除接口返回码语义（依据官方接口文档与实际调用结果归纳）
CODE_OK = 0
CODE_NO_LOGIN = -101
CODE_CSRF = -111
CODE_FORBIDDEN = -403
CODE_NOT_FOUND = -404
CODE_RATE_LIMIT = -509
CODE_CLOSED = 12002
CODE_ALREADY_DELETED = 12022
CODE_RISK = -352

Emit = Callable[[dict[str, Any]], None]

# 判定只有两种，和 db.py 的 V_NORMAL / V_BAD 同一套字面值（库里存的就是这两个词）
V_NORMAL = "正常"
V_BAD = "不正常"


@dataclass
class Row:
    """一条待处理的评论，也是 GUI 表格的一行。"""
    bvid: str
    oid: int
    rpid: int
    uid: int
    uname: str
    content: str
    ctime: int = 0
    likes: int = 0
    is_sub: bool = False
    is_top: bool = False
    is_protected: bool = False                            # 弹幕被 UP 主保护（=置顶）
    reply_to: str = ""                                    # 楼中楼在回复谁
    root_text: str = ""                                   # 根评论正文
    floor: int = 0                                        # 楼层号
    hits: list[str] = field(default_factory=list)
    matched: bool = False
    ai_verdict: str = ""
    ai_reason: str = ""
    skip_reason: str = ""
    action: str = ""
    result: str = ""
    emots: dict[str, str] = field(default_factory=dict)   # 表情代码 -> 图片地址
    pictures: list[str] = field(default_factory=list)     # 评论配图
    account: str = ""                                     # 哪个号扫出来的（多账号轮扫用）
    # ---- 弹幕专用 ----
    kind: str = "comment"                                 # comment / danmaku
    dmid: int = 0                                         # 弹幕 id（删除弹幕用它）
    cid: int = 0                                          # 弹幕所属分 P 的 cid
    progress: int = 0                                     # 弹幕出现时间点（毫秒）
    verdict_fix: str = ""                                 # 导回 CSV 改过的判定，空=按规则算
    # ---- 稿件信息（导出 CSV 用：这条评论/弹幕属于哪个稿件、什么时候发的、多少弹幕）----
    video_title: str = ""
    video_pub: int = 0                                    # 稿件发布 Unix 时间戳
    video_dm: int = 0                                     # 稿件弹幕数
    video_reply: int = 0                                  # 稿件评论数

    @property
    def video_pub_text(self) -> str:
        """发布列：只到天。时间戳按本机时区换算，和界面上「发布」列一个口径。"""
        if not self.video_pub:
            return ""
        try:
            return time.strftime("%Y-%m-%d", time.localtime(self.video_pub))
        except (ValueError, OSError):
            return str(self.video_pub)

    @property
    def account_text(self) -> str:
        """结果表「账号」列：轮扫时这里显示 up 主昵称，单号时留空。"""
        return self.account

    @property
    def media_text(self) -> str:
        """结果表「媒体」列：一眼看出这条评论有没有图/表情。"""
        if self.kind == "danmaku":
            # 弹幕没有图和表情，显示它出现在第几秒
            return f"{self.progress / 1000:.1f}s"
        bits = []
        if self.pictures:
            bits.append(trf("{n}图", n=len(self.pictures)))
        if self.emots:
            bits.append(trf("{n}表情", n=len(self.emots)))
        return "·".join(bits)

    @property
    def pinned(self) -> bool:
        """置顶：评论是 UP 主/楼主置顶，弹幕是保护弹幕（平台会把保护的弹幕置顶）。"""
        return self.is_top or self.is_protected

    @property
    def tag_text(self) -> str:
        """结果表内容列前面那个小标记，一眼看出层级和置顶。

        只用中文和 ASCII：Tk 8.6 对 emoji / 箭头符号渲染不稳，会出豆腐块。
        """
        if self.kind == "danmaku":
            return tr("[置顶] ") if self.is_protected else ""
        if self.is_top:
            return tr("[置顶] ")
        if self.is_sub:
            return (trf("[回复 @{name}] ", name=self.reply_to) if self.reply_to
                    else tr("[楼中楼] "))
        return ""

    @property
    def content_text(self) -> str:
        """表格里实际显示的正文：带上级/置顶标记。"""
        return self.tag_text + self.content.replace("\n", " ")

    @property
    def display_text(self) -> str:
        """显示用正文：开了自动翻译就换成译文，没开/没翻过就是原文。"""
        return translate.t(self.content_text) if self.content else ""

    @property
    def display_raw(self) -> str:
        """不带层级标记的显示正文：表情分段要用这份，否则翻译后表情对不上。"""
        return translate.t(self.content.replace("\n", " "))

    @property
    def display_uname(self) -> str:
        return translate.t(self.uname)

    @property
    def floor_text(self) -> str:
        """「楼层关系」列：这条评论/弹幕处在什么层级。

        评论（管理端通道给的字段）：
        - 一级评论：1级；有 floor 就带上「N楼」
        - 楼中楼：楼中楼 → @被回复的人；有 floor 就带上「N楼」
        - 置顶：前面加「置顶 · 」，置顶和层级是两件事，都要能看出来

        弹幕没有楼层概念（平台弹幕不分层），所以只标「弹幕」，
        被 UP 主保护的（=置顶）标「弹幕 · 置顶」。
        """
        if self.kind == "danmaku":
            return tr("弹幕 · 置顶") if self.is_protected else tr("弹幕")
        if self.is_top:
            base = tr("置顶")
        elif self.is_sub:
            base = trf("楼中楼 → @{name}", name=self.reply_to) if self.reply_to else tr("楼中楼")
        else:
            base = tr("1级")
        if self.floor:
            base = trf("{base} · {n}楼", base=base, n=self.floor)
        return base

    @property
    def ctime_text(self) -> str:
        """「ctime」列：接口给的 Unix 时间戳，按这台机器的本地时区显示。

        接口给的是 UTC 秒数，直接 time.localtime() 换成本机时区（东八区就是北京时间），
        改成 2026-12-10 05:01:04 这种能一眼看懂的格式。导出 CSV 用同一套显示。
        """
        if not self.ctime:
            return ""
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.ctime))
        except (ValueError, OSError):
            return str(self.ctime)

    @property
    def ctime_raw(self) -> str:
        """原始 Unix 时间戳：核对接口数据时还要用，导出 CSV 里单独一列。"""
        return str(self.ctime) if self.ctime else ""

    @property
    def verdict(self) -> str:
        """判定只留两种：正常 / 不正常。
        置顶、白名单、已删除这类「跳过」不算违规，归正常；
        规则命中或 AI 判为可疑，归不正常（细节看「命中规则」列）。
        从 CSV 导回来的判定优先：人工核过的那份说了算。"""
        if self.verdict_fix:
            return self.verdict_fix
        if self.skip_reason:
            return "正常"
        if self.ai_verdict or self.matched:
            return "不正常"
        return "正常"

    @property
    def abnormal(self) -> bool:
        """本次算不算「要处理」：判定=不正常。删除范围与各处计数都只认它。"""
        return self.verdict == "不正常"

    def to_dict(self) -> dict[str, Any]:
        return {
            "bvid": self.bvid, "rpid": self.rpid, "uid": self.uid,
            "uname": self.uname, "content": self.content,
            "hits": "|".join(self.hits), "matched": self.matched,
            "ai": self.ai_verdict, "ai_reason": self.ai_reason,
            "verdict": self.verdict, "skip": self.skip_reason,
        }


def row_from_db(d: dict[str, Any]) -> Row:
    """把库里的一行还原成 Row —— 数据页要拿它去删平台内容。

    删除只需要身份字段（bvid / oid / rpid / cid / dmid / uid / uname），
    其余照抄，缺的用默认值。老库里可能还留着「硬:/软:」前缀，这里顺手剥掉。
    """
    hits = [h for h in str(d.get("hits") or "").split("|") if h]
    hits = [h[2:] if h.startswith(("硬:", "软:")) else h for h in hits]
    # 库里的 verdict 是终值（首判定 / AI / 人工 / CSV 导回都汇到这里），
    # 还原时直接当权威结论用 —— 塞进 ai_verdict 会被属性误判成「不正常」，
    # 因为 ai_verdict 只要非空就代表 AI 判过。曾经因此所有还原行都 abnormal。
    stored = str(d.get("verdict") or "")
    vc = str(d.get("verdict_content") or "")
    return Row(
        bvid=str(d.get("bvid") or ""),
        oid=int(d.get("oid") or 0),
        rpid=int(d.get("rpid") or 0),
        uid=int(d.get("uid") or 0),
        uname=str(d.get("uname") or ""),
        content=str(d.get("content") or ""),
        ctime=int(d.get("ctime") or 0),
        likes=int(d.get("likes") or 0),
        is_sub=bool(d.get("is_sub")),
        is_top=bool(d.get("is_top")),
        is_protected=bool(d.get("is_protected")),
        reply_to=str(d.get("reply_to") or ""),
        floor=int(d.get("floor_no") or 0),
        hits=hits,
        matched=bool(d.get("matched")),
        verdict_fix=stored if stored in (V_NORMAL, V_BAD) else "",
        ai_verdict="不正常" if vc == "不正常" else "",
        ai_reason=str(d.get("ai_reason") or ""),
        skip_reason=str(d.get("skip_reason") or ""),
        action=str(d.get("action") or ""),
        result=str(d.get("result") or ""),
        account=str(d.get("account") or ""),
        kind=str(d.get("kind") or "comment"),
        dmid=int(d.get("dmid") or 0),
        cid=int(d.get("cid") or 0),
        progress=int(d.get("progress") or 0),
        video_title=str(d.get("video_title") or ""),
        video_pub=int(d.get("video_pub") or 0),
        video_dm=int(d.get("video_dm") or 0),
        video_reply=int(d.get("video_reply") or 0),
    )


class Cancelled(Exception):
    pass


class Job:
    # 这类任务用哪一套规则开关：评论任务只装「评论开启」的规则，
    # 弹幕任务（DanmakuScanJob）覆盖成 danmaku。
    ENGINE_KIND = KIND_COMMENT

    def __init__(self, session: Session, config: Config, emit: Emit,
                 checkpoint: Any = None) -> None:
        self.session = session
        self.config = config
        self.emit = emit
        self._stop = threading.Event()
        # 传了 DbCheckpoint 就落 SQLite；不传还是老 JSON，行为不变
        self.checkpoint = checkpoint or Checkpoint()
        self.audit = AuditLog()
        self._owned_cache: dict[str, tuple[bool, api.VideoInfo | None]] = {}
        # 配置里的页间延迟折成全局限速的基准；多账号跑的时候这份节奏是共享的
        try:
            pace = float(self.config.get("scan.page_delay",
                                         self.config.get("scan.delay_base", 0.6)))
            gate.set_base(max(0.15, min(pace, 2.0)))
        except Exception:
            pass

    # ---------------- 基础设施 ----------------
    def cancel(self) -> None:
        self._stop.set()

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise Cancelled()

    def log(self, message: str, level: str = "info") -> None:
        self.emit({"type": "log", "level": level, "message": message})

    def progress(self, current: int, total: int, text: str = "") -> None:
        self.emit({"type": "progress", "current": current,
                   "total": total, "text": text})

    def sleep_delay(self) -> None:
        """页间抖动。

        1.23 之后主力节拍交给全局 gate（所有账号共享一份间隔），
        这里只补一点点随机抖动，免得几个号在同一毫秒对齐打点。
        """
        time.sleep(random.uniform(0.02, 0.12))

    def _sleep(self, seconds: float) -> None:
        """可被「停止」打断的等待。"""
        end = time.time() + max(0.0, seconds)
        while True:
            self._check_stop()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.5, left))

    # ---------------- 页级取数：这一页必须拿到 ----------------
    # 一块读不完就等于那条数据永久漏掉，所以页级失败要退避重试，
    # 而不是「出错就跳下一篇」。三次都失败才交回去，由调用方记 failed。
    PAGE_TRIES = 3
    PAGE_BACKOFF = (3, 8, 20)
    BULK_EMIT = 200          # 每攒这么多行推一次界面

    def _page(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, str]:
        """调一次分页接口，带退避重试。

        Returns:
            (返回值, "") 成功；(None, 错误文本) 三次都失败。

        被拒（-412/-352/-401）会让全局 gate 降速并等 api.note_risk() 给的冷静时间；
        业务性错误（-403 无权限、12002 评论区已关）不浪费重试，直接交回。
        """
        err = ""
        risk_tries = 0
        for attempt in range(self.PAGE_TRIES):
            self._check_stop()
            try:
                value = fn(*args, **kwargs)
            except Cancelled:
                raise
            except BiliError as exc:
                err = str(exc)
                if exc.code in (-412, -352, -401):
                    # 被拒不是「这一页的问题」，是整条通道被临时掐了。
                    # 实测这种掐断是短时的（1~3 分钟自愈），于是分两段冷静：
                    # 先 20 秒（多数情况这一下就过），不行再 90 秒。
                    # 还不行就整轮停手 —— 继续硬打只会把冷却期拖得更长。
                    risk_tries += 1
                    if risk_tries >= self.PAGE_TRIES:
                        self.log(tr('连续被拒绝，这一轮先停下。这条通道是临时掐断的，'
                                    '隔 1~3 分钟再点一次扫描通常就恢复了；'
                                    '急着要数据就换个网络或换个号。'), "error")
                        raise Cancelled()
                    iv = gate.slow_down()
                    wait = 20 if risk_tries == 1 else 90
                    if risk_tries == 1:
                        # 412 有一半是 buvid 上了临时名单，换张脸比干等更有效
                        try:
                            self.session.rotate_fingerprint()
                            self.log(tr('  被拒绝：已换一组会话参数，冷静 20 秒再试'), "warning")
                        except Exception:
                            self.log(tr('  被拒绝：冷静 20 秒再试'), "warning")
                    else:
                        self.log(trf('  还在被拒绝：全场降速到每 {v1:.1f} 秒一个请求，'
                                     '再冷静 {v2} 秒', v1=iv, v2=wait), "warning")
                    self._sleep(wait)
                    continue
                if exc.code == -403:
                    self.log(trf('  无权限（{v1}）：不是自己的稿件，或者这个号看不到这条', v1=err),
                             "warning")
                    return None, err
                if exc.code in (-404, 12002, 12022):
                    return None, err
                gate.slow_down()
                delay = self.PAGE_BACKOFF[min(attempt, len(self.PAGE_BACKOFF) - 1)]
                self.log(trf('  这一页出错（{v1}），{v2} 秒后重试', v1=err, v2=delay), "warning")
                self._sleep(delay)
            except Exception as exc:
                err = str(exc)
                delay = self.PAGE_BACKOFF[min(attempt, len(self.PAGE_BACKOFF) - 1)]
                self.log(trf('  这一页出错（{v1}），{v2} 秒后重试', v1=err, v2=delay), "warning")
                self._sleep(delay)
            else:
                api.clear_risk()
                gate.relax()
                return value, ""
        return None, err or "重试次数用完了"

    def _push(self, buf: list[Row], rows: list[Row], force: bool = False) -> None:
        """攒批推给界面。十万条逐行 emit 会把 Tk 主线程拖死。"""
        if rows:
            buf.extend(rows)
        if buf and (force or len(buf) >= self.BULK_EMIT):
            self.emit({"type": "rows", "data": list(buf)})
            buf.clear()

    # ---------------- 归属校验 ----------------
    def verify_ownership(self, bvid: str, my_mid: int) -> tuple[bool, api.VideoInfo | None, str]:
        if bvid in self._owned_cache:
            cached_owned, cached_info = self._owned_cache[bvid]
            return cached_owned, cached_info, ("" if cached_owned else "无管理权限")
        try:
            info = api.get_video_info(self.session, bvid)
        except BiliError as exc:
            self.log(trf('{v1} 取视频信息失败: {v2}', v1=bvid, v2=tr(str(exc))), "error")
            return False, None, f"取视频信息失败: {exc}"
        owned = info.owner_mid == my_mid
        self._owned_cache[bvid] = (owned, info)
        if not owned:
            msg = (f"{bvid} 不属于当前账号（UP 主 UID={info.owner_mid}，"
                   f"我的 UID={my_mid}），将跳过")
            self.log(msg, "warning")
            return False, info, msg
        return True, info, ""

    # ---------------- 规则 / 白名单 ----------------
    def build_engine(self) -> RuleEngine:
        items = [Rule.from_dict(d) for d in self.config.get("rules.items", [])]
        try:
            items += load_keyword_rules(app_dir() / KEYWORD_FILE_NAME)
        except Exception:  # 词库文件坏了不能连带扫描一起挂
            pass
        return RuleEngine(
            items,
            logic=self.config.get("rules.logic", "any"),
            case_sensitive=bool(self.config.get("rules.case_sensitive", False)),
            kind=self.ENGINE_KIND,
        )

    def build_whitelist(self) -> WhiteList:
        return WhiteList(
            uids=self.config.get("whitelist.uids", []),
            names=self.config.get("whitelist.names", []),
            rpids=self.config.get("whitelist.rpids", []),
            case_sensitive=bool(self.config.get("whitelist.case_sensitive", False)),
        )


# ======================================================================
# 扫描
# ======================================================================
class ScanJob(Job):
    def __init__(self, session: Session, config: Config, emit: Emit,
                 incremental: bool | None = None, account: str = "",
                 skip_ownership: bool = False, checkpoint: Any = None,
                 plan: dict[str, Any] | None = None) -> None:
        super().__init__(session, config, emit, checkpoint=checkpoint)
        # None = 跟随配置；GUI 的「全量重扫」会显式传 False
        self.incremental = incremental
        # 读取范围：since / until 是时间窗（秒），max_rows 是本次最多收多少条。
        # max_rows 跨稿件累计 —— 「读一点，剩下的下次接着读」靠它。
        self.plan = dict(plan or {})
        # 多账号轮扫时，把「这条评论是哪个号扫出来的」带进每行
        self.account = account
        # 轮扫的稿件来自 list_own_videos（本来就是本人的），
        # 再逐个调 view 接口校验归属纯属浪费一次请求，直接跳过
        self.skip_ownership = skip_ownership

    def _make_llm_client(self):
        """开了 AI 复核才去导入 llm 模块。

        llm 会连带导入 requests（约 420 ms），而平时根本用不到，
        放模块顶层等于每次冷启动都白等。
        """
        if not self.config.get("llm.enabled", False):
            return None
        from .llm import (LLMClient, needs_key as llm_needs_key,
                          provider_label as llm_provider_label)
        provider = str(self.config.get("llm.provider", "deepseek"))
        client = LLMClient(
            api_key=str(self.config.get("llm.api_key", "")),
            base_url=self.config.get("llm.base_url", "https://api.deepseek.com"),
            model=self.config.get("llm.model", "deepseek-chat"),
            batch_size=int(self.config.get("llm.batch_size", 30)),
            provider=provider,
        )
        if client.ready:
            self.log(trf('AI 复核已启用：{v1} · 模型 {v2}', v1=llm_provider_label(provider), v2=client.model))
            return client
        if llm_needs_key(provider):
            self.log(trf('开启了 AI 复核但没填 API Key（{v1}），本次只用规则', v1=llm_provider_label(provider)), "warning")
        else:
            self.log(tr('开启了 AI 复核但 Base URL / 模型名没填全，本次只用规则'), "warning")
        return None

    def run(self, targets: list[dict[str, Any]], my_mid: int) -> list[Row]:
        engine = self.build_engine()
        whitelist = self.build_whitelist()
        rows: list[Row] = []

        self.log(tr('评论读取走评论管理通道（一级评论和楼中楼一次返回）'))

        llm_client = self._make_llm_client()

        total = len(targets)
        cap = int(self.plan.get("max_rows") or 0)
        for index, target in enumerate(targets, 1):
            self._check_stop()
            if cap and len(rows) >= cap:
                self.log(trf('已读到本次上限 {n} 条，剩下的下次接着读', n=cap))
                break
            bvid = str(target.get("bvid", "")).strip()
            if not bvid:
                continue
            self.log(trf('[{v1}/{v2}] 开始扫描 {v3}', v1=index, v2=total, v3=bvid))
            self.progress(index - 1, total, f"扫描 {bvid}")

            if self.skip_ownership:
                info = api.VideoInfo(
                    bvid=bvid, aid=int(target.get("aid", 0) or 0),
                    title=str(target.get("title", "")), owner_mid=my_mid,
                    reply_count=int(target.get("comment", 0) or 0),
                    pubdate=int(target.get("created", 0) or 0),
                    danmaku_count=int(target.get("danmaku", 0) or 0),
                )
                if not info.aid:      # 没有 aid 就还是老实查一次
                    owned, info, reason = self.verify_ownership(bvid, my_mid)
                    if not owned or info is None:
                        skip_row = Row(
                            bvid=bvid, oid=0, rpid=0, uid=0, uname="", content="",
                            skip_reason=reason or "无管理权限", account=self.account,
                        )
                        rows.append(skip_row)
                        self.emit({"type": "row", "data": skip_row})
                        continue
            else:
                owned, info, reason = self.verify_ownership(bvid, my_mid)
                if not owned or info is None:
                    skip_row = Row(
                        bvid=bvid, oid=0, rpid=0, uid=0, uname="", content="",
                        skip_reason=reason or "无管理权限", account=self.account,
                    )
                    rows.append(skip_row)
                    self.emit({"type": "row", "data": skip_row})
                    continue

            try:
                cap_left = (cap - len(rows)) if cap else None
                video_rows = self._scan_one(bvid, info, engine, whitelist,
                                            llm_client, cap_left=cap_left)
            except Cancelled:
                raise
            except BiliError as exc:
                if exc.code in (-412, -352, -401):
                    wait = api.note_risk()
                    if not wait:
                        self.log(tr('连续被拒绝，这一轮先停下。平台按 IP 限流，歇 15~30 分钟或换个网络再扫'), "error")
                        raise Cancelled()
                    self.log(trf('{v1} 被拒绝（{v2}），暂停 {v3} 秒再继续', v1=bvid, v2=exc.code, v3=wait), "warning")
                    for _ in range(wait):
                        self._check_stop()
                        time.sleep(1)
                    continue
                self.log(trf('{v1} 扫描出错: {v2}', v1=bvid, v2=tr(str(exc))), "error")
                self.log(traceback.format_exc(), "debug")
                continue
            except Exception as exc:
                self.log(trf('{v1} 扫描出错: {v2}', v1=bvid, v2=tr(str(exc))), "error")
                self.log(traceback.format_exc(), "debug")
                continue
            else:
                api.clear_risk()      # 这一页拿到了，被拒计数清零

            rows.extend(video_rows)
            self.emit({"type": "progress", "current": index,
                       "total": total, "text": trf("完成 {b}", b=bvid)})

        self.log(trf('扫描结束，共 {v1} 条评论', v1=len(rows)))
        return rows

    def _scan_one(self, bvid: str, info: api.VideoInfo,
                  engine: RuleEngine, whitelist: WhiteList,
                  llm_client: LLMClient | None,
                  cap_left: int | None = None) -> list[Row]:
        # 单页上限 50：批量档一律用满，十万条 = 2000 页而不是 5000 页
        ps_conf = int(self.config.get("scan.page_size", 50))
        page_size = (api.UP_COMMENT_PS_MAX if self.plan.get("bulk")
                     else max(1, min(ps_conf, api.UP_COMMENT_PS_MAX)))
        max_pages = int(self.config.get("scan.max_pages", 0))
        include_sub = bool(self.config.get("scan.include_sub", True))
        if self.incremental is None:
            incremental = bool(self.config.get("scan.incremental", True))
        else:
            incremental = bool(self.incremental)
        if self.plan.get("full"):
            incremental = False      # 「全量」= 不看水位，从第一页翻起
        # 时间窗优先于断点：用户指定了区间，就按区间读，不看水位
        p_since = int(self.plan.get("since") or 0)
        p_until = int(self.plan.get("until") or 0)
        cap = int(self.plan.get("max_rows") or 0)
        if cap_left is not None:
            # 「上限」是这一次扫描的总额，不是每个稿件各读这么多。
            # 上层把剩余额度传进来，这里只管把这一稿读到这个额度为止。
            cap = max(0, int(cap_left))
            if cap <= 0:
                return []          # 额度已经用完，这一稿不用再请求
        cp = self.checkpoint.get(bvid)
        # base = 库里存的水位；last_ctime = 这一轮真正的下界。
        # 指定了区间就按区间读、不看水位（和档位语义一致），
        # 但收尾时水位只能往前推 —— 用区间当基准会把水位带回过去，
        # 下次「继续读」就会把老评论再拉一遍。
        base_ctime = int(cp.get("last_ctime", 0)) if incremental else 0
        last_ctime = base_ctime
        if p_since:
            last_ctime = p_since
        # 页码书签只在「同一区间 + 上次没读完」时有效。
        # 区间换过还接着旧页码读，等于从半空接一根断掉的线，中间整段会漏。
        # 「全量」档例外：用户明确要重新从头读一遍，书签作废。
        start_pn = 1
        book_pn = int(cp.get("pn") or 0)
        book_origin = int(cp.get("origin") or 0)
        book_ps = int(cp.get("ps") or 0)
        # 页码还绑着「每页多少条」：ps 一换，同一个 pn 指向的数据就变了，
        # 接着读会错位。0 = 老书签没记 ps，宽一点放行。
        if (not self.plan.get("full") and book_pn > 1
                and not bool(cp.get("done", 1))
                and book_origin == p_since
                and book_ps in (0, page_size)):
            start_pn = book_pn
            self.log(trf('  {v1} 从第 {v2} 页接着读（上次断在这里，前面不重复拉）',
                         v1=bvid, v2=start_pn))
        if p_since:
            st_s = time.strftime("%Y-%m-%d", time.localtime(p_since))
            st_e = (time.strftime("%Y-%m-%d", time.localtime(p_until))
                    if p_until else "现在")
            self.log(trf('  {v1} 按时间窗读：{v2} ~ {v3}', v1=bvid, v2=st_s, v3=st_e))
        if last_ctime:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(last_ctime))
            self.log(trf('  {v1} 沿用断点：只扫 {v2} 之后的新评论（要重扫全部，把档位切到「全量（从头读）」）', v1=bvid, v2=stamp))

        rows: list[Row] = []
        buf: list[Row] = []                       # 批量推界面的缓冲
        seen_keys: set[tuple[int, int]] = set()   # 跨页/楼中楼去重
        skipped_old = 0
        cursor = start_pn - 1
        page = start_pn - 1
        done = False
        failed = ""
        cut_by_pages = False
        all_count = 0

        while not done:
            self._check_stop()
            if max_pages and page >= max_pages:
                cut_by_pages = True
                break
            page += 1
            got, err = self._page(
                api.list_comments, self.session, info.aid, cursor=cursor,
                page_size=page_size, mode=2, include_sub=include_sub,
            )
            if got is None:
                # 这一页三次都没拿到：已经读到的照旧保留，书签停在上一页，
                # 下次从这一页重来（库里有 key 唯一约束，重读不会重复记）。
                failed = err or "这一页没拿到"
                self.log(trf('  {v1} 第{v2}页三次都没拿到（{v3}），先停在这里，下次从这一页接着读',
                             v1=bvid, v2=page, v3=failed), "error")
                page -= 1
                break
            comments, next_cursor, all_count = got
            self.log(trf('  {v1} 第{v2}页：{v3} 条（累计 {v4} / 共 {v5}）',
                         v1=bvid, v2=page, v3=len(comments), v4=len(rows), v5=all_count))
            self.progress(min(page * page_size, all_count or 0), all_count or 0,
                          trf('{v1} 第 {v2} 页', v1=bvid, v2=page))

            # 通道按时间严格倒序返回（一级 + 楼中楼混排），所以「碰到比断点旧的
            # 评论就停」是安全的；楼中楼不再需要单独请求，include_sub 只控制要不要留。
            for idx, com in enumerate(comments):
                key = (com.oid, com.rpid)
                if key in seen_keys:
                    continue          # 同一 rpid 跨页重复时只算一次
                seen_keys.add(key)
                if last_ctime and com.ctime and com.ctime <= last_ctime:
                    if com.is_top:
                        continue      # 置顶不参与早停（这条通道里基本不会有置顶）
                    done = True
                    # 时间倒序：从这条起本页剩下的都是旧评论，一起算进「跳过」，
                    # 不然日志说「跳过 1 条」会让人以为只漏了 1 条
                    skipped_old += len(comments) - idx
                    break
                if p_until and com.ctime and com.ctime > p_until:
                    continue          # 比窗口上界还新，属于「这次不要」
                row = self._judge(com, info.bvid, engine, whitelist, info)
                rows.append(row)
                self._push(buf, [row])
                if cap and len(rows) >= cap:
                    done = True
                    break

            if done or not next_cursor:
                break
            # 读完一页就把书签推到下一页：中途被杀/断网，下次从这一页接着读
            self.checkpoint.update(bvid, pn=page + 1, done=False, origin=p_since,
                                   ps=page_size, title=info.title)
            cursor = next_cursor
            self.sleep_delay()

        self._push(buf, [], force=True)

        if page == 1 and all_count == 0 and not rows:
            self.log(trf('  {v1} 评论管理通道没有返回任何评论（只返回当前账号自己的稿件）', v1=bvid), "warning")

        if (all_count and not self.session.logged_in
                and len(rows) < min(all_count, 20)):
            self.log(
                trf('  {v1} 只取到 {v2} 条，该视频共 {v3} 条。未登录时平台只返回首页少量评论，请先在「账号」页配置 Cookie。', v1=bvid, v2=len(rows), v3=all_count),
                "warning",
            )

        if not rows and skipped_old:
            self.log(
                trf('  {v1} 没有新评论：断点之前的旧评论已跳过 {v2} 条。想重新扫全部就把档位切到「全量（从头读）」。', v1=bvid, v2=skipped_old),
                "warning",
            )

        # 收尾：只有「没失败、没被上限截断」才算这一遍读完，书签归零、水位推到最新。
        # 被上限截断时必须停在本页 —— 这一页后面还有没读的，推到下一页等于永久漏掉。
        newest = max((r.ctime for r in rows if r.ctime), default=0)
        cut_by_cap = bool(cap and len(rows) >= cap)
        if failed:
            self.checkpoint.update(bvid, pn=page + 1, done=False, origin=p_since,
                                   ps=page_size, title=info.title)
            self.log(trf('  {v1} 第 {v2} 页没读成，下次从这一页重来', v1=bvid, v2=page + 1),
                     "warning")
        elif cut_by_cap:
            self.checkpoint.update(bvid, pn=max(1, page), done=False, origin=p_since,
                                   ps=page_size, title=info.title)
            self.log(trf('  {v1} 读到本次上限 {v2} 条，第 {v3} 页还没翻完，'
                         '下次从这一页接着读', v1=bvid, v2=cap, v3=max(1, page)),
                     "warning")
        elif cut_by_pages:
            # 页数上限截断：后面还有没读的，水位一动下次就直接跳过那一段
            self.checkpoint.update(bvid, pn=page + 1, done=False, origin=p_since,
                                   ps=page_size, title=info.title)
            self.log(trf('  {v1} 达到页数上限 {v2} 页，第 {v3} 页之后还没读，'
                         '下次从那里接着读', v1=bvid, v2=max_pages, v3=page + 1),
                     "warning")
        elif newest or page:
            # 水位只能往前推：被「到」卡掉上半截时不推（推了会把没读的那段跳过）
            watermark = base_ctime
            if newest and not p_until:
                watermark = max(newest, base_ctime)
            self.checkpoint.update(
                bvid, last_ctime=watermark,
                pn=0, done=True, origin=p_since, ps=page_size, title=info.title)

        # AI 复核：只对「规则没命中」的评论做，省 token
        if llm_client and rows:
            self._run_llm(rows, engine, llm_client)

        return rows

    def _judge(self, com: api.Comment, bvid: str,
               engine: RuleEngine, whitelist: WhiteList,
               info: api.VideoInfo | None = None) -> Row:
        row = Row(
            bvid=bvid, oid=com.oid, rpid=com.rpid, uid=com.uid,
            uname=com.uname, content=com.content, ctime=com.ctime,
            likes=com.likes, is_sub=com.parent != 0 and com.parent != com.rpid,
            is_top=com.is_top, emots=dict(com.emots), pictures=list(com.pictures),
            reply_to=com.reply_to, root_text=com.root_text, floor=com.floor,
            account=self.account,
            video_title=(info.title if info else "") or com.title,
            video_pub=info.pubdate if info else 0,
            video_dm=info.danmaku_count if info else 0,
            video_reply=info.reply_count if info else 0,
        )
        blocked = whitelist.blocked(com.uid, com.uname, com.rpid)
        if blocked:
            row.skip_reason = blocked
            return row
        result = engine.match(com.content)
        row.matched = result.matched
        row.hits = result.hits
        return row

    def _run_llm(self, rows: list[Row], engine: RuleEngine,
                 llm_client: LLMClient) -> None:
        only_miss = bool(self.config.get("llm.only_when_rule_miss", True))
        candidates = [r for r in rows if (not r.matched if only_miss else True)
                      and not r.skip_reason]
        if not candidates:
            return
        self.log(trf('  AI 复核 {v1} 条评论…', v1=len(candidates)))
        payload = [{"rpid": str(r.rpid), "content": r.content} for r in candidates]
        try:
            result = llm_client.judge(
                payload,
                on_progress=lambda done, total: self.progress(done, total, "AI 判定中"),
            )
        except Exception as exc:
            self.log(trf('AI 复核失败，保持规则结果: {v1}', v1=exc), "warning")
            return

        verdict_map = result.map()
        for row in rows:
            judged = verdict_map.get(str(row.rpid))
            if not judged:
                continue
            if judged.get("is_violation"):
                row.ai_verdict = str(judged.get("category") or "AI判定")
                row.ai_reason = str(judged.get("reason") or "")
                row.matched = True
                if not row.hits:
                    row.hits = ["AI:" + row.ai_verdict]
                self.emit({"type": "update", "data": row})


# ======================================================================
# 扫描（评论管理通道）
# ======================================================================
class UpScanJob(ScanJob):
    """走评论管理通道。

    和 ScanJob 的区别：
    - 不用先拉稿件列表，也不用逐个稿件翻页，一次请求就跨全部稿件
    - 楼中楼跟着主列表一起返回（fulllist 是 mainlist 的超集），不用再补请求
    - 每条评论自带 bvid / title，结果表能直接显示是哪条稿件的
    - total 是精确值，进度条不会虚
    - 评论区已被关闭的老稿件也能拿到（公共接口会返回 12002）

    实测：936 条（577 一级 + 359 楼中楼，跨 249 个稿件）19 页 7.8 秒拉完。

    继承 ScanJob 只是为了让界面上那些 isinstance(job, ScanJob) 的判断
    （停止按钮、结果表刷新）照常工作，run() 是完全重写的。
    """

    CHECKPOINT_KEY = "__UP_AGGREGATE__"

    def __init__(self, session: Session, config: Config, emit: Emit,
                 incremental: bool | None = None, account: str = "",
                 order: int = api.UP_ORDER_TIME, keyword: str = "",
                 is_garbage: int = 0, type_code: int | None = None,
                 checkpoint: Any = None,
                 plan: dict[str, Any] | None = None) -> None:
        super().__init__(session, config, emit, incremental=incremental,
                         account=account, skip_ownership=True,
                         checkpoint=checkpoint, plan=plan)
        self.order = order
        self.keyword = keyword
        self.is_garbage = is_garbage
        self.type_code = type_code

    def run(self, my_mid: int = 0) -> list[Row]:
        engine = self.build_engine()
        whitelist = self.build_whitelist()
        rows: list[Row] = []

        if self.incremental is None:
            incremental = bool(self.config.get("scan.incremental", True))
        else:
            incremental = bool(self.incremental)
        # 只有按时间倒序才能安全地「碰到旧评论就停」
        can_early_stop = incremental and self.order == api.UP_ORDER_TIME
        cp = self.checkpoint.get(self.CHECKPOINT_KEY)
        plan_since = int(self.plan.get("since") or 0)
        plan_until = int(self.plan.get("until") or 0)
        cap = int(self.plan.get("max_rows") or 0)
        # base = 库里存的水位；floor = 这一轮真正的下界。
        # 指定了区间就按区间读、不看水位（和逐稿件通道一致）；
        # 收尾时水位只能往前推，绝不能被区间带回过去。
        base_ctime = int(cp.get("last_ctime", 0)) if can_early_stop else 0
        floor = plan_since or base_ctime
        last_ctime = base_ctime
        if plan_since:
            st_s = time.strftime("%Y-%m-%d", time.localtime(plan_since))
            st_e = (time.strftime("%Y-%m-%d", time.localtime(plan_until))
                    if plan_until else "现在")
            self.log(trf('按时间窗读：{v1} ~ {v2}', v1=st_s, v2=st_e))
        elif last_ctime:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(last_ctime))
            self.log(trf('沿用断点：只收 {v1} 之后的新评论（要重扫全部，把档位切到「全量（从头读）」）', v1=stamp))

        llm_client = self._make_llm_client()

        page_size = int(self.config.get("scan.up_page_size", api.UP_COMMENT_PS_MAX))
        page_size = max(1, min(page_size, api.UP_COMMENT_PS_MAX))
        max_pages = int(self.config.get("scan.max_pages", 0))

        self.log(trf('走评论管理通道（跨全部稿件，含楼中楼，单页 {v1} 条）', v1=page_size))
        if self.keyword:
            self.log(trf('内容关键字筛选：{v1}', v1=self.keyword))
        if self.is_garbage:
            self.log(tr('只看隐藏/垃圾评论'), "warning")

        pn = 1
        total = 0
        seen: set[int] = set()
        buf: list[Row] = []      # 批量推界面
        failed = ""
        cut_by_cap = False
        cut_by_pages = False
        hit_floor = False
        book_pn = int(cp.get("pn") or 0)
        book_ps = int(cp.get("ps") or 0)
        if (not self.plan.get("full") and book_pn > 1
                and not bool(cp.get("done", 1))
                and int(cp.get("origin") or 0) == plan_since
                and book_ps in (0, page_size)):
            pn = book_pn
            self.log(trf('从第 {v1} 页接着读（上次断在这里，前面不重复拉）', v1=pn))
        while True:
            self._check_stop()
            if max_pages and pn > max_pages:
                self.log(trf('达到页数上限 {v1}，停止', v1=max_pages), "warning")
                cut_by_pages = True
                break
            got, err = self._page(
                api.list_up_comments, self.session, pn=pn, ps=page_size,
                order=self.order, type_code=self.type_code,
                keyword=self.keyword, is_garbage=self.is_garbage,
            )
            if got is None:
                failed = err or "这一页没拿到"
                self.log(trf('第 {v1} 页三次都没拿到（{v2}），书签停在这一页，'
                             '下次从这页接着读', v1=pn, v2=failed), "error")
                break
            batch, total, _ = got

            for com in batch:
                if com.rpid in seen:
                    continue
                seen.add(com.rpid)
                if floor and com.ctime and com.ctime <= floor:
                    # 这条接口实测严格按时间倒序（400 条抽样：相邻逆序 0 次，
                    # 楼中楼也按自己的时间排），所以碰到下界就能收工，后面只会更旧。
                    # 按点赞/回复数排序时不能这么干：新评论可能排在很后面。
                    if self.order == api.UP_ORDER_TIME:
                        hit_floor = True
                        break
                    continue
                if plan_until and com.ctime and com.ctime > plan_until:
                    continue          # 比区间上界还新，这次不要
                row = self._judge(com, com.bvid, engine, whitelist)
                rows.append(row)
                self._push(buf, [row])
                if cap and len(rows) >= cap:
                    cut_by_cap = True
                    break

            self.log(trf('  第 {v1} 页：{v2} 条（累计 {v3} / 共 {v4}）', v1=pn, v2=len(batch), v3=len(rows), v4=total))
            self.progress(len(rows), max(total, len(rows)), f"第 {pn} 页")

            if not batch:
                break
            if total and len(seen) >= total:
                break
            if cut_by_cap:
                break
            if hit_floor and self.order == api.UP_ORDER_TIME:
                if plan_since:
                    self.log(trf('已翻到 {v1} 之前的内容，按你选的区间收工',
                                 v1=time.strftime("%Y-%m-%d", time.localtime(plan_since))))
                else:
                    self.log(tr('已翻到断点之前，后面只会更旧，增量扫描结束'))
                break
            # 读完一页就推书签：中途被杀/断网，下次从这一页接着读
            self.checkpoint.update(self.CHECKPOINT_KEY, last_ctime=base_ctime,
                                   pn=pn + 1, done=False, origin=plan_since,
                                   ps=page_size, title="评论管理通道")
            pn += 1
            self.sleep_delay()

        self._push(buf, [], force=True)

        newest = max((r.ctime for r in rows if r.ctime), default=0)
        if failed:
            self.checkpoint.update(self.CHECKPOINT_KEY, last_ctime=base_ctime,
                                   pn=pn, done=False, origin=plan_since,
                                   ps=page_size, title="评论管理通道")
            self.log(trf('书签停在第 {v1} 页，下次从那里接着读', v1=pn), "warning")
        elif cut_by_cap:
            # 上限在一页中间用完：书签必须停在本页，推到下一页等于把这一页剩下的漏掉
            self.checkpoint.update(self.CHECKPOINT_KEY, last_ctime=base_ctime,
                                   pn=pn, done=False, origin=plan_since,
                                   ps=page_size, title="评论管理通道")
            self.log(trf('读到本次上限 {v1} 条，第 {v2} 页还没翻完，'
                         '下次从这一页接着读', v1=cap, v2=pn), "warning")
        elif cut_by_pages:
            # 页数上限截断：后面还有没读的，水位一动下次就直接跳过那一段
            self.checkpoint.update(self.CHECKPOINT_KEY, last_ctime=base_ctime,
                                   pn=pn, done=False, origin=plan_since,
                                   ps=page_size, title="评论管理通道")
            self.log(trf('达到页数上限 {v1} 页，第 {v2} 页之后还没读，'
                         '下次从那里接着读', v1=max_pages, v2=pn), "warning")
        else:
            # 读到底了：书签归零。水位只能往前推 ——
            # 用区间读老评论时不能把水位带回过去；被「到」卡掉上半截时也不动水位。
            watermark = base_ctime
            if newest and self.order == api.UP_ORDER_TIME and not plan_until:
                watermark = max(newest, base_ctime)
            self.checkpoint.update(
                self.CHECKPOINT_KEY,
                last_ctime=watermark,
                pn=0, done=True, origin=plan_since, ps=page_size,
                title="评论管理通道")

        if not rows and plan_since:
            self.log(tr('你选的时间窗里没有评论。'), "warning")
        elif not rows and last_ctime:
            self.log(tr('没有新评论：断点之前的旧评论已全部跳过。想重新扫全部就把档位切到「全量（从头读）」。'), "warning")

        if llm_client and rows:
            self._run_llm(rows, engine, llm_client)

        self.log(trf('扫描结束，共 {v1} 条评论（接口总数 {v2}）', v1=len(rows), v2=total))
        return rows

    def _judge(self, com: api.Comment, bvid: str,
               engine: RuleEngine, whitelist: WhiteList) -> Row:
        row = Row(
            bvid=bvid or com.bvid, oid=com.oid, rpid=com.rpid, uid=com.uid,
            uname=com.uname, content=com.content, ctime=com.ctime,
            likes=com.likes, is_sub=com.parent != 0 and com.parent != com.rpid,
            is_top=com.is_top, emots=dict(com.emots), pictures=list(com.pictures),
            reply_to=com.reply_to, root_text=com.root_text, floor=com.floor,
            account=self.account, video_title=com.title,
        )
        blocked = whitelist.blocked(com.uid, com.uname, com.rpid)
        if blocked:
            row.skip_reason = blocked
            return row
        result = engine.match(com.content)
        row.matched = result.matched
        row.hits = result.hits
        return row

    def _run_llm(self, rows: list[Row], engine: RuleEngine,
                 llm_client: LLMClient) -> None:
        only_miss = bool(self.config.get("llm.only_when_rule_miss", True))
        candidates = [r for r in rows if (not r.matched if only_miss else True)
                      and not r.skip_reason]
        if not candidates:
            return
        self.log(trf('  AI 复核 {v1} 条评论…', v1=len(candidates)))
        payload = [{"rpid": str(r.rpid), "content": r.content} for r in candidates]
        try:
            result = llm_client.judge(
                payload,
                on_progress=lambda done, total: self.progress(done, total, "AI 判定中"),
            )
        except Exception as exc:
            self.log(trf('AI 复核失败，保持规则结果: {v1}', v1=exc), "warning")
            return

        verdict_map = result.map()
        for row in rows:
            judged = verdict_map.get(str(row.rpid))
            if not judged:
                continue
            if judged.get("is_violation"):
                row.ai_verdict = str(judged.get("category") or "AI判定")
                row.ai_reason = str(judged.get("reason") or "")
                row.matched = True
                if not row.hits:
                    row.hits = ["AI:" + row.ai_verdict]
                self.emit({"type": "update", "data": row})


# ======================================================================
# 弹幕扫描（弹幕管理通道）
# ======================================================================
class DanmakuScanJob(ScanJob):
    """拉自己稿件下的弹幕，过同一套规则。

    走弹幕管理页那条接口：
    - total 精确，深翻 pn 到 1000 不撞墙（评论那条公共分页接口有 5000 硬限）
    - ps 上限 1000（ps=2000 直接 -400），单页就能吃掉绝大多数稿件
    - 只能查自己的稿件，查别人的 cid 返回 -403
    - 必须按分 P（cid）逐个拉：oid 传的是 cid，不是 aid

    为什么不走另外两条（实测有硬顶，会漏数据）：
    - /x/v1/dm/list.so       XML 老接口，head 里写死 maxlimit，弹幕 16.9 万的视频
                            只给 3,600 条（2.1%）
    - /x/v2/dm/web/seg.so    播放器分段接口，服务端按热度裁剪，同一批视频覆盖率
                            37.2% / 49.7% / 81.9% / 90.6% 不等，签名版完全一样

    继承 ScanJob 只是为了让界面上 isinstance(job, ScanJob) 的判断（停止按钮、
    结果表刷新）照常工作，run() 是完全重写的。
    """

    # 断点按分 P（cid）分开存：弹幕水位是每个 cid 各自的，共用一个水位会互相压掉。
    # 1.13.1 之前只有一个全局键 __DANMAKU_AGGREGATE__，扫完 A 视频再扫 B 时，
    # B 里比 A 水位旧的弹幕会被整片跳过 —— 这是那次修掉的坑。
    CID_KEY = "__DM__{cid}"
    # 跨稿件「最近弹幕」没有 cid 概念，仍然一条全局水位，但换成独立键名
    RECENT_KEY = "__DM_RECENT__"
    LEGACY_KEY = "__DANMAKU_AGGREGATE__"
    # 弹幕只过「弹幕开启」的那批规则
    ENGINE_KIND = KIND_DANMAKU

    @classmethod
    def cid_key(cls, cid: int) -> str:
        """某个分 P 的断点键。"""
        return cls.CID_KEY.format(cid=int(cid))

    def __init__(self, session: Session, config: Config, emit: Emit,
                 incremental: bool | None = None, account: str = "",
                 keyword: str = "", recent_only: bool = False,
                 checkpoint: Any = None,
                 plan: dict[str, Any] | None = None) -> None:
        super().__init__(session, config, emit, incremental=incremental,
                         account=account, skip_ownership=True,
                         checkpoint=checkpoint, plan=plan)
        self.keyword = keyword
        # True = 只拉跨稿件的最近弹幕（member 域那条），不逐个稿件翻
        self.recent_only = recent_only

    def run(self, targets: list[dict[str, Any]] | None = None,
            my_mid: int = 0) -> list[Row]:
        engine = self.build_engine()
        whitelist = self.build_whitelist()
        rows: list[Row] = []

        if self.incremental is None:
            incremental = bool(self.config.get("scan.incremental", True))
        else:
            incremental = bool(self.incremental)

        if self.recent_only:
            # 跨稿件最近弹幕：只有这一条全局水位是合理的
            cp = self.checkpoint.get(self.RECENT_KEY) or self.checkpoint.get(self.LEGACY_KEY)
            last_ctime = int(cp.get("last_ctime", 0)) if incremental else 0
            if last_ctime:
                stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(last_ctime))
                self.log(trf('沿用断点：只收 {v1} 之后的新弹幕（要重扫全部，把档位切到「全量（从头读）」）', v1=stamp))
            return self._run_recent(engine, whitelist, last_ctime or 0, rows, True)

        if incremental and self.checkpoint.get(self.LEGACY_KEY) and not self._has_cid_checkpoint():
            self.log(tr('检测到旧的全局弹幕断点（1.13.1 之前）：已改成按分 P 记录，'
                        '这一轮会把老弹幕完整拉一次，之后各分 P 各走各的'), "warning")
        return self._run_per_video(targets or [], engine, whitelist, rows, incremental)

    def _has_cid_checkpoint(self) -> bool:
        prefix = self.CID_KEY.split("{")[0]
        return any(str(k).startswith(prefix) for k in getattr(self.checkpoint, "data", {}))

    # ---------------- 逐稿件扫（主力） ----------------
    def _run_per_video(self, targets: list[dict[str, Any]], engine: RuleEngine,
                       whitelist: WhiteList, rows: list[Row],
                       incremental: bool = True) -> list[Row]:
        page_size = int(self.config.get("scan.dm_page_size", api.DM_SEARCH_PS_MAX))
        page_size = max(1, min(page_size, api.DM_SEARCH_PS_MAX))
        max_pages = int(self.config.get("scan.max_pages", 0))
        # 档位（时间窗 / 上限）以前对弹幕完全没生效，这里补上：
        # 和评论通道同一套语义 —— 指定区间就按区间读，不看水位。
        plan_since = int(self.plan.get("since") or 0)
        plan_until = int(self.plan.get("until") or 0)
        cap = int(self.plan.get("max_rows") or 0)
        cut_by_cap = False

        self.log(trf('走弹幕管理通道（按分 P 逐个拉，单页 {v1} 条）', v1=page_size))
        if self.keyword:
            self.log(trf('内容关键字筛选：{v1}', v1=self.keyword))
        if plan_since:
            st_s = time.strftime("%Y-%m-%d", time.localtime(plan_since))
            st_e = (time.strftime("%Y-%m-%d", time.localtime(plan_until))
                    if plan_until else "现在")
            self.log(trf('按时间窗读：{v1} ~ {v2}', v1=st_s, v2=st_e))

        total_targets = len(targets)
        for index, target in enumerate(targets, 1):
            self._check_stop()
            if cut_by_cap:
                break
            bvid = str(target.get("bvid", "")).strip()
            if not bvid:
                continue
            self.log(trf('[{v1}/{v2}] 开始扫弹幕 {v3}', v1=index, v2=total_targets, v3=bvid))
            self.progress(index - 1, total_targets, f"扫弹幕 {bvid}")

            try:
                aid, cids, _duration = api.get_video_cids(self.session, bvid)
            except BiliError as exc:
                self.log(trf('{v1} 取分 P 失败: {v2}', v1=bvid, v2=tr(str(exc))), "error")
                continue
            if not cids:
                self.log(trf('{v1} 没有分 P，跳过', v1=bvid), "warning")
                continue
            if len(cids) > 1:
                self.log(trf('  {v1} 共 {v2} 个分 P，逐个拉', v1=bvid, v2=len(cids)))

            for cid in cids:
                self._check_stop()
                if cut_by_cap:
                    break
                # 每个分 P 读自己的水位：换了视频/分 P，不会拿上一条的水位压下来
                ck = self.cid_key(cid)
                cp = self.checkpoint.get(ck)
                # base = 库里存的水位；floor = 这一轮真正的下界
                base_ctime = int(cp.get("last_ctime", 0)) if incremental else 0
                floor = plan_since or base_ctime
                last_ctime = base_ctime
                if last_ctime and not plan_since:
                    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(last_ctime))
                    self.log(trf('  cid={v1} 沿用断点：只收 {v2} 之后的新弹幕（要重扫全部，把档位切到「全量（从头读）」）', v1=cid, v2=stamp))
                pn = 1
                # 上次断在第几页就从第几页起：这一页之后的都还没读过。
                # 书签绑着区间和页大小，换过档位就不能沿用旧页码。
                book_pn = int(cp.get("pn") or 0)
                if (incremental and book_pn > 1
                        and int(cp.get("origin") or 0) == plan_since
                        and int(cp.get("ps") or 0) in (0, page_size)):
                    pn = book_pn
                    self.log(trf('  cid={v1} 从第 {v2} 页接着读（上次断在这里，前面不重复拉）',
                                 v1=cid, v2=pn))
                seen: set[int] = set()
                cid_rows: list[Row] = []
                buf: list[Row] = []
                complete = False
                while True:
                    self._check_stop()
                    if max_pages and pn > max_pages:
                        self.log(trf('  达到页数上限 {v1}，停止', v1=max_pages), "warning")
                        break
                    got, err = self._page(
                        api.list_video_danmaku, self.session, cid, pn=pn,
                        ps=page_size, keyword=self.keyword,
                    )
                    if got is None:
                        # 这一页三次都没拿到：书签停在原页，下次从这页重来
                        self.log(trf('  cid={v1} 第 {v2} 页三次都没拿到（{v3}），'
                                     '书签停在这一页，下次从这页接着读',
                                     v1=cid, v2=pn, v3=err), "error")
                        break
                    batch, total, _ = got

                    for dm in batch:
                        if dm.dmid in seen:
                            continue
                        seen.add(dm.dmid)
                        # 只跟本分 P 的下界比：`<=` 是刻意的，同一秒的重复弹幕不该重复记
                        if floor and dm.ctime and dm.ctime <= floor:
                            continue
                        if plan_until and dm.ctime and dm.ctime > plan_until:
                            continue          # 比区间上界还新，这次不要
                        row = self._judge_danmaku(dm, engine, whitelist, target)
                        rows.append(row)
                        cid_rows.append(row)
                        self._push(buf, [row])
                        if cap and len(rows) >= cap:
                            cut_by_cap = True
                            break

                    self.log(trf('  cid={v1} 第 {v2} 页：{v3} 条（累计 {v4} / 该分 P 共 {v5}）', v1=cid, v2=pn, v3=len(batch), v4=len(cid_rows), v5=total))
                    self.progress(len(rows), max(total, len(rows)),
                                  f"cid={cid} 第 {pn} 页")

                    if cut_by_cap:
                        # 上限在一页中间用完：书签停在本页，水位不动
                        break
                    # 到底的判定只认「这一页空了」或「累计条数够 total」。
                    # 不能拿 pn*page_size 去比 total：页大小是请求参数，服务端
                    # 不一定按它给满，遇上限截断时会误判成读完，中间那段就漏了。
                    if not batch or (total and len(seen) >= total):
                        complete = True
                        break
                    # 这一页读完了：书签推到下一页。中途被停/断网，下次就从这里起，
                    # 已经落库的行靠 key 唯一约束去重，不会重复记。
                    # 注意只推页号、不碰水位：水位的语义是「这之前全读完了」，
                    # 没翻到底就不能动，否则中间那段会被永久跳过。
                    self.checkpoint.update(ck, pn=pn + 1, done=False,
                                           origin=plan_since, ps=page_size)
                    pn += 1
                    self.sleep_delay()

                self._push(buf, [], force=True)

                # 只有翻到底才推进这个分 P 的水位。页数上限 / 单页报错停下的那轮，
                # 中间段还没扫到，水位一动下次就直接跳过那段，等于永久漏数据。
                if complete:
                    newest = max((r.ctime for r in cid_rows if r.ctime), default=0)
                    # 书签归零 = 这个分 P 这一遍读完了，下次只看新的；
                    # 水位只能往前推，用区间读老弹幕时不能把水位带回过去
                    self.checkpoint.update(
                        ck,
                        last_ctime=max(newest, base_ctime),
                        pn=0, done=True, origin=plan_since, ps=page_size,
                        title=f"弹幕管理 cid={cid}")
                    if len(cid_rows):
                        self.log(trf('  cid={v1} 读完：本轮 {v2} 条，书签归零', v1=cid, v2=len(cid_rows)))
                elif cut_by_cap:
                    self.checkpoint.update(ck, pn=pn, done=False,
                                           origin=plan_since, ps=page_size)
                    self.log(trf('  cid={v1} 读到本次上限 {v2} 条，第 {v3} 页还没翻完，'
                                 '下次从这一页接着读', v1=cid, v2=cap, v3=pn),
                             "warning")
                elif last_ctime or cid_rows:
                    self.log(trf('  cid={v1} 这一轮没翻到底，断点不推进，下次从这里接着扫', v1=cid), "warning")

            self.emit({"type": "progress", "current": index,
                       "total": total_targets, "text": trf("完成 {b}", b=bvid)})

        if not rows and incremental and self._has_cid_checkpoint():
            self.log(tr('没有新弹幕：断点之前的旧弹幕已全部跳过。想重新扫全部就把档位切到「全量（从头读）」。'), "warning")
        self.log(trf('弹幕扫描结束，共 {v1} 条', v1=len(rows)))
        return rows

    # ---------------- 跨稿件最近弹幕（省请求） ----------------
    def _run_recent(self, engine: RuleEngine, whitelist: WhiteList,
                    last_ctime: int, rows: list[Row],
                    incremental: bool = True) -> list[Row]:
        page_size = int(self.config.get("scan.dm_page_size", api.DM_RECENT_PS_MAX))
        page_size = max(1, min(page_size, api.DM_RECENT_PS_MAX))
        max_pages = int(self.config.get("scan.max_pages", 0))
        plan_since = int(self.plan.get("since") or 0)
        plan_until = int(self.plan.get("until") or 0)
        cap = int(self.plan.get("max_rows") or 0)
        base_ctime = last_ctime
        floor = plan_since or base_ctime
        cut_by_cap = False

        self.log(trf('走跨稿件最近弹幕接口 /x/web/danmu/recent（不逐个稿件翻，单页 {v1} 条）', v1=page_size))

        pn = 1
        seen: set[int] = set()
        total = 0
        complete = False
        while True:
            self._check_stop()
            if max_pages and pn > max_pages:
                self.log(trf('达到页数上限 {v1}，停止', v1=max_pages), "warning")
                break
            try:
                batch, total, _ = api.list_recent_danmaku(
                    self.session, pn=pn, ps=page_size)
            except Cancelled:
                raise
            except BiliError as exc:
                if exc.code in (-412, -352, -401):
                    wait = api.note_risk()
                    if not wait:
                        self.log(tr('连续被拒绝，这一轮先停下。平台按 IP 限流，歇 15~30 分钟或换个网络再扫'), "error")
                        raise Cancelled()
                    self.log(trf('第 {v1} 页被拒绝（{v2}），暂停 {v3} 秒再继续', v1=pn, v2=exc.code, v3=wait),
                             "warning")
                    for _ in range(wait):
                        self._check_stop()
                        time.sleep(1)
                    continue
                self.log(trf('第 {v1} 页拉取失败: {v2}', v1=pn, v2=tr(str(exc))), "error")
                break
            else:
                api.clear_risk()

            for dm in batch:
                if dm.dmid in seen:
                    continue
                seen.add(dm.dmid)
                if floor and dm.ctime and dm.ctime <= floor:
                    continue
                if plan_until and dm.ctime and dm.ctime > plan_until:
                    continue
                row = self._judge_danmaku(dm, engine, whitelist)
                rows.append(row)
                self.emit({"type": "row", "data": row})
                if cap and len(rows) >= cap:
                    cut_by_cap = True
                    break

            self.log(trf('  第 {v1} 页：{v2} 条（累计 {v3} / 共 {v4}）', v1=pn, v2=len(batch), v3=len(rows), v4=total))
            self.progress(len(rows), max(total, len(rows)), f"第 {pn} 页")

            if cut_by_cap:
                break
            if not batch or (total and len(seen) >= total):
                complete = True
                break
            pn += 1
            self.sleep_delay()

        # 最近弹幕这条没有 cid，翻到底才推进全局水位；水位只能往前推
        if complete:
            newest = max((r.ctime for r in rows if r.ctime), default=0)
            if newest and newest > base_ctime:
                self.checkpoint.update(self.RECENT_KEY, last_ctime=newest,
                                       title="弹幕管理（最近）")
        if not rows and base_ctime and incremental and not plan_since:
            self.log(tr('没有新弹幕：断点之前的旧弹幕已全部跳过。想重新扫全部就把档位切到「全量（从头读）」。'), "warning")
        self.log(trf('弹幕扫描结束，共 {v1} 条', v1=len(rows)))
        return rows

    def _judge_danmaku(self, dm: api.Danmaku, engine: RuleEngine,
                       whitelist: WhiteList,
                       video: dict[str, Any] | None = None) -> Row:
        """video 是界面稿件列表里的那条（有 comment / danmaku / created），
        弹幕 CSV 要靠它把「评论数 / 弹幕数 / 发布」一并带上。"""
        v = video or {}
        row = Row(
            bvid=dm.bvid, oid=dm.aid or dm.oid, rpid=0, uid=dm.uid,
            uname=dm.uname, content=dm.content, ctime=dm.ctime,
            likes=dm.like_count, kind="danmaku", dmid=dm.dmid,
            cid=dm.oid, progress=dm.progress, is_protected=dm.protected,
            account=self.account,
            video_title=dm.title or str(v.get("title", "")),
            video_pub=int(v.get("created", 0) or 0),
            video_dm=int(v.get("danmaku", 0) or 0),
            video_reply=int(v.get("comment", 0) or 0),
        )
        blocked = whitelist.blocked(dm.uid, dm.uname, 0)
        if blocked:
            row.skip_reason = blocked
            return row
        result = engine.match(dm.content)
        row.matched = result.matched
        row.hits = result.hits
        return row


# ======================================================================
# 删除
# ======================================================================
class DeleteJob(Job):
    def __init__(self, session: Session, config: Config, emit: Emit,
                 checkpoint: Any = None, whitelist: Any = None) -> None:
        super().__init__(session, config, emit, checkpoint)
        # 白名单要在真正下手前再挡一次：扫描之后才补进白名单的 UID，
        # 到这一步必须还能拦住，否则「加了白名单还被删」就成真了。
        self.whitelist = whitelist

    def run(self, rows: list[Row], my_mid: int, dry_run: bool | None = None) -> dict[str, int]:
        if dry_run is None:
            dry_run = bool(self.config.get("delete.dry_run", True))
        rate = int(self.config.get("delete.rate_per_minute", 10))
        daily_limit = int(self.config.get("delete.daily_limit", 100))
        skip_top = bool(self.config.get("delete.skip_top", True))
        interval = max(60.0 / max(rate, 1), 1.0) if rate > 0 else 6.0
        if rate > 60:
            # 间隔被压到 1 秒是客户端自己留的余量（实测比这更密就开始 -509）
            self.log(trf('限速设成 {v1} 条/分钟，实际按 60 条/分钟跑（1 秒 1 条是客户端保底间隔）', v1=rate), "warning")

        already = self.audit.stats_today("delete") if not dry_run else 0
        remain_quota = max(daily_limit - already, 0)
        if not dry_run and remain_quota <= 0:
            self.log(trf('今日删除已达上限 {v1} 条，本次不执行', v1=daily_limit), "warning")
            return {"ok": 0, "fail": 0, "skip": len(rows)}

        stats = {"ok": 0, "fail": 0, "skip": 0}
        seen: set[tuple[str, int]] = set()
        queue: list[Row] = []
        for row in rows:
            # 弹幕行的 rpid 是 0，唯一标识是 dmid；评论行反过来
            ident = row.dmid if row.kind == "danmaku" else row.rpid
            key = (row.bvid, ident)
            if key in seen or ident <= 0:
                continue
            seen.add(key)
            if self.whitelist is not None:
                why = self.whitelist.blocked(row.uid, row.uname, ident)
                if why:
                    stats["skip"] += 1
                    self._audit(row, "skip", "白名单：" + why)
                    # 跳过也要留痕：不然数据页里这一行的「动作 / 结果」永远是空的，
                    # 看起来像没删成功，实际是被白名单挡住了。
                    if not dry_run:
                        row.action = "delete"
                        row.result = "skip: 白名单：" + why
                        self.emit({"type": "row_update", "data": row})
                    continue
            if skip_top and row.pinned:
                stats["skip"] += 1
                why = ("置顶弹幕（已保护）不处理" if row.is_protected
                       else "置顶评论不处理")
                self._audit(row, "skip", why)
                if not dry_run:
                    row.action = "delete"
                    row.result = "skip: " + why
                    self.emit({"type": "row_update", "data": row})
                continue
            queue.append(row)

        self.log(trf('待处理 {v1} 条 | 限速 {v2} 条/分钟 | {v3} | 今日剩余额度 {v4}', v1=len(queue), v2=rate, v3='演练模式(dry-run)' if dry_run else '实际删除', v4=remain_quota if not dry_run else '不限'))
        t0 = time.time()

        for index, row in enumerate(queue, 1):
            self._check_stop()
            if not dry_run and stats["ok"] >= remain_quota:
                self.log(tr('达到今日上限，停止'), "warning")
                break

            owned, info, reason = self.verify_ownership(row.bvid, my_mid)
            if not owned or info is None:
                row.action = "delete"
                row.result = "skip: 无权限"
                stats["skip"] += 1
                self._audit(row, "skip", reason or "无管理权限")
                self.emit({"type": "row_update", "data": row})
                self.emit({"type": "delete_progress", "index": index,
                           "total": len(queue), "ok": stats["ok"],
                           "skip": stats["skip"], "fail": stats["fail"],
                           "rpid": row.rpid, "elapsed": time.time() - t0,
                           "result": row.result})
                continue

            if dry_run:
                row.action = "dry-run"
                row.result = "ok"
                stats["ok"] += 1
                self._audit(row, "dry-run", "演练，未实际删除")
                self.emit({"type": "row_update", "data": row})
                self.emit({"type": "delete_progress", "index": index,
                           "total": len(queue), "ok": stats["ok"],
                           "skip": stats["skip"], "fail": stats["fail"],
                           "rpid": row.rpid, "elapsed": time.time() - t0,
                           "result": row.result})
                continue

            outcome = self._delete_one(row)
            row.action = "delete"
            row.result = outcome
            if outcome == "ok":
                stats["ok"] += 1
            elif outcome.startswith("skip"):
                stats["skip"] += 1
            else:
                stats["fail"] += 1
            self._audit(row, "delete", outcome)
            self.emit({"type": "row_update", "data": row})
            self.emit({"type": "delete_progress", "index": index,
                       "total": len(queue), "ok": stats["ok"],
                       "skip": stats["skip"], "fail": stats["fail"],
                       "rpid": row.rpid, "elapsed": time.time() - t0,
                       "result": outcome})
            # 日志别每条都推，4G 网络下几百条会把日志页和 UI 一起拖慢
            if index % 10 == 0 or not outcome.startswith(("ok", "skip")):
                self.log(f"  [{index}/{len(queue)}] rpid={row.rpid} → {outcome}")

            if index < len(queue):
                time.sleep(interval + random.uniform(-0.3, 0.3))

        self.log(trf('删除结束：成功 {v1}，跳过 {v2}，失败 {v3}', v1=stats['ok'], v2=stats['skip'], v3=stats['fail']))
        return stats

    def _delete_one(self, row: Row, max_retries: int = 3) -> str:
        last = ""
        for attempt in range(max_retries + 1):
            self._check_stop()
            try:
                if row.kind == "danmaku":
                    # 弹幕走 /x/v2/dm/edit/state（state=1），不是独立的 /del 接口
                    api.delete_danmaku(self.session, row.cid, row.dmid)
                    # code=0 不代表删掉了：实测传不存在的 dmid 也返回 code=0，
                    # 接口只校验 csrf。而且删除是异步的（约 1.1 秒后才从列表消失），
                    # 所以必须带延迟回查确认。
                    if not api.confirm_danmaku_deleted(self.session, row.cid, row.dmid):
                        return "fail: 接口返回成功但回查弹幕仍在"
                    return "ok"
                api.delete_comment(self.session, row.oid, row.rpid)
                return "ok"
            except BiliError as exc:
                code = exc.code
                if code == CODE_OK:
                    return "ok"
                if code == CODE_ALREADY_DELETED:
                    return "skip: 已被删除"
                if code == CODE_FORBIDDEN:
                    return "skip: 权限不足"
                if code == CODE_NOT_FOUND:
                    return "skip: 弹幕不存在" if row.kind == "danmaku" else "skip: 评论不存在"
                if code == CODE_CLOSED:
                    return "skip: 评论区已关闭"
                if code == CODE_CSRF or code == CODE_NO_LOGIN:
                    self.log(tr('登录态或 csrf 失效，中止删除'), "error")
                    self._stop.set()
                    return f"fail: [{code}] {exc.message}"
                if code == CODE_RATE_LIMIT or code == CODE_RISK:
                    last = f"[{code}] {exc.message}"
                    if attempt < max_retries:
                        wait = min(120, 2 ** (attempt + 2)) + random.uniform(0, 2)
                        self.log(trf("被拒绝/限频 {v1}，等待 {v2}s 重试", v1=code, v2=round(wait)), "warning")
                        time.sleep(wait)
                        continue
                    return f"fail: {last}"
                last = f"[{code}] {exc.message}"
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                    continue
                return f"fail: {last}"
            except Exception as exc:
                last = str(exc)
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                    continue
        return f"fail: {last}"

    def _audit(self, row: Row, action: str, result: str) -> None:
        self.audit.write({
            "BV号": row.bvid, "oid": row.oid, "rpid": row.rpid,
            "UID": row.uid, "用户名": row.uname, "评论内容": row.content[:200],
            "命中规则": "|".join(row.hits), "AI判定": row.ai_verdict,
            "AI理由": row.ai_reason, "动作": action, "结果": result,
        })
