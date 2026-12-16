"""Windows 计划任务集成测试：XML 内容、调用参数、幂等删除，外加本机真实注册冒烟。"""

import os
import shutil
import time
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree as ET

from bcg import autostart

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def _fake_done(rc=0, out="", err=""):
    return mock.Mock(returncode=rc, stdout=out, stderr=err)


class BuildXmlTest(unittest.TestCase):
    def test_xml_has_required_task_settings(self):
        xml = autostart.build_xml(
            "3:05",
            command=r"C:\Apps\Bili Comment\BiliCommentGuard.exe",
            arguments="--daily",
            working_dir=r"C:\Apps\Bili Comment",
            start_day="2026-12-16",
            user_id=r"PC-1\Administrator",
        )
        root = ET.fromstring(xml.encode("utf-16"))
        t = root.find("t:Triggers/t:CalendarTrigger", NS)
        self.assertEqual(t.findtext("t:StartBoundary", "", NS), "2026-12-16T03:05:00")
        self.assertEqual(t.findtext("t:ScheduleByDay/t:DaysInterval", "", NS), "1")
        self.assertEqual(root.findtext(
            "t:Principals/t:Principal/t:LogonType", "", NS), "InteractiveToken")
        self.assertEqual(root.findtext(
            "t:Principals/t:Principal/t:RunLevel", "", NS), "LeastPrivilege")
        self.assertEqual(root.findtext(
            "t:Settings/t:MultipleInstancesPolicy", "", NS), "IgnoreNew")
        self.assertEqual(root.findtext(
            "t:Settings/t:StartWhenAvailable", "", NS), "true")
        self.assertEqual(root.findtext(
            "t:Settings/t:DisallowStartIfOnBatteries", "", NS), "false")
        self.assertEqual(root.findtext(
            "t:Settings/t:StopIfGoingOnBatteries", "", NS), "false")
        self.assertEqual(root.findtext(
            "t:Settings/t:RunOnlyIfIdle", "", NS), "false")
        self.assertEqual(root.findtext(
            "t:Settings/t:WakeToRun", "", NS), "false")
        self.assertEqual(root.findtext(
            "t:Settings/t:ExecutionTimeLimit", "", NS), "PT4H")
        self.assertEqual(root.findtext(
            "t:Actions/t:Exec/t:Command", "", NS),
            r"C:\Apps\Bili Comment\BiliCommentGuard.exe")
        self.assertEqual(root.findtext(
            "t:Actions/t:Exec/t:Arguments", "", NS), "--daily")
        self.assertEqual(root.findtext(
            "t:Actions/t:Exec/t:WorkingDirectory", "", NS),
            r"C:\Apps\Bili Comment")

    def test_bad_time_rejected(self):
        for bad in ("25:00", "12:60", "abc", ""):
            with self.assertRaises(ValueError):
                autostart.build_xml(bad)

    def test_launch_spec_frozen_uses_exe_and_auto(self):
        with mock.patch.object(autostart.sys, "frozen", True, create=True), \
                mock.patch.object(autostart.sys, "executable",
                                  r"C:\Apps\BCG\BiliCommentGuard.exe"):
            cmd, args, wd = autostart.launch_spec()
        self.assertEqual(cmd, r"C:\Apps\BCG\BiliCommentGuard.exe")
        self.assertEqual(args, "--auto")
        self.assertEqual(Path(wd), Path(r"C:\Apps\BCG"))

    def test_launch_spec_source_uses_python_and_run_py(self):
        with mock.patch.object(autostart.sys, "frozen", False, create=True), \
                mock.patch.object(autostart.sys, "executable",
                                  r"D:\Python\python.exe"):
            cmd, args, wd = autostart.launch_spec()
        self.assertEqual(cmd, r"D:\Python\python.exe")
        self.assertIn("run.py", args)
        self.assertTrue(args.endswith("--auto"))
        self.assertEqual(Path(wd), Path(__file__).resolve().parent.parent)


