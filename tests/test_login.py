"""扫码登录的纯逻辑测试（全部离线，不联网）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bcg import login  # noqa: E402


class FakeSession:
    """只实现 login.py 用到的那两个方法。"""

    def __init__(self, data: dict, jar: dict | None = None) -> None:
        self.data = data
        self.jar = jar or {}
        self.calls: list[dict] = []

    def request(self, url, params=None, data=None, method=None, retries=3,
                expect=0, allow_codes=None):
        self.calls.append({"url": url, "params": params})
        return self.data

    def raw_cookies(self) -> dict:
        return dict(self.jar)


LOGIN_URL = (
    "https://www.bilibili.com/?SESSDATA=abc%2Cdef%2Cghi&bili_jct=0123456789abcdef"
    "&DedeUserID=228292951&DedeUserID__ckMd5=deadbeef&sid=xyz&gourl=https%3A%2F%2Fwww.bilibili.com"
)


class ParseLoginUrlTest(unittest.TestCase):
    def test_keeps_percent_encoding(self):
        cookies = login.parse_login_url(LOGIN_URL)
        # SESSDATA 必须原样保留 %2C，解码成逗号就和浏览器里的值不一致了
        self.assertEqual(cookies["SESSDATA"], "abc%2Cdef%2Cghi")
        self.assertEqual(cookies["bili_jct"], "0123456789abcdef")
        self.assertEqual(cookies["DedeUserID"], "228292951")

    def test_ignores_unrelated_params(self):
        cookies = login.parse_login_url(LOGIN_URL)
        self.assertNotIn("gourl", cookies)
        self.assertNotIn("sid_other", cookies)

    def test_empty_and_garbage(self):
        self.assertEqual(login.parse_login_url(""), {})
        self.assertEqual(login.parse_login_url("https://a.com/"), {})
        self.assertEqual(login.parse_login_url("https://a.com/?other=1"), {})


class PollStatusTest(unittest.TestCase):
    def test_waiting(self):
        status = login.poll(FakeSession({"code": 86101, "message": "未扫码"}), "k")
        self.assertEqual(status.status, login.STATUS_WAITING)
        self.assertFalse(status.done)
        self.assertFalse(status.ok)

    def test_scanned(self):
        status = login.poll(FakeSession({"code": 86090, "message": "已扫码未确认"}), "k")
        self.assertEqual(status.status, login.STATUS_SCANNED)
        self.assertFalse(status.done)

    def test_expired(self):
        status = login.poll(FakeSession({"code": 86038, "message": "二维码已失效"}), "k")
        self.assertEqual(status.status, login.STATUS_EXPIRED)
        self.assertTrue(status.done)

    def test_success(self):
        fake = FakeSession({"code": 0, "message": "", "url": LOGIN_URL})
        status = login.poll(fake, "k")
        self.assertTrue(status.ok)
        self.assertTrue(status.done)
        self.assertEqual(status.cookies["DedeUserID"], "228292951")
        self.assertEqual(status.mid, 228292951)

    def test_success_but_no_cookie(self):
        status = login.poll(FakeSession({"code": 0, "url": ""}), "k")
        self.assertEqual(status.status, login.STATUS_ERROR)
        self.assertTrue(status.done)

    def test_cookie_from_jar_wins_when_url_missing(self):
        fake = FakeSession({"code": 0, "url": ""}, jar={
            "SESSDATA": "jar-sess", "bili_jct": "jar-jct", "DedeUserID": "42",
        })
        status = login.poll(fake, "k")
        self.assertTrue(status.ok)
        self.assertEqual(status.cookies["SESSDATA"], "jar-sess")
        self.assertEqual(status.mid, 42)

    def test_unknown_code(self):
        status = login.poll(FakeSession({"code": 123456, "message": "怪东西"}), "k")
        self.assertEqual(status.status, login.STATUS_ERROR)
        self.assertIn("怪东西", status.message)

    def test_poll_passes_key(self):
        fake = FakeSession({"code": 86101})
        login.poll(fake, "the-key")
        self.assertEqual(fake.calls[0]["params"]["qrcode_key"], "the-key")


class TicketTest(unittest.TestCase):
    def test_expired_after_ttl(self):
        ticket = login.QrTicket(url="u", key="k")
        self.assertFalse(ticket.expired)
        ticket.created -= login.QR_TTL + 1
        self.assertTrue(ticket.expired)


if __name__ == "__main__":
    unittest.main()

