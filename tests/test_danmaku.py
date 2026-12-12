# -*- coding: utf-8 -*-
"""弹幕接口与弹幕扫描任务的离线测试：不联网，只喂假响应。

覆盖实测确认的边界（2026-12-08）：
- /x/v2/dm/search 必须带 oid + type，total 精确
- ps 上限 1000（超过要夹住，不能把 2000 丢给服务端）
- member /x/web/danmu/recent 的 ps 上限 200，total_items 是精确总数
- 弹幕行的 rpid 恒为 0，去重、删除、结果表 key 都必须走 dmid
"""
import unittest

from bcg import api
from bcg.http import BiliError


class _FakeSession:
    """按 URL 结尾回不同 payload，并记录每次调用的参数。"""

    def __init__(self, search=None, recent=None, view=None, fail=None):
        self.search = search
        self.recent = recent
        self.view = view
        self.fail = fail or {}
        self.calls = []

    def request(self, url, params=None, data=None, method=None, retries=3,
                expect=0, allow_codes=None, headers=None, fast_fail=False):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        for suffix, code in self.fail.items():
            if url.endswith(suffix):
                raise BiliError(code, f"模拟 {code}")
        if url.endswith("/x/v2/dm/search"):
            return self.search or {}
        if url.endswith("/x/web/danmu/recent"):
            return self.recent or {}
        if url.endswith("/x/web/archive/parts"):
            return self.view or {}
        raise AssertionError(f"未预期的 URL: {url}")


def _dm(dmid, msg="弹幕", oid=43361962169, ctime=1700000000, progress=1000):
    """dm/search 返回的一条（字段名与 recent 略有差异，这里按 search 的来）。"""
    return {
        "id_str": str(dmid),
        "id": dmid,
        "oid": oid,
        "aid": 117565133166573,
        "bvid": "BV1xx411c7mD",
        "title": "测试稿件",
        "mid": 2000 + dmid,
        "uname": f"u{dmid}",
        "msg": msg,
        "ctime": ctime,
        "progress": progress,
        "mode": 1,
        "color": 16777215,
        "fontsize": 25,
        "pool": 0,
        "state": 0,
        "like_count": 0,
    }


class TestListVideoDanmaku(unittest.TestCase):
    def test_parses_fields(self):
        fs = _FakeSession(search={"page": {"num": 1, "size": 50, "total": 1},
                                  "result": [_dm(123, "你好")]})
        out, total, pn = api.list_video_danmaku(fs, 43361962169)
        self.assertEqual(total, 1)
        self.assertEqual(pn, 1)
        self.assertEqual(len(out), 1)
        dm = out[0]
        self.assertEqual(dm.dmid, 123)
        self.assertEqual(dm.content, "你好")
        self.assertEqual(dm.oid, 43361962169)
        self.assertEqual(dm.bvid, "BV1xx411c7mD")
        self.assertEqual(dm.progress, 1000)
        self.assertEqual(dm.mode, 1)

    def test_sends_oid_and_type(self):
        fs = _FakeSession(search={"page": {"total": 0}, "result": []})
        api.list_video_danmaku(fs, 999)
        params = fs.calls[0][1]
        self.assertEqual(params["oid"], 999)
        self.assertEqual(params["type"], api.TYPE_VIDEO)
        self.assertEqual(params["pn"], 1)

    def test_uses_danmaku_referer(self):
        fs = _FakeSession(search={"page": {"total": 0}, "result": []})
        api.list_video_danmaku(fs, 999)
        self.assertEqual(fs.calls[0][2].get("Referer"), api.DM_REFERER)

    def test_ps_clamped_to_1000(self):
        """ps=2000 服务端会 -400，必须在本地夹到 1000。"""
        fs = _FakeSession(search={"page": {"total": 0}, "result": []})
        api.list_video_danmaku(fs, 999, ps=2000)
        self.assertEqual(fs.calls[0][1]["ps"], api.DM_SEARCH_PS_MAX)
        self.assertEqual(api.DM_SEARCH_PS_MAX, 1000)

    def test_keyword_passed(self):
        fs = _FakeSession(search={"page": {"total": 0}, "result": []})
        api.list_video_danmaku(fs, 999, keyword="加微信")
        self.assertEqual(fs.calls[0][1]["keyword"], "加微信")

    def test_keyword_omitted_when_empty(self):
        fs = _FakeSession(search={"page": {"total": 0}, "result": []})
        api.list_video_danmaku(fs, 999)
        self.assertNotIn("keyword", fs.calls[0][1])

    def test_dedupes_by_dmid(self):
        fs = _FakeSession(search={"page": {"total": 3},
                                  "result": [_dm(1), _dm(1), _dm(2)]})
        out, total, _ = api.list_video_danmaku(fs, 1)
        self.assertEqual([d.dmid for d in out], [1, 2])
        self.assertEqual(total, 3)

    def test_skips_zero_dmid(self):
        fs = _FakeSession(search={"page": {"total": 1},
                                  "result": [_dm(0), _dm(5)]})
        out, _, _ = api.list_video_danmaku(fs, 1)
        self.assertEqual([d.dmid for d in out], [5])

    def test_permission_error_propagates(self):
        fs = _FakeSession(fail={"/x/v2/dm/search": -403})
        with self.assertRaises(BiliError) as ctx:
            api.list_video_danmaku(fs, 1)
        self.assertEqual(ctx.exception.code, -403)


