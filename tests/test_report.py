"""日报口径 + 自动扫描租约的单测。

口径是这份功能的命门，所以测试盯三件事：
1. 跨日边界：昨天的评论不能算进今天，今天的不能漏
2. 人数：uid=0（注销/匿名）不算人，同一个人发十条也只算一人
3. 重复跑：租约没释放之前不许第二份同时进来
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from bcg import daily, report
from bcg.db import DB
from bcg.dbckpt import DbCheckpoint
from bcg.store import Config
from bcg.worker import Row


class ReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bcg_report_"))
        os.environ["BCG_HOME"] = str(self.tmp)
        self.db = DB(self.tmp / "data" / "bcg.db")
        self.d0, self.d1 = report.day_bounds(date.today())

    def tearDown(self) -> None:
        self.db.close()
        os.environ.pop("BCG_HOME", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add(self, key: str, kind: str, bvid: str, uid: int, ctime: int,
             deleted: int = 0, title: str = "") -> None:
        self.db.conn.execute(
            "INSERT INTO results(key, kind, bvid, uid, ctime, deleted, video_title)"
            " VALUES(?,?,?,?,?,?,?)",
            (key, kind, bvid, uid, ctime, deleted, title))
        self.db.conn.commit()

    def test_day_bounds_is_one_day(self) -> None:
        self.assertEqual(self.d1 - self.d0, 86400)

    def test_counts_and_people(self) -> None:
        self._add("c1", "comment", "BV1", 11, self.d0 + 60)
        self._add("c2", "comment", "BV1", 11, self.d0 + 120)   # 同一人
        self._add("c3", "comment", "BV2", 0, self.d0 + 180)    # 注销号，不算人
        self._add("d1", "danmaku", "BV1", 22, self.d0 + 240)
        self._add("d2", "danmaku", "BV2", 0, self.d0 + 300)

        r = report.collect(self.db)
        self.assertEqual(r["day"], date.today().isoformat())
        self.assertEqual(r["comments"], 3)
        self.assertEqual(r["comment_people"], 1)     # 只认 uid=11
        self.assertEqual(r["danmaku"], 2)
        self.assertEqual(r["danmaku_people"], 1)     # 只认 uid=22
        self.assertEqual(r["videos"], 2)             # BV1 BV2 各一次
        self.assertEqual(len(r["videos_hit"]), 2)

    def test_yesterday_and_tomorrow_are_excluded(self) -> None:
        self._add("old", "comment", "BV1", 11, self.d0 - 60)      # 昨天 23:59
        self._add("new", "comment", "BV1", 12, self.d0 + 60)      # 今天 00:01
        self._add("future", "comment", "BV1", 13, self.d1 + 60)   # 明天
        r = report.collect(self.db)
        self.assertEqual(r["comments"], 1)
        self.assertEqual(r["comment_people"], 1)

    def test_deleted_rows_do_not_count(self) -> None:
        self._add("c1", "comment", "BV1", 11, self.d0 + 60, deleted=1)
        r = report.collect(self.db)
        self.assertEqual(r["comments"], 0)
        self.assertEqual(r["videos"], 0)

    def test_empty_db_returns_zeros(self) -> None:
        r = report.collect(self.db)
        self.assertEqual(r["comments"], 0)
        self.assertEqual(r["danmaku"], 0)
        self.assertEqual(r["videos_hit"], [])
        self.assertIn("没有新评论", report.render_md(r))

    def test_save_writes_json_and_md(self) -> None:
        self._add("c1", "comment", "BV1", 11, self.d0 + 60, title="测试稿件")
        jp, mp, r = report.save(self.db)
        self.assertTrue(jp.exists())
        self.assertTrue(mp.exists())
        self.assertIn("日报_" + date.today().isoformat(), jp.name)
        md = mp.read_text(encoding="utf-8")
        self.assertIn("测试稿件", md)
        self.assertIn("新评论：**1** 条", md)
        self.assertEqual(report.load(date.today())["comments"], 1)

    def test_summary_line_mentions_all_numbers(self) -> None:
        self._add("c1", "comment", "BV1", 11, self.d0 + 60)
        line = report.summary_line(report.collect(self.db))
        self.assertIn("1 个稿件", line)
        self.assertIn("评论 1 条 / 1 人", line)
        self.assertIn("弹幕 0 条 / 0 人", line)


class PeriodTest(unittest.TestCase):
    """日 / 周 / 月 三档周期的边界与命名。

    周是自然周（周一起），月是自然月 —— 跨月、跨年那两天最容易算错。
    """

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bcg_period_"))
        os.environ["BCG_HOME"] = str(self.tmp)
        self.db = DB(self.tmp / "data" / "bcg.db")

    def tearDown(self) -> None:
        self.db.close()
        os.environ.pop("BCG_HOME", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ts(self, d: date, hour: int = 12, minute: int = 0) -> int:
        return int(datetime(d.year, d.month, d.day, hour, minute).timestamp())

    def _add(self, key: str, kind: str, bvid: str, uid: int, ctime: int) -> None:
        self.db.conn.execute(
            "INSERT INTO results(key, kind, bvid, uid, ctime, deleted, video_title)"
            " VALUES(?,?,?,?,?,0,?)", (key, kind, bvid, uid, ctime, ""))
        self.db.conn.commit()

    # ---- 边界 ----

    def test_week_starts_monday(self) -> None:
        # 2026-12-14 是周一，2026-12-20 是周日，两天算同一周
        s1, e1, a1, b1 = report.period_bounds(date(2026, 12, 14), "week")
        s2, e2, a2, b2 = report.period_bounds(date(2026, 12, 20), "week")
        self.assertEqual((a1, b1), ("2026-12-14", "2026-12-20"))
        self.assertEqual((s1, e1), (s2, e2))
        self.assertEqual(e1 - s1, 7 * 86400)

    def test_week_crosses_month(self) -> None:
        # 2026-12-30 周三，所在周从 12-28 到 2027-01-03
        _s, _e, start, end = report.period_bounds(date(2026, 12, 30), "week")
        self.assertEqual((start, end), ("2026-12-28", "2027-01-03"))

    def test_month_bounds_and_year_roll(self) -> None:
        s, e, start, end = report.period_bounds(date(2026, 12, 14), "month")
        self.assertEqual((start, end), ("2026-12-01", "2026-12-31"))
        self.assertEqual(e - s, 31 * 86400)
        # 1 月不能退回上一年 12 月
        _s2, _e2, start2, end2 = report.period_bounds(date(2027, 1, 15), "month")
        self.assertEqual((start2, end2), ("2027-01-01", "2027-01-31"))

    def test_day_bounds_unchanged(self) -> None:
        _s, _e, start, end = report.period_bounds(date(2026, 12, 14), "day")
        self.assertEqual((start, end), ("2026-12-14", "2026-12-14"))

    def test_bad_period_falls_back_to_day(self) -> None:
        _s, _e, start, end = report.period_bounds(date(2026, 12, 14), "年")
        self.assertEqual((start, end), ("2026-12-14", "2026-12-14"))

    # ---- 统计 ----

    def test_week_collects_whole_week_only(self) -> None:
        anchor = date(2026, 12, 16)                  # 周三
        self._add("a", "comment", "BV1", 11, self._ts(date(2026, 12, 14), 0, 1))
        self._add("b", "comment", "BV1", 12, self._ts(date(2026, 12, 20), 23, 59))
        self._add("c", "comment", "BV2", 11, self._ts(date(2026, 12, 13), 23, 59))
        self._add("d", "danmaku", "BV3", 22, self._ts(date(2026, 12, 21), 0, 1))
        r = report.collect(self.db, anchor, "week")
        self.assertEqual(r["period"], "week")
        self.assertEqual(r["label"], "2026-12-14 ~ 2026-12-20")
        self.assertEqual(r["comments"], 2)           # 上周日和下周一都不算
        self.assertEqual(r["comment_people"], 2)
        self.assertEqual(r["danmaku"], 0)
        self.assertEqual(r["videos"], 1)

    def test_month_collects_calendar_month(self) -> None:
        anchor = date(2027, 1, 10)
        self._add("a", "comment", "BV1", 11, self._ts(date(2027, 1, 1), 0, 1))
        self._add("b", "comment", "BV1", 11, self._ts(date(2027, 1, 31), 23, 59))
        self._add("c", "comment", "BV2", 12, self._ts(date(2026, 12, 31), 23, 59))
        r = report.collect(self.db, anchor, "month")
        self.assertEqual(r["label"], "2027-01-01 ~ 2027-01-31")
        self.assertEqual(r["comments"], 2)
        self.assertEqual(r["videos"], 1)

    # ---- 命名 ----

    def test_shift_moves_one_period(self) -> None:
        d = date(2026, 12, 14)
        self.assertEqual(report.shift(d, "day", -1), date(2026, 12, 13))
        self.assertEqual(report.shift(d, "week", -1), date(2026, 12, 7))
        self.assertEqual(report.shift(d, "week", 1), date(2026, 12, 21))

    def test_shift_month_crosses_year(self) -> None:
        # 12 月往前 → 11 月；1 月往前 → 上一年 12 月；12 月往后 → 次年 1 月
        self.assertEqual(report.shift(date(2026, 12, 14), "month", -1),
                         date(2026, 11, 1))
        self.assertEqual(report.shift(date(2027, 1, 15), "month", -1),
                         date(2026, 12, 1))
        self.assertEqual(report.shift(date(2026, 12, 31), "month", 1),
                         date(2027, 1, 1))
        self.assertEqual(report.shift(date(2027, 1, 31), "month", -1),
                         date(2026, 12, 1))

    def test_shift_lands_in_adjacent_window(self) -> None:
        # 周：挪一周就正好接在上一段窗口后面（前一段的止 = 后一段的起）
        s, _e, _a, _b = report.period_bounds(date(2026, 12, 14), "week")
        s_prev, e_prev, _a2, _b2 = report.period_bounds(
            report.shift(date(2026, 12, 14), "week", -1), "week")
        self.assertEqual(e_prev, s)
        self.assertEqual(s_prev + 7 * 86400, s)
        # 月：12 月的止 = 次年 1 月的起，跨年不断档
        _s3, e3, _a3, _b3 = report.period_bounds(date(2026, 12, 31), "month")
        s4, _e4, _a4, _b4 = report.period_bounds(
            report.shift(date(2026, 12, 31), "month", 1), "month")
        self.assertEqual(e3, s4)
        self.assertEqual(_a4, "2027-01-01")

    def test_file_stem_per_period(self) -> None:
        day_r = report.collect(self.db, date(2026, 12, 14), "day")
        week_r = report.collect(self.db, date(2026, 12, 14), "week")
        month_r = report.collect(self.db, date(2026, 12, 14), "month")
        self.assertEqual(report.file_stem(day_r), "日报_2026-12-14")
        self.assertEqual(report.file_stem(week_r), "周报_2026-12-14_2026-12-20")
        self.assertEqual(report.file_stem(month_r), "月报_2026-12")

    def test_save_week_writes_week_files(self) -> None:
        jp, mp, r = report.save(self.db, date(2026, 12, 14), "week")
        self.assertTrue(jp.exists())
        self.assertEqual(jp.stem, "周报_2026-12-14_2026-12-20")
        self.assertIn("评论周报", mp.read_text(encoding="utf-8"))
        self.assertIn("周", report.summary_line(r))

    def test_save_month_ignores_other_months(self) -> None:
        self._add("a", "danmaku", "BV1", 33, self._ts(date(2026, 12, 5)))
        jp, _mp, r = report.save(self.db, date(2026, 12, 20), "month")
        self.assertEqual(r["danmaku"], 1)
        self.assertIn("月报_2026-12", jp.name)


class LeaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bcg_lease_"))
        os.environ["BCG_HOME"] = str(self.tmp)
        self.db = DB(self.tmp / "data" / "bcg.db")

    def tearDown(self) -> None:
        self.db.close()
        os.environ.pop("BCG_HOME", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_take_and_release(self) -> None:
        self.assertIsNone(daily.lease_holder(self.db))
        self.assertTrue(daily.take_lease(self.db))
        self.assertIsNotNone(daily.lease_holder(self.db))
        self.assertFalse(daily.take_lease(self.db))     # 第二个进不来
        daily.release_lease(self.db)
        self.assertIsNone(daily.lease_holder(self.db))
        self.assertTrue(daily.take_lease(self.db))

    def test_expired_lease_can_be_reclaimed(self) -> None:
        daily._meta_set(self.db, daily.LEASE_KEY,
                        {"pid": 1, "since": 0, "until": time.time() - 5})
        self.assertIsNone(daily.lease_holder(self.db))
        self.assertTrue(daily.take_lease(self.db))

    def test_parse_hhmm(self) -> None:
        self.assertEqual(daily.parse_hhmm("3:05"), (3, 5))
        self.assertEqual(daily.parse_hhmm(" 23：59 "), (23, 59))
        for bad in ("", "24:00", "12:60", "abc", None):
            self.assertIsNone(daily.parse_hhmm(bad))

    def test_due_respects_time_and_last_success(self) -> None:
        day = date(2026, 12, 14)
        before = datetime(2026, 12, 14, 2, 59)
        after = datetime(2026, 12, 14, 3, 1)
        self.assertFalse(daily.due(self.db, "03:00", before))
        self.assertTrue(daily.due(self.db, "03:00", after))

        daily._meta_set(self.db, daily.LAST_KEY, {
            "ok": True, "started": "2026-12-14 03:00:05"})
        self.assertFalse(daily.due(self.db, "03:00", after))

        # 昨天跑过今天没跑，照样要跑
        daily._meta_set(self.db, daily.LAST_KEY, {
            "ok": True, "started": "2026-12-13 03:00:05"})
        self.assertTrue(daily.due(self.db, "03:00", after))

        # 今天跑过但失败了：还要重试
        daily._meta_set(self.db, daily.LAST_KEY, {
            "ok": False, "started": "2026-12-14 03:00:05"})
        self.assertTrue(daily.due(self.db, "03:00", after))


class ScanOnceTest(unittest.TestCase):
    """把网络任务换成假的，只验「写库 + 出日报 + 留档 + 放租约」这条链路。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bcg_daily_"))
        os.environ["BCG_HOME"] = str(self.tmp)
        self.db = DB(self.tmp / "data" / "bcg.db")
        self.cfg = Config(self.tmp / "data" / "config.json")
        self.cfg.set("account.mid", 4242)
        self.cfg.set("account.uname", "测试UP")
        self.now = int(time.time())
        self._orig = (daily.UpScanJob, daily.DanmakuScanJob)

    def tearDown(self) -> None:
        daily.UpScanJob, daily.DanmakuScanJob = self._orig
        self.db.close()
        os.environ.pop("BCG_HOME", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _patch(self, comments=None, danmaku=None, boom: bool = False) -> dict:
        seen: dict = {}

        class FakeComments:
            def __init__(self, *a, **kw):
                seen["comment_kw"] = kw

            def run(self, mid: int = 0):
                if boom:
                    raise RuntimeError("接口挂了")
                seen["mid"] = mid
                return comments or []

        class FakeDanmaku:
            def __init__(self, *a, **kw):
                seen["dan_kw"] = kw

            def run(self, targets=None, my_mid: int = 0):
                return danmaku or []

        daily.UpScanJob = FakeComments
        daily.DanmakuScanJob = FakeDanmaku
        return seen

    def test_scan_writes_rows_and_daily_report(self) -> None:
        c = Row(bvid="BV1", oid=1, rpid=11, uid=7, uname="甲",
                content="支持", ctime=self.now, video_title="稿件一")
        d = Row(bvid="BV1", oid=1, rpid=0, uid=8, uname="乙",
                content="哈哈", ctime=self.now, kind="danmaku", dmid=99, cid=5)
        seen = self._patch([c], [d])

        res = daily.scan_once(self.cfg, self.db, session=object(), danmaku=True)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["comments"], 1)
        self.assertEqual(res["danmaku"], 1)
        self.assertEqual(seen["mid"], 4242)
        # 断点必须是 SQLite 那份，不是 JSON
        self.assertIsInstance(seen["comment_kw"]["checkpoint"], DbCheckpoint)
        self.assertTrue(seen["dan_kw"]["recent_only"])

        n = self.db.conn.execute("SELECT COUNT(*) AS n FROM results").fetchone()["n"]
        self.assertEqual(n, 2)
        self.assertEqual(res["report"]["comments"], 1)
        self.assertEqual(res["report"]["danmaku"], 1)

        last = daily.last_run(self.db)
        self.assertTrue(last["ok"])
        self.assertIsNone(daily.lease_holder(self.db))     # 租约已放

    def test_failure_releases_lease_and_records_error(self) -> None:
        self._patch(boom=True)
        res = daily.scan_once(self.cfg, self.db, session=object())
        self.assertFalse(res["ok"])
        self.assertIn("接口挂了", res["error"])
        self.assertIsNone(daily.lease_holder(self.db))
        self.assertFalse(daily.last_run(self.db)["ok"])

    def test_second_run_while_leased_is_skipped(self) -> None:
        daily.take_lease(self.db)
        res = daily.scan_once(self.cfg, self.db, session=object())
        self.assertFalse(res["ok"])
        self.assertIn("还在跑", res["skipped"])


if __name__ == "__main__":
    unittest.main()