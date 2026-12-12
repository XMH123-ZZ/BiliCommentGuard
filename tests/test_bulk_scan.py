# -*- coding: utf-8 -*-
"""大数据量读取的离线测试：十万条评论 + 二十万条弹幕，中途真出错也不许丢。

覆盖 1.23 引入的「读不完不罢休」四件事：
1. 页级重试：单页失败三次才认输，认输也只影响这一页
2. 页码书签：失败停在哪一页，下一轮从那一页接着读，前面不重复拉
3. 对已读数据零丢弃：失败时已经读到的行必须原样返回
4. 批量推送：不再逐行 emit（十万条会把 Tk 主线程拖死）

这些都是纯离线用例，用假 Session 按 pn 现算响应，不联网。
"""
import os
import tempfile
import unittest
from pathlib import Path

from bcg import api
from bcg.http import BiliError


def _comment(rpid, ctime, oid=9001, bvid="BV1BULK"):
    return {
        "rpid": rpid, "oid": oid, "bvid": bvid, "title": "压测稿件",
        "member": {"mid": 5000 + rpid, "uname": f"u{rpid}"},
        "content": {"message": f"第 {rpid} 条"},
        "ctime": ctime, "like": 0, "rcount": 0, "root": 0, "parent": 0,
    }


class _PagedSession:
    """按 pn / ps 现算 fulllist 响应，可指定「第几页前 N 次请求必失败」。"""

    def __init__(self, total=10000, start_ctime=1_700_000_000,
                 fail_pn=None, fail_times=3):
        self.total = total
        self.start_ctime = start_ctime
        self.fail_pn = fail_pn
        self.fail_times = fail_times
        self.hits = {}          # pn -> 已失败次数
        self.calls = []
        self.logged_in = True

    def request(self, url, params=None, data=None, method=None, retries=3,
                expect=0, allow_codes=None, headers=None, fast_fail=False):
        p = dict(params or {})
        self.calls.append((url, p))
        pn = int(p.get("pn", 1))
        ps = int(p.get("ps", 20))
        if self.fail_pn is not None and pn == self.fail_pn:
            used = self.hits.get(pn, 0)
            if used < self.fail_times:
                self.hits[pn] = used + 1
                raise BiliError(-1, "模拟这一页网络抖动")
        start = (pn - 1) * ps
        items = []
        for i in range(start, min(start + ps, self.total)):
            items.append(_comment(100000 + i,
                                  self.start_ctime - i * 60))
        return {"page": {"num": pn, "size": ps, "total": self.total},
                "list": items}


