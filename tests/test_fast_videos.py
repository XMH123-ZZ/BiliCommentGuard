"""两个筛选开关（并集）+ 快速稿件接口 + 封面 CDN 缩略图。

用户 2026-12-08 定的两条：
1. 「只看有评论」「只看有弹幕」默认都勾，两者取**并集**（不是交集）
2. 排行从「弹幕数量排行」改成「全部排行」，按钮叫「排行」
"""
import unittest

from bcg import api, cover
from bcg.gui import filter_videos


class TestFilterUnion(unittest.TestCase):
    def setUp(self):
        self.items = [
            {"bvid": "A", "title": "有评论有弹幕", "comment": 8, "danmaku": 3},
            {"bvid": "B", "title": "只有评论", "comment": 5, "danmaku": 0},
            {"bvid": "C", "title": "只有弹幕", "comment": 0, "danmaku": 2},
            {"bvid": "D", "title": "两样都没有", "comment": 0, "danmaku": 0},
        ]

    def _bvids(self, **kw):
        return [i["bvid"] for i in filter_videos(self.items, "", None, **kw)]

    def test_both_off_keeps_all(self):
        self.assertEqual(self._bvids(), ["A", "B", "C", "D"])

    def test_only_replied(self):
        self.assertEqual(self._bvids(only_replied=True), ["A", "B"])

    def test_only_danmaku(self):
        self.assertEqual(self._bvids(only_danmaku=True), ["A", "C"])

    def test_both_on_is_union_not_intersection(self):
        """两个都勾必须是并集——交集只剩 A，列表会被压到几乎看不见。"""
        got = self._bvids(only_replied=True, only_danmaku=True)
        self.assertEqual(got, ["A", "B", "C"])
        self.assertNotIn("D", got)
        self.assertNotEqual(got, ["A"], "两个都勾不能退化成交集")

    def test_keyword_still_applies_with_switches(self):
        got = [i["bvid"] for i in filter_videos(
            self.items, "只有评论", None, only_replied=True, only_danmaku=True)]
        self.assertEqual(got, ["B"])

    def test_missing_danmaku_field_counts_as_zero(self):
        items = [{"bvid": "X", "title": "老数据", "comment": 0}]
        got = filter_videos(items, "", None, only_replied=True, only_danmaku=True)
        self.assertEqual(got, [])

    def test_sort_still_works_with_switches(self):
        got = [i["bvid"] for i in filter_videos(
            self.items, "", ("danmaku", True),
            only_replied=True, only_danmaku=True)]
        self.assertEqual(got, ["A", "C", "B"])


