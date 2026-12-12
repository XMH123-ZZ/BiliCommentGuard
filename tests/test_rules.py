"""规则引擎单测（不联网）。"""

import unittest

from bcg.rules import Rule, RuleEngine, RuleError, WhiteList, default_rules


class TestRuleEngine(unittest.TestCase):
    def test_keyword_any(self):
        engine = RuleEngine([Rule("微信", "微信"), Rule("qq", "QQ号")])
        result = engine.match("加我微信聊")
        self.assertTrue(result.matched)
        self.assertEqual(result.hits, ["微信"])

    def test_keyword_case_insensitive(self):
        engine = RuleEngine([Rule("qq", "qq")])
        self.assertTrue(engine.match("加QQ").matched)

    def test_case_sensitive_off_by_default(self):
        self.assertFalse(RuleEngine([Rule("q", "Q")], case_sensitive=True).match("q").matched)

    def test_all_logic(self):
        engine = RuleEngine(
            [Rule("a", "微信"), Rule("b", "私聊")],
            logic="all",
        )
        self.assertFalse(engine.match("加我微信").matched)
        self.assertTrue(engine.match("加我微信私聊你").matched)

    def test_regex(self):
        engine = RuleEngine([Rule("phone", r"1[3-9]\d{9}", is_regex=True)])
        self.assertTrue(engine.match("电话13900001111").matched)
        self.assertFalse(engine.match("电话12345678").matched)

    def test_illegal_regex(self):
        with self.assertRaises(RuleError):
            RuleEngine([Rule("bad", "[", is_regex=True)])

    def test_disabled_rule_ignored(self):
        engine = RuleEngine([Rule("a", "微信", enabled=False)])
        self.assertEqual(len(engine), 0)
        self.assertFalse(engine.match("微信").matched)

    def test_empty_text(self):
        engine = RuleEngine([Rule("a", "微信")])
        self.assertFalse(engine.match("").matched)

    def test_default_rules_compile(self):
        """内置规则必须全都能编译，不允许带病出厂。"""
        for rule in default_rules():
            if rule.is_regex:
                import re
                re.compile(rule.pattern)  # 抛错即失败
        engine = RuleEngine(default_rules())
        self.assertGreater(len(engine), 0)


class TestSingleCharRule(unittest.TestCase):
    """暗号单字：整条只有「有」这类暗号字，夹表情也算（有🥰😍、有[星星眼]）。"""

    def setUp(self):
        self.engine = RuleEngine(default_rules(), dedupe_hits=False)

    def _hit(self, text):
        return "暗号单字" in self.engine.match(text).hits

    def test_hit_with_emote(self):
        for text in ["有", "有有有", "dd", "dddd", "有无", "有.", "有！",
                     "有❤", "有❤️", "有🥰", "有😍", "有🥰😍", "有😍🥰",
                     "有😂😂", "有[星星眼]", "有[微笑]", "有[doge]",
                     "❤❤❤", "❤🥰", "😍❤", " 有 ", "有 💛",
                     "求", "求求", "求求求", "求🥺", "私", "要"]:
            self.assertTrue(self._hit(text), text)

    def test_no_hit_for_normal_sentences(self):
        for text in ["有点好笑😍", "有道理", "有的", "所有都有", "都有", "啥都有",
                     "好", "哈哈哈", "这个可以有", "有内味了", "😂😂", "😍",
                     "[微笑]", "所有都有🥰", "资源都有", "两个字的正常话",
                     "求和", "追求", "求个链接", "要求退款"]:
            self.assertFalse(self._hit(text), text)


