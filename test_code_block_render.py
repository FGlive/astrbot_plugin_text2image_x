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
from core.renderer import TextRenderer  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()