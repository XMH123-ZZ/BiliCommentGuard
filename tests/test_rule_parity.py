# -*- coding: utf-8 -*-
"""工作页和数据页必须是同一套规则。

1. 规则不分软硬：命中规则只存规则名，老库的「硬:/软:」前缀打开时剥掉；
2. 人工改判（数据页右键）人工说了算，规则命中的也能改，没有锁定；
   但必须同步 verdict_content、落 verdict_history（「撤销上一批」能撤回）；
3. 「能不能删」的口径两页一致：白名单以**当前**那份为准，
   用户把 UID 从白名单删掉后，扫描时被挡过的行也能删；
4. 数据页候选里「其实没命中任何规则」的条数要能算出来，确认框才说得清。
"""
import os
import tempfile
import unittest
from pathlib import Path


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        from bcg import db as dbmod
        from bcg.rules import WhiteList
        from bcg.worker import Row
        self.dbmod = dbmod
        self.WhiteList = WhiteList
        self.Row = Row
        self.db = dbmod.DB(Path(self._tmp.name) / "t.db")

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _row(self, rpid=1, uid=9, uname="小明", hits="", matched=False,
             skip="", verdict="正常"):
        row = self.Row(bvid="BV1TEST", oid=123, rpid=rpid, uid=uid,
                       uname=uname, content="测试内容", ctime=1_700_000_000)
        row.hits = list(hits) if hits else []
        row.matched = matched
        row.skip_reason = skip
        return row

    def _save(self, *rows):
        self.db.upsert_rows(list(rows), account_mid=0)
        return [self.dbmod.result_key(r.kind, r.bvid, r.rpid, r.cid, r.dmid)
                for r in rows]

    def _get(self, key):
        return self.db.conn.execute(
            "SELECT * FROM results WHERE key=?", (key,)).fetchone()


class TestManualVerdict(Base):
    def test_rule_hit_can_be_overridden(self):
        """人工说了算：规则命中的行也能改，没有任何锁定。"""
        key = self._save(self._row(rpid=1, hits=["暗号单字"],
                                   matched=True, verdict="不正常"))[0]
        r = self.db.mark_verdict_manual([key], "正常")
        self.assertEqual(1, r["applied"])
        self.assertNotIn("locked", r)
        self.assertEqual("正常", self._get(key)["verdict"])

    def test_normal_row_can_be_marked_bad(self):
        """人工往严了判也允许：没命中的行改「不正常」。"""
        key = self._save(self._row(rpid=2))[0]
        r = self.db.mark_verdict_manual([key], "不正常")
        self.assertEqual(1, r["applied"])
        self.assertEqual("不正常", self._get(key)["verdict"])

    def test_content_dimension_is_synced(self):
        key = self._save(self._row(rpid=3, hits=["引流"],
                                   matched=True, verdict="不正常"))[0]
        self.db.mark_verdict_manual([key], "正常")
        d = self._get(key)
        self.assertEqual("正常", d["verdict"])
        self.assertEqual("正常", d["verdict_content"], "内容维度不能和总判定打架")
        self.assertEqual("manual", d["verdict_source"])

    def test_history_is_written_and_undoable(self):
        key = self._save(self._row(rpid=4, matched=True, verdict="不正常"))[0]
        self.db.mark_verdict_manual([key], "正常")
        h = self.db.conn.execute(
            "SELECT * FROM verdict_history WHERE key=? ORDER BY id DESC",
            (key,)).fetchone()
        self.assertIsNotNone(h, "改判必须留历史，否则撤销撤不回来")
        self.assertEqual("不正常", h["old_verdict"])
        self.assertEqual("正常", h["new_verdict"])

    def test_same_verdict_twice_does_not_duplicate_history(self):
        key = self._save(self._row(rpid=5, verdict="正常"))[0]
        self.db.mark_verdict_manual([key], "正常")
        n = self.db.conn.execute(
            "SELECT COUNT(*) FROM verdict_history WHERE key=?", (key,)).fetchone()[0]
        self.assertEqual(0, n)

    def test_body_and_hits_are_untouched(self):
        key = self._save(self._row(rpid=6, hits=["暗号单字"], matched=True,
                                   verdict="不正常"))[0]
        before = self._get(key)
        self.db.mark_verdict_manual([key], "正常")
        after = self._get(key)
        self.assertEqual(before["content"], after["content"])
        self.assertEqual(before["hits"], after["hits"], "命中规则不能被改判动掉")


