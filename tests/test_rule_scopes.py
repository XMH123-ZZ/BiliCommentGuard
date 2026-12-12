# -*- coding: utf-8 -*-
"""规则的两个开关（评论开启 / 弹幕开启）+ 弹幕数量排行 的离线测试。

背景：原来一条规则只有一个「启用」，弹幕和评论共用同一批规则。
现在拆成两个开关，同一条规则可以只管评论、只管弹幕、或者两边都管。
老配置只有 enabled，必须原样继承，不能因为加了新字段就全变关。
"""
import os
import tempfile
import unittest
from pathlib import Path

from bcg import api
from bcg.http import BiliError
from bcg.rules import (Rule, RuleEngine, RuleError, KIND_ALL, KIND_COMMENT,
                       KIND_DANMAKU)


class TestRuleScopes(unittest.TestCase):
    def test_legacy_config_follows_old_switch(self):
        """老配置只有 enabled：两个新开关都得跟着它走。"""
        r = Rule.from_dict({"name": "联系方式", "pattern": "微信", "enabled": True})
        self.assertTrue(r.enabled_comment)
        self.assertTrue(r.enabled_danmaku)

        off = Rule.from_dict({"name": "联系方式", "pattern": "微信", "enabled": False})
        self.assertFalse(off.enabled_comment)
        self.assertFalse(off.enabled_danmaku)

    def test_new_fields_win_over_legacy(self):
        r = Rule.from_dict({"name": "x", "pattern": "微信", "enabled": True,
                            "enabled_comment": False, "enabled_danmaku": True})
        self.assertFalse(r.enabled_comment)
        self.assertTrue(r.enabled_danmaku)

    def test_positional_construction_still_works(self):
        """内置规则是按位置参数构造的，加字段不能把它们弄坏。"""
        r = Rule("联系方式", "微信", True, True, "说明")
        self.assertTrue(r.enabled_comment)
        self.assertTrue(r.enabled_danmaku)
        self.assertEqual(r.note, "说明")

    def test_to_dict_roundtrip(self):
        r = Rule("x", "微信", False, True, "", enabled_comment=True,
                 enabled_danmaku=False)
        data = r.to_dict()
        self.assertTrue(data["enabled_comment"])
        self.assertFalse(data["enabled_danmaku"])
        # enabled 要继续写盘，老版本程序读到才不会把规则当关的
        self.assertTrue(data["enabled"])
        back = Rule.from_dict(data)
        self.assertTrue(back.enabled_comment)
        self.assertFalse(back.enabled_danmaku)

    def test_to_dict_all_off(self):
        data = Rule("x", "微信", enabled_comment=False, enabled_danmaku=False).to_dict()
        self.assertFalse(data["enabled"])
        self.assertFalse(data["enabled_comment"])
        self.assertFalse(data["enabled_danmaku"])

    def test_active_for(self):
        r = Rule("x", "微信", enabled_comment=True, enabled_danmaku=False)
        self.assertTrue(r.active_for(KIND_COMMENT))
        self.assertFalse(r.active_for(KIND_DANMAKU))
        self.assertTrue(r.active_for(KIND_ALL))

        both_off = Rule("x", "微信", enabled_comment=False, enabled_danmaku=False)
        self.assertFalse(both_off.active_for(KIND_ALL))


class TestEngineKind(unittest.TestCase):
    def _rules(self):
        return [
            Rule("只管评论", "微信", enabled_comment=True, enabled_danmaku=False),
            Rule("只管弹幕", "加群", enabled_comment=False, enabled_danmaku=True),
            Rule("两边都管", "刷粉", enabled_comment=True, enabled_danmaku=True),
        ]

    def test_comment_engine_only_comment_rules(self):
        engine = RuleEngine(self._rules(), kind=KIND_COMMENT)
        self.assertEqual(len(engine), 2)
        self.assertTrue(engine.match("加微信").matched)
        self.assertFalse(engine.match("进群").matched)   # 弹幕规则不该出现在评论里

    def test_danmaku_engine_only_danmaku_rules(self):
        engine = RuleEngine(self._rules(), kind=KIND_DANMAKU)
        self.assertEqual(len(engine), 2)
        self.assertTrue(engine.match("扫码加群").matched)
        self.assertFalse(engine.match("加微信").matched)

    def test_all_engine_takes_any_enabled(self):
        engine = RuleEngine(self._rules(), kind=KIND_ALL)
        self.assertEqual(len(engine), 3)

    def test_default_kind_is_all(self):
        """默认不能变：规则测试框和既有单测都靠它。"""
        self.assertEqual(RuleEngine(self._rules()).kind, KIND_ALL)

    def test_disabled_rule_dropped(self):
        rules = [Rule("关掉的", "微信", enabled_comment=False, enabled_danmaku=False)]
        self.assertEqual(len(RuleEngine(rules, kind=KIND_COMMENT)), 0)
        self.assertEqual(len(RuleEngine(rules, kind=KIND_DANMAKU)), 0)

    def test_bad_kind_rejected(self):
        with self.assertRaises(RuleError):
            RuleEngine([Rule("x", "微信")], kind="video")


