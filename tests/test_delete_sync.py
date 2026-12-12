# -*- coding: utf-8 -*-
"""删除结果必须「每一条都有交代」，而且留档不许被改回去。

1. 被白名单 / 置顶挡下来的行也要写 action / result —— 否则数据页那两列永远空着，
   看着像没删成功，实际是被挡住了；
2. 库里已经是 result='ok'（平台上删掉了）的行，之后再跑删除也不许降级；
3. 演练（dry-run）一个字都不许落库。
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
        from bcg.store import Config
        from bcg.worker import DeleteJob, Row
        self.dbmod = dbmod
        self.WhiteList = WhiteList
        self.Config = Config
        self.DeleteJob = DeleteJob
        self.Row = Row
        self.db = dbmod.DB(Path(self._tmp.name) / "t.db")

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _comment(self, rpid=1, uid=9, uname="小明", content="测试内容"):
        return self.Row(bvid="BV1TEST", oid=123, rpid=rpid, uid=uid,
                        uname=uname, content=content, ctime=1_700_000_000)

    def _job(self, whitelist=None, events=None):
        # 注意：空列表是假值，不能写 (events or []).append，否则事件全进了临时列表
        sink = events if events is not None else []
        return self.DeleteJob(None, self.Config(), sink.append,
                              whitelist=whitelist)


class TestSkippedRowsLeaveATrace(Base):
    def test_whitelist_block_writes_skip(self):
        row = self._comment(rpid=11, uid=9)
        wl = self.WhiteList(uids=[9])
        events: list = []
        stats = self._job(wl, events).run([row], my_mid=1, dry_run=False)
        self.assertEqual(1, stats["skip"])
        self.assertEqual("delete", row.action)
        self.assertIn("白名单", row.result)
        self.assertTrue(row.result.startswith("skip: "))
        self.assertTrue(any(e.get("type") == "row_update" for e in events))

    def test_pinned_block_writes_skip(self):
        row = self._comment(rpid=12, uid=10)
        row.is_top = True
        stats = self._job().run([row], my_mid=1, dry_run=False)
        self.assertEqual(1, stats["skip"])
        self.assertEqual("delete", row.action)
        self.assertIn("置顶", row.result)

    def test_dry_run_leaves_nothing(self):
        row = self._comment(rpid=13, uid=9)
        wl = self.WhiteList(uids=[9])
        self._job(wl).run([row], my_mid=1, dry_run=True)
        self.assertEqual("", row.action)
        self.assertEqual("", row.result)


class TestMarkActionKeepsArchive(Base):
    def _seed(self, rpid=1):
        row = self._comment(rpid=rpid)
        self.db.upsert_rows([row])
        return self.dbmod.result_key("comment", row.bvid, row.rpid)

    def test_ok_is_never_downgraded(self):
        key = self._seed()
        self.db.mark_action([(key, "delete", "ok")])
        # 之后再跑一遍，这次被判「跳过」—— 留档不能被改回去
        n = self.db.mark_action([(key, "delete", "skip: 白名单：用户 UID 白名单")])
        self.assertEqual(0, n)
        rec = self.db.rows_by_keys([key])[0]
        self.assertEqual("ok", rec["result"])
        self.assertEqual("delete", rec["action"])

    def test_skip_then_ok_still_writes(self):
        key = self._seed(rpid=2)
        self.db.mark_action([(key, "delete", "skip: 置顶评论不处理")])
        n = self.db.mark_action([(key, "delete", "ok")])
        self.assertEqual(1, n)
        self.assertEqual("ok", self.db.rows_by_keys([key])[0]["result"])

    def test_skip_is_written_when_nothing_was_deleted(self):
        key = self._seed(rpid=3)
        n = self.db.mark_action([(key, "delete", "skip: 白名单：评论白名单")])
        self.assertEqual(1, n)
        rec = self.db.rows_by_keys([key])[0]
        self.assertEqual("skip: 白名单：评论白名单", rec["result"])


if __name__ == "__main__":
    unittest.main()