class TestNoSoftHardSplit(Base):
    def test_hits_are_stored_without_prefix(self):
        key = self._save(self._row(rpid=31, hits=["暗号单字"], matched=True))[0]
        self.assertEqual("暗号单字", self._get(key)["hits"])

    def test_old_prefix_is_stripped_on_open(self):
        """老库里带「硬:/软:」的行，打开库时被剥成纯规则名。"""
        key = self._save(self._row(rpid=32, hits=["暗号单字"], matched=True))[0]
        self.db.conn.execute("UPDATE results SET hits='硬:暗号单字|软:引流'"
                             " WHERE key=?", (key,))
        self.db.conn.commit()
        self.db._migrate_hits_prefix()
        self.assertEqual("暗号单字|引流", self._get(key)["hits"])

    def test_ai_prefix_survives(self):
        key = self._save(self._row(rpid=33, hits=["暗号单字"], matched=True))[0]
        self.db.conn.execute("UPDATE results SET hits='硬:暗号单字|AI:广告'"
                             " WHERE key=?", (key,))
        self.db.conn.commit()
        self.db._migrate_hits_prefix()
        self.assertEqual("暗号单字|AI:广告", self._get(key)["hits"])


class TestDeleteParity(Base):
    def test_skip_mark_can_be_deleted_once_whitelist_cleared(self):
        """扫描时被白名单挡过、之后把 UID 从白名单删掉 → 两页都允许删。"""
        from bcg.gui import delete_candidates, db_delete_candidates
        row = self._row(rpid=11, uid=77, skip="用户 UID 白名单")
        keys = self._save(row)
        recs = self.db.rows_by_keys(keys)
        cur_wl = self.WhiteList()          # 当前白名单已放开
        old_wl = self.WhiteList(uids=[77])

        # 当前白名单放开 → 工作台可删、数据页可删
        picked_w, _scope, blocked_w = delete_candidates([row], [row], cur_wl)
        self.assertEqual(1, len(picked_w))
        self.assertEqual(0, blocked_w)
        usable_d, blocked_d, _a, _n, _h = db_delete_candidates(recs, cur_wl)
        self.assertEqual(1, len(usable_d))
        self.assertEqual(0, blocked_d)

        # 白名单还在 → 两页都挡
        picked_w2, _s2, blocked_w2 = delete_candidates([row], [row], old_wl)
        self.assertEqual(0, len(picked_w2))
        self.assertEqual(1, blocked_w2)
        usable_d2, blocked_d2, _a2, _n2, _h2 = db_delete_candidates(recs, old_wl)
        self.assertEqual(0, len(usable_d2))
        self.assertEqual(1, blocked_d2)

    def test_no_whitelist_falls_back_to_skip_mark(self):
        """没拿到当前白名单时保守退回：扫描时挡过的就不删。"""
        from bcg.gui import delete_candidates
        row = self._row(rpid=12, uid=78, skip="用户 UID 白名单")
        picked, _scope, _b = delete_candidates([row], [row], None)
        self.assertEqual(0, len(picked))

    def test_already_deleted_counts_as_already(self):
        from bcg.gui import db_delete_candidates
        row = self._row(rpid=13, uid=79)
        keys = self._save(row)
        self.db.mark_action([(keys[0], "delete", "ok")])
        usable, _b, already, _n, _h = db_delete_candidates(
            self.db.rows_by_keys(keys), self.WhiteList())
        self.assertEqual(0, len(usable))
        self.assertEqual(1, already)

    def test_unmatched_count_visible_to_confirm_box(self):
        """数据页确认框要能算出「没命中任何规则、纯手动选」的条数。"""
        from bcg.gui import db_delete_candidates
        a = self._row(rpid=21, uid=1, matched=True, hits=["暗号单字"], verdict="不正常")
        b = self._row(rpid=22, uid=2)
        keys = self._save(a, b)
        usable, *_ = db_delete_candidates(self.db.rows_by_keys(keys),
                                          self.WhiteList())
        self.assertEqual(2, len(usable))
        self.assertEqual(1, sum(1 for r in usable if not r.abnormal))


if __name__ == "__main__":
    unittest.main()
