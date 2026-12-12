# -*- coding: utf-8 -*-
"""置顶与层级回复关系：评论置顶、楼中楼层级、弹幕保护（=置顶）。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from bcg import api
from bcg.gui import row_values
from bcg.rules import KIND_COMMENT
from bcg.worker import DeleteJob, Row


def _raw_comment(rpid=1, root=0, parent=0, attr=0, is_top=False, floor=0,
                 root_info=None, parent_info=None, msg="正文"):
    raw = {
        "rpid": rpid, "oid": 100, "mid": 9, "ctime": 1000, "like": 0,
        "root": root, "parent": parent, "dialog": rpid,
        "attr": attr, "floor": floor,
        "content": {"message": msg},
        "member": {"uname": "本人"},
        "reply_control": {"is_top": is_top},
    }
    if root_info is not None:
        raw["root_info"] = root_info
    if parent_info is not None:
        raw["parent_info"] = parent_info
    return raw


def _info(uname, msg="x"):
    return {"member": {"uname": uname}, "content": {"message": msg}, "rpid": 1}


class CommentTopTest(unittest.TestCase):
    def test_attr_bit_marks_top(self):
        com = api._parse_up_comment(_raw_comment(attr=2))
        self.assertTrue(com.is_top)          # 实测置顶评论 attr=2

    def test_reply_control_marks_top(self):
        com = api._parse_up_comment(_raw_comment(attr=0, is_top=True))
        self.assertTrue(com.is_top)

    def test_normal_comment_not_top(self):
        com = api._parse_up_comment(_raw_comment(attr=0, is_top=False))
        self.assertFalse(com.is_top)

    def test_floor_parsed(self):
        com = api._parse_up_comment(_raw_comment(floor=19))
        self.assertEqual(com.floor, 19)


class SubReplyTreeTest(unittest.TestCase):
    def test_reply_to_parent_author(self):
        com = api._parse_up_comment(_raw_comment(
            rpid=5, root=3, parent=3, attr=0,
            root_info=_info("楼主", "楼主正文"),
            parent_info=_info("中间人"),
        ))
        self.assertTrue(com.is_sub)
        self.assertEqual(com.reply_to, "中间人")

    def test_reply_to_root_when_parent_is_root(self):
        com = api._parse_up_comment(_raw_comment(
            rpid=5, root=3, parent=3, attr=0,
            root_info=_info("楼主", "楼主正文"),
        ))
        self.assertTrue(com.is_sub)
        self.assertEqual(com.reply_to, "楼主")
        self.assertEqual(com.root_text, "楼主正文")

    def test_top_level_has_no_reply_to(self):
        com = api._parse_up_comment(_raw_comment(rpid=1, root=0, parent=0))
        self.assertFalse(com.is_sub)
        self.assertEqual(com.reply_to, "")


class DanmakuProtectTest(unittest.TestCase):
    def test_attrs_string_with_protect_bit(self):
        dm = api._parse_danmaku({"id_str": "123", "oid": 5, "msg": "x",
                                 "attrs": "1,16,21"})
        self.assertIn(1, dm.attrs)
        self.assertTrue(dm.protected)

    def test_attrs_string_without_protect_bit(self):
        dm = api._parse_danmaku({"id_str": "123", "oid": 5, "msg": "x",
                                 "attrs": "16,21"})
        self.assertFalse(dm.protected)

    def test_attrs_list_and_int(self):
        self.assertTrue(api._parse_danmaku({"id_str": "1", "attrs": [1, 9]}).protected)
        self.assertFalse(api._parse_danmaku({"id_str": "1", "attrs": 9}).protected)
        self.assertEqual(api._parse_attrs(None), ())
        self.assertEqual(api._parse_attrs(""), ())


class RowTagTest(unittest.TestCase):
    def test_top_comment_tag(self):
        row = Row(bvid="BV1", oid=1, rpid=2, uid=3, uname="u", content="hi",
                  is_top=True)
        self.assertEqual(row.tag_text, "[置顶] ")
        self.assertEqual(row.content_text, "[置顶] hi")
        self.assertTrue(row.pinned)

    def test_sub_comment_tag(self):
        row = Row(bvid="BV1", oid=1, rpid=2, uid=3, uname="u", content="hi",
                  is_sub=True, reply_to="小明")
        self.assertEqual(row.tag_text, "[回复 @小明] ")

    def test_danmaku_protected_tag(self):
        row = Row(bvid="BV1", oid=1, rpid=0, uid=3, uname="u", content="hi",
                  kind="danmaku", dmid=7, is_protected=True)
        self.assertEqual(row.tag_text, "[置顶] ")
        self.assertTrue(row.pinned)

    def test_normal_row_no_tag(self):
        row = Row(bvid="BV1", oid=1, rpid=2, uid=3, uname="u", content="hi")
        self.assertEqual(row.tag_text, "")
        self.assertFalse(row.pinned)

    def test_row_values_contains_tag(self):
        row = Row(bvid="BV1", oid=1, rpid=2, uid=3, uname="u", content="hi",
                  is_top=True)
        # 内容列的位置按列名算：前面有 acc/vtitle/bvid/ctime/uname/media
        self.assertEqual(row_values(row)[6], "[置顶] hi")


class SkipPinnedDeleteTest(unittest.TestCase):
    def _job(self, skip_top=True):
        from bcg.store import Config

        cfg = Config.__new__(Config)          # 不走磁盘，只借 get/set 那套逻辑
        cfg.data = {"delete.skip_top": skip_top, "delete.dry_run": True,
                    "delete.rate_per_minute": 10, "delete.daily_limit": 100}
        sess = type("S", (), {})()
        job = DeleteJob(sess, cfg, lambda _e: None)
        job.audit = type("A", (), {"stats_today": staticmethod(lambda _k: 0)})()
        return job

    def test_protected_danmaku_is_skipped(self):
        job = self._job()
        row = Row(bvid="BV1", oid=1, rpid=0, uid=3, uname="u", content="x",
                  kind="danmaku", dmid=7, is_protected=True)
        with patch.object(job, "verify_ownership", return_value=(True, object(), "")), \
                patch.object(job, "_audit"), \
                patch.object(job, "_delete_one") as dele:
            stats = job.run([row], my_mid=1)
        dele.assert_not_called()
        self.assertEqual(stats["skip"], 1)

    def test_plain_danmaku_not_skipped(self):
        job = self._job()
        row = Row(bvid="BV1", oid=1, rpid=0, uid=3, uname="u", content="x",
                  kind="danmaku", dmid=7)
        with patch.object(job, "verify_ownership", return_value=(True, object(), "")), \
                patch.object(job, "_audit"), \
                patch.object(job, "_delete_one", return_value="ok"):
            stats = job.run([row], my_mid=1)
        self.assertEqual(stats["ok"], 1)


if __name__ == "__main__":
    unittest.main()
