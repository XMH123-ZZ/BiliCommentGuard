"""缓存清理：占用统计、按天数删、审计清理。

全部在临时目录里做（用 BCG_HOME 指过去），不碰真实 data。
"""

import os
import tempfile
import time
import unittest
from pathlib import Path

from bcg import housekeeping


def _age(path: Path, days: float) -> None:
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))


class HousekeepingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._old = os.environ.get("BCG_HOME")
        os.environ["BCG_HOME"] = str(self.tmp)
        self.data = self.tmp / "data"
        (self.data / "covers").mkdir(parents=True)
        (self.data / "emotes").mkdir(parents=True)
        (self.data / "pictures").mkdir(parents=True)
        for name in ("covers", "emotes", "pictures"):
            (self.data / name / "a.bin").write_bytes(b"x" * 100)
            _age(self.data / name / "a.bin", 30)
            (self.data / name / "b.bin").write_bytes(b"y" * 50)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("BCG_HOME", None)
        else:
            os.environ["BCG_HOME"] = self._old

    def test_human_size(self):
        self.assertEqual(housekeeping.human_size(0), "0 B")
        self.assertEqual(housekeeping.human_size(512), "512 B")
        self.assertEqual(housekeeping.human_size(1024), "1.0 KB")
        self.assertIn("MB", housekeeping.human_size(5 * 1024 * 1024))

    def test_usage_counts_all_three_folders(self):
        usage = housekeeping.cache_usage()
        self.assertEqual(usage["covers"]["files"], 2)
        self.assertEqual(usage["total_bytes"], 3 * 150)

    def test_clean_cache_all(self):
        result = housekeeping.clean_cache(keep_days=None)
        self.assertEqual(result["files"], 6)
        self.assertEqual(result["bytes"], 450)
        self.assertEqual(housekeeping.cache_usage()["total_bytes"], 0)

    def test_clean_cache_keeps_fresh_files(self):
        result = housekeeping.clean_cache(keep_days=7)
        self.assertEqual(result["files"], 3)            # 只删 30 天没动的那批
        self.assertEqual(housekeeping.cache_usage()["covers"]["files"], 1)

    def test_audit_cleanup_by_days(self):
        old = self.data / "audit_202401.csv"
        old.write_text("a,b\n", encoding="utf-8")
        _age(old, 200)
        new = self.data / "audit_202612.csv"
        new.write_text("a,b\n", encoding="utf-8")
        self.assertEqual(housekeeping.audit_usage()["files"], 2)
        result = housekeeping.clean_audit(90)
        self.assertEqual(result["files"], 1)
        self.assertTrue(new.exists())
        self.assertFalse(old.exists())

    def test_audit_zero_days_means_do_nothing(self):
        (self.data / "audit_202401.csv").write_text("x", encoding="utf-8")
        self.assertEqual(housekeeping.clean_audit(0)["files"], 0)

    def test_clean_all_reports_text(self):
        result = housekeeping.clean_all(keep_days=None)
        self.assertEqual(result["files"], 6)
        self.assertIn("释放", result["text"])

    def test_clean_all_when_empty(self):
        housekeeping.clean_cache(keep_days=None)
        result = housekeeping.clean_all(keep_days=None)
        self.assertEqual(result["text"], "没有需要清理的垃圾")

    def test_missing_folder_is_zero(self):
        import shutil
        shutil.rmtree(self.data / "covers")
        self.assertEqual(housekeeping.dir_size(self.data / "covers"), 0)
        self.assertEqual(housekeeping.count_files(self.data / "covers"), 0)


if __name__ == "__main__":
    unittest.main()
