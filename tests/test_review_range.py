"""数据页「范围 + 类型」：选中的那段必须同时决定明细和分片内容。"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from bcg import db as dbmod
from bcg import review as rev


def _row(kind, bvid, rpid, uname, content, ctime, dmid=0):
    return SimpleNamespace(kind=kind, bvid=bvid, rpid=rpid, dmid=dmid, cid=0,
                           oid=1, uid=rpid, uname=uname, content=content,
                           ctime=ctime, hits=[], verdict="")


class TestReviewRange(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        self.db = dbmod.DB(Path(self._tmp.name) / "t.db")
        self.base = Path(self._tmp.name) / "review"
        now = int(time.time())
        self.now = now
        self.db.upsert_rows([
            _row("comment", "BV1A", 1, "加V领资料", "支持", now - 3600),
            _row("danmaku", "BV1A", 0, "路人", "哈哈哈", now - 7200, dmid=902),
            _row("comment", "BV1B", 3, "老粉", "看主页", now - 40 * 86400),
            _row("comment", "BV1B", 4, "广告", "私信我", now - 5 * 86400),
        ], account_mid=7)

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def keys(self, **kw):
        return sorted(r["key"] for r in self.db.review_pool(scope="rest", **kw))

    def test_time_window(self):
        self.assertEqual(self.keys(since=self.now - 7 * 86400),
                         ["comment:BV1A:1", "comment:BV1B:4", "danmaku:0:902"])
        self.assertEqual(self.keys(until=self.now - 30 * 86400), ["comment:BV1B:3"])

    def test_kind_filter(self):
        self.assertEqual(self.keys(kinds=("danmaku",)), ["danmaku:0:902"])
        self.assertEqual(self.keys(kinds=("comment",)),
                         ["comment:BV1A:1", "comment:BV1B:3", "comment:BV1B:4"])
        # 两者 = 不过滤
        self.assertEqual(len(self.keys(kinds=("comment", "danmaku"))), 4)

    def test_export_uses_same_selection(self):
        r = rev.export(self.db, scope="rest", base=self.base,
                       since=self.now - 7 * 86400, kinds=("comment",),
                       label="最近 7 天")
        self.assertEqual(r["rows"], 2)
        lines = Path(r["path"]).read_text(encoding="utf-8").splitlines()
        names = sorted(json.loads(x)["uname"] for x in lines)
        self.assertEqual(names, ["加V领资料", "广告"])
        scope = self.db.conn.execute(
            "SELECT scope FROM ai_batches WHERE batch=?", (r["batch"],)).fetchone()[0]
        self.assertIn("最近 7 天", scope)


if __name__ == "__main__":
    unittest.main()
