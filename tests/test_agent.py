"""自然语言操作层测试：计划解析、关键词兜底、安全阀、候选筛选。全离线。"""

import json
import unittest

from bcg import agent
from bcg.worker import Row


def row(rpid, content="评论", matched=False, skip="", pictures=None, emots=None, likes=0):
    return Row("BV1", 1, rpid, 9, "u", content, likes=likes, matched=matched,
               skip_reason=skip, pictures=pictures or [], emots=emots or {})


class ParseTest(unittest.TestCase):
    def test_valid_plan(self):
        raw = json.dumps({"say": "先找稿件再演练",
                          "steps": [{"tool": "find_videos", "args": {"keyword": "示例甲"},
                                     "why": "定位"}]})
        plan = agent.parse_plan(raw)
        self.assertEqual(plan["say"], "先找稿件再演练")
        self.assertEqual(plan["steps"][0]["tool"], "find_videos")
        self.assertEqual(plan["steps"][0]["args"]["keyword"], "示例甲")

    def test_fenced_json(self):
        raw = "```json\n" + json.dumps({"steps": [{"tool": "report", "args": {}}]}) + "\n```"
        self.assertEqual(agent.parse_plan(raw)["steps"][0]["tool"], "report")

    def test_unknown_tool_rejected(self):
        raw = json.dumps({"steps": [{"tool": "rm_rf", "args": {}}]})
        with self.assertRaises(agent.AgentError):
            agent.parse_plan(raw)

    def test_empty_steps_rejected(self):
        with self.assertRaises(agent.AgentError):
            agent.parse_plan(json.dumps({"steps": []}))

    def test_too_many_steps_rejected(self):
        raw = json.dumps({"steps": [{"tool": "report"}] * 7})
        with self.assertRaises(agent.AgentError):
            agent.parse_plan(raw)

    def test_no_json_rejected(self):
        with self.assertRaises(agent.AgentError):
            agent.parse_plan("我觉得应该先扫描")

    def test_unknown_args_dropped_and_types_coerced(self):
        raw = json.dumps({"steps": [{"tool": "scan",
                                     "args": {"pages": "2", "full": "true",
                                              "danger": "yes"}}]})
        args = agent.parse_plan(raw)["steps"][0]["args"]
        self.assertEqual(args["pages"], 2)
        self.assertTrue(args["full"])
        self.assertNotIn("danger", args)


class FallbackTest(unittest.TestCase):
    def test_delete_defaults_to_dry_run(self):
        plan = agent.fallback_plan("把广告评论删了")
        delete = [s for s in plan["steps"] if s["tool"] == "delete"][0]
        self.assertTrue(delete["args"]["dry_run"])
        self.assertEqual(plan["source"], "fallback")

    def test_explicit_real_delete(self):
        plan = agent.fallback_plan("清掉广告评论，真删")
        delete = [s for s in plan["steps"] if s["tool"] == "delete"][0]
        self.assertFalse(delete["args"]["dry_run"])

    def test_keyword_from_quotes(self):
        plan = agent.fallback_plan("扫一下「示例甲」的稿件")
        find = [s for s in plan["steps"] if s["tool"] == "find_videos"][0]
        self.assertEqual(find["args"]["keyword"], "示例甲")

    def test_keyword_from_bvid(self):
        self.assertEqual(agent.extract_keyword("看看 BV1xxxxxxxxx 的评论"), "BV1xxxxxxxxx")

    def test_export(self):
        plan = agent.fallback_plan("把结果导出成 csv")
        self.assertIn("export", [s["tool"] for s in plan["steps"]])

    def test_vague_instruction_falls_back_to_report(self):
        plan = agent.fallback_plan("你好")
        self.assertEqual(plan["steps"][0]["tool"], "report")

    def test_scan_keyword(self):
        plan = agent.fallback_plan("扫描一下看看")
        self.assertIn("scan", [s["tool"] for s in plan["steps"]])


class SafetyTest(unittest.TestCase):
    def _plan(self, dry):
        return {"say": "x", "steps": [{"tool": "delete", "args": {"dry_run": dry}}]}

    def test_real_delete_downgraded_without_checkbox(self):
        plan, warns = agent.apply_safety(self._plan(False), "真删掉", allow_real_delete=False, remaining_quota=100)
        self.assertTrue(plan["steps"][0]["args"]["dry_run"])
        self.assertTrue(warns)

    def test_real_delete_downgraded_without_words(self):
        plan, _ = agent.apply_safety(self._plan(False), "清理一下", allow_real_delete=True, remaining_quota=100)
        self.assertTrue(plan["steps"][0]["args"]["dry_run"])

    def test_real_delete_allowed_when_both(self):
        plan, warns = agent.apply_safety(self._plan(False), "直接删掉", allow_real_delete=True, remaining_quota=100)
        self.assertFalse(plan["steps"][0]["args"]["dry_run"])
        self.assertFalse(warns)

    def test_limit_capped_by_quota(self):
        plan, _ = agent.apply_safety(self._plan(True), "删", allow_real_delete=False, remaining_quota=7)
        self.assertEqual(plan["steps"][0]["args"]["limit"], 7)

    def test_non_delete_steps_untouched(self):
        plan = {"steps": [{"tool": "scan", "args": {"pages": 1}}]}
        out, _ = agent.apply_safety(plan, "扫描", allow_real_delete=False, remaining_quota=10)
        self.assertEqual(out["steps"][0]["args"], {"pages": 1})


class PlanTextTest(unittest.TestCase):
    def test_contains_steps_and_warnings(self):
        plan = {"say": "演练删", "source": "ai",
                "steps": [{"tool": "delete", "args": {"dry_run": True, "_why": "先演练"}}],
                "warnings": ["已降级"]}
        text = agent.plan_text(plan)
        self.assertIn("演练删", text)
        self.assertIn("delete", text)
        self.assertIn("AI 解析", text)
        self.assertIn("已降级", text)


class PickRowsTest(unittest.TestCase):
    def setUp(self):
        self.rows = [
            row(1, "加微信", matched=True),
            row(2, "普通评论"),
            row(3, "白名单老粉", skip="用户 UID 白名单"),
            row(4, "带图", pictures=["a.jpg"]),
        ]

    def test_only_hits(self):
        picked = agent.pick_rows(self.rows, {"only_hits": True})
        self.assertEqual([r.rpid for r in picked], [1])

    def test_keyword(self):
        picked = agent.pick_rows(self.rows, {"keyword": "微信"})
        self.assertEqual([r.rpid for r in picked], [1])

    def test_has_media(self):
        picked = agent.pick_rows(self.rows, {"has_media": True})
        self.assertEqual([r.rpid for r in picked], [4])

    def test_no_filter_keeps_all_valid(self):
        self.assertEqual(len(agent.pick_rows(self.rows, {})), 4)


class MakePlanTest(unittest.TestCase):
    def test_ai_success_marks_source(self):
        def client(_messages):
            return json.dumps({"say": "扫", "steps": [{"tool": "scan", "args": {"pages": 1}}]})
        plan = agent.make_plan("扫一下", {}, client)
        self.assertEqual(plan["source"], "ai")

    def test_ai_garbage_falls_back(self):
        plan = agent.make_plan("扫一下", {}, lambda _m: "我不会")
        self.assertEqual(plan["source"], "fallback")
        self.assertIn("AI 不可用", plan.get("note", ""))

    def test_no_client_uses_fallback(self):
        self.assertEqual(agent.make_plan("导出 csv", {}, None)["source"], "fallback")


if __name__ == "__main__":
    unittest.main(verbosity=2)