class TestParseDanmakuRobustness(unittest.TestCase):
    """真实响应里踩到的坑（2026-12-08 端到端验证打出来的）。"""

    def test_color_hex_string_from_recent(self):
        """member 域 recent 的 color 是十六进制字符串 'ffffff'，不是整数。

        直接 int() 会 ValueError——这条是真实接口打出来的，假数据测不出。
        """
        raw = _dm(1)
        raw["color"] = "ffffff"
        fs = _FakeSession(recent={"page": 1, "total_items": 1, "list": [raw]})
        out, _, _ = api.list_recent_danmaku(fs)
        self.assertEqual(out[0].color, 16777215)

    def test_color_hex_with_hash(self):
        raw = _dm(1)
        raw["color"] = "#11890"
        fs = _FakeSession(recent={"page": 1, "total_items": 1, "list": [raw]})
        out, _, _ = api.list_recent_danmaku(fs)
        self.assertEqual(out[0].color, 0x11890)

    def test_color_decimal_int_from_search(self):
        """api 域 dm/search 的 color 是十进制整数。"""
        raw = _dm(1)
        raw["color"] = 16777215
        fs = _FakeSession(search={"page": {"total": 1}, "result": [raw]})
        out, _, _ = api.list_video_danmaku(fs, 1)
        self.assertEqual(out[0].color, 16777215)

    def test_color_garbage_falls_back_zero(self):
        raw = _dm(1)
        raw["color"] = "not-a-color"
        fs = _FakeSession(recent={"page": 1, "total_items": 1, "list": [raw]})
        out, _, _ = api.list_recent_danmaku(fs)
        self.assertEqual(out[0].color, 0)

    def test_string_numbers_accepted(self):
        """平台偶尔把数字字段给成字符串，不能因此崩。"""
        raw = _dm(1)
        raw["oid"] = "43361962169"
        raw["aid"] = "117565133166573"
        raw["mid"] = "12345"
        raw["ctime"] = "1700000000"
        raw["mode"] = "1"
        raw["pool"] = "0"
        raw["like_count"] = "7"
        fs = _FakeSession(search={"page": {"total": 1}, "result": [raw]})
        out, _, _ = api.list_video_danmaku(fs, 1)
        d = out[0]
        self.assertEqual(d.oid, 43361962169)
        self.assertEqual(d.aid, 117565133166573)
        self.assertEqual(d.uid, 12345)
        self.assertEqual(d.ctime, 1700000000)
        self.assertEqual(d.like_count, 7)

    def test_missing_fields_default_zero(self):
        fs = _FakeSession(search={"page": {"total": 1},
                                  "result": [{"id_str": "9"}]})
        out, _, _ = api.list_video_danmaku(fs, 1)
        d = out[0]
        self.assertEqual(d.dmid, 9)
        self.assertEqual(d.content, "")
        self.assertEqual(d.color, 0)
        self.assertEqual(d.progress, 0)

    def test_dmid_from_id_when_no_id_str(self):
        fs = _FakeSession(search={"page": {"total": 1},
                                  "result": [{"id": 12345}]})
        out, _, _ = api.list_video_danmaku(fs, 1)
        self.assertEqual(out[0].dmid, 12345)


