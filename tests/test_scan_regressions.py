# -*- coding: utf-8 -*-
"""扫评论链路的回归测试（2026-12-09 审计后补的）。

锁住四个真实踩到过的坑：
1. 置顶评论时间很旧，不能触发「翻到旧评论了」的增量早停（否则新评论全漏）
2. 同一条 rpid 被分页重扫 / 楼中楼带出来时，结果里只能出现一次
3. 断点文件要原子写，而且值没变时不要反复整文件重写
4. 限流页是 200 + HTML，不能当成「网络异常」白重试三次
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bcg import api
from bcg.http import BiliError, Session
from bcg.rules import default_rules, RuleEngine, WhiteList, KIND_COMMENT
from bcg.store import AuditLog, Checkpoint, Config
from bcg.worker import ScanJob


def make_comment(rpid, ctime, content="正常评论", is_top=False, oid=100, rcount=0):
    return api.Comment(rpid=rpid, oid=oid, uid=1, uname="u", content=content,
                       ctime=ctime, is_top=is_top, rcount=rcount)


def make_job(tmp: Path):
    cfg = Config(tmp / "config.json")
    session = Session()
    job = ScanJob(session, cfg, lambda event: None,
                  incremental=True, account="", skip_ownership=True)
    job.checkpoint = Checkpoint(tmp / "checkpoint.json")
    job.audit = AuditLog(tmp / "audit.csv")
    return job


class IncrementalScanTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.job = make_job(self.tmp)
        self.engine = RuleEngine(default_rules(), kind=KIND_COMMENT)
        self.whitelist = WhiteList()
        self.info = api.VideoInfo(bvid="BV1xx", aid=100, title="t", owner_mid=1)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _scan(self, pages):
        """pages: [(comments, next_cursor), ...]，按调用顺序返回。"""
        calls = {"i": 0}

        def fake_list(session, oid, cursor=0, page_size=20, **kw):
            idx = min(calls["i"], len(pages) - 1)
            calls["i"] += 1
            comments, nxt = pages[idx]
            return comments, nxt, 0

        with mock.patch.object(api, "list_comments", side_effect=fake_list):
            return self.job._scan_one("BV1xx", self.info, self.engine,
                                      self.whitelist, None)

    def test_old_top_comment_does_not_stop_incremental(self):
        # 断点停在第 100 秒；置顶评论是 50 秒前的旧评论，新评论在 200/300
        self.job.checkpoint.update("BV1xx", last_ctime=100)
        rows = self._scan([([make_comment(1, 50, is_top=True),
                             make_comment(2, 200),
                             make_comment(3, 300)], 0)])
        rpids = [r.rpid for r in rows]
        self.assertEqual(rpids, [2, 3], "置顶旧评论把新评论挡掉了")

    def test_old_reply_still_stops_incremental(self):
        self.job.checkpoint.update("BV1xx", last_ctime=100)
        rows = self._scan([([make_comment(1, 200), make_comment(2, 90)], 0)])
        self.assertEqual([r.rpid for r in rows], [1])

    def test_duplicate_rpid_across_pages_counted_once(self):
        rows = self._scan([
            ([make_comment(1, 300), make_comment(2, 290)], 1),
            ([make_comment(2, 290), make_comment(3, 280)], 0),
        ])
        self.assertEqual(sorted(r.rpid for r in rows), [1, 2, 3])

    def test_sub_reply_returned_inline_counted_once(self):
        """聚合接口把楼中楼跟一级评论混着返回，重复出现时只能算一次。"""
        sub = make_comment(9, 310, content="楼中楼", rcount=0)
        sub.parent = 1
        sub.root = 1
        rows = self._scan([([make_comment(1, 300, rcount=1), sub], 1),
                           ([sub, make_comment(1, 300, rcount=1)], 0)])
        self.assertEqual(sorted(r.rpid for r in rows), [1, 9])


class CheckpointTest(unittest.TestCase):
    def test_value_unchanged_does_not_rewrite(self):
        with tempfile.TemporaryDirectory() as d:
            cp = Checkpoint(Path(d) / "checkpoint.json")
            cp.update("BV1", last_ctime=100)
            first = (Path(d) / "checkpoint.json").read_bytes()
            cp.update("BV1", last_ctime=100)
            second = (Path(d) / "checkpoint.json").read_bytes()
            self.assertEqual(first, second)

    def test_value_changed_is_written_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "checkpoint.json"
            cp = Checkpoint(p)
            cp.update("BV1", last_ctime=100)
            cp.update("BV1", last_ctime=200)
            data = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(data["BV1"]["last_ctime"], 200)
            self.assertFalse(p.with_suffix(".tmp").exists(), "临时文件没清干净")


class HtmlRiskPageTest(unittest.TestCase):
    def test_html_body_raises_risk_not_network(self):
        session = Session()
        fake_resp = mock.Mock()
        fake_resp.status_code = 200
        fake_resp.text = "<html><body>访问被拦截</body></html>"
        fake_resp.json.side_effect = ValueError("not json")
        with mock.patch.object(session._s, "get", return_value=fake_resp):
            with self.assertRaises(BiliError) as ctx:
                session.request("https://api.bilibili.com/x/test", retries=0)
        self.assertEqual(ctx.exception.code, -412)


class UpCommentParseTest(unittest.TestCase):
    def test_up_channel_carries_bvid_and_title(self):
        """聚合接口每条自带 bvid / title，结果表要能看出是哪个稿件的。"""
        session = mock.Mock()
        session.request.return_value = {
            "page": {"num": 1, "size": 20, "total": 2},
            "list": [
                {"rpid": 11, "oid": 100, "root": 0, "ctime": 300,
                 "bvid": "BV1xx", "title": "我的稿件",
                 "content": {"message": "一级"},
                 "member": {"mid": 7, "uname": "u", "avatar": ""}},
                {"rpid": 22, "oid": 100, "root": 11, "parent": 11, "ctime": 200,
                 "bvid": "BV1xx", "title": "我的稿件",
                 "content": {"message": "楼中楼"},
                 "member": {"mid": 8, "uname": "v", "avatar": ""}},
            ],
        }
        comments, next_cursor, total = api.list_comments(
            session, oid=100, cursor=0, page_size=20, mode=2)
        self.assertEqual([c.rpid for c in comments], [11, 22])
        self.assertEqual(total, 2)
        self.assertEqual(next_cursor, 0)
        self.assertEqual(comments[0].bvid, "BV1xx")
        self.assertEqual(comments[0].title, "我的稿件")
        self.assertTrue(comments[1].parent != 0)


if __name__ == "__main__":
    unittest.main()
