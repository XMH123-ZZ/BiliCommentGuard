# -*- coding: utf-8 -*-
"""规则引擎的行为锁定（2026-12-08）。

规则被反复「收窄 / 合并」过，很容易一不小心把真该删的放过去，或者把正常
评论误伤。这里只锁三类东西：

1. 单独内容（暗号单字 / 单数字串 / 单表情 / 单符号）该命中什么、不该命中什么
2. 归一化补刀还在（繁转简、删零宽），且命中不重复上报
3. 几条被实测误伤后收窄的规则（谐音暗号、辱骂、刷量、日结）
"""
import unittest

from bcg.rules import (Rule, RuleEngine, KIND_COMMENT, KIND_DANMAKU,
                       default_rules, normalize)


def engine(names=None, logic="any", kind=KIND_COMMENT):
    rules = default_rules()
    if names is not None:
        rules = [r for r in rules if r.name in names]
    return RuleEngine(rules, logic=logic, kind=kind)


class SingleContentTest(unittest.TestCase):
    """整条只有暗号字 / 数字 / 表情 / 标点的评论。"""

    def test_secret_single_chars_hit(self):
        eng = engine(["暗号单字"])
        for text in ["有", "私", "要", "無", "絲", "祐", "侑", "dd",
                     "有有有", "[doge]有"]:
            self.assertTrue(eng.match(text).matched, text)

    def test_secret_chars_inside_normal_words_pass(self):
        eng = engine(["暗号单字"])
        for text in ["有道理", "所有人", "私有化", "全是", "有兴趣"]:
            self.assertFalse(eng.match(text).matched, text)

    def test_digit_string_only(self):
        eng = engine(["单数字串"])
        for text in ["123", "6666"]:
            self.assertTrue(eng.match(text).matched, text)
        # 弹幕时间戳 / 小数不该当暗号
        for text in ["16:45", "3.43"]:
            self.assertFalse(eng.match(text).matched, text)

    def test_single_emoji(self):
        eng = engine(["单表情", "单平台表情"])
        self.assertTrue(eng.match("🐶").matched)
        self.assertTrue(eng.match("[doge]").matched)
        self.assertTrue(eng.match("[大笑]").matched)
        self.assertFalse(eng.match("[doge]嘿嘿").matched)

    def test_single_symbol(self):
        eng = engine(["单符号"])
        for text in ["！！！", "···", "。。。", "?!"]:
            self.assertTrue(eng.match(text).matched, text)


class NormalizeCompensationTest(unittest.TestCase):
    """第二遍补刀：只认原文没命中的，靠归一化再兜一次。"""

    def test_traditional_chinese_gets_compensated(self):
        eng = engine(["导流关键词"])
        self.assertNotEqual(normalize("看我主頁"), "看我主頁")
        self.assertTrue(eng.match("看我主頁").matched)

    def test_zero_width_filler_gets_compensated(self):
        eng = engine(["联系方式"])
        self.assertTrue(eng.match("加微\u200b信 abc123").matched)

    def test_hits_are_deduplicated(self):
        eng = engine(["联系方式"])
        hits = eng.match("加微信 abc123 微信 abc456").hits
        self.assertEqual(len(hits), len(set(hits)))