class TestListRecentDanmaku(unittest.TestCase):
    def test_parses_playtime_as_progress(self):
        """recent 用 playtime（秒，浮点），要换算成毫秒。"""
        raw = _dm(7)
        raw.pop("progress")
        raw["playtime"] = 33.28
        fs = _FakeSession(recent={"page": 1, "total_items": 1, "list": [raw]})
        out, total, pn = api.list_recent_danmaku(fs)
        self.assertEqual(total, 1)
        self.assertEqual(pn, 1)
        self.assertEqual(out[0].progress, 33280)

    def test_ps_clamped_to_200(self):
        """ps>=500 服务端直接返回空 data，必须夹到 200。"""
        fs = _FakeSession(recent={"page": 1, "total_items": 0, "list": []})
        api.list_recent_danmaku(fs, ps=500)
        self.assertEqual(fs.calls[0][1]["ps"], api.DM_RECENT_PS_MAX)
        self.assertEqual(api.DM_RECENT_PS_MAX, 200)

    def test_total_from_total_items(self):
        fs = _FakeSession(recent={"page": 1, "total_items": 16,
                                  "list": [_dm(1), _dm(2)]})
        _, total, _ = api.list_recent_danmaku(fs)
        self.assertEqual(total, 16)

    def test_dedupes(self):
        fs = _FakeSession(recent={"page": 1, "total_items": 2,
                                  "list": [_dm(1), _dm(1)]})
        out, _, _ = api.list_recent_danmaku(fs)
        self.assertEqual(len(out), 1)


class TestGetVideoCids(unittest.TestCase):
    """走创作中心 /x/web/archive/parts，不用公开 view。"""

    def test_returns_all_cids(self):
        fs = _FakeSession(view={"archive": {"aid": 116720635288448},
                                "part_list": [{"cid": 38990188136, "duration": 566},
                                              {"cid": 38990251930, "duration": 566},
                                              {"cid": 38990317455, "duration": 566}]})
        aid, cids, dur = api.get_video_cids(fs, "BV1xx411c7mD")
        self.assertEqual(aid, 116720635288448)
        self.assertEqual(cids, [38990188136, 38990251930, 38990317455])
        self.assertEqual(dur, 566 * 3)

    def test_uses_member_parts_endpoint(self):
        """必须是 member 域的 archive/parts，不能是公开的 view。"""
        fs = _FakeSession(view={"archive": {"aid": 1}, "part_list": [{"cid": 9}]})
        api.get_video_cids(fs, "BVx")
        url = fs.calls[0][0]
        self.assertIn("member.bilibili.com", url)
        self.assertTrue(url.endswith("/x/web/archive/parts"))
        self.assertNotIn("/x/web-interface/view", url)

    def test_no_parts(self):
        fs = _FakeSession(view={"archive": {"aid": 1}, "part_list": []})
        _, cids, dur = api.get_video_cids(fs, "BVx")
        self.assertEqual(cids, [])
        self.assertEqual(dur, 0)

    def test_skips_zero_cid(self):
        fs = _FakeSession(view={"archive": {"aid": 1},
                                "part_list": [{"cid": 0}, {"cid": 5}]})
        _, cids, _ = api.get_video_cids(fs, "BVx")
        self.assertEqual(cids, [5])

    def test_dedupes_repeated_cid(self):
        """part_list 理论上不该重复，但重复了会白扫一遍——去重掉。"""
        fs = _FakeSession(view={"archive": {"aid": 1},
                                "part_list": [{"cid": 5}, {"cid": 5},
                                              {"cid": 6}]})
        _, cids, _ = api.get_video_cids(fs, "BVx")
        self.assertEqual(cids, [5, 6])


