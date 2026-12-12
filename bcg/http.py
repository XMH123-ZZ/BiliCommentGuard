"""统一 HTTP 会话层。

设计要点：
1. 优先使用 curl_cffi（HTTP 客户端更完整，兼容性更好），装了就用，
   没装自动退回 requests，不强制依赖。
2. 会话所需的 buvid3 / buvid4 自动申请，并且每个请求都带上；
   请求被拒时重试。
3. 频率类返回码走指数退避，而不是无脑重试。
"""

from __future__ import annotations

import random
import threading
import time
from typing import Any

from . import gate

# curl_cffi 光 import 就要 500ms 左右，而它是首次发请求才需要的东西。
# 启动时先不碰它，窗口先出来，等第一次建会话时再加载（那会儿在后台线程里，
# 正好和界面绘制重叠）。HAS_CURL_CFFI 只有加载后才是真值。
_impl: Any = None
HAS_CURL_CFFI = False
_impl_lock = threading.Lock()


def load_impl() -> Any:
    """第一次用到才真的 import，返回 requests 兼容模块。"""
    global _impl, HAS_CURL_CFFI
    if _impl is not None:
        return _impl
    with _impl_lock:
        if _impl is not None:
            return _impl
        try:  # 可选：更完整的 HTTP 客户端
            from curl_cffi import requests as mod  # type: ignore
            HAS_CURL_CFFI = True
        except Exception:  # pragma: no cover
            import requests as mod  # type: ignore
            HAS_CURL_CFFI = False
        _impl = mod
    return _impl


def has_curl_cffi() -> bool:
    """界面上显示 HTTP 后端用：没加载过就只看包在不在，不去 import。"""
    if _impl is not None:
        return HAS_CURL_CFFI
    try:
        import importlib.util
        return importlib.util.find_spec("curl_cffi") is not None
    except Exception:
        return False


DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

API_ROOT = "https://api.bilibili.com"
MEMBER_ROOT = "https://member.bilibili.com"
# 评论管理页要求的 Referer
MEMBER_REFERER = "https://member.bilibili.com/platform/comment"

# 这些返回码代表「请求本身没成功」，需要重试
RISK_CODES = {-352, -412, -401}
RATE_LIMIT_CODES = {-509, -799}


class BiliError(Exception):
    """平台接口返回非 0 code。"""

    def __init__(self, code: int, message: str, url: str = "") -> None:
        self.code = code
        self.message = message
        self.url = url
        super().__init__(f"[{code}] {message}")


