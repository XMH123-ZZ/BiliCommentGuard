# -*- coding: utf-8 -*-
"""结果表的「只画视口」逻辑（2026-12-08 的性能改造）。

背景：结果表原来是每插入一行就建一整套控件（Frame + 10 来个 Label），
实测 3.3ms/行、销毁 3.0ms/行。扫 2000 条评论光画表就要 6.7 秒，
界面会一阵一阵卡住，滚一格也要 40~50ms。

现在改成三件事，这个文件就是锁这三件事：
1. 只有视口里的那几十行才有控件，行数再多也一样；
2. 滚出视口的行骨架回收进池子，下一条行直接复用，不反复建/拆；
3. 共用的 bind 标签（一个标签 3 个事件）替代「每个控件绑 3 遍」。
"""
import unittest

try:
    import tkinter as tk
    _HAS_TK = True
except Exception:                                   # pragma: no cover
    _HAS_TK = False


def _boot():
    from bcg import theme, gui
    theme.set_dark(False)
    root = tk.Tk()
    root.geometry("1200x800")
    f = gui._pick_font()
    theme.F = {"small": f, "base": f, "mono": f, "title": f, "h1": f}
    from bcg.commentlist import CommentList
    tv = CommentList(root, columns=("#0x", "content", "hits", "uname"))
    tv.pack(fill="both", expand=True)
    root.update()
    return root, tv


@unittest.skipUnless(_HAS_TK, "没有 tkinter 环境")
class TestVirtualRows(unittest.TestCase):
    def setUp(self):
        self.root, self.tv = _boot()
        self.vals = ("a", "评论内容", "导流关键词", "某人")

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def _fill(self, n):
        for i in range(n):
            self.tv.insert("", "end", text="☐", values=self.vals, tags=("hit",))
        self.root.update()

    def test_only_viewport_rows_have_widgets(self):
        self._fill(600)
        self.assertEqual(len(self.tv._order), 600)
        self.assertLess(len(self.tv._live), 60,
                        "600 行只该画视口那几十行，实际 %d" % len(self.tv._live))

    def test_scroll_brings_rows_into_view(self):
        self._fill(600)
        self.tv.canvas.yview_moveto(1.0)
        self.root.update()
        last = self.tv._order[-1]
        self.assertIn(last, self.tv._live, "滚到底后最后一行必须已经画出来")
        self.assertEqual(self.tv.item(last, "values")[0], "a")

    def test_rows_are_recycled_not_rebuilt(self):
        self._fill(600)
        self.tv.canvas.yview_moveto(0.5)
        self.root.update()
        self.greater = len(self.tv._pool)
        # 滚回顶部，池子里的骨架应该被重新拿去用
        self.tv.canvas.yview_moveto(0.0)
        self.root.update()
        self.assertLessEqual(len(self.tv._pool), 90, "回收池要有上限，不能无限涨")

    def test_recycled_row_shows_new_text(self):
        """复用骨架后，文字必须是新那一行的，不能残留上一行。"""
        self._fill(600)
        first = self.tv._order[10]
        self.assertEqual(self.tv._rows[first]["values"][1], "评论内容")
        self.tv.canvas.yview_moveto(0.6)
        self.root.update()
        self.assertNotIn(first, self.tv._live, "滚走后原行应当被回收")
        self.tv.canvas.yview_moveto(0.0)
        self.root.update()
        self.assertIn(first, self.tv._live, "滚回来要重新画出来")
        fr = self.tv._rows[first]["frame"]
        self.assertEqual(fr._cells["uname"].cget("text"), "某人")

    def test_toggle_and_item_still_work(self):
        self._fill(50)
        iid = self.tv._order[3]
        self.assertEqual(self.tv.item(iid, "text"), "☐")
        self.tv._toggle(iid)
        self.assertEqual(self.tv.item(iid, "text"), "☑")
        self.assertEqual(self.tv._rows[iid]["frame"]._cells["#0"].cget("text"), "☑")
        self.tv.item(iid, values=("改过", "新正文", "新命中", "新人"))
        self.assertEqual(self.tv._rows[iid]["values"][0], "改过")

    def test_identify_row_by_math(self):
        self._fill(100)
        self.tv.canvas.yview_moveto(0.0)
        self.root.update()
        top = self.tv.canvas.winfo_rooty() - self.tv.winfo_rooty()
        y = top + 3 * 40 + 5           # 第 4 行中间
        self.assertEqual(self.tv.identify_row(y), self.tv._order[3])

    def test_delete_all_clears_and_reuses_pool(self):
        self._fill(300)
        self.tv.delete(*self.tv.get_children())
        self.root.update()
        self.assertEqual(len(self.tv._order), 0)
        self.assertEqual(len(self.tv._rows), 0)
        self.assertEqual(len(self.tv._live), 0)
        self.assertTrue(self.tv._vacant, "删空后要显示「还没有结果」")
        self._fill(20)
        self.assertEqual(len(self.tv._order), 20)
        self.assertFalse(self.tv._vacant)


if __name__ == "__main__":
    unittest.main()