class TestDanmakuRow(unittest.TestCase):
    """弹幕行的 rpid 恒为 0，媒体列显示时间点。"""

    def _row(self, **kw):
        from bcg.worker import Row
        base = dict(bvid="BV1", oid=1, rpid=0, uid=2, uname="u", content="c",
                    kind="danmaku", dmid=99, cid=5, progress=33280)
        base.update(kw)
        return Row(**base)

    def test_media_text_shows_seconds(self):
        self.assertEqual(self._row().media_text, "33.3s")

    def test_comment_media_text_unchanged(self):
        row = self._row(kind="comment", dmid=0, progress=0, pictures=["a", "b"])
        self.assertEqual(row.media_text, "2图")

    def test_row_key_distinguishes_danmaku(self):
        from bcg.gui import row_values
        a = self._row(dmid=1)
        b = self._row(dmid=2)
        # 两条弹幕的 rpid 都是 0（弹幕没有 rpid），所以末列（rpid 位）必须显示 dmid
        self.assertEqual(a.rpid, 0)
        self.assertEqual(b.rpid, 0)
        # rpid 列在最后（前面有 acc/vtitle/bvid/.../floorrel），弹幕行显示「弹{id}」
        self.assertIn("弹1", row_values(a)[-1])
        self.assertIn("弹2", row_values(b)[-1])


