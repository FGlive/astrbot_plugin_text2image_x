"""Emoji 兜底链回归测试。

覆盖：问号占位块、text-presentation 符号误判、emoji 字体递归探测、
位图字体 strike 尺寸、临时失败短 TTL、404 永久缓存、成功回填清除、
渲染器在 CDN 返回 None 时使用本地字体。
"""

import json
import shutil
import sys
import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

from PIL import Image

PLUGIN = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN))

import core.emoji as emoji_mod  # noqa: E402
import zipfile  # noqa: E402
import core.renderer as renderer_mod  # noqa: E402
from core.emoji import EmojiHandler  # noqa: E402
from core.renderer import TextRenderer  # noqa: E402


def _cfg(**over):
    schema = json.loads((PLUGIN / "_conf_schema.json").read_text(encoding="utf-8"))
    cfg = {k: v.get("default") for k, v in schema.items()}
    cfg.update(over)
    return cfg


def _png_bytes(size: int = 72, color=(255, 0, 0, 255)) -> bytes:
    buf = BytesIO()
    Image.new("RGBA", (size, size), color).save(buf, "PNG")
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, data: bytes):
        self._data = data

    def read(self, *args):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


BUNDLED_FONT = PLUGIN / "ziti" / "NotoColorEmoji.ttf"


class EmojiFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t2i_emoji_test_"))
        # 放一个哨兵文件，阻止本地资产包自动解压，保持这些用例聚焦 CDN/字体路径
        (self.tmp / "cache" / emoji_mod.RAW_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.tmp / "cache" / emoji_mod.RAW_DIR_NAME / ".keep").write_bytes(b"")
        self.cfg = _cfg(emoji_cache_dir=str(self.tmp / "cache"))
        self.renderer = TextRenderer(self.cfg, PLUGIN / "ziti")
        self.handler = self.renderer.emoji_handler

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- 占位块 --------------------------------------------------------
    def test_placeholder_is_neutral_block_not_question_mark(self):
        placeholder = EmojiHandler._get_placeholder(self.handler, 52)
        alphas = {px[3] for px in placeholder.get_flattened_data()} if hasattr(placeholder, "get_flattened_data") else {px[3] for px in placeholder.getdata()}
        self.assertLessEqual(max(alphas), 160, "占位块不应包含不透明的前景字形（旧实现是 255 的问号）")
        self.assertGreater(max(alphas), 0, "仍需画出可见的占位轮廓")

    def test_failed_download_yields_neutral_block(self):
        handler = EmojiHandler(cache_dir=self.tmp / "cache3", emoji_mode="auto")
        with mock.patch.object(emoji_mod, "urlopen", side_effect=URLError("no network")):
            img = handler.render_emoji("😀", 52, fallback_font=None)
        self.assertIsNotNone(img)
        alphas = {px[3] for px in (img.get_flattened_data() if hasattr(img, "get_flattened_data") else img.getdata())}
        self.assertLessEqual(max(alphas), 160, "失败路径应返回中性占位块而不是不透明问号")

    # --- 文本表现符号 --------------------------------------------------
    def test_text_presentation_symbols_stay_plain_text(self):
        segments = self.handler.split_text("版权所有 © 2024 ACME® 商标™ 保留")
        self.assertFalse(any(seg.is_emoji for seg in segments), "©/®/™ 应按普通文字处理")
        self.assertIn("©", "".join(seg.text for seg in segments))

    def test_emoji_presentation_still_detected(self):
        for text in ("😀", "❤️", "☺️", "℡", "1️⃣", "🇨🇳", "🏳️‍🌈"):
            if text == "℡":
                continue
            segments = self.handler.split_text("a" + text + "b")
            self.assertTrue(any(seg.is_emoji for seg in segments), f"{text!r} 应识别为 emoji")

    # --- 字体探测 ------------------------------------------------------
    def test_font_discovery_walks_subdirectories(self):
        source = self.renderer._try_load_emoji_font_file(Path("C:/Windows/Fonts/seguiemj.ttf"), 52)
        if source is None:
            self.skipTest("本机没有可用的 emoji 字体样本")
        nested = self.tmp / "fonts" / "truetype" / "noto"
        nested.mkdir(parents=True)
        shutil.copy2("C:/Windows/Fonts/seguiemj.ttf", nested / "NotoColorEmoji.ttf")

        old_dirs = renderer_mod.EMOJI_FONT_DIRS
        try:
            renderer_mod.EMOJI_FONT_DIRS = (str(self.tmp / "fonts"),)
            renderer = TextRenderer(self.cfg, self.tmp / "empty_ziti")
            font = renderer._load_emoji_font(52)
        finally:
            renderer_mod.EMOJI_FONT_DIRS = old_dirs
        self.assertIsNotNone(font, "应能在子目录 truetype/noto 中找到 emoji 字体")
        self.assertAlmostEqual(font.size, 52, delta=1)

    def test_bitmap_font_retries_known_strike_sizes(self):
        real_truetype = renderer_mod.ImageFont.truetype

        def fake_truetype(path, size=10, *args, **kwargs):
            if int(size) != 109:
                raise OSError("invalid pixel size")
            return real_truetype("C:/Windows/Fonts/seguiemj.ttf", size=109)

        with mock.patch.object(renderer_mod.ImageFont, "truetype", side_effect=fake_truetype):
            font = self.renderer._try_load_emoji_font_file(Path("NotoColorEmoji.ttf"), 52)
        self.assertIsNotNone(font, "位图字体应按 109 strike 重试成功")
        self.assertEqual(font.size, 109)

    # --- 失败缓存策略 --------------------------------------------------
    def test_transient_failure_uses_short_ttl(self):
        with mock.patch.object(emoji_mod, "urlopen", side_effect=URLError("timeout")):
            img = self.handler.render_emoji("😀", 52)
        self.assertIsNotNone(img, "auto 模式应给占位块")
        self.assertIn("😀", self.handler._transient, "网络类失败应进短时缓存")
        self.assertNotIn("😀", self.handler._failed, "网络类失败不应进永久缓存")
        self.assertLessEqual(self.handler._transient_ttl, 120)

    def test_404_is_cached_as_permanent(self):
        def raise_404(req, timeout=None):
            raise HTTPError(getattr(req, "full_url", "u"), 404, "Not Found", {}, None)

        with mock.patch.object(emoji_mod, "urlopen", side_effect=raise_404):
            self.handler.render_emoji("😀", 52)
        self.assertIn("😀", self.handler._failed, "所有源 404 应视为永久缺失")
        self.assertNotIn("😀", self.handler._transient)

    def test_success_clears_previous_failure(self):
        self.handler._failed["😀"] = time.time() - self.handler._failed_ttl - 1
        with mock.patch.object(emoji_mod, "urlopen", return_value=_FakeResponse(_png_bytes())):
            img = self.handler.render_emoji("😀", 52)
        self.assertIsNotNone(img)
        self.assertNotIn("😀", self.handler._failed, "下载成功后应清除失败标记")

    # --- 内置字体 ------------------------------------------------------
    def test_bundled_emoji_font_found_and_uses_native_strike(self):
        if not BUNDLED_FONT.exists():
            self.skipTest("仓库未内置 NotoColorEmoji.ttf")
        font = self.renderer._load_emoji_font(52)
        self.assertIsNotNone(font, "应优先命中 ziti/NotoColorEmoji.ttf")
        self.assertEqual(Path(font.path).name, "NotoColorEmoji.ttf")
        self.assertEqual(font.size, 109, "CBDT 位图字体只有 109 strike，需按原生尺寸加载后缩放")

    def test_bundled_font_renders_color_at_body_size(self):
        if not BUNDLED_FONT.exists():
            self.skipTest("仓库未内置 NotoColorEmoji.ttf")
        font = self.renderer._load_emoji_font(52)
        img = self.handler.render_emoji("😀", 52, fallback_font=font)
        self.assertIsNotNone(img)
        self.assertEqual(img.size, (52, 52))
        coloured = sum(
            1
            for r, g, b, a in (img.get_flattened_data() if hasattr(img, "get_flattened_data") else img.getdata())
            if a > 30 and max(r, g, b) - min(r, g, b) > 40
        )
        self.assertGreater(coloured, 0, "缩放到正文字号后仍应是彩色 emoji")

    def test_offline_render_uses_bundled_font(self):
        if not BUNDLED_FONT.exists():
            self.skipTest("仓库未内置 NotoColorEmoji.ttf")
        cfg = dict(self.cfg)
        cfg["emoji_cache_dir"] = str(self.tmp / "cache5")
        with mock.patch.object(emoji_mod, "urlopen", side_effect=URLError("no network")):
            renderer = TextRenderer(cfg, PLUGIN / "ziti")
            path = renderer.render("离线渲染 😀 ❤️ 结尾")
        with Image.open(path) as img:
            rgb = img.convert("RGB")
            coloured = sum(
                1 for r, g, b in rgb.get_flattened_data() if max(r, g, b) - min(r, g, b) > 40
            )
            old_grey = sum(
                1
                for r, g, b in rgb.get_flattened_data()
                if abs(r - 218) <= 3 and abs(g - 218) <= 3 and abs(b - 218) <= 3
            )
        self.assertGreater(coloured, 0, "断网时也必须用内置字体画出彩色 emoji")

    # --- 字体渲染与渲染器兜底 -------------------------------------------
    def test_font_render_downscales_native_strike(self):
        font = self.renderer._try_load_emoji_font_file(Path("C:/Windows/Fonts/seguiemj.ttf"), 109)
        if font is None:
            self.skipTest("本机没有可用的 emoji 字体样本")
        img = self.handler._render_with_font("😀", 52, font)
        self.assertIsNotNone(img)
        self.assertEqual(img.size, (52, 52))
        coloured = sum(
            1 for r, g, b, a in img.get_flattened_data() if a > 30 and max(r, g, b) - min(r, g, b) > 40
        )
        self.assertGreater(coloured, 0, "缩放后仍应是彩色 emoji")

    def test_auto_mode_uses_local_font_on_network_failure(self):
        font = self.renderer._try_load_emoji_font_file(Path("C:/Windows/Fonts/seguiemj.ttf"), 52)
        if font is None:
            self.skipTest("本机没有可用的 emoji 字体样本")
        handler = EmojiHandler(cache_dir=self.tmp / "cache4", emoji_mode="auto")
        with mock.patch.object(emoji_mod, "urlopen", side_effect=URLError("no network")):
            img = handler.render_emoji("😀", 52, fallback_font=font)
        self.assertIsNotNone(img)
        coloured = sum(
            1
            for r, g, b, a in (img.get_flattened_data() if hasattr(img, "get_flattened_data") else img.getdata())
            if a > 30 and max(r, g, b) - min(r, g, b) > 40
        )
        self.assertGreater(coloured, 0, "auto 模式应优先用本地彩色字体而不是占位块")