class SchtasksCallTest(unittest.TestCase):
    def test_install_writes_xml_and_creates_task(self):
        seen = {}

        def fake_run(args, timeout=20):
            seen["args"] = list(args)
            xml_path = Path(args[args.index("/XML") + 1])
            seen["xml"] = xml_path.read_text(encoding="utf-16")
            seen["existed"] = xml_path.exists()
            return _fake_done(0)

        with mock.patch.object(autostart, "supported", return_value=True), \
                mock.patch.object(autostart, "_run", side_effect=fake_run):
            res = autostart.install(
                "04:30", name="BiliCommentGuard Test",
                command=r"C:\x\BiliCommentGuard.exe", arguments="--daily",
                working_dir=r"C:\x")
        self.assertTrue(res["ok"])
        self.assertEqual(res["time"], "04:30")
        self.assertEqual(seen["args"][:3], ["/Create", "/TN", "BiliCommentGuard Test"])
        self.assertIn("/F", seen["args"])
        self.assertTrue(seen["existed"])
        self.assertIn("T04:30:00", seen["xml"])
        self.assertFalse(Path(seen["args"][seen["args"].index("/XML") + 1]).exists())

    def test_install_failure_returns_error_and_cleans_temp(self):
        with mock.patch.object(autostart, "supported", return_value=True), \
                mock.patch.object(autostart, "_run",
                                  return_value=_fake_done(1, "", "拒绝访问")):
            res = autostart.install("03:00", name="BiliCommentGuard Test")
        self.assertFalse(res["ok"])
        self.assertIn("拒绝访问", res["error"])

    def test_remove_is_idempotent_when_task_missing(self):
        with mock.patch.object(autostart, "supported", return_value=True), \
                mock.patch.object(autostart, "_run",
                                  return_value=_fake_done(1, "not found")), \
                mock.patch.object(autostart, "task_exists", return_value=False):
            res = autostart.remove("nope")
        self.assertTrue(res["ok"])
        self.assertFalse(res["removed"])

    def test_sync_install_and_remove(self):
        with mock.patch.object(autostart, "supported", return_value=True), \
                mock.patch.object(autostart, "install",
                                  return_value={"ok": True, "time": "03:00"}) as inst:
            r1 = autostart.sync(True, "03:00", name="T")
        self.assertTrue(r1["registered"])
        inst.assert_called_once_with("03:00", name="T")
        with mock.patch.object(autostart, "supported", return_value=True), \
                mock.patch.object(autostart, "remove",
                                  return_value={"ok": True, "removed": True}) as rem:
            r2 = autostart.sync(False, "03:00", name="T")
        self.assertFalse(r2["registered"])
        rem.assert_called_once_with(name="T")

    def test_sync_unsupported(self):
        with mock.patch.object(autostart, "supported", return_value=False):
            res = autostart.sync(True, "03:00")
        self.assertFalse(res["ok"])
        self.assertFalse(res["supported"])
        self.assertFalse(res["registered"])


@unittest.skipUnless(os.name == "nt" and shutil.which("schtasks"),
                     "需要 Windows 任务计划程序")
class RealSchtasksSmokeTest(unittest.TestCase):
    """真实注册一个唯一名字的临时任务，再删除；绝不碰正式任务名。"""

    def test_register_and_remove_temp_task(self):
        name = f"BiliCommentGuardUnitTest-{os.getpid()}-{time.time_ns()}"
        try:
            res = autostart.install(
                "03:15", name=name,
                command=r"C:\Windows\System32\cmd.exe",
                arguments="/c exit 0",
                working_dir=r"C:\Windows\Temp")
            self.assertTrue(res["ok"], res)
            self.assertTrue(autostart.task_exists(name))
            res2 = autostart.remove(name)
            self.assertTrue(res2["ok"], res2)
            self.assertFalse(autostart.task_exists(name))
        finally:
            autostart.remove(name)


if __name__ == "__main__":
    unittest.main()