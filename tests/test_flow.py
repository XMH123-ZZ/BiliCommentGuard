"""端到端流程冒烟测试：全 mock，不联网。

验证三件必须成立的事：
1. 扫描能把一级评论 + 楼中楼都拉出来并按规则命中；
2. 不属于自己的稿件一律跳过，绝不进入删除队列；
3. 删除走限速与状态机，成功的落审计。
"""

import os
import tempfile
import unittest
from unittest import mock

from bcg import api
from bcg.api import Comment, VideoInfo
from bcg.rules import Rule
from bcg.store import Config
from bcg.worker import DeleteJob, Row, ScanJob

MY_MID = 1001
OTHER_MID = 2002


def make_comment(rpid, uid, text, ctime, parent=0, rcount=0):
    return Comment(rpid=rpid, oid=999, uid=uid, uname=f"user{uid}",
                   content=text, ctime=ctime, parent=parent, root=parent,
                   rcount=rcount)


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self.tmp.name
        self.cfg = Config()
        self.cfg.set("rules.items", [
            Rule("联系方式", "微信", False).to_dict(),
            Rule("刷量", "刷粉", False).to_dict(),
        ])
        self.cfg.set("rules.logic", "any")
        self.cfg.set("delete.rate_per_minute", 3600)   # 测试里不真睡
        self.cfg.set("delete.dry_run", False)
        self.cfg.set("scan.delay_base", 0.0)
        self.cfg.set("scan.delay_jitter", 0.0)
        self.cfg.set("scan.max_pages", 1)
        self.events = []

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self.tmp.cleanup()

    # ---------------- 数据桩 ----------------
    def _video_info(self, session, bvid):
        if bvid == "BVOWN":
            return VideoInfo(bvid, 999, "我的稿件", MY_MID, "我", 3, 0)
        return VideoInfo(bvid, 888, "别人的稿件", OTHER_MID, "别人", 1, 0)

    def _list_comments(self, session, oid, cursor=0, page_size=20,
                       type_code=1, mode=2, with_top=True, include_sub=True):
        # 创作中心聚合接口：一级 + 楼中楼按时间倒序混着一次返回
        page = [
            make_comment(202, 602, "哈哈哈", 3002, parent=101),
            make_comment(201, 601, "微信多少", 3001, parent=101),
            make_comment(101, 501, "加我微信聊", 3000, rcount=2),
            make_comment(102, 502, "讲得不错", 2999),
            make_comment(103, 503, "刷粉关注我", 2998),
        ]
        if not include_sub:
            page = [c for c in page if c.parent == 0]
        return page, 0, 5

    def _patch_all(self):
        return (
            mock.patch.object(api, "get_video_info", side_effect=self._video_info),
            mock.patch.object(api, "list_comments", side_effect=self._list_comments),
        )

    # ---------------- 用例 ----------------
    def test_scan_hits_and_skips_foreign(self):
        job = ScanJob(session=mock.Mock(), config=self.cfg, emit=self.events.append)
        p1, p2 = self._patch_all()
        with p1, p2:
            rows = job.run([{"bvid": "BVOWN"}, {"bvid": "BVOTHER"}], MY_MID)

        own = [r for r in rows if r.bvid == "BVOWN"]
        other = [r for r in rows if r.bvid == "BVOTHER"]

        self.assertEqual(len(own), 5)                       # 3 一级 + 2 楼中楼
        self.assertEqual(sum(1 for r in own if r.matched), 3)
        self.assertEqual({r.rpid for r in own if r.matched}, {101, 103, 201})

        self.assertEqual(len(other), 1)
        self.assertIn("不属于当前账号", other[0].skip_reason)

    def test_whitelist_blocks(self):
        self.cfg.set("whitelist.uids", [501])
        job = ScanJob(session=mock.Mock(), config=self.cfg, emit=self.events.append)
        p1, p2 = self._patch_all()
        with p1, p2:
            rows = job.run([{"bvid": "BVOWN"}], MY_MID)
        r101 = next(r for r in rows if r.rpid == 101)
        self.assertEqual(r101.skip_reason, "用户 UID 白名单")
        self.assertEqual(r101.verdict, "正常")

    def test_incremental_stops_at_old_ctime(self):
        """增量：checkpoint 里记录过的时间点，后面的评论会被跳过。"""
        p1, p2 = self._patch_all()
        job = ScanJob(session=mock.Mock(), config=self.cfg, emit=self.events.append)
        job.checkpoint.update("BVOWN", last_ctime=2999)
        with p1, p2:
            rows = job.run([{"bvid": "BVOWN"}], MY_MID)
        # ctime=3000 的新评论会被收，它下面的新楼中楼也收；
        # 一旦碰到 <= checkpoint 的旧评论（102/103）就停止。
        rpids = [r.rpid for r in rows]
        self.assertIn(101, rpids)
        self.assertIn(201, rpids)
        self.assertNotIn(102, rpids)
        self.assertNotIn(103, rpids)

    def test_full_rescan_ignores_checkpoint(self):
        """勾了「全量重扫」就必须无视断点，把旧评论也重新过一遍。"""
        p1, p2 = self._patch_all()
        job = ScanJob(session=mock.Mock(), config=self.cfg, emit=self.events.append,
                      incremental=False)
        job.checkpoint.update("BVOWN", last_ctime=3002)   # 断点已是最新
        with p1, p2:
            rows = job.run([{"bvid": "BVOWN"}], MY_MID)
        self.assertEqual(len(rows), 5)
        self.assertIn(102, [r.rpid for r in rows])

    def test_scan_empty_when_checkpoint_is_newest(self):
        """断点已经是最新时，增量扫会返回 0 条，但要给出可操作的提示。"""
        p1, p2 = self._patch_all()
        job = ScanJob(session=mock.Mock(), config=self.cfg, emit=self.events.append)
        job.checkpoint.update("BVOWN", last_ctime=3002)
        with p1, p2:
            rows = job.run([{"bvid": "BVOWN"}], MY_MID)
        self.assertEqual(rows, [])
        warnings = [e.get("message", "") for e in self.events if e.get("level") == "warning"]
        self.assertTrue(any("没有新评论" in m for m in warnings), warnings)

    def test_delete_flow(self):
        rows = [
            Row("BVOWN", 999, 101, 501, "user501", "加我微信聊",
                matched=True, hits=["联系方式"]),
            Row("BVOWN", 999, 102, 502, "user502", "讲得不错", matched=False),
        ]
        job = DeleteJob(session=mock.Mock(), config=self.cfg, emit=self.events.append)
        calls = []

        def fake_delete(session, oid, rpid, type_code=1):
            calls.append(rpid)
            return {}

        with mock.patch.object(api, "get_video_info", side_effect=self._video_info), \
             mock.patch.object(api, "delete_comment", side_effect=fake_delete):
            stats = job.run(rows, MY_MID, dry_run=False)

        self.assertEqual(calls, [101, 102])
        self.assertEqual(stats["ok"], 2)
        self.assertEqual(stats["fail"], 0)

        audit_rows = job.audit.path.read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(audit_rows), 3)          # 表头 + 2 条
        self.assertIn("101", audit_rows[1])

    def test_delete_refuses_foreign_video(self):
        row = Row("BVOTHER", 888, 301, 701, "u", "加微信", matched=True)
        job = DeleteJob(session=mock.Mock(), config=self.cfg, emit=self.events.append)
        with mock.patch.object(api, "get_video_info", side_effect=self._video_info), \
             mock.patch.object(api, "delete_comment") as deleter:
            stats = job.run([row], MY_MID, dry_run=False)
        deleter.assert_not_called()
        self.assertEqual(stats["skip"], 1)

    def test_dry_run_deletes_nothing(self):
        row = Row("BVOWN", 999, 101, 501, "u", "加微信", matched=True)
        job = DeleteJob(session=mock.Mock(), config=self.cfg, emit=self.events.append)
        with mock.patch.object(api, "get_video_info", side_effect=self._video_info), \
             mock.patch.object(api, "delete_comment") as deleter:
            stats = job.run([row], MY_MID, dry_run=True)
        deleter.assert_not_called()
        self.assertEqual(stats["ok"], 1)

    def test_daily_limit_zero_blocks_all(self):
        self.cfg.set("delete.daily_limit", 0)
        row = Row("BVOWN", 999, 101, 501, "u", "加微信", matched=True)
        job = DeleteJob(session=mock.Mock(), config=self.cfg, emit=self.events.append)
        with mock.patch.object(api, "get_video_info", side_effect=self._video_info), \
             mock.patch.object(api, "delete_comment") as deleter:
            job.run([row], MY_MID, dry_run=False)
        deleter.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