class TestSingleLetterRule(unittest.TestCase):
    """单字母暗示：整条只有一个字母或其重复，如 v / +v / dd / vx。"""

    def setUp(self):
        self.engine = RuleEngine(default_rules(), dedupe_hits=False)

    def _hit(self, text):
        # vx / wx / qq 归「联系方式」，dd 归「暗号单字」，这里只验"能命中"
        return bool({"单字母暗示", "暗号单字", "联系方式"} & set(self.engine.match(text).hits))

    def test_hit(self):
        for text in ["v", "V", "v.", "+v", "＋v", "v🥰", "v[星星眼]", "vx", "wx",
                     "qq", "dd", "ddd", "dddd", "lx", "q", "j", "s", "d", "l",
                     "w", " v ", "v v"]:
            self.assertTrue(self._hit(text), text)

    def test_no_hit(self):
        for text in ["V我50", "打v区", "v区", "q区", "cpdd", "ok", "a", "b",
                     "k", "va", "av", "w2", "好", "vvv我", "dd我", "扣1"]:
            self.assertFalse(self.engine.match(text).matched, text)


class TestAllHaveRule(unittest.TestCase):
    """都有暗号：整条只有「所有都有 / 全都有 / 啥都有 / 都有」，暗示资源齐全。"""

    def setUp(self):
        self.engine = RuleEngine(default_rules(), dedupe_hits=False)

    def _hit(self, text):
        return "都有暗号" in self.engine.match(text).hits

    def test_hit(self):
        for text in ["所有都有", "所有都🈶", "所有都有🥰", "所有都有的",
                     "全都有", "全部都有", "啥都有", "什么都有", "嘛都有",
                     "每样都有", "各样都有", "都有", "都🈶", "都有。",
                     "要的都有", "你要的都有", "想要的都有", "需要的都有",
                     "我都有", "这都有", "我这全都有", "俺都有", "我们都有",
                     "你这都有", "都有啥", "都有什么呢", "都有吗", "都有呀",
                     "都有啥呀", "我全都有", "这全都有"]:
            self.assertTrue(self._hit(text), text)

    def test_no_hit(self):
        for text in ["经历的所有都有意义", "不是所有都有问题", "所有都有意义",
                     "都有啥玩意儿", "这都有卖的", "我有一台", "有点好笑",
                     "都有哪些", "都有什么区别", "我都有点想笑"]:
            self.assertFalse(self._hit(text), text)


class TestLeakSamples(unittest.TestCase):
    """实机漏判样本（1207 截图）：求 / 灵石 / 个签 / 加🐦 / 吃瓜网。"""

    def setUp(self):
        self.engine = RuleEngine(default_rules())

    def test_should_hit(self):
        cases = {
            "求": "暗号单字", "求求": "暗号单字", "求求求": "暗号单字",
            "很好看bbo加个🐦wiki就能看！": "联系方式",
            "加个🕊": "联系方式",
            "有 看我个签": "导流关键词",
            "我吃瓜网搜昔药才有🐶": "导流关键词",
            "25灵石就OK": "问价暗号",
            "回复 @等等uuuu :最近没多少灵石了": "问价暗号",
        }
        for text, owner in cases.items():
            got = self.engine.match(text).hits
            self.assertEqual(got, [owner], text)

    def test_should_not_hit(self):
        # 「1」「111」这类纯数字串已按需求纳入「暗号单字」（1~4 位），
        # 不再是反例，见 tests/test_rule_fixes.py。
        for text in ["什么名字🐶关键词吗", "视频好看🐶", "最新🐶",
                     "新的嘛", "定制不错", "没直播了", "回复 @REIKZNE :在哪啊",
                     "我看看去🐶", "加个鸟啊", "灵石不错", "这个灵石"]:
            self.assertFalse(self.engine.match(text).matched, text)


class TestWordlistBorrowed(unittest.TestCase):
    """从公开词库/平台规则借来的形态：号码、邮箱、网盘、问价缩写。"""

    def setUp(self):
        self.engine = RuleEngine(default_rules())

    def test_contact_shapes(self):
        cases = {
            "13800001111": "联系方式",
            "加我 123456789": "联系方式",
            "abc_2026@qq.com": "联系方式",
            "某信同号": "联系方式",
        }
        for text, owner in cases.items():
            self.assertEqual(self.engine.match(text).hits, [owner], text)

    def test_traffic_shapes(self):
        cases = {"看置顶": "导流关键词", "移步主页": "导流关键词",
                 "网盘见": "导流关键词", "夸克": "导流关键词",
                 "多少米": "问价暗号", "多少Q": "问价暗号", "马内": "问价暗号"}
        for text, owner in cases.items():
            self.assertEqual(self.engine.match(text).hits, [owner], text)

    def test_no_false_positive(self):
        # 纯数字串 1~4 位（如「111」）已纳入「暗号单字」，5 位以上不算。
        for text in ["100000播放", "2026年12月7日", "这集 25 分钟"]:
            self.assertFalse(self.engine.match(text).matched, text)


