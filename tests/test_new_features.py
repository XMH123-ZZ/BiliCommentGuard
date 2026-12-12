# -*- coding: utf-8 -*-
"""本轮新增功能的测试：列顺序/显隐、CSV 账号列、自动翻译。"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

import re

from bcg import i18n, translate
from bcg._i18n_en import EN
from bcg.commentlist import resolve_columns
from bcg.gui import (CSV_AGENT_HEAD, CSV_RANK_HEAD, CSV_ROWS_HEAD,
                     export_row_values, rank_sort_key)
from bcg.worker import Row

DATA_COLS = ("acc", "bvid", "ctime", "uname", "content")


class ResolveColumnsTest(unittest.TestCase):
    """列设置：开关只影响显隐，顺序错了会读到隔壁列的数据，所以这两件事都要卡住。"""

    def test_default_is_data_order(self):
        self.assertEqual(resolve_columns(DATA_COLS), list(DATA_COLS))

    def test_hidden_dropped(self):
        self.assertEqual(resolve_columns(DATA_COLS, None, ["acc"]),
                         ["bvid", "ctime", "uname", "content"])

    def test_order_respected(self):
        self.assertEqual(resolve_columns(DATA_COLS, ["content", "bvid"], []),
                         ["content", "bvid", "acc", "ctime", "uname"])

    def test_unknown_keys_ignored(self):
        """配置里留着已经不存在的列名，不能让它插进表里。"""
        self.assertEqual(resolve_columns(DATA_COLS, ["nope", "bvid"], ["gone"]),
                         ["bvid", "acc", "ctime", "uname", "content"])

    def test_all_hidden_falls_back_to_all(self):
        """全关掉等于整表失灵，这里退回全显示。"""
        self.assertEqual(resolve_columns(DATA_COLS, [], list(DATA_COLS)),
                         list(DATA_COLS))


class CsvHeadersTest(unittest.TestCase):
    def test_rows_head_starts_with_account(self):
        self.assertEqual(CSV_ROWS_HEAD[0], "账号")
        self.assertIn("BV号", CSV_ROWS_HEAD)
        self.assertIn("ctime（本地时间）", CSV_ROWS_HEAD)
        self.assertEqual(len(CSV_ROWS_HEAD), len(set(CSV_ROWS_HEAD)))

    def test_rows_head_has_video_columns(self):
        """评论 CSV 前面五列：账号 / 稿件标题 / 发布 / 弹幕数 / 评论数。"""
        self.assertEqual(CSV_ROWS_HEAD[:5],
                         ["账号", "稿件标题", "发布", "弹幕数", "评论数"])
        self.assertEqual(len(CSV_ROWS_HEAD), 21)
        self.assertEqual(CSV_ROWS_HEAD.index("判定"), 15)   # 导回靠表头名找，位置只做记录
        # 正文分两列，别再用一个含糊的「内容」
        self.assertIn("评论内容", CSV_ROWS_HEAD)
        self.assertIn("弹幕内容", CSV_ROWS_HEAD)
        self.assertNotIn("内容", CSV_ROWS_HEAD)

    def test_agent_head_starts_with_account(self):
        self.assertEqual(CSV_AGENT_HEAD[0], "账号")
        self.assertIn("评论内容", CSV_AGENT_HEAD)
        self.assertEqual(len(CSV_AGENT_HEAD), len(set(CSV_AGENT_HEAD)))


class ExportRowValuesTest(unittest.TestCase):
    """评论 / 弹幕共用一份 21 列表头：正文按类型进各自的列，另一列留空。"""

    def _row(self, **kw):
        base = dict(bvid="BV1", oid=1, rpid=2, uid=3, uname="u", content="正文",
                    video_title="标题", video_dm=64, video_reply=12,
                    video_pub=1796851264)
        base.update(kw)
        return Row(**base)

    def _cell(self, row, name):
        from bcg.gui import CSV_ROWS_HEAD
        return export_row_values(row)[CSV_ROWS_HEAD.index(name)]

    def test_length_matches_head(self):
        self.assertEqual(len(export_row_values(self._row())), len(CSV_ROWS_HEAD))

    def test_comment_row_fills_comment_text_only(self):
        row = self._row()
        self.assertEqual(self._cell(row, "评论内容"), "正文")
        self.assertEqual(self._cell(row, "弹幕内容"), "")

    def test_danmaku_row_fills_danmaku_text_only(self):
        row = self._row(kind="danmaku", dmid=99, cid=5, progress=33280)
        self.assertEqual(self._cell(row, "评论内容"), "")
        self.assertEqual(self._cell(row, "弹幕内容"), "正文")

    def test_counts_go_into_their_own_columns(self):
        row = self._row()
        self.assertEqual(self._cell(row, "弹幕数"), 64)
        self.assertEqual(self._cell(row, "评论数"), 12)
        self.assertEqual(self._cell(row, "发布"), "2026-12-10")

    def test_danmaku_row_keeps_video_counts(self):
        """弹幕行也要带稿件的评论数 / 弹幕数，弹幕 CSV 和评论 CSV 才是一套口径。"""
        row = self._row(kind="danmaku", dmid=7, cid=5)
        self.assertEqual(self._cell(row, "弹幕数"), 64)
        self.assertEqual(self._cell(row, "评论数"), 12)


class RankHeadTest(unittest.TestCase):
    def test_rank_head_has_account_and_new_columns(self):
        self.assertEqual(CSV_RANK_HEAD[:6], ["排名", "账号", "稿件标题", "BV号", "时长", "发布"])
        self.assertEqual(len(CSV_RANK_HEAD), 13)
        self.assertEqual(len(CSV_RANK_HEAD), len(set(CSV_RANK_HEAD)))


class RankSortTest(unittest.TestCase):
    """排行窗口的时长 / 发布两列：不能按字符串比，否则 1:02:03 会排在 03:12 后面。"""

    def test_length_sorted_by_seconds(self):
        items = [
            dict(length="03:12", comment=0),
            dict(length="1:02:03", comment=0),
            dict(length=1240, comment=0),
            dict(length="", comment=0),
        ]
        order = [i["length"] for i in sorted(items, key=lambda i: rank_sort_key("length", i), reverse=True)]
        self.assertEqual(order, ["1:02:03", 1240, "03:12", ""])

    def test_pub_sorted_by_timestamp(self):
        items = [dict(created=0), dict(created=1762400000), dict(created=1745193600)]
        order = [i["created"] for i in sorted(items, key=lambda i: rank_sort_key("pub", i), reverse=True)]
        self.assertEqual(order, [1762400000, 1745193600, 0])

    def test_numeric_field_and_comment_tiebreak(self):
        items = [dict(danmaku=5, comment=1), dict(danmaku=5, comment=9), dict(danmaku=9, comment=0)]
        order = [i["comment"] for i in sorted(items, key=lambda i: rank_sort_key("danmaku", i), reverse=True)]
        self.assertEqual(order, [0, 9, 1])


class _Fake:
    """假翻译接口：不联网，按「EN:原文」回，用来验证队列与缓存。"""
    ready = True

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def translate_batch(self, texts, target):
        self.calls.append(list(texts))
        return {t: "EN:" + t for t in texts}


class TranslateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="bcg_tr_test_"))
        self.cache = self.dir / translate.CACHE_NAME
        translate.configure("", None)           # 每个用例从关着的状态开始
        translate.clear_cache()

    def tearDown(self) -> None:
        translate.configure("", None)
        translate.clear_cache()

    def test_needs_only_cjk_for_english(self):
        self.assertTrue(translate.needs("三分钟看完显卡行情", "en"))
        self.assertFalse(translate.needs("OpenGL benchmark 2026", "en"))
        self.assertFalse(translate.needs("a", "en"))
        self.assertFalse(translate.needs("中文", ""))

    def test_disabled_returns_original(self):
        self.assertEqual(translate.t("三分钟"), "三分钟")
        self.assertEqual(translate.feed(["三分钟"]), 0)

    def test_feed_batches_and_caches(self):
        fake = _Fake()
        hits = []
        translate.configure("en", fake, self.cache, notify=lambda: hits.append(1))
        self.assertTrue(translate.enabled())
        self.assertEqual(translate.feed(["中文标题", "路人甲", "Pure English title"]), 2)
        for _ in range(60):
            if translate.t("中文标题").startswith("EN:") and not translate.stats()["busy"]:
                break
            time.sleep(0.05)
        self.assertEqual(translate.t("中文标题"), "EN:中文标题")
        self.assertEqual(translate.t("路人甲"), "EN:路人甲")
        self.assertEqual(translate.t("Pure English title"), "Pure English title")   # 纯英文不白花调用次数
        self.assertTrue(self.cache.exists())
        self.assertTrue(hits)

    def test_cache_survives_restart(self):
        fake = _Fake()
        translate.configure("en", fake, self.cache)
        translate.feed(["中文标题"])
        for _ in range(60):
            if translate.t("中文标题").startswith("EN:") and not translate.stats()["busy"]:
                break
            time.sleep(0.05)
        translate.configure("", None)
        translate.configure("en", _Fake(), self.cache)      # 模拟重启：重新读缓存
        self.assertEqual(translate.t("中文标题"), "EN:中文标题")

    def test_row_display_uses_translation(self):
        """结果表显示的用户名/正文跟着翻译走，原始值不动（导出还是原文）。"""
        row = Row(bvid="BV1", oid=1, rpid=2, uid=3, uname="路人甲", content="有需要的私我")
        self.assertEqual(row.display_uname, "路人甲")
        translate.configure("en", _Fake(), self.cache)
        translate.feed(["路人甲", "有需要的私我"])
        for _ in range(60):
            if translate.t("有需要的私我").startswith("EN:") and not translate.stats()["busy"]:
                break
            time.sleep(0.05)
        self.assertEqual(row.display_uname, "EN:路人甲")
        self.assertEqual(row.display_text, "EN:有需要的私我")
        self.assertEqual(row.uname, "路人甲")
        self.assertEqual(row.content, "有需要的私我")


if __name__ == "__main__":
    unittest.main()


class I18nParityTest(unittest.TestCase):
    """中英对齐：列头用单数、箭头在英文下换成能显示的字符。"""

    def tearDown(self) -> None:
        i18n.set_language("zh")

    def test_account_header_singular_in_english(self):
        i18n.set_language("en")
        self.assertEqual(i18n.trc("账号"), "Account")
        i18n.set_language("zh")
        self.assertEqual(i18n.trc("账号"), "账号")

    def test_other_headers_still_follow_table(self):
        i18n.set_language("en")
        self.assertEqual(i18n.trc("判定"), "Verdict")
        self.assertEqual(i18n.trc("时长"), "Length")

    def test_arrow_switches_with_language(self):
        i18n.set_language("zh")
        self.assertEqual(i18n.arrow(True), " ▼")
        self.assertEqual(i18n.arrow(False), " ▲")
        i18n.set_language("en")
        self.assertEqual(i18n.arrow(True), " v")
        self.assertEqual(i18n.arrow(False), " ^")

    def test_no_chinese_in_short_english_values(self):
        """短词条（按钮、列头、状态）里不许再有汉字；长句子只有规则说明会保留暗号样例。"""
        zh = re.compile(r"[\u4e00-\u9fff]")
        bad = [k for k, v in EN.items() if zh.search(v) and len(v) < 20]
        self.assertEqual(bad, [])

    def test_empty_placeholder_translated(self):
        self.assertEqual(EN.get("空"), "empty")
