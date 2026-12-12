"""扫码登录（网页二维码流程）。

三步：
1. generate() 拿到二维码里要放的那条 URL 和 qrcode_key
2. 把 URL 画成二维码，用手机客户端扫
3. 每 2 秒 poll() 一次，等到 status == "ok" 就能从返回里抠出 Cookie

之所以只走这一条路：平台扫码登录成功后，会把 SESSDATA / bili_jct / DedeUserID
拼在 data.url 的 query 里（同时也 Set-Cookie）。手动 F12 抄 Cookie 容易漏字符，
扫码这条路拿到的就是原样的登录态。

注意 SESSDATA 里本身带 %2C，必须原样保留，不能做 URL 解码。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from .http import BiliError, Session

GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
SOURCE = "main-fe-header"

# 二维码有效期约 180 秒，留点余量
QR_TTL = 170
POLL_INTERVAL = 2.0

STATUS_WAITING = "waiting"      # 86101 还没扫
STATUS_SCANNED = "scanned"      # 86090 扫了没确认
STATUS_EXPIRED = "expired"      # 86038 过期
STATUS_OK = "ok"                # 0 登录成功
STATUS_ERROR = "error"

STATUS_TEXT = {
    STATUS_WAITING: "等待扫码…",
    STATUS_SCANNED: "已扫码，请在手机上点「确认登录」",
    STATUS_EXPIRED: "二维码已过期",
    STATUS_OK: "登录成功",
    STATUS_ERROR: "扫码登录失败",
}

COOKIE_KEYS = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")


@dataclass
class QrTicket:
    """一条待扫的二维码。"""

    url: str
    key: str
    created: float = field(default_factory=time.time)

    @property
    def expired(self) -> bool:
        return time.time() - self.created > QR_TTL


@dataclass
class QrStatus:
    """一次轮询的结果。"""

    status: str = STATUS_WAITING
    message: str = ""
    cookies: dict[str, str] = field(default_factory=dict)
    code: int = 0

    @property
    def mid(self) -> int:
        try:
            return int(self.cookies.get("DedeUserID") or 0)
        except ValueError:
            return 0

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    @property
    def done(self) -> bool:
        return self.status in (STATUS_OK, STATUS_EXPIRED, STATUS_ERROR)


def parse_login_url(url: str) -> dict[str, str]:
    """从登录成功的跳转 URL 里抠 Cookie。

    手工切分而不是 parse_qs：SESSDATA 的值本身就是 URL 编码过的
    （形如 xxx%2Cyyy），parse_qs 会把它解码成逗号，反倒和浏览器里的
    Cookie 值不一致。
    """
    out: dict[str, str] = {}
    query = urlparse(url).query
    if not query:
        return out
    for part in query.split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        if key in COOKIE_KEYS and value:
            out[key] = value
    return out


def generate(session: Session) -> QrTicket:
    """申请一张登录二维码。"""
    data = session.request(
        GENERATE_URL, params={"source": SOURCE}, retries=2, expect=0
    )
    url = str(data.get("url") or "")
    key = str(data.get("qrcode_key") or "")
    if not url or not key:
        raise BiliError(-1, "通行证没返回二维码地址")
    return QrTicket(url=url, key=key)


def poll(session: Session, key: str) -> QrStatus:
    """轮询扫码状态。返回的 QrStatus.done 为真时即可停止轮询。"""
    data = session.request(
        POLL_URL,
        params={"qrcode_key": key, "source": SOURCE},
        retries=1,
        expect=0,
    )
    inner = int(data.get("code") or 0)
    message = str(data.get("message") or "")

    if inner == 0:
        cookies = _collect_cookies(session, str(data.get("url") or ""))
        if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
            return QrStatus(STATUS_ERROR, "登录成功但没拿到 Cookie，可能被拦截", {}, inner)
        return QrStatus(STATUS_OK, "登录成功", cookies, inner)
    if inner == 86101:
        return QrStatus(STATUS_WAITING, message or STATUS_TEXT[STATUS_WAITING], {}, inner)
    if inner == 86090:
        return QrStatus(STATUS_SCANNED, message or STATUS_TEXT[STATUS_SCANNED], {}, inner)
    if inner == 86038:
        return QrStatus(STATUS_EXPIRED, message or STATUS_TEXT[STATUS_EXPIRED], {}, inner)
    return QrStatus(STATUS_ERROR, message or f"未知状态 {inner}", {}, inner)


def _collect_cookies(session: Session, url: str) -> dict[str, str]:
    """Cookie 有两个来源：响应 Set-Cookie、跳转 URL 的 query。后者更全。"""
    cookies: dict[str, str] = {}
    try:
        jar = session.raw_cookies()
        for key in COOKIE_KEYS:
            if jar.get(key):
                cookies[key] = jar[key]
    except Exception:
        pass
    for key, value in parse_login_url(url).items():
        cookies[key] = value
    return cookies


def wait_for_login(session: Session, ticket: QrTicket,
                   on_status=None, cancel=None) -> QrStatus:
    """阻塞等待扫码结果（CLI 用）。on_status 每轮回调一次，cancel 为线程事件。"""
    deadline = time.time() + QR_TTL
    while time.time() < deadline:
        if cancel is not None and cancel.is_set():
            return QrStatus(STATUS_ERROR, "已取消")
        try:
            status = poll(session, ticket.key)
        except BiliError as exc:
            status = QrStatus(STATUS_ERROR, str(exc), {}, exc.code)
        if on_status is not None:
            on_status(status)
        if status.done:
            return status
        time.sleep(POLL_INTERVAL)
    return QrStatus(STATUS_EXPIRED, "二维码已过期")