class Session:
    """一体化会话：Cookie、重试、退避。"""

    def __init__(
        self,
        sessdata: str = "",
        bili_jct: str = "",
        buvid3: str = "",
        buvid4: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.timeout = timeout
        self.sessdata = sessdata.strip()
        self.bili_jct = bili_jct.strip()
        self.buvid3 = buvid3.strip()
        self.buvid4 = buvid4.strip()
        self._lock = threading.RLock()
        self._wbi_keys: tuple[str, str] | None = None
        self._build()

    # ------------------------------------------------------------------
    @property
    def logged_in(self) -> bool:
        return bool(self.sessdata and self.bili_jct)

    def _build(self) -> None:
        mod = load_impl()
        if HAS_CURL_CFFI:
            self._s = mod.Session(impersonate="chrome124")  # type: ignore[call-arg]
        else:
            self._s = mod.Session()
        self._s.headers.update({
            "User-Agent": DEFAULT_UA,
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com",
        })
        self._apply_cookies()

    def _apply_cookies(self) -> None:
        jar: dict[str, str] = {}
        if self.sessdata:
            jar["SESSDATA"] = self.sessdata
        if self.bili_jct:
            jar["bili_jct"] = self.bili_jct
        if self.buvid3:
            jar["buvid3"] = self.buvid3
        if self.buvid4:
            jar["buvid4"] = self.buvid4
        for key, value in jar.items():
            try:
                self._s.cookies.set(key, value, domain=".bilibili.com")
            except Exception:
                self._s.cookies.set(key, value)

    def ensure_buvid(self) -> None:
        """没有 buvid 时自动申请一套。"""
        if self.buvid3 and self.buvid4:
            return
        try:
            resp = self._s.get(f"{API_ROOT}/x/frontend/finger/spi", timeout=self.timeout)
            data = resp.json().get("data") or {}
            self.buvid3 = self.buvid3 or data.get("b_3", "")
            self.buvid4 = self.buvid4 or data.get("b_4", "")
            self._apply_cookies()
        except Exception:
            pass

    def raw_cookies(self) -> dict[str, str]:
        """当前会话里实际生效的 Cookie（扫码登录成功后要落盘用）。"""
        try:
            jar = self._s.cookies.get_dict()
        except Exception:
            return {}
        return {str(k): str(v) for k, v in jar.items() if v}

    def rotate_fingerprint(self) -> None:
        """请求被拒时换一套 buvid。

        必须和 request() 用同一把锁：否则一边在换 Cookie、一边有线程
        正在发请求，会拿到新旧混用的值，
        反而更容易失败。
        """
        with self._lock:
            self.buvid3 = ""
            self.buvid4 = ""
            self.ensure_buvid()

    # ------------------------------------------------------------------
    def request(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        method: str | None = None,
        retries: int = 3,
        expect: int = 0,
        allow_codes: set[int] | None = None,
        headers: dict[str, str] | None = None,
        fast_fail: bool = False,
    ) -> dict[str, Any]:
        """发起请求并返回 data 字段（失败抛 BiliError）。

        headers 用于按接口临时切换 Referer / Origin。
        fast_fail=True：碰到拒绝类返回码立刻抛，不退避重试。
        给「主通道试探」用——那条接口如果被封了，重试多少次都是白等 3 秒。
        """
        method = method or ("POST" if data is not None else "GET")
        last_err = ""
        for attempt in range(retries + 1):
            # 全局限速：所有账号共用一份节拍，谁也别抢跑
            try:
                gate.wait()
            except Exception:
                pass
            try:
                with self._lock:
                    if method == "POST":
                        resp = self._s.post(url, params=params, data=data,
                                            timeout=self.timeout, headers=headers)
                    else:
                        resp = self._s.get(url, params=params,
                                           timeout=self.timeout, headers=headers)
                # 拦截页是 HTML，不是 JSON。先看状态码，否则会被当成「网络异常」反复重试
                status = int(getattr(resp, "status_code", 200) or 200)
                if status == 412:
                    raise BiliError(-412, "HTTP 412：平台返回了拦截页，不是接口数据", url)
                if status == 403:
                    raise BiliError(-403, "HTTP 403 拒绝访问", url)
                try:
                    payload = resp.json()
                except Exception:
                    # 拦截页常是 200 + HTML / 空 body，直接进 json() 会抛成
                    # 「网络异常」白重试三次，这里单独识别出来
                    body = (getattr(resp, "text", "") or "")[:300].lower()
                    if "<html" in body or "blocked" in body or "验证" in body:
                        raise BiliError(-412, "接口返回 HTML 拦截页", url)
                    raise BiliError(-1, "接口返回的不是 JSON（可能是拦截页或接口变更）", url)
            except BiliError:
                raise
            except Exception as exc:  # 网络层异常
                last_err = f"网络异常: {exc}"
                if attempt < retries:
                    time.sleep(2 ** attempt + random.uniform(0, 0.5))
                    continue
                raise BiliError(-1, last_err, url) from exc

            code = int(payload.get("code", -1))
            if allow_codes and code in allow_codes:
                return payload.get("data") or {}
            if code == expect and (expect != 0 or code == 0):
                return payload.get("data") or {}

            message = str(payload.get("message", ""))

            if code in RISK_CODES:
                if fast_fail or attempt >= retries:
                    raise BiliError(code, message or "访问被拒绝", url)
                self.rotate_fingerprint()
                time.sleep(1.5 + random.uniform(0, 0.8))
                continue
            if code in RATE_LIMIT_CODES:
                if attempt < retries:
                    backoff = min(60, 2 ** (attempt + 2)) + random.uniform(0, 1.5)
                    time.sleep(backoff)
                    continue
            if code in (-101, -111) :
                # 未登录 / csrf 失效：不要重试，直接抛
                raise BiliError(code, message, url)
            if attempt < retries and code in (-500, -503, -504):
                time.sleep(2 ** attempt)
                continue
            raise BiliError(code, message or last_err, url)

        raise BiliError(-1, last_err or "重试次数用尽", url)

    # ------------------------------------------------------------------
    def wbi_keys(self, force: bool = False) -> tuple[str, str]:
        """获取并缓存请求签名用的双 key。"""
        from .wbi import extract_keys

        if self._wbi_keys and not force:
            return self._wbi_keys
        # 未登录时该接口仍会返回 data，不能因此失败
        data = self.request(
            f"{API_ROOT}/x/web-interface/nav",
            retries=2,
            allow_codes={0, -101},
        )
        wbi = data.get("wbi_img") or {}
        img_url = wbi.get("img_url", "")
        sub_url = wbi.get("sub_url", "")
        if not img_url or not sub_url:
            raise BiliError(-1, "拿不到签名 key（可能未登录）")
        self._wbi_keys = extract_keys(img_url, sub_url)
        return self._wbi_keys

    def signed_get(self, url: str, params: dict[str, Any],
                   retries: int = 3) -> dict[str, Any]:
        from .wbi import sign

        for attempt in range(retries + 1):
            try:
                img_key, sub_key = self.wbi_keys(force=attempt > 0)
                signed = sign(params, img_key, sub_key)
                return self.request(url, params=signed, retries=1)
            except BiliError as exc:
                if attempt < retries and exc.code in (RISK_CODES | {-403}):
                    self._wbi_keys = None
                    self.rotate_fingerprint()
                    time.sleep(1.2 + random.uniform(0, 0.6))
                    continue
                raise
        raise BiliError(-1, "签名重试次数用尽", url)

    def close(self) -> None:
        try:
            self._s.close()
        except Exception:
            pass
