"""CLI 与 GUI 纯逻辑的测试（不联网、不开窗口）。"""

import csv
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cli
from bcg import api
from bcg.api import Comment, VideoInfo
from bcg.gui import (all_ticked, content_units, delete_candidates,
                     filter_videos, login_status_text,
                     looks_like_login_expired, row_tag, row_values,
                     row_visible, select_toggle)
from bcg.store import Config
from bcg.worker import Row

MY_MID = 777


def comment(rpid, uid, text, ctime=1000):
    return Comment(rpid=rpid, oid=55, uid=uid, uname=f"u{uid}", content=text, ctime=ctime)


class CliFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self.tmp.name
        self.cfg = Config()
        self.cfg.set("account.sessdata", "s")
        self.cfg.set("account.bili_jct", "j")
        self.cfg.set("account.mid", MY_MID)
        self.cfg.set("delete.rate_per_minute", 3600)
        self.cfg.set("scan.delay_base", 0.0)
        self.cfg.set("scan.delay_jitter", 0.0)
        self.cfg.set("scan.max_pages", 1)
        self.cfg.save()

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self.tmp.cleanup()

    def _patches(self):
        return [
            mock.patch.object(api, "get_nav", return_value={
                "mid": MY_MID, "uname": "我", "level": 5}),
            mock.patch.object(api, "get_video_info", return_value=VideoInfo(
                "BVOWN", 55, "我的稿件", MY_MID, "我", 2, 0)),
            mock.patch.object(api, "list_comments", return_value=(
                [comment(11, 1, "加微信"), comment(12, 2, "好看")], 0, 2)),
        ]

    def _run(self, argv, session=None):
        patches = self._patches()
        with mock.patch("cli.make_session", return_value=session or mock.Mock()), \
                patches[0], patches[1], patches[2]:
            return cli.main(argv)

    def test_scan_writes_report(self):
        out = Path(self.tmp.name) / "scan.csv"
        rc = self._run(["scan", "--bv", "BVOWN", "--out", str(out)])
        self.assertEqual(rc, 0)
        self.assertTrue(out.exists())
        rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(1 for r in rows if r["matched"] == "1"), 1)

    def test_delete_dry_run_from_report(self):
        out = Path(self.tmp.name) / "scan.csv"
        self._run(["scan", "--bv", "BVOWN", "--out", str(out)])
        deleter = mock.Mock()
        rc = self._run(["delete", "--from", str(out)], session=deleter)
        self.assertEqual(rc, 0)
        deleter.assert_not_called()          # 没加 --apply，绝不能碰接口

    def test_delete_apply_calls_api(self):
        out = Path(self.tmp.name) / "scan.csv"
        self._run(["scan", "--bv", "BVOWN", "--out", str(out)])
        fake_session = mock.Mock()
        with mock.patch.object(api, "get_nav", return_value={"mid": MY_MID, "uname": "我",
                                                             "level": 5}), \
             mock.patch.object(api, "delete_comment", return_value={}) as deleter, \
             mock.patch.object(api, "get_video_info", return_value=VideoInfo(
                 "BVOWN", 55, "我的稿件", MY_MID, "我", 2, 0)), \
             mock.patch("cli.make_session", return_value=fake_session):
            rc = cli.main(["delete", "--from", str(out), "--apply", "--yes"])
        self.assertEqual(rc, 0)
        self.assertEqual(deleter.call_count, 1)


