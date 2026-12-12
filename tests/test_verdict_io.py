# -*- coding: utf-8 -*-
"""导回判定：只认判定列，只改判定。"""
import tempfile
import unittest
from pathlib import Path

from bcg import verdict_io
from bcg.verdict_io import ABNORMAL, NORMAL, VerdictFileError, apply, normalize, read
from bcg.worker import Row

HEAD = ("账号,BV号,oid,rpid,UID,用户名,内容,命中规则,AI判定,AI理由,判定,动作,结果,"
        "楼层关系,ctime（本地时间）,ctime（原始）")
EN_HEAD = ("Account,BV,material id,rpid,UID,User,Content,Hits,AI verdict,AI reason,"
           "Verdict,Action,Result,Floor,Created,ts")


def row(rpid, bvid="BV1xx411c7mD", uname="张三", content="这是三十个字的评论内容用来兜底匹配",
        matched=True):
    return Row(bvid=bvid, oid=1, rpid=rpid, uid=2, uname=uname, content=content,
               matched=matched)


def dump(text, encoding="utf-8-sig"):
    p = Path(tempfile.mkdtemp()) / "改好的.csv"
    p.write_bytes(text.encode(encoding))
    return p


class NormalizeTest(unittest.TestCase):
    def test_two_values(self):
        for word in ("正常", "正常 ", "Clean", "否", "n", "0", "不删"):
            self.assertEqual(normalize(word), NORMAL, word)
        for word in ("不正常", "不正常。", "命中", "删", "是", "yes", "1", "违规"):
            self.assertEqual(normalize(word), ABNORMAL, word)

    def test_blank_and_junk_do_nothing(self):
        for word in ("", "   ", None, "??", "再看看"):
            self.assertEqual(normalize(word), "", repr(word))


class ReadTest(unittest.TestCase):
    def test_reads_own_export(self):
        text = "\n".join([HEAD,
                          f"demo_up,BV1xx411c7mD,1,1999999999999999999,2,张三,内容A,规则1,正常,,不正常,,,楼, 2026-12-10, 1765000000",
                          f"demo_up,BV1xx411c7mD,1,1888888888888888888,2,李四,内容B,规则1,正常,,正常,,,楼, 2026-12-10, 1765000001"])
        parsed = read(dump(text))
        self.assertEqual(parsed.rows_total, 2)
        self.assertEqual([e.verdict for e in parsed.entries], [ABNORMAL, NORMAL])
        self.assertEqual(parsed.entries[0].rpid, "1999999999999999999")

    def test_english_export(self):
        text = "\n".join([EN_HEAD,
                          "demo_up,BV1xx411c7mD,1,1999999999999999999,2,张三,内容A,规则1,Clean,,Flagged,,,楼,2026-12-10,1"])
        parsed = read(dump(text))
        self.assertEqual(parsed.entries[0].verdict, ABNORMAL)

    def test_blank_verdict_keeps_row(self):
        text = "\n".join([HEAD,
                          "a,BV1,1,1999999999999999999,2,张三,内容A,规则1,正常,,,,,楼,t,1"])
        parsed = read(dump(text))
        self.assertEqual(parsed.blank, 1)
        self.assertEqual(parsed.entries, [])

    def test_gbk_file(self):
        text = "\n".join([HEAD,
                          "a,BV1,1,1999999999999999999,2,张三,内容A,规则1,正常,,正常,,,楼,t,1"])
        parsed = read(dump(text, "gbk"))
        self.assertEqual(parsed.entries[0].verdict, NORMAL)

    def test_tab_separated(self):
        text = "\n".join([HEAD.replace(",", "\t"),
                          "a\tBV1\t1\t1999999999999999999\t2\t张三\t内容A\t规则1\t正常\t\t正常\t\t\t楼\tt\t1"])
        parsed = read(dump(text))
        self.assertEqual(len(parsed.entries), 1)

    def test_no_verdict_column(self):
        p = dump("账号,BV号,rpid\ndemo_up,BV1,1999999999999999999\n")
        with self.assertRaises(VerdictFileError) as ctx:
            read(p)
        self.assertEqual(str(ctx.exception), "no-verdict-column")

    def test_empty_file(self):
        with self.assertRaises(VerdictFileError) as ctx:
            read(dump("   \n"))
        self.assertEqual(str(ctx.exception), "empty")

    def test_excel_ruined_rpid_falls_back(self):
        text = "\n".join([HEAD,
                          "a,BV1xx411c7mD,1,1.99999999999999E+18,2,张三,这是三十个字的评论内容用来兜底匹配,规则1,正常,,不正常,,,楼,t,1"])
        parsed = read(dump(text))
        self.assertEqual(parsed.entries[0].rpid, "")
        self.assertIsNotNone(parsed.entries[0].fallback_key)

    def test_ruined_rpid_without_key_is_dropped(self):
        text = "\n".join([HEAD,
                          "a,,,,2,张三,,,,,不正常,,,楼,t,1"])
        parsed = read(dump(text))
        self.assertEqual(parsed.bad_rpid, 1)

    def test_conflicting_duplicate_rpid_skipped(self):
        text = "\n".join([HEAD,
                          "a,BV1,1,1999999999999999999,2,张三,内容A,规则1,正常,,不正常,,,楼,t,1",
                          "a,BV1,1,1999999999999999999,2,张三,内容A,规则1,正常,,正常,,,楼,t,1"])
        parsed = read(dump(text))
        self.assertEqual(parsed.conflicts, 1)
        self.assertEqual(len(parsed.entries), 1)