class TestListAllArchives(unittest.TestCase):
    """list_all_archives：把创作中心字段映射成稿件表用的键名。"""

    def _session(self, pages):
        """pages: {pn: (arc_audits, count)}"""
        class _S:
            def __init__(self):
                self.calls = []

            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                pn = int((params or {}).get("pn", 1))
                self.calls.append(pn)
                audits, count = pages.get(pn, ([], 0))
                return {"arc_audits": audits, "page": {"pn": pn, "ps": 50,
                                                       "count": count}}

        return _S()

    def _audit(self, bvid="BV1", danmaku=8, reply=71, view=73937, dur=638):
        return {"Archive": {"aid": 1, "bvid": bvid, "title": "t",
                            "cover": "http://i0.hdslb.com/bfs/archive/x.jpg",
                            "duration": dur, "ptime": 1700000000},
                "stat": {"danmaku": danmaku, "reply": reply, "view": view,
                         "like": 3, "coin": 2, "favorite": 4, "share": 5},
                "cid_list": [11, 22]}

    def test_field_mapping(self):
        fs = self._session({1: ([self._audit()], 1)})
        items, count, note = api.list_all_archives(fs)
        self.assertEqual(count, 1)
        self.assertEqual(note, "")
        it = items[0]
        self.assertEqual(it["bvid"], "BV1")
        self.assertEqual(it["comment"], 71)          # stat.reply
        self.assertEqual(it["danmaku"], 8)
        self.assertEqual(it["play"], 73937)          # stat.view
        self.assertEqual(it["length"], 638)          # duration（秒）
        self.assertEqual(it["created"], 1700000000)  # ptime
        self.assertEqual(it["pic"], "http://i0.hdslb.com/bfs/archive/x.jpg")
        self.assertEqual(it["like"], 3)
        self.assertEqual(it["coin"], 2)
        self.assertEqual(it["favorite"], 4)
        self.assertEqual(it["share"], 5)

    def test_stops_when_count_reached(self):
        fs = self._session({1: ([self._audit("BV1")] * 50, 50)})
        items, count, _ = api.list_all_archives(fs)
        self.assertEqual(len(items), 50)
        self.assertEqual(fs.calls, [1], "够数了就不该再翻页")

    def test_partial_on_error_returns_note(self):
        """拉一半被限流：已拿到的照样返回，并带备注说明不全。"""
        from bcg.http import BiliError

        def one_audit():
            return {"Archive": {"bvid": "BV1", "title": "t", "duration": 1,
                                "ptime": 1, "cover": ""},
                    "stat": {"danmaku": 1, "reply": 1, "view": 1},
                    "cid_list": []}

        class _S:
            def __init__(self):
                self.n = 0

            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                self.n += 1
                if self.n == 1:
                    # 必须给满一页：不满页会走「提前结束」分支，压根翻不到第二页
                    return {"arc_audits": [one_audit()] * 50,
                            "page": {"count": 100}}
                raise BiliError(-412, "请求被拦截")

        items, _count, note = api.list_all_archives(_S())
        self.assertEqual(len(items), 50)
        self.assertIn("只拿到前 50 个", note)

    def test_first_page_error_raises(self):
        from bcg.http import BiliError

        class _S:
            def request(self, *a, **k):
                raise BiliError(-412, "请求被拦截")

        with self.assertRaises(BiliError):
            api.list_all_archives(_S())

    def test_status_param_is_passed_through(self):
        """「含未通过」开关靠 status 传参，必须真的传到接口上。"""
        seen = []

        class _S:
            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                seen.append((params or {}).get("status"))
                return {"arc_audits": [], "page": {"count": 0}}

        api.list_all_archives(_S(), status="all")
        self.assertEqual(seen, ["all"])
        seen.clear()
        api.list_all_archives(_S())           # 默认只拉已发布
        self.assertEqual(seen, ["pubed"])


class TestThumbUrl(unittest.TestCase):
    def test_appends_cdn_suffix(self):
        got = cover.thumb_url("http://i0.hdslb.com/bfs/archive/abc.jpg")
        self.assertTrue(got.endswith(cover.THUMB_SUFFIX))
        self.assertIn("abc.jpg@", got)

    def test_https_normalized(self):
        got = cover.thumb_url("//i0.hdslb.com/bfs/archive/abc.jpg")
        self.assertTrue(got.startswith("https://"))

    def test_not_double_appended(self):
        once = cover.thumb_url("http://i0.hdslb.com/bfs/archive/abc.jpg")
        self.assertEqual(cover.thumb_url(once), once)

    def test_empty_stays_empty(self):
        self.assertEqual(cover.thumb_url(""), "")
        self.assertEqual(cover.thumb_url(None), "")

    def test_cache_path_differs_from_original(self):
        """缩略图和原图必须落在不同缓存文件，不然会互相覆盖。"""
        raw = "http://i0.hdslb.com/bfs/archive/abc.jpg"
        self.assertNotEqual(cover.cache_path(raw), cover.cache_path(cover.thumb_url(raw)))


class TestFetchCovers(unittest.TestCase):
    def test_empty_input(self):
        self.assertEqual(cover.fetch_covers([]), {})
        self.assertEqual(cover.fetch_covers(["", None]), {})

    def test_dedupes_urls(self):
        """同一张图传三次只该下一张。"""
        seen = []

        def fake(url, timeout=8.0, thumb=True):
            seen.append(url)
            from pathlib import Path
            return Path("/tmp/x.img")

        orig = cover.fetch_cover
        cover.fetch_cover = fake
        try:
            out = cover.fetch_covers(["http://a/1.jpg", "http://a/1.jpg", "http://a/1.jpg"])
        finally:
            cover.fetch_cover = orig
        self.assertEqual(len(out), 1)
        self.assertEqual(len(seen), 1, "重复地址不该重复下载")


if __name__ == "__main__":
    unittest.main()