class TestBulkScanResume(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        from bcg.store import Config
        self.cfg = Config(Path(self._tmp.name) / "config.json")
        self.cfg.set("rules.items", [])
        self.cfg.set("scan.page_size", 50)
        self.cfg.set("scan.max_pages", 0)
        self.cfg.set("scan.page_delay", 0.0)
        api.clear_risk()

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _job(self, session, plan=None, incremental=False):
        from bcg import gate
        from bcg.worker import ScanJob
        events = []
        job = ScanJob(session, self.cfg, events.append,
                      incremental=incremental, plan=plan or {"bulk": True})
        job.PAGE_BACKOFF = (0, 0, 0)      # 测试里不等真实退避
        gate.set_base(0.0)
        gate.reset()
        return job, events

    def _info(self):
        return api.VideoInfo(bvid="BV1BULK", aid=7007, title="压测稿件",
                             owner_mid=1, reply_count=10000,
                             pubdate=1_600_000_000, danmaku_count=0)

    def test_bulk_reads_everything_in_batches(self):
        """一万条一次读全：行数对得上，且是批量推而不是逐行推。"""
        from bcg.worker import RuleEngine
        from bcg.rules import WhiteList
        fs = _PagedSession(total=10000)
        job, events = self._job(fs)
        rows = job._scan_one("BV1BULK", self._info(),
                             RuleEngine([], logic="any", case_sensitive=False),
                             WhiteList(), None)
        self.assertEqual(len(rows), 10000)
        self.assertEqual(len({r.rpid for r in rows}), 10000)
        # 单页 50 条：一万条正好 200 页
        self.assertEqual(len(fs.calls), 200)
        row_events = [e for e in events if e.get("type") == "row"]
        batch_events = [e for e in events if e.get("type") == "rows"]
        self.assertEqual(len(row_events), 0, "不该再逐行推")
        self.assertTrue(batch_events, "应该攒批推")
        self.assertTrue(all(int(c[1].get("ps")) == 50 for c in fs.calls))

    def test_page_failure_keeps_read_rows_and_leaves_bookmark(self):
        """第 120 页怎么都拿不到：已读的 5950 条一条不丢，书签钉在第 120 页。"""
        from bcg.worker import RuleEngine
        from bcg.rules import WhiteList
        fs = _PagedSession(total=10000, fail_pn=120)
        job, _ = self._job(fs)
        rows = job._scan_one("BV1BULK", self._info(),
                             RuleEngine([], logic="any", case_sensitive=False),
                             WhiteList(), None)
        # 前 119 页 × 50 条，第 120 页三次都失败
        self.assertEqual(len(rows), 119 * 50)
        cp = job.checkpoint.get("BV1BULK")
        self.assertEqual(int(cp.get("pn")), 120)
        self.assertFalse(bool(cp.get("done", 1)))

    def test_resume_starts_from_bookmarked_page(self):
        """第二轮从第 120 页接着读：补上剩下的，且不回头重复拉前 119 页。"""
        from bcg.worker import RuleEngine
        from bcg.rules import WhiteList
        engine = RuleEngine([], logic="any", case_sensitive=False)
        wl = WhiteList()
        fs1 = _PagedSession(total=10000, fail_pn=120)
        job, _ = self._job(fs1)
        first = job._scan_one("BV1BULK", self._info(), engine, wl, None)
        self.assertEqual(len(first), 119 * 50)

        fs2 = _PagedSession(total=10000)
        job2, _ = self._job(fs2)
        rest = job2._scan_one("BV1BULK", self._info(), engine, wl, None)
        pages = [int(c[1].get("pn")) for c in fs2.calls]
        self.assertEqual(pages[0], 120, "必须从书签页起，不能回头重拉")
        self.assertEqual(len(rest), (200 - 119) * 50)
        merged = {r.rpid for r in first} | {r.rpid for r in rest}
        self.assertEqual(len(merged), 10000, "两轮合起来必须一条不少")

    def test_bookmark_invalid_after_range_change(self):
        """换了日期区间，旧页码必须作废：否则会从半空接一根断线。"""
        from bcg.worker import RuleEngine
        from bcg.rules import WhiteList
        engine = RuleEngine([], logic="any", case_sensitive=False)
        wl = WhiteList()
        fs1 = _PagedSession(total=10000, fail_pn=50)
        job, _ = self._job(fs1, plan={"bulk": True, "since": 1_600_000_000})
        job._scan_one("BV1BULK", self._info(), engine, wl, None)
        cp = job.checkpoint.get("BV1BULK")
        self.assertEqual(int(cp.get("origin")), 1_600_000_000)

        fs2 = _PagedSession(total=10000)
        job2, _ = self._job(fs2, plan={"bulk": True, "since": 1_650_000_000})
        job2._scan_one("BV1BULK", self._info(), engine, wl, None)
        self.assertEqual(int(fs2.calls[0][1].get("pn")), 1, "区间变了要回到第 1 页")

    def test_cap_in_middle_of_page_keeps_bookmark_on_that_page(self):
        """上限在一页中间用完：书签必须停在本页，推到下一页就漏掉本页剩下的。"""
        from bcg.worker import RuleEngine
        from bcg.rules import WhiteList
        fs = _PagedSession(total=10000)
        job, _ = self._job(fs, plan={"bulk": True, "max_rows": 120})
        rows = job._scan_one("BV1BULK", self._info(),
                             RuleEngine([], logic="any", case_sensitive=False),
                             WhiteList(), None)
        self.assertEqual(len(rows), 120)
        cp = job.checkpoint.get("BV1BULK")
        # 第 3 页只读了 20 条就被上限截断，书签必须留在第 3 页
        self.assertEqual(int(cp.get("pn")), 3)
        self.assertFalse(bool(cp.get("done", 1)))

        # 第二轮不限量：从第 3 页起，且总数凑齐 10000
        fs2 = _PagedSession(total=10000)
        job2, _ = self._job(fs2)
        rest = job2._scan_one("BV1BULK", self._info(),
                              RuleEngine([], logic="any", case_sensitive=False),
                              WhiteList(), None)
        self.assertEqual(int(fs2.calls[0][1].get("pn")), 3)
        merged = {r.rpid for r in rows} | {r.rpid for r in rest}
        self.assertEqual(len(merged), 10000)

    def test_bookmark_invalid_after_page_size_change(self):
        """改了「每页评论数」，旧页码指向的数据全变，必须回到第 1 页。"""
        from bcg.worker import RuleEngine
        from bcg.rules import WhiteList
        engine = RuleEngine([], logic="any", case_sensitive=False)
        wl = WhiteList()
        self.cfg.set("scan.page_size", 50)
        fs1 = _PagedSession(total=10000, fail_pn=40)
        job, _ = self._job(fs1, plan={"bulk": False})
        job._scan_one("BV1BULK", self._info(), engine, wl, None)
        cp = job.checkpoint.get("BV1BULK")
        self.assertEqual(int(cp.get("ps")), 50)
        self.assertEqual(int(cp.get("pn")), 40)

        self.cfg.set("scan.page_size", 20)
        fs2 = _PagedSession(total=10000)
        job2, _ = self._job(fs2, plan={"bulk": False})
        job2._scan_one("BV1BULK", self._info(), engine, wl, None)
        self.assertEqual(int(fs2.calls[0][1].get("pn")), 1, "ps 变了要从第 1 页重来")
        self.assertEqual(int(fs2.calls[0][1].get("ps")), 20)

    def test_max_pages_does_not_advance_watermark(self):
        """页数上限截断：后面还没读，「读完」标记和水位都不能写。"""
        from bcg.worker import RuleEngine
        from bcg.rules import WhiteList
        self.cfg.set("scan.max_pages", 2)
        fs = _PagedSession(total=10000)
        job, _ = self._job(fs)
        rows = job._scan_one("BV1BULK", self._info(),
                             RuleEngine([], logic="any", case_sensitive=False),
                             WhiteList(), None)
        self.assertEqual(len(rows), 100)
        cp = job.checkpoint.get("BV1BULK")
        self.assertEqual(int(cp.get("pn")), 3)
        self.assertFalse(bool(cp.get("done", 1)))
        self.assertEqual(int(cp.get("last_ctime") or 0), 0)

    def test_all_rows_deduped_across_overlap(self):
        from bcg.worker import RuleEngine
        from bcg.rules import WhiteList

        class _Drift(_PagedSession):
            def request(self, url, params=None, **kw):
                p = dict(params or {})
                pn = int(p.get("pn", 1))
                ps = int(p.get("ps", 50))
                self.calls.append((url, p))
                start = max(0, (pn - 1) * ps - 3)     # 每页故意往前错 3 条
                items = [_comment(100000 + i, self.start_ctime - i * 60)
                         for i in range(start, min(start + ps, self.total))]
                return {"page": {"num": pn, "size": ps, "total": self.total},
                        "list": items}

        fs = _Drift(total=500)
        job, _ = self._job(fs)
        rows = job._scan_one("BV1BULK", self._info(),
                             RuleEngine([], logic="any", case_sensitive=False),
                             WhiteList(), None)
        self.assertEqual(len({r.rpid for r in rows}), len(rows))


class TestUpAggregateWindow(unittest.TestCase):
    """聚合通道（本号全部稿件）的档位语义。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        from bcg.store import Config
        self.cfg = Config(Path(self._tmp.name) / "config.json")
        self.cfg.set("rules.items", [])
        self.cfg.set("scan.max_pages", 0)
        self.cfg.set("scan.page_delay", 0.0)
        api.clear_risk()

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _job(self, session, plan=None, incremental=True):
        from bcg import gate
        from bcg.worker import UpScanJob
        events = []
        job = UpScanJob(session, self.cfg, events.append,
                        incremental=incremental, plan=plan or {})
        job.PAGE_BACKOFF = (0, 0, 0)
        gate.set_base(0.0)
        gate.reset()
        return job, events

    def test_window_lower_bound_filters_and_keeps_watermark(self):
        """区间档：只收区间里的评论；水位只能往前推，不能被区间带回过去。"""
        start = 1_700_000_000
        fs = _PagedSession(total=1000, start_ctime=start)
        since = start - 100 * 60          # 只有前 100 条落在窗口里
        job, _ = self._job(fs, plan={"since": since, "until": 0, "max_rows": 0})
        # 库里水位比窗口新：区间档必须按区间读
        job.checkpoint.update("__UP_AGGREGATE__", last_ctime=start,
                              pn=0, done=True)
        rows = job.run(my_mid=1)
        self.assertEqual(len(rows), 100, "下界必须真的过滤掉更旧的评论")
        cp = job.checkpoint.get("__UP_AGGREGATE__")
        self.assertEqual(int(cp.get("last_ctime")), start, "水位不能被区间带回过去")

    def test_until_bound_does_not_stop_after_two_pages(self):
        """区间上界卡在很后面：前面整页都比 until 新时不能当成「扫完了」。"""
        start = 1_700_000_000
        fs = _PagedSession(total=1000, start_ctime=start)
        until = start - 150 * 60
        since = start - 300 * 60
        job, _ = self._job(fs, plan={"since": since, "until": until,
                                     "max_rows": 0})
        rows = job.run(my_mid=1)
        # 窗口内是第 150~299 条，共 150 条
        self.assertEqual(len(rows), 150)

    def test_max_pages_keeps_bookmark(self):
        """页数上限截断：书签停在下一页，不能写「读完」和水位。"""
        self.cfg.set("scan.max_pages", 2)
        fs = _PagedSession(total=1000)
        job, _ = self._job(fs, plan={"since": 0, "until": 0, "max_rows": 0},
                           incremental=False)
        rows = job.run(my_mid=1)
        self.assertEqual(len(rows), 100)
        cp = job.checkpoint.get("__UP_AGGREGATE__")
        self.assertEqual(int(cp.get("pn")), 3)
        self.assertFalse(bool(cp.get("done", 1)))
        self.assertEqual(int(cp.get("last_ctime") or 0), 0)


class TestCapIsPerRun(unittest.TestCase):
    """「上限」是这一次扫描的总额，不是每个稿件各读这么多。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        from bcg.store import Config
        self.cfg = Config(Path(self._tmp.name) / "config.json")
        self.cfg.set("rules.items", [])
        self.cfg.set("scan.page_size", 50)
        self.cfg.set("scan.max_pages", 0)
        self.cfg.set("scan.page_delay", 0.0)
        api.clear_risk()

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def test_cap_counts_across_videos(self):
        from bcg import gate
        from bcg.worker import ScanJob
        fs = _PagedSession(total=10000)
        events = []
        job = ScanJob(fs, self.cfg, events.append, incremental=False,
                      plan={"bulk": True, "max_rows": 120})
        job.PAGE_BACKOFF = (0, 0, 0)
        gate.set_base(0.0)
        gate.reset()
        job.skip_ownership = True
        targets = [
            {"bvid": "BV1AAA", "aid": 7007, "title": "甲", "comment": 10000,
             "created": 1_600_000_000, "danmaku": 0},
            {"bvid": "BV1BBB", "aid": 7008, "title": "乙", "comment": 10000,
             "created": 1_600_000_000, "danmaku": 0},
        ]
        rows = job.run(targets, my_mid=1)
        self.assertEqual(len(rows), 120, "两个稿件合起来只能读 120 条")
        self.assertEqual(len(fs.calls), 3, "第二个稿件不该再发请求")


class TestGate(unittest.TestCase):
    def test_slow_down_then_relax(self):
        from bcg import gate
        gate.set_base(0.2)
        start = gate.current()
        gate.slow_down()
        self.assertGreater(gate.current(), start)
        for _ in range(gate.RECOVER_AFTER + 2):
            gate.relax()
        self.assertLessEqual(gate.current(), gate.MAX_INTERVAL)
        gate.set_base(0.0)
        gate.reset()

    def test_wait_is_cheap_when_interval_zero(self):
        import time as _t
        from bcg import gate
        gate.set_base(0.0)
        gate.reset()
        t0 = _t.monotonic()
        for _ in range(50):
            gate.wait()
        self.assertLess(_t.monotonic() - t0, 1.0)


if __name__ == "__main__":
    unittest.main()
