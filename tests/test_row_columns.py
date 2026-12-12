# -*- coding: utf-8 -*-
"""结果表新增的两列：ctime（接口原始 Unix 时间戳）与 楼层关系。"""
from __future__ import annotations

import time
import unittest

from bcg import commentlist
from bcg.gui import row_values
from bcg.worker import Row


# 结果表的数据顺序（和 gui 里的 cols2 一致）：断言按列名取下标，不再写死数字
COLS = ("acc", "vtitle", "bvid", "ctime", "uname", "media", "content",
        "verdict", "hits", "action", "result", "floorrel", "rpid")


def _col(name: str) -> int:
    return COLS.index(name)


def _row(**kw) -> Row:
    base = dict(bvid="BV1", oid=1, rpid=2, uid=3, uname="u", content="正文")
    base.update(kw)
    return Row(**base)


class CtimeColumnTest(unittest.TestCase):
    def test_ctime_text_is_local_time(self):
        """ctime 列显示本地时间；同一时间戳换算结果跟本机时区走。"""
        expected = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1796851264))
        self.assertEqual(_row(ctime=1796851264).ctime_text, expected)
        self.assertRegex(_row(ctime=1796851264).ctime_text,
                         r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_ctime_raw_kept(self):
        """原始 Unix 时间戳单独留着，导出 CSV 要用。"""
        self.assertEqual(_row(ctime=1796851264).ctime_raw, "1796851264")

    def test_ctime_text_empty_when_zero(self):
        self.assertEqual(_row(ctime=0).ctime_text, "")

    def test_row_values_time_and_id(self):
        """ctime 在 BV 右边，楼层关系在 rpid 前面，rpid 在最右。"""
        row = _row(ctime=1796851264, floor=3)
        vals = row_values(row)
        self.assertEqual(len(vals), len(COLS))
        self.assertEqual(vals[_col("ctime")], row.ctime_text)
        self.assertEqual(vals[_col("floorrel")], "1级 · 3楼")
        self.assertEqual(vals[_col("rpid")], 2)

    def test_existing_columns_unchanged(self):
        """每列的语义跟列名绑定：加列只影响下标，不影响谁显示什么。"""
        row = _row(ctime=1796851264, is_top=True)
        vals = row_values(row)
        self.assertEqual(vals[_col("acc")], "")
        self.assertEqual(vals[_col("bvid")], "BV1")
        self.assertEqual(vals[_col("ctime")], row.ctime_text)
        self.assertEqual(vals[_col("uname")], "u")
        self.assertEqual(vals[_col("content")], "[置顶] 正文")
        self.assertEqual(vals[_col("action")], "")
        self.assertEqual(vals[_col("rpid")], 2)


class FloorRelationTest(unittest.TestCase):
    def test_top_level(self):
        self.assertEqual(_row().floor_text, "1级")

    def test_top_level_with_floor(self):
        self.assertEqual(_row(floor=3).floor_text, "1级 · 3楼")

    def test_sub_reply_to_someone(self):
        row = _row(is_sub=True, reply_to="Biggeger", floor=1)
        self.assertEqual(row.floor_text, "楼中楼 → @Biggeger · 1楼")

    def test_sub_without_parent_info(self):
        """被回复的那条已删（孤儿回复）时 parent_info 为空，只能标到这一层。"""
        self.assertEqual(_row(is_sub=True).floor_text, "楼中楼")

    def test_pinned_top_level(self):
        row = _row(is_top=True, floor=1)
        self.assertEqual(row.floor_text, "置顶 · 1楼")

    def test_danmaku_has_no_floor(self):
        row = _row(kind="danmaku", dmid=7, rpid=0)
        self.assertEqual(row.floor_text, "弹幕")

    def test_protected_danmaku(self):
        row = _row(kind="danmaku", dmid=7, rpid=0, is_protected=True)
        self.assertEqual(row.floor_text, "弹幕 · 置顶")


class ColumnLayoutTest(unittest.TestCase):
    def test_widths_and_headers_registered(self):
        for col in ("ctime", "floorrel"):
            self.assertIn(col, commentlist.COL_W)
            self.assertIn(col, commentlist.HEAD_TEXT)
        self.assertEqual(commentlist.HEAD_TEXT["ctime"], "ctime")
        self.assertEqual(commentlist.HEAD_TEXT["floorrel"], "楼层关系")


class VerdictColumnTest(unittest.TestCase):
    def test_verdict_only_two_values(self):
        """判定只给「正常 / 不正常」：干净的不扎眼，有问题的才看得出来。"""
        self.assertEqual(_row().verdict, "正常")
        self.assertEqual(_row(matched=True, hits=["导流关键词"]).verdict, "不正常")
        self.assertEqual(_row(ai_verdict="广告引流").verdict, "不正常")
        # 置顶 / 白名单 / 已删除不算违规，归正常
        self.assertEqual(_row(skip_reason="用户名白名单").verdict, "正常")

    def test_verdict_sits_before_hits(self):
        """判定在评论内容右边，命中规则排它后面。"""
        row = _row(matched=True, hits=["导流关键词"])
        vals = row_values(row)
        self.assertEqual(vals[_col("verdict")], "不正常")
        self.assertEqual(vals[_col("hits")], "导流关键词")
        self.assertEqual(_col("hits"), _col("verdict") + 1)


if __name__ == "__main__":
    unittest.main()
