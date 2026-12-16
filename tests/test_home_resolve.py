"""数据目录定位：环境变量 → 指针 → 便携 → 上次用过 → 默认用户目录。

这几条判断决定「库在哪」，写错了用户会以为数据丢了，所以逐条钉死。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from bcg import homepick, store


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.app = self.tmp / "app"
        self.app.mkdir()
        self._saved = {k: os.environ.get(k) for k in
                       ("BCG_HOME", store.APP_ROOT_ENV, store.NO_LAST_ENV,
                        "LOCALAPPDATA")}
        os.environ.pop("BCG_HOME", None)
        os.environ[store.APP_ROOT_ENV] = str(self.app)
        os.environ[store.NO_LAST_ENV] = "1"
        self._orig_last = store.read_last_home
        store.read_last_home = lambda: None       # 别读到这台机器真跑过的库
        store.reset_home_cache()

    def tearDown(self) -> None:
        store.read_last_home = self._orig_last
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        store.reset_home_cache()
        self._tmp.cleanup()

    # ---------- 小工具 ----------

    def make_db(self, data_dir: Path, rows: int = 1) -> Path:
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / store.DB_NAME
        # 必须显式关连接：with 只提交事务不关句柄，Windows 下会占着文件
        c = sqlite3.connect(db)
        try:
            c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT, v TEXT)")
            for i in range(rows):
                c.execute("INSERT INTO meta VALUES(?,?)", (f"k{i}", "v"))
            c.commit()
        finally:
            c.close()
        return db

    def write_pointer_file(self, text: str) -> None:
        (self.app / store.POINTER_NAME).write_text(text + "\n", encoding="utf-8")
        store.reset_home_cache()


class ResolutionTest(_Base):
    def test_env_wins_over_everything(self) -> None:
        env_home = self.tmp / "envhome"
        os.environ["BCG_HOME"] = str(env_home)
        self.make_db(self.app / store.DATA_DIR_NAME)
        self.write_pointer_file(str(self.tmp / "other"))
        store.reset_home_cache()
        home, data, src = store.resolve_home()
        self.assertEqual(src, "env")
        self.assertEqual(data, env_home / store.DATA_DIR_NAME)

    def test_pointer_beats_portable(self) -> None:
        self.make_db(self.app / store.DATA_DIR_NAME)          # 便携库存在
        pointed = self.tmp / "pointed"
        pointed.mkdir()
        self.write_pointer_file(str(pointed))
        home, data, src = store.resolve_home()
        self.assertEqual(src, "pointer")
        self.assertEqual(home, pointed)
        self.assertEqual(data, pointed / store.DATA_DIR_NAME)

    def test_pointer_relative_to_app_root(self) -> None:
        (self.app / "portable_data").mkdir()
        self.write_pointer_file(".\\portable_data")
        home, data, src = store.resolve_home()
        self.assertEqual(src, "pointer")
        self.assertEqual(home, self.app / "portable_data")

    def test_pointer_pointing_at_data_dir_is_normalized(self) -> None:
        data_dir = self.tmp / "d2" / store.DATA_DIR_NAME
        self.make_db(data_dir)
        self.write_pointer_file(str(data_dir))
        home, data, _src = store.resolve_home()
        self.assertEqual(home, self.tmp / "d2")
        self.assertEqual(data, data_dir)          # 不能拼成 data/data

    def test_stale_pointer_falls_back_to_portable(self) -> None:
        self.make_db(self.app / store.DATA_DIR_NAME)
        self.write_pointer_file(str(self.tmp / "gone"))       # 指到不存在的目录
        home, data, src = store.resolve_home()
        self.assertEqual(src, "portable")
        self.assertEqual(data, self.app / store.DATA_DIR_NAME)

    def test_nothing_available_uses_install_dir_as_default(self) -> None:
        home, data, src = store.resolve_home()
        self.assertEqual(src, "default")
        self.assertEqual(store.default_root(), self.app)
        self.assertEqual(home, self.app)
        self.assertEqual(data, self.app / store.DATA_DIR_NAME)

    def test_default_root_is_program_dir_not_localappdata(self) -> None:
        os.environ["LOCALAPPDATA"] = str(self.tmp / "fake_local")
        store.reset_home_cache()
        self.assertEqual(store.default_root(), self.app)
        self.assertNotIn("fake_local", str(store.default_root()))
        p = store._last_home_path()
        self.assertNotIn("fake_local", str(p))
        self.assertEqual(p, self.app.parent / store.LAST_HOME_NAME)

    def test_c_drive_paths_are_forbidden_when_guard_on(self) -> None:
        old = os.environ.pop(store.ALLOW_C_ENV, None)
        try:
            with self.assertRaises(ValueError):
                store.ensure_not_c("C:\\Temp\\Local\\x", "数据目录")
            with self.assertRaises(ValueError):
                store.write_pointer("C:\\Temp\\BiliCommentGuard")
            with self.assertRaises(ValueError):
                store.set_db_dir("C:\\Temp\\bcg_db")
            with self.assertRaises(ValueError):
                store.set_cache_dir("C:\\Temp\\bcg_cache")
        finally:
            if old is not None:
                os.environ[store.ALLOW_C_ENV] = old
            store.reset_home_cache()

    def test_app_dir_creates_and_caches(self) -> None:
        os.environ["BCG_HOME"] = str(self.tmp / "h")
        store.reset_home_cache()
        d = store.app_dir()
        self.assertTrue(d.is_dir())
        self.assertIs(store.app_dir(), d)        # 进程内复用同一个 Path

    def test_describe_home_lists_candidates(self) -> None:
        os.environ["BCG_HOME"] = str(self.tmp / "h")
        store.reset_home_cache()
        info = store.describe_home()
        self.assertEqual(info["source"], "env")
        self.assertTrue(info["candidates"])
        self.assertIn("data", info["candidates"][0])


class MigrateTest(_Base):
    def test_migrate_copies_rows_and_keeps_backup(self) -> None:
        src = self.tmp / "old" / store.DATA_DIR_NAME
        dst = self.tmp / "new" / store.DATA_DIR_NAME
        self.make_db(src, rows=3)
        (src / store.CONFIG_NAME).write_text('{"account": {"mid": 1}}',
                                             encoding="utf-8")

        info = store.migrate_data(src, dst)

        self.assertTrue((dst / store.DB_NAME).exists())
        c = sqlite3.connect(dst / store.DB_NAME)
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM meta").fetchone()[0], 3)
        finally:
            c.close()
        self.assertTrue(Path(info["backup"]).exists())        # 老库改名留底
        self.assertFalse((src / store.DB_NAME).exists())
        self.assertTrue((dst / store.CONFIG_NAME).exists())
        self.assertTrue(info["config_copied"])

    def test_migrate_does_not_overwrite_existing_config(self) -> None:
        src = self.tmp / "old" / store.DATA_DIR_NAME
        dst = self.tmp / "new" / store.DATA_DIR_NAME
        self.make_db(src)
        (src / store.CONFIG_NAME).write_text('{"from": "old"}', encoding="utf-8")
        dst.mkdir(parents=True)
        (dst / store.CONFIG_NAME).write_text('{"from": "new"}', encoding="utf-8")

        info = store.migrate_data(src, dst)
        self.assertFalse(info["config_copied"])
        self.assertIn("new", (dst / store.CONFIG_NAME).read_text(encoding="utf-8"))

    def test_migrate_missing_source_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            store.migrate_data(self.tmp / "none", self.tmp / "dst")


class ConflictTest(_Base):
    def _conflict_setup(self) -> Path:
        """指针指到一个空目录，程序目录里有便携库 —— 这就是搬了 exe 的典型现场。"""
        self.make_db(self.app / store.DATA_DIR_NAME, rows=2)
        empty = self.tmp / "empty"
        empty.mkdir()
        self.write_pointer_file(str(empty))
        return empty

    def test_conflict_detected_when_chosen_is_empty(self) -> None:
        self._conflict_setup()
        conflict = homepick.find_conflict()
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict["other"]["source"], "portable")
        self.assertGreater(conflict["other_bytes"], 0)

    def test_no_conflict_when_chosen_has_db(self) -> None:
        self.make_db(self.tmp / "h" / store.DATA_DIR_NAME)
        os.environ["BCG_HOME"] = str(self.tmp / "h")
        store.reset_home_cache()
        self.assertIsNone(homepick.find_conflict())

    def test_no_conflict_under_explicit_env(self) -> None:
        self.make_db(self.app / store.DATA_DIR_NAME)
        os.environ["BCG_HOME"] = str(self.tmp / "fresh")
        store.reset_home_cache()
        self.assertIsNone(homepick.find_conflict())

    def test_unattended_bootstrap_uses_existing_db(self) -> None:
        self._conflict_setup()
        info = homepick.bootstrap(interactive=False)
        self.assertEqual(info["action"], homepick.USE_EXISTING)
        home, data, _src = store.resolve_home()
        self.assertEqual(data, self.app / store.DATA_DIR_NAME)
        self.assertTrue((data / store.DB_NAME).exists())

    def test_bootstrap_without_conflict_does_nothing(self) -> None:
        os.environ["BCG_HOME"] = str(self.tmp / "h")
        store.reset_home_cache()
        info = homepick.bootstrap(interactive=False)
        self.assertEqual(info["action"], "none")

    def test_interactive_migrate_moves_db_to_new_place(self) -> None:
        self._conflict_setup()
        orig = homepick._ask
        homepick._ask = lambda _c: homepick.MIGRATE
        try:
            info = homepick.bootstrap(interactive=True)
        finally:
            homepick._ask = orig
        self.assertEqual(info["action"], homepick.MIGRATE)
        self.assertTrue((self.tmp / "empty" / store.DATA_DIR_NAME / store.DB_NAME).exists())
        self.assertTrue(info["backup"])            # 老库留了底

    def test_interactive_use_existing_keeps_old_db(self) -> None:
        self._conflict_setup()
        orig = homepick._ask
        homepick._ask = lambda _c: homepick.USE_EXISTING
        try:
            info = homepick.bootstrap(interactive=True)
        finally:
            homepick._ask = orig
        self.assertEqual(info["action"], homepick.USE_EXISTING)
        _home, data, _src = store.resolve_home()
        self.assertEqual(data, self.app / store.DATA_DIR_NAME)

    def test_dialog_builds_and_starts_at_cancel(self) -> None:
        """窗口能搭起来就行；没有图形环境就跳过，别把 CI 弄红。"""
        self._conflict_setup()
        conflict = homepick.find_conflict()
        built = homepick._build(conflict)
        if built is None:
            self.skipTest("当前环境没有图形界面")
        root, result = built
        try:
            self.assertEqual(result["value"], homepick.CANCEL)
            self.assertTrue(root.winfo_exists())
        finally:
            root.destroy()


class PointerFileTest(_Base):
    def test_write_and_clear_pointer(self) -> None:
        target = self.tmp / "target"
        p = store.write_pointer(target)
        self.assertTrue(p.exists())
        self.assertTrue(target.exists())              # 指过去之前把目录建好
        self.assertEqual(store.read_pointer(), target)
        self.assertTrue(store.clear_pointer())
        self.assertFalse(p.exists())
        self.assertIsNone(store.read_pointer())

    def test_pointer_ignores_comments_and_quotes(self) -> None:
        target = self.tmp / "quoted"
        target.mkdir()
        (self.app / store.POINTER_NAME).write_text(
            f'# 换设备就改这一行\n"{target}"\n', encoding="utf-8")
        self.assertEqual(store.read_pointer(), target)


if __name__ == "__main__":
    unittest.main()