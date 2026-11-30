"""代码块渲染回归测试。

覆盖缺陷：fenced code block 的第一行带 no_wrap=True，曾被 render() 的
"旧 no_wrap 兼容分支"误判成表格，导致整段代码只剩第一行、并被渲染成
"字段：值" 卡片（用户看到的 {： {）。
"""

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

PLUGIN = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN))

from core import renderer as renderer_mod  # noqa: E402
from core.markdown import LineContext, parse_markdown  # noqa: E402
from core.renderer import TextRenderer  # noqa: E402
from core.styles import TextSegment  # noqa: E402

FENCE = chr(96) * 3


def _cfg():
    schema = json.loads((PLUGIN / "_conf_schema.json").read_text(encoding="utf-8"))
    return {k: v.get("default") for k, v in schema.items()}


def _fenced(lines, lang=""):
    return "\n" + FENCE + lang + "\n" + "\n".join(lines) + "\n" + FENCE + "\n"


class CodeBlockRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.renderer = TextRenderer(_cfg(), PLUGIN / "ziti")

    def _render(self, text):
        path = self.renderer.render(text)
        self.assertIsNotNone(path)
        return Path(path)

    def _height(self, text):
        with Image.open(self._render(text)) as img:
            return img.size[1]

    def test_code_block_does_not_use_table_renderer(self):
        text = _fenced(['{', '  "type": "tun",', '  "auto_route": true', '}'], "json")
        with mock.patch.object(
            renderer_mod, "draw_table_cards", wraps=renderer_mod.draw_table_cards
        ) as spy:
            self._render(text)
        self.assertEqual(spy.call_count, 0, "代码块不应被旧 no_wrap 兼容分支当成表格")

    def test_code_block_height_grows_with_lines(self):
        one = self._height(_fenced(["{"]))
        five = self._height(_fenced(["{", '  "a": 1,', '  "b": 2,', '  "c": 3', "}"]))
        self.assertGreater(five, one, "多行代码块必须比单行代码块更高（内容被吞时会相等）")

    def test_code_block_contents_change_output(self):
        a = self._render(_fenced(['{ "a": 1 }'])).read_bytes()
        b = self._render(_fenced(['{ "b": 2 }'])).read_bytes()
        self.assertNotEqual(a, b, "不同代码内容不应渲染出完全相同的图片")

    def test_pipe_table_still_uses_table_renderer(self):
        text = "\n| name | value |\n| --- | --- |\n| type | tun |\n"
        with mock.patch.object(
            renderer_mod, "draw_table_cards", wraps=renderer_mod.draw_table_cards
        ) as spy:
            self._render(text)
        self.assertGreaterEqual(spy.call_count, 1, "管道表格仍应走表格卡片渲染")


    # --- 代码块列布局 ------------------------------------------------------
    def test_wide_ascii_line_is_scaled_not_split(self):
        line = "        ┌" + "─" * 21 + "┴" + "─" * 21 + "┐"
        items = [renderer_mod._mk_item([(TextSegment(text=line, code_block=True, no_wrap=True), 0)])]
        self.renderer._plan_code_blocks(items, 654, 48)
        self.assertEqual(len(items), 1, "超宽代码行应整体缩放，而不是被折断")
        self.assertLess(items[0]["code_size"], 48, "超宽行必须触发整体缩放")

    def test_code_block_background_is_single_block(self):
        with Image.open(self._render(_fenced(["a", "b", "c", "d"]))) as img:
            rgb = img.convert("RGB")
            width, height = rgb.size
            px = rgb.load()
            grey_rows = [y for y in range(height)
                         if all(abs(px[width // 2, y][i] - 245) <= 3 for i in range(3))]
        bands = 0
        prev = None
        for y in grey_rows:
            if prev is None or y - prev > 1:
                bands += 1
            prev = y
        self.assertEqual(bands, 1, "代码块背景必须是整块，而不是逐行碎片")

    def test_code_block_cjk_uses_cjk_font(self):
        class _Draw:
            def __init__(self):
                self.calls = []

            def text(self, xy, text, font=None, fill=None):
                self.calls.append((xy, text, font))

        draw = _Draw()
        seg = TextSegment(text="匹A", code_block=True, no_wrap=True)
        palette = self.renderer._build_palette((255, 255, 255), (51, 51, 51), 2)
        self.renderer._draw_mono_run(draw, [seg], 0, 30, 22, palette)
        fonts = [font for _, _, font in draw.calls]
        self.assertEqual(len({id(font) for font in fonts}), 2, "宽字符必须回退到中文字体")
        x_positions = [xy[0] for xy, _, _ in draw.calls]
        cell = self.renderer._code_mono(22)[1]
        self.assertEqual(x_positions[1] - x_positions[0], 2 * cell, "宽字符应占 2 列")

    # --- 表格单元格断行 ----------------------------------------------------
    def test_table_code_value_breaks_at_underscore(self):
        mono = self.renderer._load_mono_font(48)
        seg = TextSegment(text="auto_redirect_mark", code=True)
        max_width = sum(self.renderer._get_char_render_width(mono, c) for c in "auto_redirect_") + 4
        lines = self.renderer.wrap_text_segments([seg], mono, mono, max_width)
        joined = ["".join(s.text for s, _ in line) for line in lines]
        self.assertEqual(joined[0], "auto_redirect_", "应优先在 _ 处断行，而不是劈开标识符")

    # --- 行内代码 ----------------------------------------------------------
    def test_inline_code_is_a_code_segment(self):
        span = chr(96)
        segments = parse_markdown("这是 " + span + "code" + span + " 测试", LineContext())
        codes = [s for s in segments if s.code]
        self.assertEqual([s.text for s in codes], ["code"])
        self.assertFalse(any(span in s.text for s in segments), "反引号不应出现在输出文本中")

    def test_unclosed_backtick_stays_literal(self):
        span = chr(96)
        segments = parse_markdown("孤立" + span + "反引号", LineContext())
        self.assertEqual(len(segments), 1)
        self.assertIn(span, segments[0].text)


    # --- 等宽字体校验（列网格前提） -----------------------------------
    def test_non_monospace_font_is_detected(self):
        serif = self.renderer._load_font(48)
        self.assertFalse(self.renderer._is_monospace_font(serif), "中文衬线字体不应被当成等宽字体")
        mono = self.renderer._load_mono_font(48)
        if mono is not None:
            self.assertTrue(self.renderer._is_monospace_font(mono))

    def test_non_monospace_configured_font_is_rejected(self):
        cfg = _cfg()
        cfg["mono_font_name"] = "LXGWWenKai-Regular.ttf"  # 中文比例字体
        renderer = TextRenderer(cfg, PLUGIN / "ziti")
        mono = renderer._load_mono_font(48)
        self.assertIsNotNone(mono, "配置了非等宽字体时应回退到系统等宽字体")
        self.assertNotIn("LXGW", Path(mono.path).name, "非等宽字体不能用于代码列网格")

    def test_mono_font_discovery_walks_subdirectories(self):
        source = Path("C:/Windows/Fonts/Consola.ttf")
        if not source.exists():
            self.skipTest("本机没有 Consolas 字体样本")
        import shutil
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="t2i_mono_"))
        old_dirs = renderer_mod.MONO_FONT_DIRS
        try:
            nested = tmp / "fonts" / "truetype" / "dejavu"
            nested.mkdir(parents=True)
            shutil.copy2(source, nested / "DejaVuSansMono.ttf")
            renderer_mod.MONO_FONT_DIRS = (str(tmp / "fonts"),)
            renderer = TextRenderer(_cfg(), tmp / "empty_ziti")
            mono = renderer._load_mono_font(48)
        finally:
            renderer_mod.MONO_FONT_DIRS = old_dirs
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIsNotNone(mono, "应能在 fonts/truetype/dejavu 子目录里找到等宽字体")

    def test_non_mono_fallback_draws_char_by_char_on_grid(self):
        renderer = TextRenderer(_cfg(), PLUGIN / "ziti")
        renderer._load_mono_font = lambda size: None  # 完全没有等宽字体
        palette = renderer._build_palette((255, 255, 255), (51, 51, 51), 2)

        class _Draw:
            def __init__(self):
                self.calls = []

            def text(self, xy, text, font=None, fill=None, **kwargs):
                self.calls.append((xy, text))

        draw = _Draw()
        renderer._draw_mono_run(draw, [TextSegment(text="ab", code_block=True)], 10, 100, 48, palette)
        xs = [xy[0] for xy, _ in draw.calls]
        cell = renderer._code_cell(48)
        self.assertEqual(len(xs), 2, "非等宽兜底必须逐字落列，不能整串绘制")
        self.assertEqual(xs[0], 10)
        self.assertEqual(xs[1] - xs[0], cell)

    def test_oversized_inline_code_is_not_dropped(self):
        """比整行还宽的行内代码曾被整段丢弃（内容凭空消失）"""
        bt = chr(96)
        text = "运行 " + bt + "python tools/prefetch_emoji.py" + bt + " 可增量补齐"
        drawn = []
        original = renderer_mod.TextRenderer._draw_mono_run

        def spy(inner_self, draw, segments, x, baseline, size, palette):
            drawn.append("".join(seg.text for seg in segments))
            return original(inner_self, draw, segments, x, baseline, size, palette)

        with mock.patch.object(renderer_mod.TextRenderer, "_draw_mono_run", spy):
            self._render(text)
        self.assertEqual("".join(drawn), "python tools/prefetch_emoji.py",
                         "超宽行内代码必须完整绘制，不能整段丢失")

    def test_oversized_inline_code_keeps_chip_background(self):
        bt = chr(96)
        text = "运行 " + bt + "a" * 60 + bt + " 结束"
        path = self._render(text)
        with Image.open(path) as img:
            height = img.size[1]
        one_line = self._height("运行 结束")
        self.assertGreater(height, one_line, "超宽行内代码应换行成多行，而不是被丢弃")
if __name__ == "__main__":
    unittest.main()