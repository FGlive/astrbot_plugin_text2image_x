"""渲染布局回归测试（二期）。

覆盖缺陷：表格被代码块插队、强调状态跨段落泄漏、链接样式丢失、行内代码
中文缺字、混排基线不齐、嵌套引用、表格首列标题、暗色主题、tab 列宽、
列表序号对齐、标题字号、PNG 输出。
"""

import json
import sys
import unittest
from pathlib import Path

from PIL import Image

PLUGIN = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN))

import core.renderer as renderer_mod  # noqa: E402
from core.markdown import LineContext, parse_markdown  # noqa: E402
from core.renderer import TextRenderer  # noqa: E402
from core.styles import TextSegment  # noqa: E402

BT = chr(96)
FENCE = BT * 3


def _cfg(**over):
    schema = json.loads((PLUGIN / "_conf_schema.json").read_text(encoding="utf-8"))
    cfg = {k: v.get("default") for k, v in schema.items()}
    cfg.update(over)
    return cfg


class _RecordDraw:
    """记录 draw.text 调用（坐标 + 字体），用于白盒断言。"""

    def __init__(self):
        self.calls = []

    def text(self, xy, text, font=None, fill=None, **kwargs):
        self.calls.append((xy, text, font))

    def rounded_rectangle(self, *args, **kwargs):
        pass

    def line(self, *args, **kwargs):
        pass

    def rectangle(self, *args, **kwargs):
        pass


class RenderLayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.renderer = TextRenderer(_cfg(), PLUGIN / "ziti")
        cls.palette = cls.renderer._build_palette((255, 255, 255), (51, 51, 51), 2)

    def _render(self, text, **over):
        renderer = TextRenderer(_cfg(**over), PLUGIN / "ziti")
        path = renderer.render(text)
        self.assertIsNotNone(path)
        return path

    # --- 解析顺序 / 状态 ------------------------------------------------
    def test_table_flushes_before_following_code_fence(self):
        ctx = LineContext()
        kinds = []
        for line in ["| 列A | 列B |", "|---|---|", "| 1 | 2 |", "", FENCE, "code-line", FENCE]:
            for seg in parse_markdown(line, ctx):
                if seg.is_table:
                    kinds.append("table")
                elif seg.code_block:
                    kinds.append("code")
        self.assertIn("table", kinds)
        self.assertIn("code", kinds)
        self.assertLess(kinds.index("table"), kinds.index("code"), "表格必须先于其后的代码块输出")

    def test_emphasis_does_not_leak_across_paragraphs(self):
        ctx = LineContext()
        parse_markdown("第一段 **未闭合", ctx)
        parse_markdown("", ctx)
        segments = parse_markdown("第二段普通", ctx)
        self.assertFalse(any(seg.bold for seg in segments), "空行必须复位强调状态")

    def test_unclosed_emphasis_keeps_bold_on_same_line(self):
        segments = parse_markdown("一段 **未闭合", LineContext())
        self.assertTrue(any(seg.bold for seg in segments))

    # --- 链接 ----------------------------------------------------------
    def test_link_renders_blue(self):
        with Image.open(self._render("点击 [链接文字](https://example.com) 查看")) as img:
            rgb = img.convert("RGB")
            px = rgb.load()
            blue = sum(
                1
                for y in range(rgb.size[1])
                for x in range(0, rgb.size[0], 2)
                if px[x, y][2] > 140
                and px[x, y][2] > px[x, y][0] + 60
                and px[x, y][2] > px[x, y][1] + 60
            )
        self.assertGreater(blue, 0, "链接必须有可见的蓝色与下划线")

    # --- 行内代码 ------------------------------------------------------
    def test_inline_code_cjk_uses_cjk_font(self):
        draw = _RecordDraw()
        self.renderer._draw_mono_run(draw, [TextSegment(text="匹A", code=True)], 0, 50, 48, self.palette)
        fonts = [font for _, _, font in draw.calls]
        self.assertEqual(len({id(font) for font in fonts}), 2, "宽字符必须回退到中文字体")
        xs = sorted(xy[0] for xy, _, _ in draw.calls)
        self.assertEqual(xs[1] - xs[0], 2 * self.renderer._code_cell(48), "宽字符占 2 列")

    def test_inline_code_keeps_identifier_intact(self):
        draw = _RecordDraw()
        self.renderer._draw_mono_run(
            draw, [TextSegment(text="auto_redirect_mark", code=True)], 0, 50, 48, self.palette
        )
        drawn = "".join(text for _, text, _ in draw.calls)
        self.assertIn("auto_redirect_mark", drawn, "标识符中的下划线不能被吞掉")

    # --- 基线 ----------------------------------------------------------
    def test_mono_run_sits_on_baseline(self):
        draw = _RecordDraw()
        self.renderer._draw_mono_run(draw, [TextSegment(text="abc", code=True)], 5, 100, 48, self.palette)
        xy, _, font = draw.calls[0]
        self.assertEqual(xy[0], 5)
        self.assertAlmostEqual(xy[1] + self.renderer._font_ascent(font), 100, delta=1)

    def test_table_cell_shares_one_baseline(self):
        draw = _RecordDraw()
        font = self.renderer._load_font(48)
        line = [(TextSegment(text="中文"), 96), (TextSegment(text="code", code=True), 53)]
        self.renderer._draw_segment_line(
            draw, line, 0, 0, 65, font, self.renderer._load_mono_font(48), 48, 2, self.palette
        )
        baselines = {xy[1] + self.renderer._font_ascent(font_) for xy, _, font_ in draw.calls}
        self.assertEqual(len(baselines), 1, "同一行内所有片段必须共用一条基线")

    # --- 引用 ----------------------------------------------------------
    def test_nested_quote_depth(self):
        segments = parse_markdown(">> 嵌套引用", LineContext())
        self.assertTrue(all(seg.quote for seg in segments))
        self.assertEqual(max(seg.quote_depth for seg in segments), 2)
        self.assertFalse(any(">" in seg.text for seg in segments), "引用标记不应残留为文本")

    def test_quote_content_is_parsed_as_list(self):
        segments = parse_markdown("> - 引用内列表项", LineContext())
        self.assertTrue(segments[0].list_item)
        self.assertTrue(segments[0].quote)
        self.assertFalse(any(seg.text.strip().startswith("-") for seg in segments))

    # --- 表格首列 ------------------------------------------------------
    def test_hide_first_column_label_draws_title_only(self):
        renderer = TextRenderer(_cfg(hide_table_first_column_label=True), PLUGIN / "ziti")
        recorded = []
        original = renderer._draw_segment_line

        def spy(*args, **kwargs):
            line = args[1]
            recorded.append("".join(seg.text for seg, _ in line) if line else "")
            return original(*args, **kwargs)

        renderer._draw_segment_line = spy
        renderer.render("| 名称 | 值 |\n|---|---|\n| 阿尔法 | 1 |\n")
        self.assertTrue(recorded, "表格必须实际绘制")
        self.assertEqual(recorded[0], "阿尔法", "首列应作为卡片标题")
        self.assertNotIn("名称", "".join(recorded), "隐藏首列时不应再出现该列表头")

    # --- 主题 ----------------------------------------------------------
    def test_dark_theme_uses_dark_surfaces(self):
        path = self._render("code 中文\n\n" + FENCE + "\nx = 1\n" + FENCE + "\n",
                            bg_color="#1e1e1e", text_color="#eaeaea")
        with Image.open(path) as img:
            rgb = img.convert("RGB")
            colours = [colour for _, colour in rgb.getcolors(maxcolors=1000000)]
        self.assertLess(sum(rgb.getpixel((1, 1))), 150, "背景应为深色")
        self.assertNotIn((245, 245, 245), colours, "代码/表格底色不能沿用固定的浅灰")
        self.assertTrue(any(r > 200 and g > 200 and b > 200 for r, g, b in colours), "深色下仍需浅色文字")

    # --- 列宽 / 列表 / 标题 ---------------------------------------------
    def test_tab_counts_as_four_columns(self):
        self.assertEqual(renderer_mod._char_cells("\t"), 4)
        item_tab = renderer_mod._mk_item([(TextSegment(text="a\tb", code_block=True), 0)])
        item_spaces = renderer_mod._mk_item([(TextSegment(text="a    b", code_block=True), 0)])
        self.assertEqual(self.renderer._code_cells(item_tab), self.renderer._code_cells(item_spaces))

    def test_ordered_list_bullet_width_is_uniform(self):
        font = self.renderer._load_font(48)
        one = self.renderer._build_line_layout(
            [TextSegment(text="a", list_item=True, list_ordered=True, list_index=1)], 654, font, 2, 20
        )
        ten = self.renderer._build_line_layout(
            [TextSegment(text="a", list_item=True, list_ordered=True, list_index=10)], 654, font, 2, 20
        )
        self.assertEqual(one["list_bullet_width"], ten["list_bullet_width"], "1. 与 10. 的序号列必须等宽")
        self.assertEqual(one["list_indent"], ten["list_indent"])

    def test_heading_never_smaller_than_body(self):
        sizes = {level: self.renderer._heading_size(48, level) for level in range(1, 7)}
        self.assertGreaterEqual(sizes[6], 48, "h6 不得小于正文字号")
        self.assertGreater(sizes[1], sizes[2])
        self.assertGreater(sizes[1], sizes[6])

    # --- 输出格式 ------------------------------------------------------
    def test_default_output_is_png(self):
        path = self._render("hello")
        self.assertEqual(Path(path).read_bytes()[:4], b"\x89PNG", "默认输出应为 PNG")


if __name__ == "__main__":
    unittest.main()
