"""封面缩略图的纯函数与画图。

时长、发布时间是纯函数；缩略图用 Pillow 画，没装 Pillow 就跳过画图部分。
不联网：封面路径由临时文件造。
"""

import tempfile
import unittest
from pathlib import Path

from bcg import cover


class DurationTest(unittest.TestCase):
    def test_mm_ss(self):
        self.assertEqual(cover.parse_duration("40:46"), 2446)
        self.assertEqual(cover.duration_text("40:46"), "40:46")

    def test_hours(self):
        self.assertEqual(cover.parse_duration("1:02:03"), 3723)
        self.assertEqual(cover.duration_text("1:02:03"), "1:02:03")

    def test_long_minutes_roll_into_hours(self):
        # 平台接口给的是「分:秒」，67:47 就是 1 小时 7 分
        self.assertEqual(cover.duration_text("67:47"), "1:07:47")
        self.assertEqual(cover.duration_text("361:41"), "6:01:41")

    def test_seconds_and_bad_input(self):
        self.assertEqual(cover.duration_text(247), "04:07")
        self.assertEqual(cover.duration_text(""), "")
        self.assertEqual(cover.duration_text(None), "")
        self.assertEqual(cover.duration_text("abc"), "")
        self.assertEqual(cover.duration_text(True), "")
        self.assertEqual(cover.duration_text(-5), "")


class PubDateTest(unittest.TestCase):
    def test_stamp(self):
        self.assertRegex(cover.pub_date(1776000000), r"^\d{4}-\d{2}-\d{2}$")

    def test_empty(self):
        self.assertEqual(cover.pub_date(0), "")
        self.assertEqual(cover.pub_date(""), "")
        self.assertEqual(cover.pub_date(None), "")


@unittest.skipUnless(cover.HAS_PIL, "没装 Pillow，跳过画图")
class ThumbTest(unittest.TestCase):
    def _cover_file(self) -> Path:
        tmp = Path(tempfile.mkdtemp()) / "c.jpg"
        from PIL import Image
        Image.new("RGB", (1280, 720), (90, 100, 120)).save(tmp)
        return tmp

    def test_size_and_modes(self):
        path = self._cover_file()
        for checked in (True, False):
            image = cover.make_thumb(path, "1:12:44", checked)
            self.assertEqual(image.size, (cover.WIDTH, cover.HEIGHT))
            self.assertEqual(image.mode, "RGB")
            # 右下角有黑底角标：该处像素应明显比左上角暗
            self.assertLess(sum(image.getpixel((cover.WIDTH - 6, cover.HEIGHT - 6))),
                            sum(image.getpixel((10, cover.HEIGHT - 6))) + 60)

    def test_checked_mark_differs(self):
        path = self._cover_file()
        on = cover.make_thumb(path, "", True)
        off = cover.make_thumb(path, "", False)
        self.assertNotEqual(on.getpixel((10, 12)), off.getpixel((10, 12)))

    def test_missing_cover_still_draws_placeholder(self):
        image = cover.make_thumb(None, "40:46", False)
        self.assertEqual(image.size, (cover.WIDTH, cover.HEIGHT))

    def test_bad_file_falls_back(self):
        bad = Path(tempfile.mkdtemp()) / "x.jpg"
        bad.write_bytes(b"not an image")
        image = cover.make_thumb(bad, "", False)
        self.assertEqual(image.size, (cover.WIDTH, cover.HEIGHT))


if __name__ == "__main__":
    unittest.main()