class TestDanmakuScanJob(unittest.TestCase):
    def setUp(self):
        from bcg.store import Config
        import tempfile
        from pathlib import Path
        self._tmp = tempfile.TemporaryDirectory()
        import os
        os.environ["BCG_HOME"] = self._tmp.name
        self.cfg = Config(Path(self._tmp.name) / "config.json")
        self.cfg.set("rules.items", [])
        api.clear_risk()

    def tearDown(self):
        import os
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _job(self, session, **kw):
        from bcg.worker import DanmakuScanJob
        events = []
        job = DanmakuScanJob(session, self.cfg, events.append, **kw)
        return job, events

    def test_is_scan_job_subclass(self):
        """界面靠 isinstance(job, ScanJob) 控制停止按钮，必须成立。"""
        from bcg.worker import DanmakuScanJob, ScanJob
        self.assertTrue(issubclass(DanmakuScanJob, ScanJob))

    def test_per_video_scans_all_cids(self):
        fs = _FakeSession(
            view={"archive": {"aid": 7},
                  "part_list": [{"cid": 11, "duration": 50},
                                {"cid": 22, "duration": 50}]},
            search={"page": {"num": 1, "total": 1}, "result": [_dm(1, oid=11)]},
        )
        job, events = self._job(fs, incremental=False)
        rows = job.run([{"bvid": "BV1"}])
        # 去重是按分 P 各自算的，两个分 P 各返回一条 → 两行
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].kind, "danmaku")
        self.assertEqual(rows[0].dmid, 1)
        self.assertEqual(rows[0].rpid, 0)
        oids = [c[1].get("oid") for c in fs.calls if c[0].endswith("/x/v2/dm/search")]
        self.assertIn(11, oids)
        self.assertIn(22, oids)

    def test_rows_emitted_during_scan(self):
        fs = _FakeSession(
            view={"archive": {"aid": 7}, "part_list": [{"cid": 11, "duration": 100}]},
            search={"page": {"num": 1, "total": 2},
                    "result": [_dm(1, oid=11), _dm(2, oid=11)]},
        )
        job, events = self._job(fs, incremental=False)
        job.run([{"bvid": "BV1"}])
        # 1.23 起改成批量推：攒够一批发一次 {"type":"rows"}，
        # 十万条逐行 emit 会把 Tk 主线程拖死
        pushed = []
        for e in events:
            if e.get("type") == "rows":
                pushed.extend(e.get("data") or [])
        self.assertEqual(len(pushed), 2)

    def test_forbidden_stops_that_cid(self):
        fs = _FakeSession(
            view={"archive": {"aid": 7}, "part_list": [{"cid": 11, "duration": 100}]},
            fail={"/x/v2/dm/search": -403},
        )
        job, events = self._job(fs, incremental=False)
        rows = job.run([{"bvid": "BV1"}])
        self.assertEqual(rows, [])
        self.assertTrue(any("无权限" in str(e.get("message", ""))
                            for e in events if e.get("type") == "log"))

    def test_incremental_skips_old(self):
        fs = _FakeSession(
            view={"archive": {"aid": 7}, "part_list": [{"cid": 11, "duration": 100}]},
            search={"page": {"num": 1, "total": 2},
                    "result": [_dm(1, oid=11, ctime=100),
                               _dm(2, oid=11, ctime=200)]},
        )
        job, events = self._job(fs, incremental=False)
        rows = job.run([{"bvid": "BV1"}])
        self.assertEqual(len(rows), 2)
        # 断点写进去之后，第二次增量应该全部跳过
        newest = max(r.ctime for r in rows)
        self.assertEqual(newest, 200)
        fs2 = _FakeSession(
            view={"archive": {"aid": 7}, "part_list": [{"cid": 11, "duration": 100}]},
            search={"page": {"num": 1, "total": 2},
                    "result": [_dm(1, oid=11, ctime=100),
                               _dm(2, oid=11, ctime=200)]},
        )
        job2, _ = self._job(fs2, incremental=True)
        rows2 = job2.run([{"bvid": "BV1"}])
        self.assertEqual(rows2, [])

    def test_recent_mode_uses_member_endpoint(self):
        fs = _FakeSession(recent={"page": 1, "total_items": 1,
                                  "list": [_dm(5)]})
        job, events = self._job(fs, incremental=False, recent_only=True)
        rows = job.run([])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].dmid, 5)
        self.assertTrue(any(c[0].endswith("/x/web/danmu/recent")
                            for c in fs.calls))

    def test_rule_engine_applies(self):
        self.cfg.set("rules.items", [{
            "name": "联系方式", "enabled": True, "pattern": "微信",
            "kind": "regex", "flags": "",
        }])
        fs = _FakeSession(
            view={"archive": {"aid": 7}, "part_list": [{"cid": 11, "duration": 100}]},
            search={"page": {"num": 1, "total": 2},
                    "result": [_dm(1, "加微信领福利", oid=11),
                               _dm(2, "正常弹幕", oid=11)]},
        )
        job, _ = self._job(fs, incremental=False)
        rows = job.run([{"bvid": "BV1"}])
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0].matched)
        self.assertFalse(rows[1].matched)


class _PerCidSession:
    """按 oid（cid）回不同弹幕页，用来测「每个分 P 各自一个断点」。"""

    def __init__(self, part_list, pages):
        self.part_list = part_list
        self.pages = pages          # {cid: (page_dict, [dm, ...])}

    def request(self, url, params=None, data=None, method=None, retries=3,
                expect=0, allow_codes=None, headers=None, fast_fail=False):
        params = dict(params or {})
        if url.endswith("/x/web/archive/parts"):
            return {"archive": {"aid": 7}, "part_list": self.part_list}
        if url.endswith("/x/v2/dm/search"):
            page, dms = self.pages.get(int(params["oid"]), ({"total": 0}, []))
            return {"page": page, "result": dms}
        raise AssertionError(f"未预期的 URL: {url}")