class LoginCheckCliTest(unittest.TestCase):
    """cli check：登录有效返回 0，失效返回 1，不联网。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self.tmp.name
        cfg = Config()
        cfg.set("account.sessdata", "s")
        cfg.set("account.bili_jct", "j")
        cfg.save()

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self.tmp.cleanup()

    def test_valid_login_exits_zero(self):
        with mock.patch("cli.make_session", return_value=mock.Mock()), \
                mock.patch.object(api, "get_nav",
                                  return_value={"mid": MY_MID, "uname": "我", "level": 5}):
            self.assertEqual(cli.main(["check"]), 0)

    def test_expired_login_exits_one(self):
        from bcg.http import BiliError
        with mock.patch("cli.make_session", return_value=mock.Mock()), \
                mock.patch.object(api, "get_nav", side_effect=BiliError(-101, "账号未登录")):
            self.assertEqual(cli.main(["check"]), 1)

    def test_no_cookie_exits_one(self):
        cfg = Config()
        cfg.set("account.sessdata", "")
        cfg.set("account.bili_jct", "")
        cfg.save()
        self.assertEqual(cli.main(["check"]), 1)


class GuiPureLogicTest(unittest.TestCase):
    # 结果表的数据顺序（和 gui 里的 cols2 一致）：按名字取下标，加列不会错位
    COLS = ("acc", "vtitle", "bvid", "ctime", "uname", "media", "content",
            "verdict", "hits", "action", "result", "floorrel", "rpid")

    def test_row_values(self):
        row = Row("BV1", 1, 2, 3, "张三", "第一行\n第二行", hits=["微信"],
                  video_title="显卡行情")
        values = row_values(row)
        i = self.COLS.index
        self.assertEqual(values[i("acc")], "")           # 账号列：单号扫描时留空
        self.assertEqual(values[i("vtitle")], "显卡行情")
        self.assertEqual(values[i("bvid")], "BV1")
        self.assertNotIn("\n", values[i("content")])
        self.assertEqual(values[i("media")], "")          # 媒体列：没有图/表情就是空

    def test_row_values_account_column(self):
        row = Row("BV1", 1, 2, 3, "张三", "hi", account="tester")
        self.assertEqual(row_values(row)[self.COLS.index("acc")], "tester")

    def test_row_values_media_column(self):
        row = Row("BV1", 1, 2, 3, "张三", "有[doge]", pictures=["a.jpg"],
                  emots={"[doge]": "https://x/doge.png"})
        self.assertEqual(row_values(row)[self.COLS.index("media")], "1图·1表情")

    def test_row_tag_priority(self):
        self.assertEqual(row_tag(Row("B", 1, 2, 3, "u", "c", result="ok")), "done")
        self.assertEqual(row_tag(Row("B", 1, 2, 3, "u", "c", result="skip: x")), "skip")
        self.assertEqual(row_tag(Row("B", 1, 2, 3, "u", "c", matched=True)), "hit")
        self.assertEqual(row_tag(Row("B", 1, 2, 3, "u", "c")), "")

    def test_row_visible_default_shows_everything(self):
        """默认不勾「只显示命中」：普通评论也要能看见，否则界面像没扫到东西。"""
        plain = Row("B", 1, 2, 3, "u", "讲得不错")
        self.assertTrue(row_visible(plain, only_hit=False))
        self.assertFalse(row_visible(plain, only_hit=True))

    def test_row_visible_keeps_hit_skip_action(self):
        hit = Row("B", 1, 2, 3, "u", "加微信", matched=True)
        skip = Row("B", 1, 2, 3, "u", "熟人", skip_reason="用户 UID 白名单")
        done = Row("B", 1, 2, 3, "u", "已删", result="ok")
        for row in (hit, skip, done):
            self.assertTrue(row_visible(row, only_hit=True))


class DeletePickTest(unittest.TestCase):
    """「执行删除」删谁：勾选优先，没勾才按规则命中。"""

    def setUp(self):
        self.plain = Row("B", 1, 100, 3, "u", "普通评论")           # 未命中
        self.hit = Row("B", 1, 101, 4, "u", "加微信", matched=True, hits=["联系方式"])
        self.skip = Row("B", 1, 102, 5, "u", "老粉", skip_reason="用户 UID 白名单")
        self.done = Row("B", 1, 103, 6, "u", "已删", result="ok")
        self.rows = [self.plain, self.hit, self.skip, self.done]

    def test_checked_plain_comment_is_deletable(self):
        """手动勾一条没命中规则的评论，必须能进删除队列（这是本次报的 bug）。"""
        picked, scope, blocked = delete_candidates(self.rows, [self.plain])
        self.assertEqual([r.rpid for r in picked], [100])
        self.assertEqual(scope, "勾选的")
        self.assertEqual(blocked, 0)

    def test_no_check_falls_back_to_hits(self):
        picked, scope, _ = delete_candidates(self.rows, [])
        self.assertEqual([r.rpid for r in picked], [101])
        self.assertEqual(scope, "判定=不正常的")

    def test_whitelist_and_done_never_picked_even_if_checked(self):
        picked, _, _ = delete_candidates(self.rows, [self.skip, self.done])
        self.assertEqual(picked, [])

    def test_whitelist_blocks_at_delete_time(self):
        """扫描之后才加进白名单的 UID，删除时也必须被挡住。"""
        from bcg.rules import WhiteList
        wl = WhiteList(uids=[999])
        later = Row("B", 1, 104, 999, "广告号", "加微信", matched=True, hits=["联系方式"])
        picked, _, blocked = delete_candidates([later], [later], wl)
        self.assertEqual(picked, [])
        self.assertEqual(blocked, 1)

    def test_nothing_available(self):
        picked, _, _ = delete_candidates([self.plain], [])
        self.assertEqual(picked, [])


class VideoFilterTest(unittest.TestCase):
    def setUp(self):
        self.items = [
            {"bvid": "BV1aaa", "title": "示例甲 2026-01-01", "comment": 88, "play": 72974},
            {"bvid": "BV1bbb", "title": "示例乙 2026-01-02", "comment": 0, "play": 1090},
            {"bvid": "BV1ccc", "title": "示例丙 2026-01-03 转码", "comment": 12, "play": 412},
        ]

    def test_filter_by_title(self):
        self.assertEqual([i["bvid"] for i in filter_videos(self.items, "示例甲")], ["BV1aaa"])
        self.assertEqual([i["bvid"] for i in filter_videos(self.items, "示例乙")], ["BV1bbb"])

    def test_filter_by_bvid_case_insensitive(self):
        self.assertEqual([i["bvid"] for i in filter_videos(self.items, "bv1ccc")], ["BV1ccc"])

    def test_empty_keyword_keeps_all(self):
        self.assertEqual(len(filter_videos(self.items, "  ")), 3)

    def test_sort_by_comment_desc_then_asc(self):
        desc = filter_videos(self.items, "", ("reply", True))
        self.assertEqual([i["comment"] for i in desc], [88, 12, 0])
        asc = filter_videos(self.items, "", ("reply", False))
        self.assertEqual([i["comment"] for i in asc], [0, 12, 88])

    def test_sort_by_play(self):
        desc = filter_videos(self.items, "", ("play", True))
        self.assertEqual([i["play"] for i in desc], [72974, 1090, 412])

    def test_filter_and_sort_together(self):
        out = filter_videos(self.items, "2026", ("reply", True))
        self.assertEqual([i["comment"] for i in out], [88, 12, 0])

    def test_sort_by_title(self):
        # 中文按拼音序（GBK 字节序近似）：丙 < 甲 < 乙
        asc = filter_videos(self.items, "", ("title", False))
        self.assertEqual([i["bvid"] for i in asc], ["BV1ccc", "BV1aaa", "BV1bbb"])
        desc = filter_videos(self.items, "", ("title", True))
        self.assertEqual([i["bvid"] for i in desc], ["BV1bbb", "BV1aaa", "BV1ccc"])

    def test_sort_by_length_uses_seconds(self):
        items = [
            {"bvid": "A", "title": "短", "length": "40:46"},
            {"bvid": "B", "title": "长", "length": "1:12:44"},
            {"bvid": "C", "title": "中", "length": "67:47"},
            {"bvid": "D", "title": "空", "length": ""},
        ]
        out = filter_videos(items, "", ("length", True))
        self.assertEqual([i["bvid"] for i in out], ["B", "C", "A", "D"])

    def test_sort_by_pub_date(self):
        items = [
            {"bvid": "A", "created": 1700000000},
            {"bvid": "B", "created": 1776000000},
            {"bvid": "C", "created": 0},
        ]
        out = filter_videos(items, "", ("pub", False))
        self.assertEqual([i["bvid"] for i in out], ["C", "A", "B"])

    def test_unknown_sort_field_keeps_order(self):
        out = filter_videos(self.items, "", ("nope", True))
        self.assertEqual([i["bvid"] for i in out], ["BV1aaa", "BV1bbb", "BV1ccc"])


class PreviewWidthTest(unittest.TestCase):
    """预览栏宽度跟着评论内容走，短评论才不会把配图顶到最右边。"""

    def test_short_text_is_narrow(self):
        self.assertEqual(content_units("? 扫下号，扫下号"), 18)

    def test_ascii_counts_one(self):
        self.assertEqual(content_units("hello"), 12)   # 低于下限，取下限

    def test_chinese_counts_two(self):
        self.assertEqual(content_units("充钱必出SSR"), 13)
        self.assertEqual(content_units("充钱必出SSR[doge][doge]"), 25)

    def test_long_text_is_capped(self):
        self.assertEqual(content_units("测" * 200), 62)

    def test_multiline_takes_longest(self):
        self.assertEqual(content_units("短\n很长很长的一段话"), 18)

    def test_empty(self):
        self.assertEqual(content_units(""), 12)


class LoginStatusTest(unittest.TestCase):
    """自动校验登录的文案与「是否失效」判断。"""

    def test_none_means_logged_out(self):
        self.assertEqual(login_status_text(None), "未登录")

    def test_full_text_with_stamp(self):
        me = {"uname": "tester", "mid": 123456789, "level": 5}
        text = login_status_text(me, "23:41:02")
        self.assertIn("tester", text)
        self.assertIn("123456789", text)
        self.assertIn("Lv5", text)
        self.assertIn("校验于 23:41:02", text)

    def test_missing_level_does_not_print_none(self):
        text = login_status_text({"uname": "x", "mid": 9})
        self.assertNotIn("None", text)
        self.assertNotIn("Lv", text)

    def test_expired_msgs_detected(self):
        for msg in ("平台接口报错：-101 账号未登录", "未登录", "csrf 校验失败 -111",
                    "登录已过期"):
            self.assertTrue(looks_like_login_expired(msg), msg)

    def test_normal_errors_not_treated_as_expired(self):
        for msg in ("-509 请求过于频繁", "-403 权限不足", "网络连接超时"):
            self.assertFalse(looks_like_login_expired(msg), msg)



class SelectToggleTest(unittest.TestCase):
    """一个按钮干两件事：没勾满就全选，勾满了就全不选。"""

    def test_nothing_ticked_selects_all(self):
        self.assertTrue(select_toggle({}, ["BV1", "BV2"]))

    def test_partial_ticked_selects_all(self):
        self.assertTrue(select_toggle({"BV1": True, "BV2": False}, ["BV1", "BV2"]))
        self.assertFalse(all_ticked({"BV1": True, "BV2": False}, ["BV1", "BV2"]))

    def test_all_ticked_clears(self):
        sel = {"BV1": True, "BV2": True}
        self.assertTrue(all_ticked(sel, ["BV1", "BV2"]))
        self.assertFalse(select_toggle(sel, ["BV1", "BV2"]))

    def test_empty_list_counts_as_not_ticked(self):
        """列表空了也算「没勾满」，按钮回到全选，不会卡在全不选。"""
        self.assertFalse(all_ticked({}, []))
        self.assertTrue(select_toggle({}, []))

if __name__ == "__main__":
    unittest.main(verbosity=2)

