# -*- coding: utf-8 -*-
"""数据页明细列必须和工作台结果表「同名同序同口径」的回归。

工作台那一列读的是接口给的 Row（pictures / emots / hits 列表），
数据页读的是库里的行 —— 两边一旦各写一套算法，数字就会悄悄对不上。
这里钉死：
1. 列名、列序与工作台一致，数据页只多一列「状态」；
2. 媒体列用入库时记下的精确计数，不许再去数正文里的 http 和 [；
3. 命中规则只存规则名（规则不分软硬），但保留工作台也带着的「AI:」；
4. 账号列只认 account（单号扫出来的行两边都留空）；
5. 排序：状态先分隐藏/未隐藏，楼层关系先置顶再按楼层号；白名单仍防注入。
"""
import os
import tempfile
import unittest
from pathlib import Path


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        from bcg import datapage
        from bcg import db as dbmod
        from bcg.worker import Row
        self.datapage = datapage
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

    def _comment(self, rpid=1, uid=9, uname="小明", content="测试内容",
                 pictures=0, emots=0):
        r = self.Row(bvid="BV1TEST", oid=123, rpid=rpid, uid=uid, uname=uname,
                     content=content, ctime=1_700_000_000)
        r.pictures = [f"http://i0.hdslb.com/{i}.png" for i in range(pictures)]
        r.emots = {f"表情{i}": f"http://i0.hdslb.com/e{i}.png" for i in range(emots)}
        return r

    def _danmaku(self, dmid=77, cid=456, progress=1538300):
        r = self.Row(bvid="BV1TEST", oid=123, rpid=0, uid=9, uname="小红",
                     content="弹幕内容", ctime=1_700_000_000)
        r.kind = "danmaku"
        r.dmid = dmid
        r.cid = cid
        r.progress = progress
        return r

    def _one(self, row):
        self.db.upsert_rows([row])
        key = self.dbmod.result_key(row.kind, row.bvid, row.rpid,
                                    getattr(row, "cid", 0),
                                    getattr(row, "dmid", 0))
        recs = self.db.rows_by_keys([key])
        self.assertEqual(1, len(recs))
        return recs[0]