class NarrowedRuleTest(unittest.TestCase):
    """实测误伤后收窄的几条。"""

    def test_homophone_keeps_only_lingqu(self):
        eng = engine(["谐音暗号"])
        self.assertFalse(eng.match("领取").matched)
        self.assertTrue(eng.match("令取").matched)

    def test_abuse_needs_qualifier(self):
        eng = engine(["辱骂攻击"])
        self.assertFalse(eng.match("工业废物处理").matched)
        self.assertTrue(eng.match("你就是个废物").matched)
        self.assertTrue(eng.match("傻逼").matched)

    def test_service_guard(self):
        eng = engine(["刷量服务"])
        self.assertFalse(eng.match("涨粉好难啊").matched)
        self.assertFalse(eng.match("今天涨粉了").matched)
        self.assertTrue(eng.match("刷播放量价格便宜").matched)

    def test_daily_settle_deny(self):
        eng = engine(["赌博诈骗"])
        self.assertFalse(eng.match("今天日结工资到账").matched)
        self.assertTrue(eng.match("日结兼职一天300").matched)

    def test_resource_drain(self):
        eng = engine(["资源引流"])
        self.assertTrue(eng.match("全集私我").matched)
        self.assertFalse(eng.match("这部剧全集好看").matched)

    def test_price_code(self):
        eng = engine(["问价暗号"])
        self.assertTrue(eng.match("多少米").matched)
        self.assertTrue(eng.match("几米一个").matched)
        self.assertFalse(eng.match("米").matched)


class KindSwitchTest(unittest.TestCase):
    """同一套规则，评论和弹幕的开关可以不一样。"""

    def test_single_letter_off_for_danmaku(self):
        self.assertTrue(engine(["单字母暗示"]).match("s").matched)
        self.assertFalse(
            engine(["单字母暗示"], kind=KIND_DANMAKU).match("s").matched)

    def test_plain_sentence_passes_everywhere(self):
        for text in ["最新 s 啊", "有很多", "有十几个",
                     "主页 1 🐶快交个朋友🐶"]:
            self.assertFalse(engine().match(text).matched, text)


class RuleModelTest(unittest.TestCase):
    """Rule 的序列化 / 整条判定。"""

    def test_dict_round_trip_keeps_new_fields(self):
        rule = Rule(name="测试", pattern="x", is_regex=True,
                    guard="g", deny="d")
        same = Rule.from_dict(rule.to_dict())
        self.assertEqual((same.name, same.pattern, same.guard, same.deny),
                         ("测试", "x", "g", "d"))

    def test_old_tier_key_is_ignored(self):
        """老配置里的 tier（硬/软）现在直接忽略，规则不分软硬。"""
        rule = Rule.from_dict({"name": "老规则", "pattern": "x", "tier": "review"})
        self.assertEqual("老规则", rule.name)
        self.assertNotIn("tier", rule.to_dict())

    def test_whole_text_detection(self):
        whole = Rule(name="a", pattern=r"\A有\Z", is_regex=True)
        loose = Rule(name="b", pattern="有")
        self.assertTrue(whole.is_whole_text())
        self.assertFalse(loose.is_whole_text())


class DiversionHomepageVariantsTest(unittest.TestCase):
    """「看我主页」及其变体（加主页 / ➕主页）都得判不正常。"""

    def test_homepage_variants_hit(self):
        eng = engine(["导流关键词"])
        for text in ["看我主页", "回复 @拉噜噜嗎 :➕主页", "回复 @原神-启动- :➕主页",
                     "回复 @乐途凑哦哦哦 :加主页q", "加个主页", "加我主页", "＋主页"]:
            self.assertTrue(eng.match(text).matched, text)

    def test_plain_homepage_chatter_passes(self):
        eng = engine(["导流关键词"])
        for text in ["这个主页排版好看", "主页更新了", "主页 1 🐶快交个朋友🐶"]:
            self.assertFalse(eng.match(text).matched, text)

    def test_old_pattern_upgrades_to_new(self):
        from bcg import rules
        self.assertEqual(
            rules.upgrade_pattern("导流关键词", rules.LEGACY_DIVERSION_PATTERN),
            rules.DIVERSION_PATTERN)
        self.assertIsNone(rules.upgrade_pattern("导流关键词", "我自己改过的正则"))

    def test_suspect_marks_homepage_variants(self):
        from bcg import suspect
        for text in ["➕主页", "加主页q", "看我主页"]:
            self.assertTrue(suspect.is_suspect(text), text)
            self.assertIn("站外引流", suspect.scan(text), text)


if __name__ == "__main__":
    unittest.main()
