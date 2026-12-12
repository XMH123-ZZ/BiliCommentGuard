# -*- coding: utf-8 -*-
"""防「用了但没定义」的名字（datapage 重建时把 import 丢了，导出直接 NameError）。

两层保险：
1. 静态扫全部模块，任何作用域里引用了没定义/没导入的全局名都算失败；
2. 真跑一遍数据页的导出 / 回收 / 采纳链路，确保不是「能导入但一用就炸」。
"""
import builtins
import os
import symtable
import tempfile
import unittest
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "bcg"
EXTRA_OK = {"__file__", "__name__", "__doc__", "__package__", "__spec__",
            "__loader__", "__builtins__", "__class__", "self", "cls"}


def _undefined(path: Path) -> list[tuple[str, int, str]]:
    src = path.read_text(encoding="utf-8-sig")
    st = symtable.symtable(src, str(path), "exec")
    defined = set()
    for name in st.get_identifiers():
        s = st.lookup(name)
        if s.is_assigned() or s.is_imported() or s.is_namespace():
            defined.add(name)
    found = []

    def walk(t):
        for name in t.get_identifiers():
            sym = t.lookup(name)
            if not sym.is_global() or sym.is_assigned():
                continue
            if name in defined or name in EXTRA_OK or hasattr(builtins, name):
                continue
            found.append((t.get_name(), t.get_lineno(), name))
        for child in t.get_children():
            walk(child)

    walk(st)
    return sorted(set(found), key=lambda x: x[1])


class TestNoUndefinedNames(unittest.TestCase):
    def test_every_module_resolves_its_names(self):
        bad = {}
        for p in sorted(PKG.glob("*.py")):
            found = _undefined(p)
            if found:
                bad[p.name] = found
        self.assertEqual({}, bad, "有模块引用了没定义的名字")

    def test_datapage_has_review_and_threading(self):
        import bcg.datapage as dp
        self.assertTrue(hasattr(dp, "rev"), "数据页的导出/回收/AI 都靠 rev")
        self.assertTrue(hasattr(dp, "threading"), "AI 复核要起后台线程")


class TestReviewPipelineRuns(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self._tmp.name
        from bcg import db as dbmod
        self.db = dbmod.DB(Path(self._tmp.name) / "t.db")
        self.base = Path(self._tmp.name) / "review"

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        os.environ.pop("BCG_HOME", None)
        self._tmp.cleanup()

    def _seed(self):
        self.db.upsert_rows([{
            "key": "BV1TEST:1", "kind": "comment", "bvid": "BV1TEST", "oid": 1,
            "rpid": 1, "uid": 9, "uname": "u", "content": "测试内容",
            "ctime": 1_700_000_000, "hits": "", "verdict": "",
        }])

    def test_export_collect_apply(self):
        import json
        from bcg import review as rev
        self._seed()
        r = rev.export(self.db, scope="rest", base=self.base)
        self.assertEqual(r["rows"], 1)

        # 造一份 AI 改完的 _out 文件（key 必须用导出文件里那个真 key）
        src = Path(r["path"])
        first = json.loads(src.read_text(encoding="utf-8").splitlines()[0])
        out = src.with_name(src.stem + "_out.jsonl")
        out.write_text(json.dumps({"key": first["key"], "vc": "违规",
                                   "vu": "正常", "why": "测试"},
                                  ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertTrue(rev.find_out_files(self.base), "回收要能看见 _out 文件")

        c = rev.collect(self.db, base=self.base)
        self.assertEqual(c["rows"], 1)
        st = rev.apply(self.db, c)
        self.assertIn("applied", st)


if __name__ == "__main__":
    unittest.main()
