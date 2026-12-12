"""二维码编码器的结构测试（不依赖任何图像库）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bcg import qr  # noqa: E402

LOGIN_URL = (
    "https://account.bilibili.com/h5/account-h5/auth/scan-web?navhide=1"
    "&callback=close&qrcode_key=0123456789abcdef0123456789abcdef&from=main-fe-header"
)


class CapacityTest(unittest.TestCase):
    def test_known_capacities(self):
        # 规范里的经典数字，用来卡住容量表写错
        self.assertEqual(qr.capacity_bytes(1, "L"), 17)
        self.assertEqual(qr.capacity_bytes(1, "M"), 14)
        self.assertEqual(qr.capacity_bytes(1, "H"), 7)
        self.assertEqual(qr.capacity_bytes(10, "L"), 271)
        self.assertEqual(qr.capacity_bytes(10, "H"), 119)

    def test_pick_smallest_version(self):
        self.assertEqual(qr.pick_version(10, "M"), 1)
        self.assertEqual(qr.pick_version(15, "M"), 2)
        # 边界：刚好装满某版就选它，多 1 字节升一版
        for version in (1, 3, 6, 9):
            cap = qr.capacity_bytes(version, "M")
            self.assertEqual(qr.pick_version(cap, "M"), version)
            if version < qr.MAX_VERSION:
                self.assertEqual(qr.pick_version(cap + 1, "M"), version + 1)

    def test_too_long(self):
        with self.assertRaises(qr.QrError):
            qr.pick_version(500, "M")

    def test_bad_ecc(self):
        with self.assertRaises(qr.QrError):
            qr.encode("abc", ecc="Z")


class MatrixTest(unittest.TestCase):
    def test_size_follows_version(self):
        for version in (1, 2, 5, 7, 10):
            matrix = qr.encode("a" * 5, version=version, ecc="L")
            self.assertEqual(len(matrix), version * 4 + 17)
            self.assertTrue(all(len(row) == len(matrix) for row in matrix))

    def test_deterministic(self):
        self.assertEqual(qr.encode(LOGIN_URL), qr.encode(LOGIN_URL))

    def test_finder_patterns(self):
        matrix = qr.encode(LOGIN_URL)
        size = len(matrix)
        for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
            # 7x7 定位图形：外圈全黑、第二圈全白、中心 3x3 全黑
            for i in range(7):
                self.assertTrue(matrix[cy - 3 + i][cx - 3])
                self.assertTrue(matrix[cy - 3][cx - 3 + i])
            for i in range(1, 6):
                self.assertFalse(matrix[cy - 3 + 1][cx - 3 + i])
            for dy in range(-1, 2):
                for dx in range(-1, 2):
                    self.assertTrue(matrix[cy + dy][cx + dx])

    def test_dark_module(self):
        matrix = qr.encode(LOGIN_URL)
        size = len(matrix)
        self.assertTrue(matrix[size - 8][8])   # 固定黑点

    def test_timing_pattern(self):
        matrix = qr.encode(LOGIN_URL)
        for i in range(8, len(matrix) - 8):
            self.assertEqual(matrix[6][i], i % 2 == 0)

    def test_version_info_present_for_v7(self):
        matrix = qr.encode("b" * 20, version=7, ecc="L")
        size = len(matrix)
        # 版本信息块在右上角和左下角，两处必须一致
        for i in range(18):
            a, b = size - 11 + i % 3, i // 3
            self.assertEqual(matrix[b][a], matrix[a][b])

    def test_login_url_fits_comfortably(self):
        matrix = qr.encode(LOGIN_URL, ecc="M")
        self.assertLessEqual(len(matrix), 4 * 8 + 17)


class RenderTest(unittest.TestCase):
    def test_ascii_shape(self):
        matrix = qr.encode("hello", ecc="L")
        lines = qr.to_ascii(matrix, quiet=1).splitlines()
        self.assertEqual(len(lines), len(matrix) + 2)
        self.assertEqual(len(lines[1]), (len(matrix) + 2) * 2)

    def test_ansi_has_reset(self):
        out = qr.to_ansi(qr.encode("hello", ecc="L"), quiet=1)
        self.assertTrue(out.startswith("\033[47m"))
        self.assertTrue(out.rstrip().endswith("\033[0m"))


if __name__ == "__main__":
    unittest.main()
