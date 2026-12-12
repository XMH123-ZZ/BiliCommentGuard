"""核心逻辑单测：签名、配置、审计、删除错误码状态机（全部 mock，不联网）。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bcg import api
from bcg.http import BiliError
from bcg.rules import RuleEngine, Rule
from bcg.store import AuditLog, Checkpoint, Config
from bcg.wbi import extract_keys, sign
from bcg.worker import DeleteJob, Row


class TestWbi(unittest.TestCase):
    def test_extract_keys(self):
        img, sub = extract_keys(
            "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
            "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
        )
        self.assertEqual(img, "7cd084941338484aae1ad9425b84077c")
        self.assertEqual(sub, "4932caff0ff746eab6f01bf08b70ac45")

    def test_sign_structure(self):
        signed = sign({"mid": 1, "pn": 1}, "a" * 32, "b" * 32, ts=1700000000)
        self.assertEqual(signed["wts"], 1700000000)
        self.assertEqual(len(signed["w_rid"]), 32)
        self.assertIn("w_rid", signed)

    def test_sign_filters_illegal_chars(self):
        signed = sign({"keyword": "a!b(c)"}, "a" * 32, "b" * 32, ts=1)
        # 过滤后仍然生成签名，且不抛出
        self.assertIn("w_rid", signed)

    def test_sign_deterministic(self):
        a = sign({"oid": 5}, "x" * 32, "y" * 32, ts=99)
        b = sign({"oid": 5}, "x" * 32, "y" * 32, ts=99)
        self.assertEqual(a["w_rid"], b["w_rid"])


class TestStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self.tmp.cleanup()

    def test_config_roundtrip(self):
        cfg = Config()
        self.assertTrue(cfg.get("delete.dry_run"))   # 默认必须是演练
        self.assertGreater(len(cfg.get("rules.items")), 0)
        cfg.set("delete.rate_per_minute", 7)
        cfg.save()
        cfg2 = Config()
        self.assertEqual(cfg2.get("delete.rate_per_minute"), 7)

    def test_config_broken_file_recovers(self):
        path = Path(self.tmp.name) / "broken.json"
        path.write_text("{不是合法 json", encoding="utf-8")
        cfg = Config(path)
        self.assertEqual(cfg.get("delete.rate_per_minute"), 10)

    def test_audit_write_and_count(self):
        log = AuditLog()
        log.write({"BV号": "BV1", "rpid": 1, "动作": "delete", "结果": "ok"})
        log.write({"BV号": "BV1", "rpid": 2, "动作": "delete", "结果": "fail"})
        log.write({"BV号": "BV1", "rpid": 3, "动作": "dry-run", "结果": "ok"})
        self.assertEqual(log.stats_today("delete"), 1)
        row = open(log.path, encoding="utf-8-sig").readline()
        self.assertTrue(row.startswith("时间,BV号,oid,rpid"))

    def test_checkpoint(self):
        cp = Checkpoint()
        self.assertEqual(cp.get("BV1"), {})
        cp.update("BV1", last_ctime=123, title="t")
        self.assertEqual(cp.get("BV1")["last_ctime"], 123)
        cp.clear("BV1")
        self.assertEqual(cp.get("BV1"), {})


class TestRowVerdict(unittest.TestCase):
    def test_verdict_priority(self):
        row = Row(bvid="BV1", oid=1, rpid=2, uid=3, uname="u", content="c",
                  matched=True, hits=["微信"])
        self.assertEqual(row.verdict, "不正常")
        row.ai_verdict = "广告引流"
        self.assertEqual(row.verdict, "不正常")
        row.skip_reason = "用户名白名单"
        self.assertEqual(row.verdict, "正常")
        row.skip_reason = ""
        self.assertEqual(row.verdict, "不正常")


class TestDeleteStateMachine(unittest.TestCase):
    """删除错误码必须按语义分类，不能一律当失败重试。"""

    def _job(self) -> DeleteJob:
        cfg = Config()
        cfg.set("delete.rate_per_minute", 10)
        return DeleteJob(session=mock.Mock(), config=cfg, emit=lambda e: None)

    def test_ok(self):
        job = self._job()
        with mock.patch.object(api, "delete_comment", return_value={}):
            self.assertEqual(job._delete_one(Row("BV1", 1, 2, 3, "u", "c")), "ok")

    def test_forbidden_is_skip_not_retry(self):
        job = self._job()
        with mock.patch.object(api, "delete_comment",
                               side_effect=BiliError(-403, "权限不足")):
            self.assertEqual(job._delete_one(Row("BV1", 1, 2, 3, "u", "c")),
                             "skip: 权限不足")

    def test_already_deleted_is_skip(self):
        job = self._job()
        with mock.patch.object(api, "delete_comment",
                               side_effect=BiliError(12022, "已经被删除了")):
            self.assertEqual(job._delete_one(Row("BV1", 1, 2, 3, "u", "c")),
                             "skip: 已被删除")

    def test_csrf_error_stops_job(self):
        job = self._job()
        with mock.patch.object(api, "delete_comment",
                               side_effect=BiliError(-111, "csrf校验失败")):
            outcome = job._delete_one(Row("BV1", 1, 2, 3, "u", "c"))
            self.assertTrue(outcome.startswith("fail"))
            self.assertTrue(job._stop.is_set())

    def test_rate_limit_retries_then_fails(self):
        job = self._job()
        sleeps = []
        with mock.patch.object(api, "delete_comment",
                               side_effect=BiliError(-509, "请求过于频繁")), \
             mock.patch("bcg.worker.time.sleep", side_effect=lambda s: sleeps.append(s)):
            outcome = job._delete_one(Row("BV1", 1, 2, 3, "u", "c"), max_retries=1)
        self.assertTrue(outcome.startswith("fail"))
        self.assertGreaterEqual(len(sleeps), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
