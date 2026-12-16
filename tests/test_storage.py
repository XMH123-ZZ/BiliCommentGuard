import os
import tempfile
import unittest
from pathlib import Path

from bcg import cover, db as dbmod, housekeeping, media, storage, store
from bcg.store import AuditLog


class StorageMoveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["BCG_HOME"] = self.tmp.name
        os.environ["BCG_NO_LAST_HOME"] = "1"
        store.reset_home_cache()
        dbmod.reset_shared()

    def tearDown(self):
        dbmod.reset_shared()
        os.environ.pop("BCG_HOME", None)
        os.environ.pop("BCG_NO_LAST_HOME", None)
        store.reset_home_cache()

    def test_default_locations_are_data_dir(self):
        data = store.app_dir()
        self.assertEqual(store.cache_dir(), data)
        self.assertEqual(store.db_dir(), data)
        self.assertFalse((data / store.CACHE_DIR_FILE).exists())
        self.assertFalse((data / store.DB_DIR_FILE).exists())

    def test_move_cache_moves_files_and_updates_all_users(self):
        data = store.app_dir()
        (data / "covers").mkdir(parents=True)
        (data / "covers" / "a.jpg").write_bytes(b"cover")
        (data / "emotes").mkdir(parents=True)
        (data / "emotes" / "b.png").write_bytes(b"emote")
        (data / "pictures").mkdir(parents=True)
        (data / "pictures" / "c.img").write_bytes(b"pic")
        (data / "audit_202612.csv").write_text("x\n", encoding="utf-8")
        dest = Path(self.tmp.name) / "moved_cache"

        res = storage.move_cache(dest)
        self.assertFalse(res["same"])
        self.assertEqual(res["files"], 4)
        self.assertTrue((dest / "covers" / "a.jpg").exists())
        self.assertTrue((dest / "emotes" / "b.png").exists())
        self.assertTrue((dest / "pictures" / "c.img").exists())
        self.assertTrue((dest / "audit_202612.csv").exists())
        self.assertFalse((data / "covers").exists())
        self.assertFalse((data / "audit_202612.csv").exists())
        self.assertTrue((data / store.CACHE_DIR_FILE).exists())

        self.assertEqual(store.cache_dir(), dest.resolve())
        self.assertEqual(cover.cache_dir(), dest / "covers")
        self.assertEqual(media.emote_dir(), dest / "emotes")
        self.assertEqual(media.picture_dir(), dest / "pictures")
        usage = housekeeping.cache_usage()
        self.assertEqual(usage["total_bytes"], len(b"cover") + len(b"emote") + len(b"pic"))
        self.assertEqual(housekeeping.audit_usage()["files"], 1)
        log = AuditLog()
        self.assertEqual(log.path.parent, dest.resolve())
        self.assertTrue(log.path.read_text(encoding="utf-8-sig").strip())

        # 再搬回数据目录：内容合并回去，指针文件删掉恢复默认
        back = storage.move_cache(data)
        self.assertFalse(back["same"])
        self.assertTrue((data / "covers" / "a.jpg").exists())
        self.assertTrue((data / "audit_202612.csv").exists())
        self.assertFalse((data / store.CACHE_DIR_FILE).exists())
        self.assertEqual(store.cache_dir(), data)

    def test_move_cache_rejects_subfolder(self):
        data = store.app_dir()
        with self.assertRaises(ValueError):
            storage.move_cache(data / "inside_cache")
        self.assertFalse((data / store.CACHE_DIR_FILE).exists())

    def test_move_database_and_switch_live_instance(self):
        db = dbmod.DB()
        db.conn.execute("CREATE TABLE IF NOT EXISTS t_probe(x TEXT)")
        db.conn.execute("INSERT INTO t_probe VALUES ('keep')")
        db.conn.commit()
        src = Path(db.path)
        dest = Path(self.tmp.name) / "moved_db"

        res = storage.move_database(db, dest)
        self.assertFalse(res["same"])
        self.assertEqual(Path(db.path), (dest / "bcg.db").resolve())
        self.assertTrue(Path(db.path).exists())
        self.assertFalse(src.exists())
        self.assertTrue(Path(res["backup"]).exists())
        self.assertEqual(db.conn.execute("SELECT x FROM t_probe").fetchone()[0], "keep")
        self.assertEqual(store.db_dir(), dest.resolve())
        self.assertTrue((store.app_dir() / store.DB_DIR_FILE).exists())
        # 新进程 / 新 DB 实例也认指针位置
        fresh = dbmod.DB()
        self.assertEqual(Path(fresh.path), (dest / "bcg.db").resolve())
        self.assertEqual(fresh.conn.execute("SELECT x FROM t_probe").fetchone()[0], "keep")
        fresh.close()

        # 目标已存在同名库时拒绝，并继续用原来的库
        again = Path(self.tmp.name) / "again"
        (again).mkdir()
        (again / "bcg.db").write_bytes(b"")
        with self.assertRaises(FileExistsError):
            storage.move_database(db, again)
        self.assertEqual(Path(db.path), (dest / "bcg.db").resolve())

        db.close()


if __name__ == "__main__":
    unittest.main()