class ApplyTest(unittest.TestCase):
    def test_only_verdict_changes(self):
        r = row("1999999999999999999")
        before = (r.matched, list(r.hits), r.result, r.action)
        parsed = verdict_io.Parsed(entries=[verdict_io.Entry(verdict=NORMAL,
                                                             rpid="1999999999999999999")])
        stats = apply([r], parsed)
        self.assertEqual(stats.down, 1)
        self.assertEqual(r.verdict, NORMAL)
        self.assertFalse(r.abnormal)
        self.assertEqual((r.matched, list(r.hits), r.result, r.action), before)

    def test_raise_to_abnormal(self):
        r = row("1999999999999999999", matched=False)
        self.assertFalse(r.abnormal)
        stats = apply([r], verdict_io.Parsed(
            entries=[verdict_io.Entry(verdict=ABNORMAL, rpid="1999999999999999999")]))
        self.assertEqual(stats.up, 1)
        self.assertTrue(r.abnormal)

    def test_fallback_when_rpid_lost(self):
        r = row("1999999999999999999")
        parsed = verdict_io.Parsed(entries=[verdict_io.Entry(
            verdict=ABNORMAL, bvid=r.bvid.lower(), uname=r.uname,
            content=r.content[:30])])
        stats = apply([r], parsed)
        self.assertEqual(stats.by_fallback, 1)
        self.assertEqual(r.verdict, ABNORMAL)

    def test_unmatched_and_same(self):
        a, b = row("1111111111111111111"), row("2222222222222222222")
        parsed = verdict_io.Parsed(entries=[
            verdict_io.Entry(verdict=ABNORMAL, rpid="2222222222222222222"),
            verdict_io.Entry(verdict=NORMAL, rpid="3333333333333333333")])
        stats = apply([a, b], parsed)
        self.assertEqual(stats.same, 1)        # a 本来就正常
        self.assertEqual(stats.unmatched, 1)   # 3 不在表里，不新增行
        self.assertEqual(len([a, b]), 2)

    def test_rescan_drops_override(self):
        """重扫产生的 Row 没有 verdict_fix，覆盖自然失效。"""
        r = row("1999999999999999999")
        r.verdict_fix = ABNORMAL
        self.assertEqual(r.verdict, ABNORMAL)
        fresh = row("1999999999999999999", matched=False)
        self.assertEqual(fresh.verdict, NORMAL)

    def test_empty_table(self):
        stats = apply([], verdict_io.Parsed(entries=[verdict_io.Entry(verdict=NORMAL,
                                                                     rpid="1")]))
        self.assertEqual(stats.total, 0)
        self.assertEqual(stats.touched, 0)


class HeaderParityTest(unittest.TestCase):
    """英文导出必须是纯英文表头，导回也要认回来。"""

    def test_en_headers_have_no_chinese(self):
        from bcg import i18n
        from bcg.gui import CSV_AGENT_HEAD, CSV_RANK_HEAD, CSV_ROWS_HEAD
        old = i18n.current()
        try:
            i18n.set_language("en")
            for head in (CSV_ROWS_HEAD, CSV_AGENT_HEAD, CSV_RANK_HEAD):
                for name in head:
                    out = i18n.trc(name)
                    self.assertFalse(any("\u4e00" <= c <= "\u9fff" for c in out),
                                     f"{name} -> {out}")
        finally:
            i18n.set_language(old)

    def test_en_export_roundtrip(self):
        from bcg import i18n
        from bcg.gui import CSV_ROWS_HEAD
        old = i18n.current()
        try:
            i18n.set_language("en")
            head = [i18n.trc(h) for h in CSV_ROWS_HEAD]
        finally:
            i18n.set_language(old)
        cell = {"Account": "demo_up", "BV": "BV1xx411c7mD", "rpid": "1999999999999999999",
                "User": "张三", "评论内容": "内容A", "Comment text": "内容A", "Verdict": "Flagged"}
        line = ",".join(cell.get(h, "") for h in head)
        parsed = read(dump("\n".join([",".join(head), line])))
        self.assertEqual(parsed.entries[0].verdict, ABNORMAL)
        self.assertEqual(parsed.entries[0].rpid, "1999999999999999999")


class DanmakuVerdictTest(unittest.TestCase):
    """弹幕行 rpid 恒为 0，正文在「弹幕内容」列，导回只能靠兜底键。"""

    def test_danmaku_row_matches_by_danmaku_text(self):
        head = "账号,BV号,用户名,评论内容,弹幕内容,判定"
        line = 'demo_up,BV1xx411c7mD,弹幕君,,"这卡多少钱 私我",不正常'
        rows = [Row(bvid="BV1xx411c7mD", oid=1, rpid=0, uid=2, uname="弹幕君",
                    content="这卡多少钱 私我", kind="danmaku", dmid=88, cid=11)]
        parsed = read(dump("\n".join([head, line])))
        stats = apply(rows, parsed)
        self.assertEqual(stats.touched, 1)
        self.assertEqual(rows[0].verdict, ABNORMAL)


    def test_en_export_writes_english_verdict_values(self):
        """英文界面导出的判定列是 Clean / Flagged；导回来照样认。"""
        from bcg import i18n
        old = i18n.current()
        try:
            i18n.set_language("en")
            self.assertEqual(i18n.tr("正常"), "Clean")
            self.assertEqual(i18n.tr("不正常"), "Flagged")
            self.assertEqual(normalize(i18n.tr("不正常")), ABNORMAL)
            self.assertEqual(normalize(i18n.tr("正常")), NORMAL)
        finally:
            i18n.set_language(old)


if __name__ == "__main__":
    unittest.main()
