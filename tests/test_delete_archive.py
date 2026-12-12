# -*- coding: utf-8 -*-
"""删平台内容但库里留档 / 软删（隐藏）这套逻辑的回归。

三条铁律：
1. 删除结果只回写 action/result，**一行都不许删**（mark_action）；
2. 库里已经是 result='ok' 的行，重扫再碰到也不能被空值覆盖（_UPSERT）；
3. 「从列表隐藏」是软删：行、判定历史、命中记录都还在（deleted 列）。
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
        from bcg.worker import Row
        self.dbmod = dbmod
        self.Row = Row
        self.db = dbmod.DB(Path(self._tmp.name) / "t.db")

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _comment(self, rpid=1, uid=9, uname="u", content="测试内容"):
        return self.Row(bvid="BV1TEST", oid=123, rpid=rpid, uid=uid,
                        uname=uname, content=content, ctime=1_700_000_000)

    def _danmaku(self, dmid=77, cid=456, uid=9, uname="u"):
        r = self.Row(bvid="BV1TEST", oid=123, rpid=0, uid=uid, uname=uname,
                     content="弹幕内容", ctime=1_700_000_000)
        r.kind = "danmaku"
        r.dmid = dmid
        r.cid = cid
        return r


class TestDeleteKeepsRows(Base):
    def test_mark_action_updates_but_never_deletes(self):
        row = self._comment()
        self.db.upsert_rows([row])
        key = self.dbmod.result_key("comment", row.bvid, row.rpid)
        recs = self.db.rows_by_keys([key])
        self.assertEqual(1, len(recs))

        n = self.db.mark_action([(key, "delete", "ok")])
        self.assertEqual(1, n)

        recs = self.db.rows_by_keys([key])
        self.assertEqual(1, len(recs), "删平台之后库里这一行必须还在")
        self.assertEqual("ok", recs[0]["result"])
        self.assertEqual("delete", recs[0]["action"])
        self.assertEqual(1, self.db.counts()["deleted"])

    def test_rescan_cannot_wipe_deleted_flag(self):
        row = self._comment()
        self.db.upsert_rows([row])
        key = self.dbmod.result_key("comment", row.bvid, row.rpid)
        self.db.mark_action([(key, "delete", "ok")])

        # 重扫又碰到同一条（Row 上 result/action 是空的）
        self.db.upsert_rows([self._comment()])
        rec = self.db.rows_by_keys([key])[0]
        self.assertEqual("ok", rec["result"], "已删留档不能被重扫覆盖")
        self.assertEqual("delete", rec["action"])

    def test_failed_delete_is_archived_too(self):
        row = self._comment()
        self.db.upsert_rows([row])
        key = self.dbmod.result_key("comment", row.bvid, row.rpid)
        self.db.mark_action([(key, "delete", "fail: 无权限")])
        rec = self.db.rows_by_keys([key])[0]
        self.assertTrue(str(rec["result"]).startswith("fail"))
        self.assertEqual(0, self.db.counts()["deleted"])


class TestSoftDelete(Base):
    def test_hide_keeps_row_and_can_restore(self):
        row = self._comment()
        self.db.upsert_rows([row])
        key = self.dbmod.result_key("comment", row.bvid, row.rpid)

        self.assertEqual(1, self.db.hide_rows([key]))
        self.assertEqual(0, self.db.count_where(), "默认列表不该再看到隐藏行")
        self.assertEqual(1, self.db.count_where(include_hidden=True))
        self.assertEqual(1, self.db.count_hidden())
        # 行本身还在
        self.assertEqual(1, len(self.db.rows_by_keys([key])))

        self.assertEqual(1, self.db.restore_rows([key]))
        self.assertEqual(1, self.db.count_where())
        self.assertEqual(0, self.db.count_hidden())

    def test_hidden_rows_stay_out_of_stats_and_ai_pool(self):
        row = self._comment()
        self.db.upsert_rows([row])
        key = self.dbmod.result_key("comment", row.bvid, row.rpid)
        self.db.hide_rows([key])

        self.assertEqual(0, self.db.counts()["total"])
        self.assertEqual(0, self.db.review_stats()["no_hit"])
        self.assertEqual([], self.db.review_pool(scope="rest"))


class TestRowFromDb(Base):
    def test_comment_roundtrip(self):
        from bcg.worker import row_from_db
        row = self._comment(rpid=4242, uid=99, uname="小明")
        self.db.upsert_rows([row])
        key = self.dbmod.result_key("comment", row.bvid, row.rpid)
        back = row_from_db(self.db.rows_by_keys([key])[0])
        self.assertEqual("BV1TEST", back.bvid)
        self.assertEqual(123, back.oid)
        self.assertEqual(4242, back.rpid)
        self.assertEqual(99, back.uid)
        self.assertEqual("小明", back.uname)
        self.assertEqual("comment", back.kind)

    def test_danmaku_roundtrip(self):
        from bcg.worker import row_from_db
        row = self._danmaku(dmid=8899, cid=456)
        self.db.upsert_rows([row])
        key = self.dbmod.result_key("danmaku", row.bvid, row.rpid, row.cid, row.dmid)
        back = row_from_db(self.db.rows_by_keys([key])[0])
        self.assertEqual("danmaku", back.kind)
        self.assertEqual(8899, back.dmid)
        self.assertEqual(456, back.cid)


class TestDataPageState(unittest.TestCase):
    def test_state_labels(self):
        import bcg.datapage as dp
        self.assertIn("留档", dp._row_state({"result": "ok"}))
        self.assertIn("隐藏", dp._row_state({"deleted": 1, "result": "ok"}))


class TestDbDeleteCandidates(unittest.TestCase):
    """数据页删除前的筛选：白名单必须再挡一次，已删过/缺标识的不动。"""

    def _recs(self):
        return [
            {"kind": "comment", "bvid": "BV1", "oid": 1, "rpid": 11, "uid": 9,
             "uname": "正常人", "content": "a", "result": ""},
            {"kind": "comment", "bvid": "BV1", "oid": 1, "rpid": 12, "uid": 10,
             "uname": "白名单号", "content": "b", "result": ""},
            {"kind": "comment", "bvid": "BV1", "oid": 1, "rpid": 13, "uid": 11,
             "uname": "已删过", "content": "c", "result": "ok"},
            {"kind": "comment", "bvid": "BV1", "oid": 1, "rpid": 0, "uid": 12,
             "uname": "缺标识", "content": "d", "result": ""},
            {"kind": "danmaku", "bvid": "BV1", "oid": 1, "rpid": 0, "cid": 5,
             "dmid": 99, "uid": 13, "uname": "弹幕", "content": "e", "result": ""},
        ]

    def test_filters(self):
        from bcg.gui import db_delete_candidates
        from bcg.rules import WhiteList
        wl = WhiteList(uids=[10], names=[], rpids=[], case_sensitive=False)
        usable, blocked, already, noid, hits = db_delete_candidates(
            self._recs(), wl)
        self.assertEqual(2, len(usable), "正常评论 + 弹幕可删")
        self.assertEqual(1, blocked)
        self.assertEqual(1, already)
        self.assertEqual(1, noid)
        self.assertEqual(1, len(hits))
        kinds = sorted(r.kind for r in usable)
        self.assertEqual(["comment", "danmaku"], kinds)

    def test_whitelist_by_rpid_blocks_danmaku(self):
        from bcg.gui import db_delete_candidates
        from bcg.rules import WhiteList
        wl = WhiteList(uids=[], names=[], rpids=[99], case_sensitive=False)
        usable, blocked, already, noid, _hits = db_delete_candidates(
            self._recs(), wl)
        self.assertEqual(1, blocked, "dmid 命中白名单 rpid 列表的弹幕要挡住")
        self.assertEqual(2, len(usable))
        self.assertTrue(all(r.kind == "comment" for r in usable))


class TestOrderSafety(Base):
    """明细表排序：只认白名单里的列，拼不进来的直接退回默认顺序。"""

    def _seed(self):
        self.db.upsert_rows([
            self._comment(rpid=1, uname="b"), self._comment(rpid=2, uname="a"),
            self._comment(rpid=3, uname="c"),
        ])

    def test_asc_and_desc(self):
        self._seed()
        asc = [r["uname"] for r in self.db.page(0, 10, order="uname ASC")]
        desc = [r["uname"] for r in self.db.page(0, 10, order="uname DESC")]
        self.assertEqual(["a", "b", "c"], asc)
        self.assertEqual(["c", "b", "a"], desc)

    def test_bad_order_falls_back(self):
        self._seed()
        for bad in ("uname; DROP TABLE results", "1=1", "deleted", "uname UP",
                    "uname ASC DESC"):
            rows = self.db.page(0, 10, order=bad)
            self.assertEqual(3, len(rows), bad)

    def test_order_sql_whitelist(self):
        self.assertTrue(self.db._order_sql("ctime DESC").startswith("ctime DESC"))
        self.assertEqual("", self.db._order_sql("nope ASC"))
        self.assertEqual("", self.db._order_sql(""))


if __name__ == "__main__":
    unittest.main()
