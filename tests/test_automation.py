# -*- coding: utf-8 -*-
"""自动化闭环测试：分片 → 回采采纳 → 自动删除 → 完整周期与豆包提示词。"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from bcg import automation, cli, review
from bcg import db as dbmod
from bcg import store
from bcg.store import Config
from bcg.worker import Row


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        os.environ["BCG_HOME"] = str(self.tmp)
        os.environ["BCG_NO_LAST_HOME"] = "1"
        self.data = store.app_dir()
        self.db = dbmod.DB(self.tmp / "data" / "bcg.db")
        self.cfg = Config(self.tmp / "config.json")
        self.cfg.set("auto.batch_size", 20)
        self.cfg.set("account.mid", 42)

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        os.environ.pop("BCG_HOME", None)
        os.environ.pop("BCG_NO_LAST_HOME", None)
        self._tmp.cleanup()

    def _row(self, rpid, *, hits=None, verdict="", deleted=False):
        r = Row(bvid="BV1TEST", oid=123, rpid=rpid, uid=100 + rpid,
                uname=f"user{rpid}", content=f"评论内容 {rpid}",
                ctime=1_700_000_000 + rpid, hits=list(hits or []),
                verdict_fix=verdict)
        self.db.upsert_rows([r], account_mid=42)
        key = dbmod.result_key("comment", r.bvid, r.rpid)
        if deleted:
            self.db.conn.execute("UPDATE results SET deleted=1 WHERE key=?", (key,))
            self.db.conn.commit()
        return key


class TestExportAndCollect(Base):
    def test_export_roundtrip_and_collect_apply(self):
        keys = [self._row(i) for i in range(1, 26)]
        self._row(99, hits=["广告"], verdict=dbmod.V_BAD)

        exp = automation.auto_export(self.db, self.cfg, base=self.data)
        self.assertEqual(exp["rows"], 20)
        self.assertTrue(exp["batch"])
        self.assertTrue(Path(exp["path"]).exists())
        out_path = Path(exp["path"]).with_name(
            f"in_{exp['batch']}_out.jsonl")
        # 已有待回稿批次：再次导出必须跳过，不能重复切新片
        exp2 = automation.auto_export(self.db, self.cfg, base=self.data)
        self.assertEqual(exp2["rows"], 0)
        self.assertEqual(exp2["batch"], exp["batch"])
        self.assertIn("已有待处理批次", exp2["skipped"])
        self.assertIsNotNone(automation.active_batch(self.db, base=self.data))

        # 模拟豆包回稿：只回两条，其中一条违规一条正常；乱编 key 必须被丢弃
        sent_keys = []
        for line in Path(exp["path"]).read_text(encoding="utf-8").splitlines():
            sent_keys.append(json.loads(line)["key"])
        self.assertEqual(len(sent_keys), 20)
        with open(out_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"key": sent_keys[0], "vc": "不正常", "vu": "正常",
                                "reason": "广告引流"}, ensure_ascii=False) + "\n")
            f.write(json.dumps({"key": sent_keys[1], "vc": "正常", "vu": "正常",
                                "reason": "正常评论"}, ensure_ascii=False) + "\n")
            f.write(json.dumps({"key": "comment:FAKE:1", "vc": "不正常",
                                "vu": "正常", "reason": "编的"}, ensure_ascii=False) + "\n")

        col = automation.auto_collect(self.db, self.cfg, base=self.data)
        self.assertEqual(col["rows"], 2)
        self.assertEqual(col["dropped"], 1)
        self.assertEqual(col["applied"], 2)
        self.assertEqual(col["to_bad"], 1)
        self.assertEqual(col["to_ok"], 1)
        recs = {r["key"]: r for r in self.db.rows_by_keys(sent_keys[:2])}
        self.assertEqual(recs[sent_keys[0]]["verdict"], dbmod.V_BAD)
        self.assertEqual(recs[sent_keys[0]]["verdict_source"], "ai")
        self.assertEqual(recs[sent_keys[1]]["verdict"], dbmod.V_NORMAL)
        row = self.db.conn.execute(
            "SELECT state, rows_back, rows_applied FROM ai_batches WHERE batch=?",
            (exp["batch"],)).fetchone()
        self.assertEqual(row["state"], "applied")
        self.assertEqual(row["rows_back"], 2)
        self.assertEqual(row["rows_applied"], 2)
        # 回采完不再有待回稿批次，可以继续分下一片
        self.assertIsNone(automation.active_batch(self.db, base=self.data))
        exp3 = automation.auto_export(self.db, self.cfg, base=self.data)
        self.assertEqual(exp3["rows"], 20)
        self.assertNotEqual(exp3["batch"], exp["batch"])

    def test_invalid_out_marks_imported_and_unblocks_export(self):
        self._row(1)
        exp = automation.auto_export(self.db, self.cfg, base=self.data)
        out_path = Path(exp["path"]).with_name(f"in_{exp['batch']}_out.jsonl")
        out_path.write_text("这不是 JSON\n", encoding="utf-8")
        col = automation.auto_collect(self.db, self.cfg, base=self.data)
        self.assertEqual(col["rows"], 0)
        self.assertEqual(col["empty"], [exp["batch"]])
        state = self.db.conn.execute(
            "SELECT state FROM ai_batches WHERE batch=?", (exp["batch"],)
        ).fetchone()["state"]
        self.assertEqual(state, "imported")
        self.assertIsNone(automation.active_batch(self.db, base=self.data))


class TestAutoDelete(Base):
    def test_dry_run_does_not_delete_or_archive_then_real_delete(self):
        k_bad = self._row(1, hits=["广告"], verdict=dbmod.V_BAD)
        k_ok = self._row(2, hits=["广告"], verdict=dbmod.V_NORMAL)
        k_done = self._row(3, hits=["广告"], verdict=dbmod.V_BAD)
        self.db.conn.execute("UPDATE results SET result='ok', action='delete' WHERE key=?",
                             (k_done,))
        k_hidden = self._row(4, hits=["广告"], verdict=dbmod.V_BAD, deleted=True)
        self.db.conn.commit()

        seen = {}

        class FakeDeleteJob:
            def __init__(self, session, cfg, emit, whitelist=None):
                seen["wl"] = whitelist

            def run(self, rows, my_mid, dry_run=None):
                seen["rows"] = [r.rpid for r in rows]
                seen["mid"] = my_mid
                seen["dry"] = dry_run
                for r in rows:
                    r.action = "dry-run" if dry_run else "delete"
                    r.result = "ok"
                return {"ok": len(rows), "skip": 0, "fail": 0}

        self.cfg.set("delete.dry_run", True)
        with mock.patch.object(automation, "DeleteJob", FakeDeleteJob):
            dry = automation.auto_delete(self.db, self.cfg, session=object())
        self.assertTrue(dry["success"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["candidates"], 1)
        self.assertEqual(dry["would_delete"], 1)
        self.assertEqual(dry["deleted"], 0)
        self.assertEqual(dry["written"], 0)
        self.assertEqual(seen["rows"], [1])
        self.assertEqual(seen["mid"], 42)
        self.assertTrue(seen["dry"])
        self.assertIsNotNone(seen["wl"])
        rec = self.db.rows_by_keys([k_bad])[0]
        self.assertEqual(rec["result"], "", "演练模式绝不能把结果写回数据库")
        self.assertEqual(rec["action"], "")

        self.cfg.set("delete.dry_run", False)
        with mock.patch.object(automation, "DeleteJob", FakeDeleteJob):
            real = automation.auto_delete(self.db, self.cfg, session=object())
        self.assertTrue(real["success"])
        self.assertFalse(real["dry_run"])
        self.assertEqual(real["deleted"], 1)
        self.assertEqual(real["written"], 1)
        rec = self.db.rows_by_keys([k_bad])[0]
        self.assertEqual(rec["result"], "ok")
        self.assertEqual(rec["action"], "delete")
        self.assertEqual(self.db.rows_by_keys([k_ok])[0]["result"], "")
        self.assertEqual(self.db.rows_by_keys([k_done])[0]["result"], "ok")
        self.assertEqual(self.db.rows_by_keys([k_hidden])[0]["result"], "")
        self.assertEqual(automation.auto_delete_candidates(self.db, self.cfg), [])
        self.cfg.set("delete.dry_run", True)
        empty = automation.auto_delete(self.db, self.cfg, session=object())
        self.assertTrue(empty["success"])
        self.assertTrue(empty["dry_run"], "没有待删行时也要如实显示当前是演练模式")


class TestAutoAlign(Base):
    """自动处理和扫描对齐：按扫描先后逐片跑完，不插队、不留积压。"""

    def _write_all_ok(self, exp, keys=None):
        out_path = Path(exp["path"]).with_name(f"in_{exp['batch']}_out.jsonl")
        if keys is None:
            keys = [json.loads(line)["key"] for line in
                    Path(exp["path"]).read_text(encoding="utf-8").splitlines()
                    if line.strip()]
        with open(out_path, "w", encoding="utf-8", newline="\n") as f:
            for k in keys:
                f.write(json.dumps({"key": k, "vc": "正常", "vu": "正常",
                                    "reason": "正常"}, ensure_ascii=False) + "\n")
        return out_path

    def test_auto_export_oldest_first_and_manual_export_newest_first(self):
        for i in range(1, 26):
            self._row(i)
        # 手动/界面默认池仍是最新优先
        manual_keys = [r["key"] for r in self.db.review_pool(
            scope="rest", soft_limit=5)]
        self.assertEqual([int(k.rsplit(":", 1)[1]) for k in manual_keys],
                         [25, 24, 23, 22, 21])
        # 手动分片：筛选范围里的未处理行全导出（不按每片条数截断），
        # 写到 review/manual/，批次带 manual_ 前缀
        newest_export = review.export(self.db, scope="rest",
                                      base=self.data)
        self.assertEqual(newest_export["rows"], 25)
        self.assertTrue(newest_export["batch"].startswith("manual_"))
        self.assertEqual(Path(newest_export["path"]).parent.name, "manual")
        self.assertEqual(newest_export["origin"], "manual")
        manual_exp_keys = [json.loads(line)["key"] for line in
                           Path(newest_export["path"]).read_text(
                               encoding="utf-8").splitlines()]
        self.assertEqual(len(manual_exp_keys), 25)
        # 手动批次不会挡住自动分片：自动仍从最旧开始、按每片条数切
        self.assertIsNone(automation.active_batch(self.db, base=self.data))
        exp = automation.auto_export(self.db, self.cfg, base=self.data)
        self.assertEqual(exp["rows"], 20)
        self.assertTrue(exp["batch"].startswith("auto_"))
        self.assertEqual(Path(exp["path"]).parent.name, "auto")
        auto_keys = [json.loads(line)["key"] for line in
                     Path(exp["path"]).read_text(encoding="utf-8").splitlines()]
        self.assertEqual([int(k.rsplit(":", 1)[1]) for k in auto_keys],
                         list(range(1, 21)))
        self.assertTrue(exp["out_path"].endswith(f"in_{exp['batch']}_out.jsonl"))
        # 两条流的文件.find 能按 origin 分开，也能总览一起看见
        self.assertEqual([b for b, _ in review.find_out_files(
            self.data, origin="auto")], [])
        self.assertEqual(len(review.find_out_files(self.data)), 0)
        # 手动回收只找 manual/，不会把自动的 _out 当自己的收走
        auto_out = self._write_all_ok(exp)
        self.assertEqual(review.collect(self.db, base=self.data,
                                        origin="manual")["rows"], 0)
        self.assertEqual(review.collect(self.db, base=self.data,
                                        origin="auto")["rows"], 20)
        self.assertTrue(auto_out.exists())

    def test_manual_export_all_unprocessed_and_collect_isolated(self):
        for i in range(1, 26):
            self._row(i)
        # 手动分片不管 auto.batch_size=20，当前范围未处理的 25 条全导出
        r = review.export(self.db, scope="rest", base=self.data)
        self.assertEqual(r["rows"], 25)
        self.assertEqual(Path(r["path"]).parent.name, "manual")
        manual_out = self._write_all_ok(r)
        # 自动回采只认 auto 批次，不会碰手动文件
        auto_col = automation.auto_collect(
            self.db, self.cfg, base=self.data, emit=lambda _e: None)
        self.assertEqual(auto_col["batches"], [])
        self.assertEqual(self.db.review_pool(scope="rest").__len__(), 25)
        # 手动收集只认 manual，能正常收走
        col = review.collect(self.db, base=self.data, origin="manual")
        self.assertEqual(col["rows"], 25)
        self.assertTrue(Path(col["path"]).exists())
        self.assertFalse(auto_col["batches"])
        self.assertTrue(manual_out.exists())

    def test_collect_next_export_loops_until_pool_empty(self):
        for i in range(1, 26):
            self._row(i)
        self.cfg.set("auto.delete_enabled", False)
        self.cfg.set("auto.collect_enabled", True)

        exp1 = automation.auto_export(self.db, self.cfg, base=self.data)
        self.assertEqual(exp1["rows"], 20)
        self._write_all_ok(exp1)
        res1 = automation.run_collect(self.cfg, self.db, next_export=True)
        self.assertTrue(res1["ok"], res1)
        self.assertEqual(res1["collect"]["applied"], 20)
        exp2 = res1["export"]
        self.assertEqual(exp2["rows"], 5)
        self.assertEqual(exp2["batch"], automation.active_batch(
            self.db, base=self.data)["batch"])
        keys2 = [json.loads(line)["key"] for line in
                 Path(exp2["path"]).read_text(encoding="utf-8").splitlines()]
        self.assertEqual([int(k.rsplit(":", 1)[1]) for k in keys2],
                         [21, 22, 23, 24, 25])
        self._write_all_ok(exp2)
        res2 = automation.run_collect(self.cfg, self.db, next_export=True)
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(res2["collect"]["applied"], 5)
        self.assertEqual(res2["export"]["rows"], 0)
        self.assertEqual(res2["export"]["skipped"], "没有待复核的行")
        self.assertIsNone(automation.active_batch(self.db, base=self.data))
        self.assertEqual(self.db.review_pool(scope="rest"), [])

    def test_auto_ai_direct_drains_all_batches_oldest_first(self):
        for i in range(1, 26):
            self._row(i)
        self.cfg.set("llm.enabled", True)

        class FakeLLM:
            def __init__(self, *a, **kw):
                self.ready = True
                self.batch_size = kw.get("batch_size", 30)

            def _chat(self, messages):
                payload = json.loads(messages[1]["content"])["items"]
                items = [{"key": it["key"], "vc": "正常", "vu": "正常",
                          "reason": "正常"} for it in payload]
                return json.dumps({"items": items}, ensure_ascii=False)

        with mock.patch.object(automation.llm, "LLMClient", FakeLLM):
            res = automation.auto_ai_direct(self.db, self.cfg, base=self.data)
        self.assertEqual(res["rows"], 25)
        self.assertEqual(res["applied"], 25)
        self.assertEqual(len(res["rounds"]), 2)
        first_keys = [json.loads(line)["key"] for line in
                      Path(res["rounds"][0]["path"]).read_text(
                          encoding="utf-8").splitlines()]
        self.assertEqual([int(k.rsplit(":", 1)[1]) for k in first_keys],
                         list(range(1, 21)))
        self.assertEqual(self.db.review_pool(scope="rest"), [])


class TestRunCollectAndPrompt(Base):
    def test_run_collect_applies_and_records_last_without_delete(self):
        key = self._row(1)
        exp = automation.auto_export(self.db, self.cfg, base=self.data)
        out_path = Path(exp["path"]).with_name(f"in_{exp['batch']}_out.jsonl")
        out_path.write_text(json.dumps(
            {"key": key, "vc": "不正常", "vu": "正常", "reason": "违规"},
            ensure_ascii=False) + "\n", encoding="utf-8")
        self.cfg.set("auto.delete_enabled", False)
        self.cfg.set("auto.collect_enabled", True)

        res = automation.run_collect(self.cfg, self.db)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["collect"]["applied"], 1)
        self.assertFalse(res["delete"]["enabled"])
        self.assertIsNone(automation.lease_holder(self.db))
        last = automation.last_run(self.db)
        self.assertTrue(last["ok"])
        self.assertTrue(last["finished"])
        self.assertEqual(last["collect"]["applied"], 1)
        rec = self.db.rows_by_keys([key])[0]
        self.assertEqual(rec["verdict"], dbmod.V_BAD)

    def test_lease_blocks_concurrent_cycle(self):
        self.assertTrue(automation.take_lease(self.db))
        res = automation.run_collect(self.cfg, self.db)
        self.assertFalse(res["ok"])
        self.assertIn("还在跑", res["skipped"])
        automation.release_lease(self.db)

    def test_doubao_prompt_has_paths_rules_and_command(self):
        prompt = automation.doubao_prompt()
        self.assertIn(automation.DOUBAO_TITLE, prompt)
        self.assertIn(str(review.review_dir()), prompt)
        self.assertIn("_out.jsonl", prompt)
        self.assertIn("--auto-collect", prompt)
        self.assertIn("vc", prompt)
        self.assertIn("vu", prompt)
        self.assertIn(automation.DOUBAO_STATUS_FILE, prompt)
        self.assertIn('"running"', prompt)
        self.assertIn('"success"', prompt)
        self.assertNotIn("SESSDATA", prompt)
        self.assertNotIn("bili_jct", prompt)

    def test_pipeline_status_shows_doubao_started_and_success(self):
        self._row(1)
        exp = automation.auto_export(self.db, self.cfg, base=self.data)
        batch = exp["batch"]
        # 刚分片、豆包还没启动
        st = automation.pipeline_status(self.db, self.cfg, base=self.data)
        by_key = {s["key"]: s for s in st["steps"]}
        self.assertEqual(by_key["export"]["state"], "done")
        self.assertEqual(by_key["doubao"]["state"], "wait")
        self.assertIn("尚未检测到豆包启动", by_key["doubao"]["text"])
        self.assertFalse(st["doubao"]["success"])

        # 豆包写了 running 标记 → 已启动
        marker = review.review_dir(self.data) / automation.DOUBAO_STATUS_FILE
        marker.write_text(json.dumps({
            "state": "running", "batch": batch,
            "started": "2026-12-16 04:00:00"}, ensure_ascii=False),
            encoding="utf-8")
        st = automation.pipeline_status(self.db, self.cfg, base=self.data)
        doubao = {s["key"]: s for s in st["steps"]}["doubao"]
        self.assertEqual(doubao["state"], "running")
        self.assertIn("已启动", doubao["text"])
        self.assertEqual(st["doubao"]["state"], "running")

        # 写出回稿 + success 标记 → 成功回稿，等待回采
        out_path = Path(exp["path"]).with_name(f"in_{batch}_out.jsonl")
        out_path.write_text("", encoding="utf-8")
        marker.write_text(json.dumps({
            "state": "success", "batch": batch, "rows": 1,
            "started": "2026-12-16 04:00:00",
            "finished": "2026-12-16 04:01:00"}, ensure_ascii=False),
            encoding="utf-8")
        st = automation.pipeline_status(self.db, self.cfg, base=self.data)
        by_key = {s["key"]: s for s in st["steps"]}
        self.assertEqual(by_key["doubao"]["state"], "done")
        self.assertTrue(st["doubao"]["success"])
        self.assertEqual(by_key["collect"]["state"], "wait")
        self.assertIn("等待回采", by_key["collect"]["text"])

        # 豆包写失败标记（还没产出回稿）→ 失败可见
        out_path.unlink()
        marker.write_text(json.dumps({
            "state": "failed", "batch": batch, "error": "模型超时",
            "finished": "2026-12-16 04:02:00"}, ensure_ascii=False),
            encoding="utf-8")
        st = automation.pipeline_status(self.db, self.cfg, base=self.data)
        doubao = {s["key"]: s for s in st["steps"]}["doubao"]
        self.assertEqual(doubao["state"], "fail")
        self.assertIn("模型超时", doubao["text"])

    def test_other_ai_tool_setting_uses_generic_status_and_labels(self):
        self._row(1)
        self.cfg.set("auto.ai_tool", "chatgpt")
        self.assertTrue(automation.auto_settings(self.cfg)["ai_tool"] == "chatgpt")
        self.assertEqual(automation.ai_tool_name(self.cfg), "ChatGPT")
        self.assertEqual(automation.ai_status_file(self.cfg),
                         automation.AI_STATUS_FILE)

        prompt = automation.doubao_prompt(cfg=self.cfg)
        self.assertIn(automation.AI_STATUS_FILE, prompt)
        self.assertNotIn(automation.DOUBAO_STATUS_FILE, prompt)
        self.assertIn("--auto-collect", prompt)

        exp = automation.auto_export(self.db, self.cfg, base=self.data)
        st = automation.pipeline_status(self.db, self.cfg, base=self.data)
        by_key = {s["key"]: s for s in st["steps"]}
        self.assertEqual(by_key["doubao"]["title"], "ChatGPT复核")
        self.assertIn("尚未检测到ChatGPT启动", by_key["doubao"]["text"])
        self.assertEqual(st["ai_tool"], "ChatGPT")

        marker = review.review_dir(self.data) / automation.AI_STATUS_FILE
        marker.write_text(json.dumps({
            "state": "running", "batch": exp["batch"],
            "started": "2026-12-16 04:00:00"}, ensure_ascii=False),
            encoding="utf-8")
        st = automation.pipeline_status(self.db, self.cfg, base=self.data)
        doubao = {s["key"]: s for s in st["steps"]}["doubao"]
        self.assertEqual(doubao["state"], "running")

        # 自定义工具名同时用于标题、提示词状态文件和断点显示
        self.cfg.set("auto.ai_tool", "custom")
        self.cfg.set("auto.ai_tool_name", "Kimi 小助手")
        self.assertEqual(automation.ai_tool_name(self.cfg), "Kimi 小助手")
        self.assertIn("Kimi 小助手", automation.auto_settings(self.cfg)["ai_tool_name"])
        st = automation.pipeline_status(self.db, self.cfg, base=self.data)
        self.assertEqual(
            {s["key"]: s for s in st["steps"]}["doubao"]["title"],
            "Kimi 小助手复核")

    def test_prompt_modes_full_and_compact_switchable(self):
        self.cfg.set("auto.prompt_mode", "full")
        self.assertEqual(automation.auto_settings(self.cfg)["prompt_mode"], "full")
        full = automation.doubao_prompt(cfg=self.cfg)
        self.cfg.set("auto.prompt_mode", "compact")
        self.assertEqual(automation.prompt_mode(self.cfg), "compact")
        self.assertEqual(automation.auto_settings(self.cfg)["prompt_mode"], "compact")
        compact = automation.doubao_prompt(cfg=self.cfg)
        self.assertLess(len(compact), len(full))
        self.assertIn("最高优先级规则", full)
        self.assertNotIn("最高优先级规则", compact)
        for text in (full, compact):
            self.assertIn("--auto-status", text)
            self.assertIn("--auto-collect", text)
            self.assertIn("vc", text)
            self.assertIn("vu", text)
            self.assertIn(str(review.review_dir()), text)
            self.assertIn("active_batch", text)
            self.assertIn("out_path", text)
            self.assertIn("export", text)
            self.assertIn("下一片", text)
        self.assertEqual(automation.prompt_mode(self.cfg), "compact")

    def test_cli_auto_status_and_prompt(self):
        from bcg import store as storemod
        with mock.patch.object(cli, "DB", return_value=self.db), \
                mock.patch.object(storemod, "Config", lambda *a, **k: self.cfg):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main(["run.py", "--auto-status"])
            self.assertEqual(code, 0)
            data = json.loads(buf.getvalue())
            self.assertTrue(data["ok"])
            self.assertIn("collect_command", data)
            self.assertEqual(data["settings"]["batch_size"], 20)

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main(["run.py", "--auto-prompt"])
            self.assertEqual(code, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["title"], automation.DOUBAO_TITLE)
            self.assertEqual(data["tool"], "豆包")
            self.assertEqual(data["status_file"], automation.DOUBAO_STATUS_FILE)
            self.assertEqual(data["prompt_mode"], "full")
            self.assertIn("full", data["prompts"])
            self.assertIn("compact", data["prompts"])
            self.assertLess(len(data["prompts"]["compact"]), len(data["prompts"]["full"]))
            self.assertIn("--auto-collect", data["collect_command"])
            self.assertIn("_out.jsonl", data["prompt"])


if __name__ == "__main__":
    unittest.main()