class TestKeywordFile(unittest.TestCase):
    """data/keywords.txt：一行一个词，编译成「自定义词库」规则。"""

    def test_load_and_match(self):
        import tempfile
        from pathlib import Path
        from bcg.rules import load_keyword_rules

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "keywords.txt"
            p.write_text("# 注释\n资源自取\n上车\n\n  # 又是注释\n私我发你\n",
                         encoding="utf-8")
            extra = load_keyword_rules(p)
        self.assertEqual(len(extra), 1)
        self.assertEqual(extra[0].name, "自定义词库")
        eng = RuleEngine(extra)
        self.assertTrue(eng.match("完整版资源自取🚀").matched)
        self.assertTrue(eng.match("私我发你").matched)
        self.assertFalse(eng.match("今天天气不错").matched)

    def test_missing_file(self):
        from bcg.rules import load_keyword_rules
        self.assertEqual(load_keyword_rules("D:/不存在的目录/keywords.txt"), [])

    def test_chunking(self):
        import tempfile
        from pathlib import Path
        from bcg.rules import load_keyword_rules, MAX_PATTERN_LEN

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "keywords.txt"
            p.write_text("\n".join(f"词条{i:03d}号" for i in range(200)), encoding="utf-8")
            rules = load_keyword_rules(p)
        self.assertGreater(len(rules), 1)
        for r in rules:
            self.assertLessEqual(len(r.pattern), MAX_PATTERN_LEN)
        RuleEngine(rules)  # 必须能编译


class TestNoConflict(unittest.TestCase):
    """规则不互相打架：同一条评论只报一条规则，且归属固定。"""

    def setUp(self):
        self.engine = RuleEngine(default_rules())  # 默认 dedupe_hits=True

    def test_one_hit_only(self):
        for text in ["+v", "vx", "wx", "qq", "dd", "dddd", "v", "lx", "全都有",
                     "所有都有", "都🈶", "所有都🈶", "🈶", "有", "有🥰😍",
                     "[doge]", "🐶", "懂的都懂", "看主页", "加我微信"]:
            hits = self.engine.match(text).hits
            self.assertLessEqual(len(hits), 1, f"{text} -> {hits}")

    def test_owner_is_stable(self):
        # 裸平台名（qq/推特/telegram）不再算「联系方式」，要带导流上下文，
        # 见 tests/test_rule_fixes.py；整条只有 qq 仍由「单字母暗示」兜住。
        cases = {"+v": "联系方式", "vx": "联系方式", "wx": "联系方式",
                 "qq": "单字母暗示", "dd": "暗号单字", "v": "单字母暗示",
                 "lx": "单字母暗示", "🈶": "资源引流", "有": "暗号单字",
                 "所有都有": "都有暗号"}
        for text, owner in cases.items():
            self.assertEqual(self.engine.match(text).hits, [owner], text)


class TestWhiteList(unittest.TestCase):
    def test_uid(self):
        wl = WhiteList(uids=[123])
        self.assertEqual(wl.blocked(123, "某人", 999), "用户 UID 白名单")
        self.assertEqual(wl.blocked(456, "某人", 999), "")

    def test_name_case_insensitive(self):
        wl = WhiteList(names=["SomeFan"])
        self.assertEqual(wl.blocked(1, "somefan", 9), "用户名白名单")

    def test_rpid(self):
        wl = WhiteList(rpids=[555])
        self.assertEqual(wl.blocked(1, "a", 555), "评论白名单")

    def test_invalid_uid_ignored(self):
        wl = WhiteList(uids=["abc", "12"])
        self.assertEqual(wl.uids, {12})


if __name__ == "__main__":
    unittest.main(verbosity=2)
