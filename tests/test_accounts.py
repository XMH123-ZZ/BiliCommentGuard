"""多账号：账号库读写、切号、删除、老配置迁移。"""

import unittest
from pathlib import Path

from bcg import accounts
from bcg.store import Config


def _cfg(tmpdir: str) -> Config:
    return Config(Path(tmpdir) / "config.json")


class AccountsTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.tmp = tempfile.mkdtemp()
        self.cfg = _cfg(self.tmp)
        self.cfg.set("accounts", [])
        self.cfg.set("account.current", 0)

    def test_upsert_and_list(self) -> None:
        accounts.upsert(self.cfg, 111, "甲", sessdata="s1", bili_jct="j1")
        accounts.upsert(self.cfg, 222, "乙", sessdata="s2", bili_jct="j2")
        self.assertEqual([a["mid"] for a in accounts.list_accounts(self.cfg)], [111, 222])
        # 同一个 mid 再写一次是更新，不是新增
        accounts.upsert(self.cfg, 111, "甲改名", sessdata="s1b")
        items = accounts.list_accounts(self.cfg)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["uname"], "甲改名")
        self.assertEqual(items[0]["sessdata"], "s1b")
        self.assertEqual(items[0]["bili_jct"], "j1")   # 没传的字段不动

    def test_activate_writes_creds_back(self) -> None:
        accounts.upsert(self.cfg, 111, "甲", sessdata="s1", bili_jct="j1")
        accounts.upsert(self.cfg, 222, "乙", sessdata="s2", bili_jct="j2")
        accounts.activate(self.cfg, 222)
        self.cfg.set("account.mid", 222)
        self.assertEqual(accounts.current(self.cfg)["sessdata"], "s2")
        self.assertEqual(accounts.find(self.cfg, 111)["sessdata"], "s1")

    def test_remove_last_one_clears_creds(self) -> None:
        accounts.upsert(self.cfg, 111, "甲", sessdata="s1", bili_jct="j1")
        accounts.activate(self.cfg, 111)
        self.assertTrue(accounts.remove(self.cfg, 111))
        self.assertEqual(accounts.list_accounts(self.cfg), [])
        self.assertEqual(accounts.current(self.cfg), None)
        self.assertEqual(accounts.find(self.cfg, 111), None)

    def test_remove_switches_to_first_left(self) -> None:
        accounts.upsert(self.cfg, 111, "甲", sessdata="s1", bili_jct="j1")
        accounts.upsert(self.cfg, 222, "乙", sessdata="s2", bili_jct="j2")
        accounts.activate(self.cfg, 111)
        accounts.remove(self.cfg, 111)
        self.assertEqual(accounts.current(self.cfg)["mid"], 222)

    def test_migrate_old_single_account(self) -> None:
        cfg = _cfg(self.tmp)
        cfg.set("accounts", [])
        cfg.set("account.sessdata", "old")
        cfg.set("account.bili_jct", "oldjct")
        cfg.set("account.mid", 999)
        cfg.set("account.uname", "老号")
        self.assertTrue(accounts.migrate_from_single(cfg))
        items = accounts.list_accounts(cfg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["mid"], 999)
        self.assertEqual(items[0]["sessdata"], "old")
        self.assertEqual(int(cfg.get("account.current", 0)), 999)
        # 已经有账号库了就不再迁移
        self.assertFalse(accounts.migrate_from_single(cfg))

    def test_touch_verify(self) -> None:
        accounts.upsert(self.cfg, 111, "甲", sessdata="s1", bili_jct="j1")
        accounts.touch_verify(self.cfg, 111, 1735689600)
        self.assertEqual(accounts.find(self.cfg, 111)["last_verify"], 1735689600)


if __name__ == "__main__":
    unittest.main()
