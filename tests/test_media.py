"""评论媒体层测试：表情切分、缓存命名、下载、接口字段解析。全离线。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bcg import api, media


class SegmentTest(unittest.TestCase):
    EMOTS = {"[doge]": "//i0.hdslb.com/bfs/emote/doge.png"}

    def test_plain_text(self):
        segs = media.segments("就这", {})
        self.assertEqual(segs, [{"kind": "text", "value": "就这"}])

    def test_emote_split(self):
        segs = media.segments("有[doge]哈哈", self.EMOTS)
        self.assertEqual([s["kind"] for s in segs], ["text", "emote", "text"])
        self.assertEqual(segs[1]["value"], "[doge]")
        self.assertTrue(segs[1]["url"].startswith("https://"))

    def test_unknown_code_kept_as_text(self):
        segs = media.segments("有个[不存在的表情]", self.EMOTS)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["value"], "有个[不存在的表情]")

    def test_multiple_same_emote(self):
        segs = media.segments("[doge][doge]", self.EMOTS)
        self.assertEqual(sum(1 for s in segs if s["kind"] == "emote"), 2)

    def test_empty_text(self):
        self.assertEqual(media.segments("", self.EMOTS), [{"kind": "text", "value": ""}])

    def test_emote_names_dedupe_keeps_order(self):
        emots = {"[doge]": "u1", "[吃瓜]": "u2"}
        names = media.emote_names("[吃瓜][doge][吃瓜]", emots)
        self.assertEqual(names, ["[吃瓜]", "[doge]"])

    def test_normalize_url(self):
        self.assertEqual(media.normalize_url("//i0.hdslb.com/a.png"),
                         "https://i0.hdslb.com/a.png")
        self.assertEqual(media.normalize_url("https://x/a.png"), "https://x/a.png")
        self.assertEqual(media.normalize_url(""), "")


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["BCG_HOME"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("BCG_HOME", None)
        self.tmp.cleanup()

    def test_cache_path_stable_and_png(self):
        a = media.cache_path("https://i0.hdslb.com/x/1.png")
        b = media.cache_path("https://i0.hdslb.com/x/1.png")
        self.assertEqual(a, b)
        self.assertEqual(a.suffix, ".png")
        self.assertIn("emotes", str(a))

    def test_cache_path_webp_falls_back_to_png_name(self):
        p = media.cache_path("https://i0.hdslb.com/x/a.webp")
        self.assertEqual(p.suffix, ".png")

    def test_fetch_emote_writes_file(self):
        resp = mock.Mock()
        resp.content = b"\x89PNG\r\n\x1a\nfake"
        resp.raise_for_status.return_value = None
        with mock.patch("bcg.media.requests.get", return_value=resp):
            path = media.fetch_emote("//i0.hdslb.com/bfs/emote/x.png")
        self.assertIsNotNone(path)
        self.assertTrue(Path(path).exists())
        self.assertGreater(Path(path).stat().st_size, 0)

    def test_fetch_emote_uses_cache(self):
        resp = mock.Mock()
        resp.content = b"\x89PNG\r\n\x1a\nfake"
        resp.raise_for_status.return_value = None
        with mock.patch("bcg.media.requests.get", return_value=resp) as get:
            media.fetch_emote("https://i0.hdslb.com/a.png")
            media.fetch_emote("https://i0.hdslb.com/a.png")
        self.assertEqual(get.call_count, 1)

    def test_fetch_emote_network_error_returns_none(self):
        with mock.patch("bcg.media.requests.get", side_effect=RuntimeError("boom")):
            self.assertIsNone(media.fetch_emote("https://i0.hdslb.com/b.png"))

    def test_prefetch_skips_failures(self):
        def fake(url, timeout=8.0):
            if "bad" in url:
                return None
            p = media.cache_path(url)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")
            return p
        with mock.patch("bcg.media.fetch_emote", side_effect=fake):
            got = media.prefetch(["https://a/good.png", "https://a/bad.png"])
        self.assertEqual(list(got), ["https://a/good.png"])


class ParseCommentMediaTest(unittest.TestCase):
    def test_emote_and_pictures_parsed(self):
        raw = {
            "rpid": 1, "mid": 9, "ctime": 1, "like": 0,
            "member": {"uname": "u", "level_info": {"current_level": 3}},
            "content": {
                "message": "有[doge]图",
                "emote": {"[doge]": {"url": "//i0.hdslb.com/doge.png"}},
                "pictures": [{"img_src": "//i0.hdslb.com/p1.jpg"},
                             {"img_src": "//i0.hdslb.com/p2.jpg"}],
            },
        }
        com = api._parse_comment(raw, oid=55)
        self.assertEqual(com.emots["[doge]"], "//i0.hdslb.com/doge.png")
        self.assertEqual(len(com.pictures), 2)

    def test_missing_media_fields_default_empty(self):
        raw = {"rpid": 2, "mid": 9, "member": {"uname": "u"},
               "content": {"message": "普通"}}
        com = api._parse_comment(raw, oid=55)
        self.assertEqual(com.emots, {})
        self.assertEqual(com.pictures, [])

    def test_emote_given_as_plain_string(self):
        raw = {"rpid": 3, "mid": 9, "member": {"uname": "u"},
               "content": {"message": "x", "emote": {"[x]": "//a/x.png"}}}
        self.assertEqual(api._parse_comment(raw, oid=1).emots["[x]"], "//a/x.png")


if __name__ == "__main__":
    unittest.main(verbosity=2)

class PictureTest(unittest.TestCase):
    """评论配图：缓存命名 + 缩略图（不联网）。"""

    def test_picture_path_stable_and_suffixed(self):
        a = media.picture_path("https://i0.hdslb.com/bfs/x.jpg")
        b = media.picture_path("//i0.hdslb.com/bfs/x.jpg")
        self.assertEqual(a, b)
        self.assertEqual(a.suffix, ".img")

    @unittest.skipUnless(media.HAS_PIL, "没装 Pillow")
    def test_preview_image_fits_box_and_keeps_ratio(self):
        from PIL import Image
        tmp = Path(tempfile.mkdtemp()) / "p.jpg"
        Image.new("RGB", (1200, 600), (10, 20, 30)).save(tmp)
        small = media.preview_image(tmp, 150, 96)
        self.assertIsNotNone(small)
        self.assertLessEqual(small.width, 150)
        self.assertLessEqual(small.height, 96)
        self.assertAlmostEqual(small.width / small.height, 2.0, places=1)

    @unittest.skipUnless(media.HAS_PIL, "没装 Pillow")
    def test_preview_image_bad_file(self):
        tmp = Path(tempfile.mkdtemp()) / "bad.jpg"
        tmp.write_bytes(b"nope")
        self.assertIsNone(media.preview_image(tmp))

    def test_preview_image_missing_path(self):
        self.assertIsNone(media.preview_image(None))
        self.assertIsNone(media.preview_image(""))

    @unittest.skipUnless(media.HAS_PIL, "没装 Pillow")
    def test_preview_size(self):
        from PIL import Image
        tmp = Path(tempfile.mkdtemp()) / "p.png"
        Image.new("RGB", (64, 48)).save(tmp)
        self.assertEqual(media.preview_size(tmp), (64, 48))

    def test_fetch_picture_empty_url(self):
        self.assertIsNone(media.fetch_picture(""))