class TestColumnsMatchWorkbench(Base):
    def test_column_names_and_order(self):
        from bcg.gui import row_values  # noqa: F401  只是确认工作台那套还在
        cols = [c[0] for c in self.datapage.DETAIL_COLS]
        self.assertEqual(
            ["账号", "稿件标题", "BV", "ctime", "用户", "媒体", "评论内容",
             "判定", "命中规则", "动作", "结果", "楼层关系", "rpid", "状态"],
            cols)
        # 状态是数据页独有的一列，必须垫在最后
        self.assertEqual("状态", cols[-1])

    def test_row_values_len_matches_columns(self):
        r = self._one(self._comment())
        self.assertEqual(len(self.datapage.DETAIL_COLS),
                         len(self.datapage.row_values_db(r)))

    def test_media_uses_exact_counts_not_text_scan(self):
        # 正文里带 3 个 http + 2 个 [表情]，但实际配图 7 张、表情 9 个：
        # 入库时正文标记会被截断（配图 3 / 表情 6），数正文必然数错。
        row = self._comment(content="看这个 http://a http://b http://c [doge] [妙啊]",
                            pictures=7, emots=9)
        r = self._one(row)
        self.assertEqual(7, r["pictures_n"])
        self.assertEqual(9, r["emots_n"])
        vals = self.datapage.row_values_db(r)
        media = vals[5]
        self.assertIn("7图", media)
        self.assertIn("9表情", media)

    def test_media_danmaku_shows_progress(self):
        r = self._one(self._danmaku(progress=1538300))
        self.assertEqual("1538.3s", self.datapage.row_values_db(r)[5])

    def test_media_old_rows_are_blank_not_guessed(self):
        # 老库补列后是 0：宁可空着，也不能数正文猜一个假数字出来
        r = self._one(self._comment(content="http://a [doge]"))
        self.assertEqual(0, r["pictures_n"])
        self.assertEqual("", self.datapage.row_values_db(r)[5])

    def test_hits_store_plain_names_keep_ai(self):
        row = self._comment()
        row.hits = ["暗号单字"]
        r = self._one(row)
        # 规则不分软硬：库里只存规则名，没有「硬:/软:」前缀
        self.assertEqual("暗号单字", r["hits"])
        self.assertEqual("暗号单字", self.datapage.row_values_db(r)[8])
        # 「AI:」前缀工作台是带着显示的，这里必须留着；老库残留的严重度前缀照剥
        self.assertEqual("x|AI:广告", self.datapage._hit_names("软:x|AI:广告"))

    def test_account_column_only_uses_account(self):
        r = self._one(self._comment())          # 单号扫的，account 为空
        self.assertEqual("", self.datapage.row_values_db(r)[0])

    def test_ctime_has_seconds(self):
        r = self._one(self._comment())
        self.assertRegex(self.datapage.row_values_db(r)[3],
                         r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_floor_and_ident(self):
        row = self._comment(rpid=4242)
        row.is_sub = True
        row.reply_to = "楼主"
        row.floor = 3
        vals = self.datapage.row_values_db(self._one(row))
        self.assertEqual("楼中楼 → @楼主 · 3楼", vals[11])
        self.assertEqual("4242", vals[12])

        d = self._one(self._danmaku(dmid=8899))
        dvals = self.datapage.row_values_db(d)
        self.assertEqual("弹幕", dvals[11])
        self.assertEqual("弹8899", dvals[12])

    def test_state_column(self):
        r = self._one(self._comment())
        self.assertEqual("正常", self.datapage.row_values_db(r)[13])
        key = r["key"]
        self.db.mark_action([(key, "delete", "ok")])
        self.assertEqual("已删（留档）",
                         self.datapage.row_values_db(self.db.rows_by_keys([key])[0])[13])
        self.db.hide_rows([key])
        self.assertEqual("已隐藏（库内保留）",
                         self.datapage.row_values_db(self.db.rows_by_keys([key])[0])[13])


class TestOrderWhitelist(Base):
    def test_two_column_order_allowed(self):
        sql = self.db._order_sql("deleted ASC, result DESC")
        self.assertTrue(sql.startswith("deleted ASC, result DESC"), sql)

    def test_injection_still_rejected(self):
        for bad in ("uname; DROP TABLE results", "1=1", "uname UP",
                    "uname ASC DESC", "deleted ASC, result; --",
                    "ctime DESC, nope ASC", "ctime DESC, result DESC, key ASC"):
            self.assertEqual("", self.db._order_sql(bad), bad)

    def test_single_column_still_works(self):
        self.assertTrue(self.db._order_sql("ctime DESC").startswith("ctime DESC"))
        self.assertTrue(self.db._order_sql("floor_no").startswith("floor_no ASC"))
        self.assertEqual("", self.db._order_sql(""))
        self.assertEqual("", self.db._order_sql("nope ASC"))

    def test_state_sort_groups_hidden(self):
        a = self._comment(rpid=1)
        b = self._comment(rpid=2)
        self.db.upsert_rows([a, b])
        ka = self.dbmod.result_key("comment", a.bvid, 1)
        kb = self.dbmod.result_key("comment", a.bvid, 2)
        self.db.hide_rows([ka])
        rows = self.db.page(0, 10, include_hidden=True,
                            order="deleted ASC, result ASC")
        self.assertEqual([kb, ka], [r["key"] for r in rows])
        rows = self.db.page(0, 10, include_hidden=True,
                            order="deleted DESC, result ASC")
        self.assertEqual([ka, kb], [r["key"] for r in rows])

    def test_floor_sort_puts_top_first(self):
        top = self._comment(rpid=1)
        top.is_top = True
        top.floor = 99
        normal = self._comment(rpid=2)
        normal.floor = 1
        self.db.upsert_rows([top, normal])
        rows = self.db.page(0, 10, order="is_top DESC, floor_no ASC")
        self.assertEqual([1, 2], [r["rpid"] for r in rows])


class TestMigration(Base):
    def test_old_db_gets_media_columns(self):
        """老库（没有这两列）打开后要自动补上，且老行是 0，不是猜出来的数。"""
        p = Path(self._tmp.name) / "old.db"
        db = self.dbmod.DB(p)
        db.upsert_rows([self._comment(pictures=3, emots=2)])
        db.conn.execute("ALTER TABLE results DROP COLUMN pictures_n")
        db.conn.execute("ALTER TABLE results DROP COLUMN emots_n")
        db.conn.commit()
        cols = {r["name"] for r in
                db.conn.execute("PRAGMA table_info(results)").fetchall()}
        self.assertNotIn("pictures_n", cols)
        db.close()

        db2 = self.dbmod.DB(p)
        try:
            cols = {r["name"] for r in
                    db2.conn.execute("PRAGMA table_info(results)").fetchall()}
            self.assertIn("pictures_n", cols)
            self.assertIn("emots_n", cols)
            rows = db2.page(0, 10)
            self.assertEqual(1, len(rows))
            self.assertEqual(0, rows[0]["pictures_n"])
            self.assertEqual("", self.datapage.row_values_db(rows[0])[5])
        finally:
            db2.close()


if __name__ == "__main__":
    unittest.main()