class _FakeSession:
    """按 URL 结尾回不同 payload。"""

    def __init__(self, search=None, view=None, vlist=None):
        self.search = search
        self.view = view
        self.vlist = vlist
        self.calls = []

    def request(self, url, params=None, data=None, method=None, retries=3,
                expect=0, allow_codes=None, headers=None, fast_fail=False):
        self.calls.append((url, dict(params or {})))
        if url.endswith("/x/v2/dm/search"):
            return self.search or {}
        if url.endswith("/x/web/archive/parts"):
            return self.view or {}
        raise AssertionError(f"未预期的 URL: {url}")

    def signed_get(self, url, params):
        self.calls.append((url, dict(params or {})))
        return {"list": {"vlist": self.vlist or []}, "page": {"count": len(self.vlist or [])}}


def _dm(dmid, msg, oid=11, ctime=1700000000):
    return {
        "id_str": str(dmid), "id": dmid, "oid": oid, "aid": 7,
        "bvid": "BV1", "title": "测试稿件", "mid": 2000 + dmid,
        "uname": f"u{dmid}", "msg": msg, "ctime": ctime, "progress": 1000,
        "mode": 1, "color": 16777215, "fontsize": 25, "pool": 0, "state": 0,
        "like_count": 0,
    }


class TestScanJobsUseOwnScope(unittest.TestCase):
    """弹幕任务只吃「弹幕开启」的规则，评论任务只吃「评论开启」的。"""

    def setUp(self):
        from bcg.store import Config
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        self.cfg = Config(Path(self._tmp.name) / "config.json")
        self.cfg.set("rules.items", [
            {"name": "只管评论", "pattern": "微信", "enabled": True,
             "enabled_comment": True, "enabled_danmaku": False},
            {"name": "只管弹幕", "pattern": "加群", "enabled": True,
             "enabled_comment": False, "enabled_danmaku": True},
        ])
        api.clear_risk()

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def test_danmaku_job_uses_danmaku_scope(self):
        from bcg.worker import DanmakuScanJob
        fs = _FakeSession(
            view={"archive": {"aid": 7}, "part_list": [{"cid": 11, "duration": 100}]},
            search={"page": {"num": 1, "total": 2},
                    "result": [_dm(1, "加微信领福利"), _dm(2, "扫码加群")]},
        )
        job = DanmakuScanJob(fs, self.cfg, lambda e: None, incremental=False)
        rows = job.run([{"bvid": "BV1"}])
        self.assertEqual(len(rows), 2)
        # 「只管评论」的规则不该命中弹幕
        self.assertFalse(rows[0].matched)
        self.assertTrue(rows[1].matched)
        self.assertEqual(rows[1].hits, ["只管弹幕"])

    def test_comment_job_uses_comment_scope(self):
        from bcg.worker import ScanJob
        job = ScanJob(_FakeSession(), self.cfg, lambda e: None, incremental=False)
        engine = job.build_engine()
        self.assertEqual(len(engine), 1)
        self.assertTrue(engine.match("加微信").matched)
        self.assertFalse(engine.match("扫码加群").matched)

    def test_danmaku_engine_kind(self):
        from bcg.worker import DanmakuScanJob, ScanJob
        self.assertEqual(DanmakuScanJob.ENGINE_KIND, KIND_DANMAKU)
        self.assertEqual(ScanJob.ENGINE_KIND, KIND_COMMENT)


class TestDanmakuCountInVideoList(unittest.TestCase):
    """空间列表的 video_review 就是弹幕数，排行靠它。"""

    def test_parses_video_review_as_danmaku(self):
        fs = _FakeSession(vlist=[{
            "bvid": "BV1xx411c7mD", "aid": 1, "title": "t",
            "comment": 71, "video_review": 8, "play": 73937,
            "created": 1700000000, "length": "10:38", "pic": "",
        }])
        out = api.list_own_videos(fs, 123)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["danmaku"], 8)
        self.assertEqual(out[0]["comment"], 71)

    def test_missing_field_defaults_zero(self):
        fs = _FakeSession(vlist=[{"bvid": "BVx", "title": "t"}])
        out = api.list_own_videos(fs, 123)
        self.assertEqual(out[0]["danmaku"], 0)