class EmojiRawPackTest(unittest.TestCase):
    """本地 72x72 资产包 + 下载校验（离线/假 200 回归）"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t2i_emoji_pack_"))
        self.cache = self.tmp / "cache"
        self.ziti = self.tmp / "ziti"
        self.ziti.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_zip(self, names):
        zip_path = self.ziti / emoji_mod.RAW_PACK_NAME
        with zipfile.ZipFile(zip_path, "w") as archive:
            for name in names:
                archive.writestr(name + ".png", _png_bytes())
        return zip_path

    def test_bundled_zip_extracted_and_used_offline(self):
        self._make_zip(["1f600"])
        handler = EmojiHandler(font_dir=self.ziti, cache_dir=self.cache, emoji_mode="auto")
        with mock.patch.object(emoji_mod, "urlopen", side_effect=URLError("offline")):
            img = handler.render_emoji("\U0001F600", 52)
        self.assertIsNotNone(img, "有本地资产包时断网也应拿到 emoji")
        self.assertEqual(img.size, (52, 52), "72x72 原图应缩放到目标尺寸")
        self.assertTrue((self.cache / emoji_mod.RAW_DIR_NAME / "1f600.png").exists(),
                        "首次使用应把 zip 解压到 raw/")
        self.assertTrue((self.cache / "1F600_52.png").exists(), "命中后应写入尺寸缓存")

    def test_raw_pack_reused_across_sizes(self):
        self._make_zip(["1f600"])
        handler = EmojiHandler(font_dir=self.ziti, cache_dir=self.cache, emoji_mode="auto")
        with mock.patch.object(emoji_mod, "urlopen", side_effect=URLError("offline")):
            small = handler.render_emoji("\U0001F600", 52)
            large = handler.render_emoji("\U0001F600", 81)
        self.assertEqual(small.size, (52, 52))
        self.assertEqual(large.size, (81, 81))
        self.assertEqual(len(list((self.cache / emoji_mod.RAW_DIR_NAME).glob("*.png"))), 1,
                         "同一张原图不应因尺寸不同被重复下载/存放")

    def test_fake_200_body_is_rejected(self):
        """已下线的 twemoji.maxcdn.com 会对缺失文件返回 200 + 文本"""
        handler = EmojiHandler(font_dir=self.ziti, cache_dir=self.cache, emoji_mode="cdn")
        fake = b"Hello World!! (twemoji.maxcdn.com)\n"
        with mock.patch.object(emoji_mod, "urlopen", return_value=_FakeResponse(fake)):
            img = handler.render_emoji("\U0001F600", 52)
        self.assertIsNone(img, "cdn 模式下假响应不应产出图片")
        self.assertEqual([p.name for p in self.cache.glob("*_52.png")], [],
                         "假 200 的响应体不能被写进缓存")

    def test_asset_names_cover_fe0f_variants(self):
        names = emoji_mod.emoji_asset_names("\u2764\ufe0F")
        self.assertIn("2764", names)
        self.assertIn("2764-fe0f", names)
        run = emoji_mod.emoji_asset_names("\U0001F3C3\U0001F3FE\u200D\u2642\ufe0F")
        self.assertIn("1f3c3-1f3fe-200d-2642", run, "canonical 命名（去 FE0F）优先")
        self.assertIn("1f3c3-1f3fe-200d-2642-fe0f", run, "Twemoji 该序列的真实文件名带 FE0F")

    def test_is_valid_image_bytes(self):
        self.assertTrue(emoji_mod.is_valid_image_bytes(_png_bytes()))
        self.assertFalse(emoji_mod.is_valid_image_bytes(b"Hello World!! (twemoji.maxcdn.com)"))
        self.assertFalse(emoji_mod.is_valid_image_bytes(b""))

    def test_dead_maxcdn_removed_from_sources(self):
        self.assertFalse([b for b in EmojiHandler.CDN_BASES if "maxcdn" in b],
                         "maxcdn 已下线，会返回假 200，必须从源列表移除")
if __name__ == "__main__":
    unittest.main()
