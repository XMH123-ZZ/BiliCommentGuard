# -*- coding: utf-8 -*-
"""判定写库的三条路必须都落到 SQLite，且工作台内存行跟着变。

1. CSV 导回判定：以前只改内存里的 row.verdict_fix，库里不写 ——
   数据页显示原判、关掉程序结论全丢；
2. 「按白名单刷新」：以前只改 verdict，内容维度还留着「不正常」，
   也不落历史、也不回灌工作台；
3. AI 撤销：回滚过的 key 要交出来，调用方才能刷新工作台。

外加规则编辑器：保存时必须保住守卫 / 排除。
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
        # 让 gui 里的 dbmod.shared() 拿到同一个库
        dbmod._shared = self.db

    def tearDown(self):
        try:
            self.dbmod._shared = None
            self.db.close()
        except Exception:
            pass
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _row(self, rpid=1, uid=9, uname="小明", hits=(), matched=False):
        row = self.Row(bvid="BV1TEST", oid=123, rpid=rpid, uid=uid,
                       uname=uname, content=f"内容{rpid}", ctime=1_700_000_000)
        row.hits = list(hits)
        row.matched = matched
        return row

    def _save(self, *rows):
        self.db.upsert_rows(list(rows), account_mid=0)
        return [self.dbmod.result_key(r.kind, r.bvid, r.rpid, r.cid, r.dmid)
                for r in rows]

    def _get(self, key):
        return self.db.conn.execute(
            "SELECT * FROM results WHERE key=?", (key,)).fetchone()


class TestCsvImportLandsInDb(Base):
    def test_csv_verdict_is_written_to_db(self):
        from bcg import gui
        row = self._row(rpid=11)
        keys = self._save(row)
        self.assertEqual("正常", self._get(keys[0])["verdict"])

        row.verdict_fix = "不正常"            # verdict_io.apply 干的事
        app = gui.App.__new__(gui.App)
        app.rows = [row]
        app.log = lambda *a, **k: None
        n = app._persist_csv_verdicts()
        self.assertEqual(1, n)
        d = self._get(keys[0])
        self.assertEqual("不正常", d["verdict"])
        self.assertEqual("不正常", d["verdict_content"])
        self.assertEqual("csv", d["verdict_source"])
        hist = self.db.conn.execute(
            "SELECT COUNT(*) FROM verdict_history WHERE key=?", (keys[0],)).fetchone()[0]
        self.assertEqual(1, hist)

    def test_csv_import_keeps_untouched_rows(self):
        from bcg import gui
        a = self._row(rpid=21)
        b = self._row(rpid=22, hits=["暗号单字"], matched=True)
        keys = self._save(a, b)
        a.verdict_fix = "不正常"
        app = gui.App.__new__(gui.App)
        app.rows = [a, b]
        app.log = lambda *a_, **k: None
        app._persist_csv_verdicts()
        self.assertEqual("不正常", self._get(keys[0])["verdict"])
        self.assertEqual("不正常", self._get(keys[1])["verdict"], "没导回的行不能动")
        self.assertEqual("暗号单字", self._get(keys[1])["hits"])


class TestWhitelistRestore(Base):
    def test_restore_syncs_both_dimensions_and_history(self):
        row = self._row(rpid=31, hits=["暗号单字"], matched=True)
        key = self._save(row)[0]
        n = self.db.mark_whitelist_skip([(key, "白名单：用户 UID 白名单")])
        self.assertEqual(1, n)
        d = self._get(key)
        self.assertEqual("正常", d["verdict"])
        self.assertEqual("正常", d["verdict_content"], "内容维度不能还留着不正常")
        self.assertIn("白名单", d["skip_reason"])
        hist = self.db.conn.execute(
            "SELECT source FROM verdict_history WHERE key=?", (key,)).fetchone()
        self.assertEqual("whitelist", hist["source"])

    def test_restore_keeps_hits_as_evidence(self):
        row = self._row(rpid=32, hits=["暗号单字"], matched=True)
        key = self._save(row)[0]
        self.db.mark_whitelist_skip([(key, "白名单：x")])
        self.assertEqual("暗号单字", self._get(key)["hits"])

    def test_workbench_row_gets_skip_reason_back(self):
        from bcg import gui
        row = self._row(rpid=33, hits=["暗号单字"], matched=True)
        key = self._save(row)[0]
        self.db.mark_whitelist_skip([(key, "白名单：用户 UID 白名单")])
        app = gui.App.__new__(gui.App)
        app.rows = [row]
        app.row_objs = {}
        app.tree_items = {}
        app._update_row = lambda r: app.row_objs.__setitem__(r.rpid, r)
        app._refresh_count = lambda: None
        self.assertEqual(1, app.sync_verdict_rows([key]))
        self.assertEqual("正常", row.verdict)
        self.assertIn("白名单", row.skip_reason)


class TestUndoReturnsKeys(Base):
    def test_undo_batch_with_keys(self):
        row = self._row(rpid=41)
        key = self._save(row)[0]
        self.db.update_verdicts([{"key": key, "vc": "不正常"}],
                                source="ai", batch="b1")
        self.assertEqual("不正常", self._get(key)["verdict"])
        n, keys = self.db.undo_batch_with_keys("b1")
        self.assertEqual(1, n)
        self.assertIn(key, keys)
        self.assertEqual("正常", self._get(key)["verdict"])

    def test_undo_batch_still_returns_int(self):
        row = self._row(rpid=42)
        key = self._save(row)[0]
        self.db.update_verdicts([{"key": key, "vc": "不正常"}],
                                source="ai", batch="b2")
        self.assertEqual(1, self.db.undo_batch("b2"))


class TestRuleEditorKeepsConditions(Base):
    def test_guard_and_deny_survive_save(self):
        from bcg.gui import rule_from_editor
        rule = rule_from_editor("刷量服务", "刷粉|刷赞", True, "说明",
                                True, False, "服务|价格|联系", "涨粉好难")
        self.assertEqual("服务|价格|联系", rule.guard)
        self.assertEqual("涨粉好难", rule.deny)
        d = rule.to_dict()
        self.assertEqual("服务|价格|联系", d["guard"])
        self.assertEqual("涨粉好难", d["deny"])

    def test_empty_conditions_stay_empty(self):
        from bcg.gui import rule_from_editor
        rule = rule_from_editor("x", "y", False, "", True, True)
        self.assertEqual("", rule.guard)
        self.assertEqual("", rule.deny)

    def test_guard_actually_narrows_matching(self):
        from bcg.gui import rule_from_editor
        from bcg.rules import RuleEngine
        rule = rule_from_editor("刷量服务", "刷粉|涨粉", True, "",
                                True, True, "服务|价格|联系", "")
        eng = RuleEngine([rule])
        self.assertFalse(eng.match("涨粉好难啊").matched, "没守卫就会误伤")
        self.assertTrue(eng.match("刷粉服务 9.9").matched)


if __name__ == "__main__":
    unittest.main()
