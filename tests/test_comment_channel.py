# -*- coding: utf-8 -*-
"""评论读取通道的测试：只允许走创作中心聚合接口。

锁住 2026-12-09 定下的规矩：
1. 只能请求 /x/v2/reply/up/fulllist，公共评论区接口一个都不许出现
2. 时间模式必须发 order=1（时间倒序）；order=2/3 是点赞/回复序，不能用于增量
3. ps 必须被夹到 50 以内（ps>=60 服务端直接返回非 JSON 错误体）
4. 一级评论和楼中楼一起返回；include_sub=False 时才把楼中楼滤掉
5. total 是精确总数，据此判断还有没有下一页
"""
from __future__ import annotations

import unittest
from typing import Any

from bcg import api
from bcg.http import BiliError

PUBLIC_PATHS = ("/x/v2/reply/main", "/x/v2/reply/reply", "/x/v2/dm/list.so",
                "/x/v2/dm/web/seg.so")


class FakeSession:
    """记录每次请求，按 URL 后缀回放 payload。"""

    def __init__(self, payload: dict[str, Any] | None = None,
                 error: BiliError | None = None) -> None:
        self.payload = payload or {}
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.bili_jct = "csrf"
        self.sessdata = "s"
        self.buvid3 = ""
        self.buvid4 = ""

    def request(self, url: str, **kw: Any) -> dict[str, Any]:
        self.calls.append((url, kw))
        if self.error:
            raise self.error
        return self.payload


def _item(rpid: int, ctime: int, root: int = 0, msg: str = "x") -> dict[str, Any]:
    return {"rpid": rpid, "oid": 1001, "root": root, "parent": root,
            "ctime": ctime, "bvid": "BV1xx", "title": "t",
            "content": {"message": msg},
            "member": {"mid": 7, "uname": "u", "avatar": ""}}


def _payload(total: int, items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"page": {"num": 1, "size": 20, "total": total}, "list": items}


class ChannelTest(unittest.TestCase):
    def test_only_creator_center_endpoint_is_used(self) -> None:
        sess = FakeSession(_payload(1, [_item(11, 100)]))
        api.list_comments(sess, oid=1001, cursor=0, page_size=20, mode=2)
        self.assertEqual(len(sess.calls), 1)
        url = sess.calls[0][0]
        self.assertTrue(url.endswith("/x/v2/reply/up/fulllist"), url)
        for bad in PUBLIC_PATHS:
            self.assertNotIn(bad, url)

    def test_time_mode_sends_order_one(self) -> None:
        sess = FakeSession(_payload(1, [_item(11, 100)]))
        api.list_comments(sess, oid=1001, cursor=0, page_size=20, mode=2)
        self.assertEqual(sess.calls[0][1]["params"]["order"], 1,
                         "时间模式必须 order=1；2/3 是点赞/回复序，增量会误早停")

    def test_like_mode_sends_order_two(self) -> None:
        sess = FakeSession(_payload(1, [_item(11, 100)]))
        api.list_comments(sess, oid=1001, cursor=0, page_size=20, mode=3)
        self.assertEqual(sess.calls[0][1]["params"]["order"], 2)

    def test_page_size_is_clamped_to_50(self) -> None:
        sess = FakeSession(_payload(1, [_item(11, 100)]))
        api.list_comments(sess, oid=1001, cursor=0, page_size=200, mode=2)
        self.assertEqual(sess.calls[0][1]["params"]["ps"], 50,
                         "ps>=60 服务端会返回非 JSON 错误体")

    def test_oid_and_type_are_sent(self) -> None:
        sess = FakeSession(_payload(1, [_item(11, 100)]))
        api.list_comments(sess, oid=1001, cursor=0, page_size=20, mode=2)
        params = sess.calls[0][1]["params"]
        self.assertEqual(params["oid"], 1001)
        self.assertEqual(params["type"], api.TYPE_VIDEO)

    def test_sub_replies_come_back_with_top_level(self) -> None:
        sess = FakeSession(_payload(3, [
            _item(11, 300), _item(22, 200, root=11), _item(33, 100),
        ]))
        comments, _, total = api.list_comments(sess, oid=1001, cursor=0,
                                               page_size=20, mode=2)
        self.assertEqual([c.rpid for c in comments], [11, 22, 33])
        self.assertEqual(total, 3)
        self.assertTrue(comments[1].parent != 0, "楼中楼要能认出自己是回复")

    def test_include_sub_false_filters_replies(self) -> None:
        sess = FakeSession(_payload(3, [
            _item(11, 300), _item(22, 200, root=11), _item(33, 100),
        ]))
        comments, _, _ = api.list_comments(sess, oid=1001, cursor=0,
                                           page_size=20, mode=2,
                                           include_sub=False)
        self.assertEqual([c.rpid for c in comments], [11, 33])

    def test_duplicate_rpid_in_one_page_counted_once(self) -> None:
        sess = FakeSession(_payload(2, [_item(11, 300), _item(11, 300)]))
        comments, _, _ = api.list_comments(sess, oid=1001, cursor=0,
                                           page_size=20, mode=2)
        self.assertEqual([c.rpid for c in comments], [11])

    def test_next_cursor_uses_exact_total(self) -> None:
        sess = FakeSession(_payload(45, [_item(11, 300)]))
        _, nxt, _ = api.list_comments(sess, oid=1001, cursor=0, page_size=20, mode=2)
        self.assertEqual(nxt, 1, "45 条 / 每页 20 条还没到底")

        sess = FakeSession(_payload(20, [_item(11, 300)]))
        _, nxt, _ = api.list_comments(sess, oid=1001, cursor=0, page_size=20, mode=2)
        self.assertEqual(nxt, 0, "正好一页翻完就到底")

    def test_empty_list_means_end(self) -> None:
        sess = FakeSession(_payload(931, []))
        comments, nxt, total = api.list_comments(sess, oid=1001, cursor=18,
                                                 page_size=20, mode=2)
        self.assertEqual(comments, [])
        self.assertEqual(nxt, 0)
        self.assertEqual(total, 931)

    def test_cursor_advances_page_number(self) -> None:
        sess = FakeSession(_payload(100, [_item(11, 300)]))
        api.list_comments(sess, oid=1001, cursor=2, page_size=20, mode=2)
        self.assertEqual(sess.calls[0][1]["params"]["pn"], 3)

    def test_risk_error_propagates(self) -> None:
        sess = FakeSession(error=BiliError(-412, "限流校验失败"))
        with self.assertRaises(BiliError) as ctx:
            api.list_comments(sess, oid=1001, cursor=0, page_size=20, mode=2)
        self.assertEqual(ctx.exception.code, -412)


if __name__ == "__main__":
    unittest.main()
