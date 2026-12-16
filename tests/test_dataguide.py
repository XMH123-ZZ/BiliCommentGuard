# -*- coding: utf-8 -*-
"""数据目录「先看我」说明：自动生成、误删补回、清理不误删。"""
import os
import tempfile
import time
import unittest
from pathlib import Path

from bcg import dataguide, housekeeping


class DataGuideTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._old = os.environ.get("BCG_HOME")
        os.environ["BCG_HOME"] = str(self.tmp)
        self.data = self.tmp / "data"
        self.data.mkdir(parents=True)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("BCG_HOME", None)
        else:
            os.environ["BCG_HOME"] = self._old

    def test_ensure_guide_creates_readable_file(self):
        path = dataguide.ensure_guide()
        self.assertIsNotNone(path)
        self.assertEqual(path.name, dataguide.GUIDE_NAME)
        self.assertTrue(path.exists())
        text = path.read_text(encoding="utf-8-sig")
        for key in ("bcg.db", "config.json", "keywords.txt",
                    "review", "reports", "audit_", "covers", "bcg.db.bak-"):
            self.assertIn(key, text)
        self.assertIn("核心 · 勿删", text)
        self.assertFalse(list(self.data.glob("*.tmp")))

    def test_ensure_guide_recreates_after_delete(self):
        path = dataguide.ensure_guide()
        path.unlink()
        self.assertFalse(path.exists())
        again = dataguide.ensure_guide()
        self.assertEqual(again, path)
        self.assertTrue(path.exists())

    def test_core_status_reports_missing(self):
        status = dataguide.core_status()
        self.assertFalse(status["bcg.db"])
        (self.data / "bcg.db").write_bytes(b"db")
        self.assertTrue(dataguide.core_status()["bcg.db"])

    def test_cache_clean_does_not_delete_guide_or_core(self):
        guide = dataguide.ensure_guide()
        (self.data / "bcg.db").write_bytes(b"db")
        (self.data / "config.json").write_text("{}", encoding="utf-8")
        (self.data / "keywords.txt").write_text("词", encoding="utf-8")
        (self.data / "covers").mkdir()
        (self.data / "covers" / "a.bin").write_bytes(b"x" * 10)
        old = self.data / "audit_202001.csv"
        old.write_text("a,b\n", encoding="utf-8")
        stamp = time.time() - 400 * 86400
        os.utime(old, (stamp, stamp))
        housekeeping.clean_cache(keep_days=None)
        housekeeping.clean_audit(30)
        for path in (guide, self.data / "bcg.db", self.data / "config.json",
                     self.data / "keywords.txt"):
            self.assertTrue(path.exists(), path.name)
        self.assertFalse((self.data / "covers" / "a.bin").exists())
        self.assertFalse(old.exists())

    def test_guide_records_moved_database_location(self):
        other = self.tmp / "db_elsewhere"
        other.mkdir()
        (self.data / "db.path").write_text(str(other), encoding="utf-8")
        text = dataguide.guide_text(self.data)
        self.assertIn("数据库实际位置", text)
        self.assertIn(str(other), text)


if __name__ == "__main__":
    unittest.main(verbosity=2)