class TestListOwnArchives(unittest.TestCase):
    """创作中心稿件管理列表：一次给出弹幕/评论/播放/点赞/投币/收藏/分享。"""

    def _session(self, payload):
        class _S:
            def __init__(self):
                self.calls = []

            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                self.calls.append((url, dict(params or {}), dict(headers or {})))
                return payload

        return _S()

    def _payload(self):
        return {
            "arc_audits": [{
                "Archive": {"aid": 117625044671983, "bvid": "BV1xx411c7mD",
                            "title": "小孟", "cover": "http://x.jpg",
                            "duration": 4598, "ptime": 1795939380},
                "stat": {"view": 308, "danmaku": 8, "reply": 71, "favorite": 14,
                         "coin": 0, "share": 0, "like": 6},
                "cid_list": [43650384467, 43650384468],
            }],
            "page": {"pn": 1, "ps": 50, "count": 344},
        }

    def test_parses_all_stats(self):
        s = self._session(self._payload())
        items, count = api.list_own_archives(s, pn=1)
        self.assertEqual(count, 344)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["bvid"], "BV1xx411c7mD")
        self.assertEqual(it["danmaku"], 8)
        self.assertEqual(it["comment"], 71)
        self.assertEqual(it["play"], 308)
        self.assertEqual(it["like"], 6)
        self.assertEqual(it["favorite"], 14)
        self.assertEqual(it["coin"], 0)
        self.assertEqual(it["share"], 0)
        self.assertEqual(it["cids"], [43650384467, 43650384468])
        self.assertEqual(it["duration"], 4598)

    def test_uses_member_endpoint_and_referer(self):
        s = self._session(self._payload())
        api.list_own_archives(s, pn=2)
        url, params, headers = s.calls[0]
        self.assertTrue(url.endswith("/x/web/archives"))
        self.assertIn("member.bilibili.com", url)
        self.assertEqual(params["pn"], 2)
        self.assertEqual(params["status"], "pubed")
        self.assertEqual(headers.get("Referer"), api.ARCHIVE_REFERER)

    def test_ps_clamped(self):
        s = self._session(self._payload())
        api.list_own_archives(s, ps=500)
        self.assertEqual(s.calls[0][1]["ps"], api.ARCHIVE_PS_MAX)

    def test_keyword_only_when_given(self):
        s = self._session(self._payload())
        api.list_own_archives(s)
        self.assertNotIn("keyword", s.calls[0][1])
        s2 = self._session(self._payload())
        api.list_own_archives(s2, keyword="原神")
        self.assertEqual(s2.calls[0][1]["keyword"], "原神")

    def test_empty_payload(self):
        items, count = api.list_own_archives(self._session({}))
        self.assertEqual(items, [])
        self.assertEqual(count, 0)


class TestVideoSortByDanmaku(unittest.TestCase):
    def test_sort_desc(self):
        from bcg.gui import filter_videos
        items = [
            {"bvid": "BV1", "title": "a", "danmaku": 2, "comment": 9},
            {"bvid": "BV2", "title": "b", "danmaku": 8, "comment": 1},
            {"bvid": "BV3", "title": "c", "danmaku": 0, "comment": 5},
        ]
        out = filter_videos(items, "", ("danmaku", True))
        self.assertEqual([i["bvid"] for i in out], ["BV2", "BV1", "BV3"])

    def test_sort_asc(self):
        from bcg.gui import filter_videos
        items = [
            {"bvid": "BV1", "title": "a", "danmaku": 2},
            {"bvid": "BV2", "title": "b", "danmaku": 8},
        ]
        out = filter_videos(items, "", ("danmaku", False))
        self.assertEqual([i["bvid"] for i in out], ["BV1", "BV2"])

    def test_missing_danmaku_key_is_zero(self):
        """手动加的 BV 没有弹幕数字段，排序不能炸。"""
        from bcg.gui import filter_videos
        items = [{"bvid": "BV1", "title": "a"}, {"bvid": "BV2", "title": "b", "danmaku": 3}]
        out = filter_videos(items, "", ("danmaku", True))
        self.assertEqual([i["bvid"] for i in out], ["BV2", "BV1"])


if __name__ == "__main__":
    unittest.main()