class TestDanmakuCheckpointPerCid(unittest.TestCase):
    """1.13.2：弹幕断点从「一条全局水位」改成「每个分 P 一个」。

    修的是这个坑：扫完 A 视频（最新弹幕抬到 T）再扫 B 视频，B 里比 T 旧的弹幕
    全被 `ctime <= T` 跳过 —— 换个视频就整片漏，日志还只说「没有新弹幕」。
    """

    def setUp(self):
        from bcg.store import Config
        import os
        import tempfile
        from pathlib import Path
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        self.cfg = Config(Path(self._tmp.name) / "config.json")
        self.cfg.set("rules.items", [])
        api.clear_risk()

    def tearDown(self):
        import os
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _job(self, session, **kw):
        from bcg.worker import DanmakuScanJob
        events = []
        return DanmakuScanJob(session, self.cfg, events.append, **kw), events

    def test_each_cid_keeps_its_own_watermark(self):
        """cid 11 的水位到 100 之后，cid 23 里 ctime=50 的弹幕照样要收。"""
        s1 = _PerCidSession([{"cid": 11}, {"cid": 22}],
                            {11: ({"total": 1}, [_dm(1, oid=11, ctime=100)]),
                             22: ({"total": 1}, [_dm(2, oid=22, ctime=100)])})
        job, _ = self._job(s1, incremental=False)
        self.assertEqual(len(job.run([{"bvid": "BV1"}])), 2)
        self.assertEqual(job.checkpoint.get(job.cid_key(11))["last_ctime"], 100)
        self.assertEqual(job.checkpoint.get(job.cid_key(22))["last_ctime"], 100)

        # 换一个视频：cid 11 还是老内容（跳过），cid 23 是新的分 P（ctime 比 100 旧也得收）
        s2 = _PerCidSession([{"cid": 11}, {"cid": 23}],
                            {11: ({"total": 2}, [_dm(1, oid=11, ctime=100),
                                                 _dm(3, oid=11, ctime=150)]),
                             23: ({"total": 1}, [_dm(4, oid=23, ctime=50)])})
        job2, _ = self._job(s2, incremental=True)
        rows = job2.run([{"bvid": "BV1"}])
        self.assertEqual(sorted(r.ctime for r in rows), [50, 150])
        self.assertEqual(job2.checkpoint.get(job2.cid_key(23))["last_ctime"], 50)

    def test_page_cap_does_not_advance_checkpoint(self):
        """只翻了一页就走了（页数上限），水位不能动，否则没扫到的那段永久丢。"""
        self.cfg.set("scan.max_pages", 1)
        s = _PerCidSession([{"cid": 11}],
                           {11: ({"total": 5}, [_dm(1, oid=11, ctime=100),
                                                _dm(2, oid=11, ctime=200)])})
        job, events = self._job(s, incremental=True)
        job.run([{"bvid": "BV1"}])
        self.assertNotIn("last_ctime", job.checkpoint.get(job.cid_key(11)))
        self.assertTrue(any("断点不推进" in str(e.get("message", ""))
                            for e in events if e.get("type") == "log"))

    def test_legacy_global_checkpoint_is_ignored(self):
        """老的全局水位（__DANMAKU_AGGREGATE__）不能再压新分 P。"""
        s = _PerCidSession([{"cid": 11}],
                           {11: ({"total": 1}, [_dm(1, oid=11, ctime=100)])})
        job, events = self._job(s, incremental=True)
        job.checkpoint.update(job.LEGACY_KEY, last_ctime=999, title="创作中心弹幕")
        rows = job.run([{"bvid": "BV1"}])
        self.assertEqual(len(rows), 1)
        self.assertTrue(any("旧的全局弹幕断点" in str(e.get("message", ""))
                            for e in events if e.get("type") == "log"))

    def test_recent_mode_writes_recent_key(self):
        """跨稿件最近弹幕没有 cid，写自己的键，不去碰 legacy。"""
        fs = _FakeSession(recent={"page": 1, "total_items": 1,
                                  "list": [_dm(5, ctime=777)]})
        job, _ = self._job(fs, incremental=False, recent_only=True)
        self.assertEqual(len(job.run([])), 1)
        self.assertEqual(job.checkpoint.get(job.RECENT_KEY)["last_ctime"], 777)
        self.assertNotIn("last_ctime", job.checkpoint.get(job.LEGACY_KEY))


class TestDanmakuDelete(unittest.TestCase):
    """弹幕删除走 /x/v2/dm/edit/state（state=1），不是独立的 /del 接口。"""

    def setUp(self):
        from bcg.store import Config
        import tempfile
        from pathlib import Path
        import os
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        self.cfg = Config(Path(self._tmp.name) / "config.json")

    def tearDown(self):
        import os
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def test_delete_uses_edit_state_with_state_1(self):
        """删除必须打 /x/v2/dm/edit/state 且 state=1，oid 传 cid。"""
        calls = []

        class _S:
            bili_jct = "tok"

            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                calls.append((url, dict(data or {}), method, dict(headers or {})))
                return {}

        api.delete_danmaku(_S(), 11, 42)
        self.assertEqual(len(calls), 1)
        url, data, method, headers = calls[0]
        self.assertTrue(url.endswith("/x/v2/dm/edit/state"), url)
        self.assertEqual(method, "POST")
        self.assertEqual(data["state"], 1)
        self.assertEqual(data["oid"], 11)          # cid，不是 aid
        self.assertEqual(data["dmids"], "42")
        self.assertEqual(data["csrf"], "tok")
        self.assertEqual(data["csrf_token"], "tok")
        self.assertIn("danmaku/manage", headers.get("Referer", ""))

    def test_batch_dmids_comma_separated(self):
        """dmids 支持逗号分隔批量（前端就是这么拼的）。"""
        calls = []

        class _S:
            bili_jct = "tok"

            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                calls.append(dict(data or {}))
                return {}

        api.set_danmaku_state(_S(), 11, [1, 2, 3], api.DM_STATE_PROTECT)
        self.assertEqual(calls[0]["dmids"], "1,2,3")
        self.assertEqual(calls[0]["state"], 2)

    def test_delete_requires_csrf(self):
        """没有 bili_jct 必须直接抛，不能发请求。"""
        calls = []

        class _S:
            bili_jct = ""

            def request(self, *a, **kw):
                calls.append(a)
                return {}

        with self.assertRaises(BiliError) as ctx:
            api.delete_danmaku(_S(), 11, 42)
        self.assertEqual(ctx.exception.code, -111)
        self.assertEqual(calls, [])

    def test_delete_rejects_empty_dmid(self):
        calls = []

        class _S:
            bili_jct = "tok"

            def request(self, *a, **kw):
                calls.append(a)
                return {}

        with self.assertRaises(BiliError):
            api.delete_danmaku(_S(), 11, 0)
        self.assertEqual(calls, [])

    def test_danmaku_exists_true_when_present(self):
        class _S:
            def request(self, url, params=None, **kw):
                return {"page": {"num": 1, "total": 1},
                        "result": [{"id_str": "42", "oid": 11, "msg": "x"}]}

        self.assertTrue(api.danmaku_exists(_S(), 11, 42))
        self.assertFalse(api.danmaku_exists(_S(), 11, 43))

    def test_danmaku_row_verifies_after_delete(self):
        """回查发现弹幕还在，必须报 fail，不能返回 ok 骗用户。"""
        from bcg.worker import DeleteJob, Row
        from unittest import mock
        calls = []

        class _S:
            bili_jct = "tok"

            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                calls.append(url)
                if url.endswith("/x/v2/dm/edit/state"):
                    return {}
                # 回查：弹幕仍然在
                return {"page": {"num": 1, "total": 1},
                        "result": [{"id_str": "42", "oid": 11, "msg": "x"}]}

        job = DeleteJob(_S(), self.cfg, lambda e: None)
        row = Row(bvid="BV1", oid=7, rpid=0, uid=1, uname="u", content="c",
                  kind="danmaku", dmid=42, cid=11, progress=33280)
        with mock.patch("bcg.api.time.sleep"):
            outcome = job._delete_one(row)
        self.assertNotEqual(outcome, "ok")
        self.assertTrue(outcome.startswith("fail"), outcome)
        self.assertIn("回查", outcome)

    def test_danmaku_row_ok_when_gone_after_delete(self):
        """回查确认弹幕没了，才算 ok。"""
        from bcg.worker import DeleteJob, Row
        from unittest import mock
        calls = []

        class _S:
            bili_jct = "tok"

            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                calls.append(url)
                if url.endswith("/x/v2/dm/edit/state"):
                    return {}
                # 回查：列表已空
                return {"page": {"num": 1, "total": 0}, "result": []}

        job = DeleteJob(_S(), self.cfg, lambda e: None)
        row = Row(bvid="BV1", oid=7, rpid=0, uid=1, uname="u", content="c",
                  kind="danmaku", dmid=42, cid=11, progress=33280)
        with mock.patch("bcg.api.time.sleep"):
            self.assertEqual(job._delete_one(row), "ok")
        # 必须真的发过删除 + 回查两条请求
        self.assertTrue(any(u.endswith("/x/v2/dm/edit/state") for u in calls))
        self.assertTrue(any(u.endswith("/x/v2/dm/search") for u in calls))

    def test_confirm_waits_before_checking(self):
        """删除是异步的（约 1.1 秒后才消失），确认必须先等再查。"""
        from unittest import mock
        seq = []

        class _S:
            def request(self, url, params=None, **kw):
                # 第一次回查还在，第二次才消失
                if seq:
                    return {"page": {"num": 1, "total": 0}, "result": []}
                seq.append(1)
                return {"page": {"num": 1, "total": 1},
                        "result": [{"id_str": "42", "oid": 11, "msg": "x"}]}

        with mock.patch("bcg.api.time.sleep") as sl:
            self.assertTrue(api.confirm_danmaku_deleted(_S(), 11, 42))
        self.assertGreaterEqual(sl.call_count, 2, "每次回查前都要等")

    def test_confirm_false_when_never_gone(self):
        from unittest import mock

        class _S:
            def request(self, url, params=None, **kw):
                return {"page": {"num": 1, "total": 1},
                        "result": [{"id_str": "42", "oid": 11, "msg": "x"}]}

        with mock.patch("bcg.api.time.sleep"):
            self.assertFalse(api.confirm_danmaku_deleted(_S(), 11, 42, attempts=2))

    def test_comment_row_uses_reply_del(self):
        from bcg.worker import DeleteJob, Row
        calls = []

        class _S:
            bili_jct = "x"

            def request(self, url, params=None, data=None, method=None, retries=3,
                        expect=0, allow_codes=None, headers=None, fast_fail=False):
                calls.append((url, dict(data or {})))
                return {}

        job = DeleteJob(_S(), self.cfg, lambda e: None)
        row = Row(bvid="BV1", oid=7, rpid=99, uid=1, uname="u", content="c")
        self.assertEqual(job._delete_one(row), "ok")
        self.assertTrue(calls[0][0].endswith("/x/v2/reply/del"))
        self.assertEqual(calls[0][1]["rpid"], 99)

    def test_queue_keeps_danmaku_rows(self):
        """弹幕行 rpid=0，旧逻辑会把它们全当无效行丢掉。"""
        from bcg.worker import DeleteJob, Row
        job = DeleteJob(_S_ok(), self.cfg, lambda e: None)
        rows = [
            Row(bvid="BV1", oid=7, rpid=0, uid=1, uname="u", content="a",
                kind="danmaku", dmid=1, cid=11),
            Row(bvid="BV1", oid=7, rpid=0, uid=2, uname="v", content="b",
                kind="danmaku", dmid=2, cid=11),
            Row(bvid="BV1", oid=7, rpid=5, uid=3, uname="w", content="c"),
        ]
        stats = job.run(rows, my_mid=1, dry_run=True)
        # dry-run 不发请求，三行都应该进入队列并标记 ok
        self.assertEqual(stats["ok"], 3)


class _S_ok:
    """假会话：view 接口回本人稿件，让归属校验通过。"""
    bili_jct = "x"

    def request(self, url, params=None, data=None, method=None, retries=3,
                expect=0, allow_codes=None, headers=None, fast_fail=False):
        if url.endswith("/x/web-interface/view"):
            return {"bvid": "BV1", "aid": 7, "title": "t",
                    "owner": {"mid": 1}, "stat": {"reply": 0}, "pubdate": 0}
        return {}


if __name__ == "__main__":
    unittest.main()
