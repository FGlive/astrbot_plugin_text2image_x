"""文本渲染器"""

import tempfile
import unicodedata
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageColor, ImageDraw, ImageFont

from .styles import TextSegment, TableRow
from .table_layout import calc_table_card_height, draw_table_cards
from .emoji import EmojiHandler
from .markdown import parse_markdown, LineContext, parse_table, _serialize_table

try:
    from astrbot.api import logger
except Exception:  # 兼容独立测试/未安装 AstrBot 的环境
    import logging
    logger = logging.getLogger("astrbot_plugin_text2image_x.renderer")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s - %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

# 不能出现在行首的标点符号（避头标点）
NO_LINE_START = set('，。、；：？！）】》」』"\',.;:?!)>]}·…—～')


# 表格内优先断行的字符（避免把标识符、URL 从中间劈开）
_BREAK_AFTER = set(" \t-_/.,;:!?、，。；：！？·)|]}>")


def _char_cells(ch: str) -> int:
    """终端列宽：制表符占 4 列，全角/宽字符占 2 列，其余占 1 列。"""
    if ch == "\t":
        return 4
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _mk_item(segments, is_empty=False, is_table=False, is_hr=False, table_data=None):
    """构造一个渲染行条目（行高与代码字号在布局阶段回填）。"""
    return {
        "segments": segments,
        "is_empty": is_empty,
        "is_table": is_table,
        "is_hr": is_hr,
        "table_data": table_data,
        "code_size": 0,
        "line_h": 0,
    }


# 本地彩色 emoji 字体的搜索目录（测试可替换）
EMOJI_FONT_DIRS = (
    "C:/Windows/Fonts",
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    "/System/Library/Fonts",
    "/Library/Fonts",
    "~/.fonts",
    "~/.local/share/fonts",
    "~/Library/Fonts",
)

# 等宽字体搜索目录（测试可替换）
MONO_FONT_DIRS = (
    "C:/Windows/Fonts",
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    "/System/Library/Fonts",
    "/Library/Fonts",
    "~/.fonts",
    "~/.local/share/fonts",
    "~/Library/Fonts",
)

# 常见的等宽字体文件名
MONO_FONT_NAMES = (
    "Consola.ttf", "Consolas.ttf",
    "Courier New.ttf", "cour.ttf", "Courier.ttf",
    "DejaVuSansMono.ttf", "LiberationMono-Regular.ttf", "NotoSansMono-Regular.ttf",
    "SourceCodePro.ttf", "FiraCode.ttf", "JetBrainsMono-Regular.ttf",
    "UbuntuMono-R.ttf", "RobotoMono-Regular.ttf", "Menlo.ttc", "Menlo.ttf",
    "Monaco.ttf", "SFMono-Regular.otf", "Andale Mono.ttf",
)

# 常见的彩色 emoji 字体文件名
EMOJI_FONT_NAMES = (
    "NotoColorEmoji.ttf",
    "NotoColorEmoji-Regular.ttf",
    "NotoColorEmoji.ttc",
    "TwemojiMozilla.ttf",
    "Segoe UI Emoji.ttf",
    "seguiemj.ttf",
    "Apple Color Emoji.ttc",
    "Apple Color Emoji.ttf",
)


class TextRenderer:
    """文本渲染器"""

    def __init__(self, config: Dict[str, Any], font_dir: Path):
        import tempfile
        
        self.config = config
        self.font_dir = font_dir
        
        # 从配置中读取 Emoji 相关参数
        emoji_timeout = int(self._get_config("emoji_timeout", 10))
        emoji_failed_ttl = int(self._get_config("emoji_failed_ttl", 3600))
        emoji_cache_dir = self._get_config("emoji_cache_dir", None)
        emoji_mode = str(self._get_config("emoji_mode", "auto")).lower().strip()

        # 转换缓存目录路径（如果提供）
        cache_dir = Path(emoji_cache_dir) if emoji_cache_dir else font_dir.parent / ".emoji-cache"

        self._emoji_font_cache: Dict[str, Optional[ImageFont.FreeTypeFont]] = {}
        self.emoji_handler = EmojiHandler(
            font_dir=font_dir,
            cache_dir=cache_dir,
            timeout=emoji_timeout,
            failed_ttl=emoji_failed_ttl,
            emoji_mode=emoji_mode,
            fallback_font_provider=self._load_emoji_font,
        )
        self._font_cache: Dict[str, ImageFont.FreeTypeFont] = {}
        self._mono_font_cache: Dict[str, ImageFont.FreeTypeFont] = {}
        self._mono_grid_cache: Dict[Tuple[str, int], bool] = {}
        self._warned_mono_fonts: set = set()
        self._char_width_cache: OrderedDict[Tuple[int, str, bool], int] = OrderedDict()
        self._char_width_cache_limit = max(1024, int(self._get_config("char_width_cache_limit", 8192)))

    def _get_config(self, key: str, default: Any) -> Any:
        return self.config.get(key, default)

    def _load_font(self, size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
        """加载字体
        
        优先级: 配置字体 -> 默认字体 -> 系统默认字体
        """
        cache_key = f"{size}_{bold}"
        if cache_key in self._font_cache:
            return self._font_cache[cache_key]

        # 从配置获取字体文件名，默认使用 ziti 内置的 LXGW 文楷
        configured_font = self._get_config("font_name", "LXGWWenKai-Regular.ttf")
        # 内置字体兜底顺序：LXGW 文楷 -> Source Han Serif（两者都随插件分发）
        bundled_defaults = ("LXGWWenKai-Regular.ttf", "Source_Han_Serif_SC_Light_Light.otf")

        # 粗体优先使用配置的粗体字体文件（不存在时继续用常规字体 + 描边模拟）
        candidates: List[str] = []
        if bold:
            bold_font = str(self._get_config("bold_font_name", "") or "")
            if bold_font:
                candidates.append(bold_font)
        if configured_font:
            candidates.append(configured_font)
        candidates.extend(bundled_defaults)

        for font_name in candidates:
            font_path = self.font_dir / font_name
            if font_path.exists():
                try:
                    font = ImageFont.truetype(str(font_path), size=size)
                    self._font_cache[cache_key] = font
                    return font
                except Exception:
                    continue

        # 所有尝试都失败，回退到系统默认字体
        return ImageFont.load_default()

    def _has_real_bold(self) -> bool:
        """配置了可用的粗体字体文件时返回 True（此时不再用描边模拟）。"""
        bold_font = str(self._get_config("bold_font_name", "") or "")
        if not bold_font:
            return False
        return (self.font_dir / bold_font).exists()

    def _heading_size(self, real_font_size: int, level: int) -> int:
        """标题字号：h1..h6 均不小于正文字号。"""
        scales = (1.55, 1.38, 1.26, 1.14, 1.07, 1.00)
        index = min(max(int(level), 1), 6) - 1
        return max(real_font_size, int(real_font_size * scales[index]))

    def _font_ascent(self, font: ImageFont.FreeTypeFont) -> int:
        """字体 ascent（用于行基线对齐）。"""
        try:
            ascent, _descent = font.getmetrics()
            return int(ascent)
        except Exception:
            return int(getattr(font, "size", 0) or 0)

    def _blend(self, color_a: Tuple[int, int, int], color_b: Tuple[int, int, int],
               ratio: float) -> Tuple[int, int, int]:
        """线性混合两个颜色，ratio=0 取 a，1 取 b。"""
        ratio = max(0.0, min(1.0, float(ratio)))
        return tuple(int(round(a + (b - a) * ratio)) for a, b in zip(color_a, color_b))  # type: ignore[return-value]

    def _luma(self, rgb: Tuple[int, int, int]) -> float:
        """相对亮度（0 黑 → 1 白），用于判断亮/暗主题。"""
        channels = []
        for value in rgb:
            c = value / 255.0
            channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    def _build_palette(self, bg_rgb: Tuple[int, int, int], text_rgb: Tuple[int, int, int],
                       scale: int) -> Dict[str, Any]:
        """从背景/文字色派生全部装饰色，保证亮色与暗色主题都可读。"""
        is_dark = self._luma(bg_rgb) < 0.5
        surface = self._blend(bg_rgb, text_rgb, 0.16 if is_dark else 0.06)
        surface_soft = self._blend(bg_rgb, text_rgb, 0.28 if is_dark else 0.12)
        return {
            "is_dark": is_dark,
            "bg": bg_rgb,
            "text": text_rgb,
            "code_bg": surface,
            "inline_code_bg": surface_soft,
            "card_bg": surface,
            "code_text": text_rgb,
            "quote_text": self._blend(text_rgb, bg_rgb, 0.20),
            "label_text": self._blend(text_rgb, bg_rgb, 0.28),
            "hr": self._blend(text_rgb, bg_rgb, 0.72),
            "strike": self._blend(text_rgb, bg_rgb, 0.45),
            "link": (120, 168, 255) if is_dark else (0, 0, 238),
            "bar": (122, 166, 255) if is_dark else (100, 149, 237),
            "bullet": text_rgb,
        }

    def _code_cell(self, size: int) -> int:
        """等宽列宽（像素）。"""
        return self._code_mono(size)[1]

    def _is_monospace_font(self, font: Optional[ImageFont.FreeTypeFont]) -> bool:
        """判断字体是否等宽——列网格对齐的前提。

        配置了非等宽字体（例如把中文衬线字体填进 mono_font_name）时，按列网格
        排布会让 ASCII 与中文互相错位、"字号×列数"与实际字形宽度不符，最终表现
        为代码块出现大洞、标点被甩到很远的位置。
        """
        if font is None:
            return False
        key = (getattr(font, "path", ""), getattr(font, "size", 0))
        cached = self._mono_grid_cache.get(key)
        if cached is not None:
            return cached
        try:
            widths = [round(float(font.getlength(ch)), 1) for ch in "MiW1. "]
        except Exception:
            self._mono_grid_cache[key] = False
            return False
        is_mono = (max(widths) - min(widths)) <= 1.0
        self._mono_grid_cache[key] = is_mono
        return is_mono

    def _split_oversized_inline_code(self, segments: List[TextSegment],
                                     effective_width: int, font_size: int) -> List[TextSegment]:
        """把比整行还宽的行内代码切成多段（按等宽列对齐），避免整段被丢弃。

        行内代码是原子布局单元，放不下时不会拆行；但若它本身比一整行还宽，
        原子分支无法放置，旧实现会直接跳过后面的绘制，导致内容凭空消失
        （例如超长命令/路径）。这里按每行可容纳的列数切块，切片仍保留 code 属性。
        """
        limit = max(1, int(effective_width) - 2)
        cell = max(1, self._code_cell(font_size))
        max_cells = max(1, limit // cell)

        result: List[TextSegment] = []
        for seg in segments:
            if seg.code_block or not seg.code:
                result.append(seg)
                continue
            if sum(_char_cells(ch) for ch in seg.text) * cell <= limit:
                result.append(seg)
                continue

            chunk: List[str] = []
            cells = 0
            for ch in seg.text:
                width = _char_cells(ch)
                if chunk and cells + width > max_cells:
                    result.append(replace(seg, text="".join(chunk)))
                    chunk = []
                    cells = 0
                chunk.append(ch)
                cells += width
            if chunk:
                result.append(replace(seg, text="".join(chunk)))

        return result

    def _draw_mono_run(self, draw: ImageDraw.ImageDraw, segments: List[TextSegment],
                       x: int, baseline: int, size: int,
                       palette: Dict[str, Any]) -> int:
        """按等宽列网格绘制一段代码文本：宽字符占 2 列并用中文字体，tab 占 4 列。"""
        mono, cell = self._code_mono(size)
        cjk_size = max(size, cell * 2)
        cjk_font = self._load_font(cjk_size)
        mono_top = baseline - self._font_ascent(mono)
        cjk_top = baseline - self._font_ascent(cjk_font)
        color = palette["code_text"]
        # 等宽字体可以把整串交给 FreeType 一次画完；非等宽字体必须逐字落到列上，
        # 否则整串的自然宽度与列网格不一致，后续字符会被甩到错误位置。
        grid_font = self._is_monospace_font(mono)

        col = 0
        run = ""
        run_start = 0

        def flush_run() -> None:
            nonlocal run
            if run:
                if grid_font:
                    draw.text((x + run_start * cell, mono_top), run, font=mono, fill=color)
                else:
                    for offset, ch in enumerate(run):
                        draw.text((x + (run_start + offset) * cell, mono_top), ch, font=mono, fill=color)
                run = ""

        for seg in segments:
            for ch in seg.text:
                if ch == "\t":
                    flush_run()
                    col += 4
                    continue
                if _char_cells(ch) == 2:
                    flush_run()
                    draw.text((x + col * cell, cjk_top), ch, font=cjk_font, fill=color)
                    col += 2
                else:
                    if not run:
                        run_start = col
                    run += ch
                    col += 1
        flush_run()
        return col * cell

    def _load_mono_font(self, size: int) -> Optional[ImageFont.FreeTypeFont]:
        """加载等宽字体
        
        优先级: 配置字体 -> ziti 目录字体文件 -> 系统字体探测
        """
        cache_key = f"mono_{size}"
        if cache_key in self._mono_font_cache:
            return self._mono_font_cache[cache_key]

        # 优先从配置获取等宽字体
        configured_font = self._get_config("mono_font_name", "")
        if configured_font:
            font_path = self.font_dir / configured_font
            if font_path.exists():
                try:
                    font = ImageFont.truetype(str(font_path), size=size)
                    if self._is_monospace_font(font):
                        self._mono_font_cache[cache_key] = font
                        return font
                    # 非等宽字体不能用于代码列网格，回退系统等宽字体
                    if configured_font not in self._warned_mono_fonts:
                        self._warned_mono_fonts.add(configured_font)
                        logger.warning(
                            f"[text2image-x] mono_font_name '{configured_font}' 不是等宽字体，"
                            "代码块列对齐会错乱，已回退到系统等宽字体"
                        )
                except Exception:
                    pass  # 配置字体加载失败，继续尝试系统字体

        for font_path in self._mono_font_candidates():
            try:
                if not font_path.is_file():
                    continue
            except OSError:
                continue
            try:
                font = ImageFont.truetype(str(font_path), size=size)
            except Exception:
                continue
            if self._is_monospace_font(font):
                self._mono_font_cache[cache_key] = font
                return font

        self._mono_font_cache[cache_key] = None
        return None

    def _emoji_font_candidates(self) -> List[Path]:
        """彩色 emoji 字体候选文件（含配置项），按渲染器实例缓存，避免每个字号重扫目录。"""
        cached = getattr(self, "_emoji_candidates_cache", None)
        if cached is not None:
            return cached

        candidates: List[Path] = []
        seen = set()

        def _add(path: Optional[Path]) -> None:
            if path is not None and path not in seen:
                seen.add(path)
                candidates.append(path)

        configured_font = self._get_config("emoji_font_name", "")
        if configured_font:
            _add(self.font_dir / configured_font)

        search_dirs: List[Path] = [self.font_dir]
        for raw_dir in EMOJI_FONT_DIRS:
            try:
                search_dirs.append(Path(raw_dir).expanduser())
            except Exception:
                continue

        for search_dir in search_dirs:
            try:
                if not search_dir.is_dir():
                    continue
            except OSError:
                continue
            for font_name in EMOJI_FONT_NAMES:
                _add(search_dir / font_name)
            for pattern in ("*[Ee]moji*.ttf", "*[Ee]moji*.ttc", "*[Ee]moji*.otf"):
                try:
                    matched = 0
                    for found in search_dir.rglob(pattern):
                        _add(found)
                        matched += 1
                        if matched >= 8:
                            break
                except OSError:
                    continue

        self._emoji_candidates_cache = candidates
        return candidates

    def _mono_font_candidates(self) -> List[Path]:
        """等宽字体候选文件（按优先级），结果按渲染器实例缓存。

        目录递归只在首次调用时做一遍；否则每个字号都会重新扫描系统字体目录。
        """
        cached = getattr(self, "_mono_candidates_cache", None)
        if cached is not None:
            return cached

        candidates: List[Path] = []
        seen = set()

        def _add(path: Optional[Path]) -> None:
            if path is not None and path not in seen:
                seen.add(path)
                candidates.append(path)

        search_dirs: List[Path] = [self.font_dir]  # 最后尝试 ziti 目录
        for raw_dir in MONO_FONT_DIRS:
            try:
                search_dirs.append(Path(raw_dir).expanduser())
            except Exception:
                continue

        for search_dir in search_dirs:
            try:
                if not search_dir.is_dir():
                    continue
            except OSError:
                continue
            for font_name in MONO_FONT_NAMES:
                _add(search_dir / font_name)
            for pattern in ("*[Mm]ono*.ttf", "*[Mm]ono*.ttc", "*[Mm]ono*.otf"):
                try:
                    matched = 0
                    for found in search_dir.rglob(pattern):
                        _add(found)
                        matched += 1
                        if matched >= 8:
                            break
                except OSError:
                    continue

        self._mono_candidates_cache = candidates
        return candidates

    def _load_emoji_font(self, size: int) -> Optional[ImageFont.FreeTypeFont]:
        """加载彩色 emoji 字体

        优先级: 配置字体 -> 已知文件名 -> 目录递归探测（发行版通常把 Noto 放在
        fonts/truetype/noto 这类子目录）-> ziti 目录。
        """
        cache_key = f"emoji_{size}"
        if cache_key in self._emoji_font_cache:
            return self._emoji_font_cache[cache_key]

        candidates: List[Path] = []
        seen = set()

        def _add(path: Optional[Path]) -> None:
            if path is not None and path not in seen:
                seen.add(path)
                candidates.append(path)

        configured_font = self._get_config("emoji_font_name", "")
        if configured_font:
            _add(self.font_dir / configured_font)

        for cached_path in self._emoji_font_candidates():
            _add(cached_path)

        for font_path in candidates:
            try:
                if not font_path.is_file():
                    continue
            except OSError:
                continue
            font = self._try_load_emoji_font_file(font_path, size)
            if font is not None:
                self._emoji_font_cache[cache_key] = font
                logger.info(f"[Emoji] 使用本地 emoji 字体: {font_path} (strike={getattr(font, 'size', size)})")
                return font

        logger.warning(
            "[Emoji] 未找到可用的本地 emoji 字体：网络失败时只能显示占位块。"
            "可在 ziti 目录放置 NotoColorEmoji.ttf，或用 emoji_font_name 指定字体文件。"
        )
        self._emoji_font_cache[cache_key] = None
        return None

    def _try_load_emoji_font_file(self, path: Path, size: int) -> Optional[ImageFont.FreeTypeFont]:
        """加载 emoji 字体文件。

        位图字体（CBDT/CBLC，如 NotoColorEmoji.ttf）只提供固定 strike 尺寸，
        用任意 size 加载会抛 "invalid pixel size"，因此按已知 strike 尺寸重试。
        """
        probe_sizes = [size]
        for strike in (109, 128, 96, 64, 48, 32):
            if strike != size:
                probe_sizes.append(strike)
        for probe in probe_sizes:
            try:
                return ImageFont.truetype(str(path), size=probe)
            except Exception:
                continue
        return None

    def _hex_to_rgb(self, color_value: str, fallback: str = "#ffffff") -> Tuple[int, int, int]:
        """颜色字符串转 RGB，兼容十六进制与命名色。"""
        try:
            return ImageColor.getrgb(str(color_value).strip())
        except Exception:
            try:
                return ImageColor.getrgb(str(fallback).strip())
            except Exception:
                return 255, 255, 255

    def render(self, text: str) -> Optional[str]:
        """渲染文本为图片"""
        # 兼容 LLM 输出的字面量 \n（仅在无真实换行时处理）
        if "\\n" in text and "\n" not in text:
            text = text.replace("\\r\\n", "\n").replace("\\n", "\n")
        width = int(self._get_config("image_width", 375))
        scale = int(self._get_config("image_scale", 2))
        padding = int(self._get_config("padding", 24))
        padding_left = int(self._get_config("padding_left", padding))
        padding_right = int(self._get_config("padding_right", padding))
        font_size = int(self._get_config("font_size", 24))
        line_height = float(self._get_config("line_height", 1.6))
        bg_color = str(self._get_config("bg_color", "#ffffff"))
        text_color = str(self._get_config("text_color", "#333333"))

        real_width = width * scale
        real_padding_y = padding * scale
        real_padding_left = max(0, padding_left * scale)
        real_padding_right = max(0, padding_right * scale)
        real_font_size = font_size * scale
        emoji_size = int(real_font_size * 1.1)

        # 若可能使用本地彩色 emoji 字体，提前加载一次（按实际渲染尺寸）
        emoji_font = None
        if self.emoji_handler.use_fallback_font:
            emoji_font = self._load_emoji_font(emoji_size)

        content_left = min(real_width - 1, real_padding_left) if real_width > 0 else 0
        content_right = max(content_left + 1, real_width - real_padding_right)
        content_right = min(real_width, content_right)
        text_area_width = max(1, content_right - content_left)

        font = self._load_font(real_font_size)
        font_height = self._get_font_height(font, real_font_size)
        line_pixel_height = int(real_font_size * line_height)
        table_line_height = int(real_font_size * 1.35)

        # 解析所有行
        lines = text.split('\n')
        hide_first_col_label = bool(self._get_config("hide_table_first_column_label", False))
        ctx = LineContext(hide_table_first_column_label=hide_first_col_label)
        render_items = []  # _mk_item 条目：segments/is_empty/is_table/is_hr/table_data/code_size/line_h

        for line in lines:
            md_segments = parse_markdown(line, ctx)

            # 检查是否是分割线
            if md_segments and md_segments[0].horizontal_rule:
                render_items.append(_mk_item([], is_hr=True))
                continue

            # 检查是否是结构化表格标记
            if md_segments and md_segments[0].is_table:
                table_data = md_segments[0].table_rows
                if table_data:
                    render_items.append(_mk_item([], is_table=True, table_data=table_data))
                continue

            # 保留旧兼容分支：只接受「旧式整表文本」（带 | 或 │ 的 no_wrap 片段）。
            # 代码块片段同样带 no_wrap=True，若不排除会被 parse_table 误判成 1 列表格，
            # 导致整段代码只剩首行，并被渲染成「字段：值」卡片（曾表现为 {： {）。
            if (
                md_segments
                and md_segments[0].no_wrap
                and md_segments[0].text
                and not md_segments[0].code_block
                and ("|" in md_segments[0].text or "│" in md_segments[0].text)
            ):
                table_data = parse_table(md_segments[0].text)
                if table_data:
                    render_items.append(_mk_item([], is_table=True, table_data=table_data))
                    continue

            if not md_segments:
                # 表格/代码块解析过程中的中间行不应生成空白占位
                if ctx.in_table or ctx.in_code_block:
                    continue
                render_items.append(_mk_item([], is_empty=True))
                continue

            # 处理每个片段
            segments = []
            for seg in md_segments:
                if getattr(seg, "is_newline", False):
                    segments.append(seg)
                    continue

                if seg.code_block:
                    # 代码块每行是一个原子布局单元：内部拆分（emoji 分段）不得改变换行行为，
                    # 因此所有子片段都保留 code_block/no_wrap，并统一走等宽列布局。
                    code_parts = []
                    for es in self.emoji_handler.split_text(seg.text):
                        es.code_block = True
                        es.no_wrap = True
                        es.is_emoji = False
                        code_parts.append(es)
                    if not code_parts:
                        # 空代码行仍占一行，保证代码块背景连续
                        code_parts.append(TextSegment(text="", code_block=True, no_wrap=True))
                    segments.extend(code_parts)
                    continue

                if seg.code and not seg.code_block:
                    # 行内代码整体保留为一个片段（emoji 拆分会产生逐字片段，破坏不拆行约束）
                    segments.append(seg)
                    continue

                if seg.text:
                    emoji_subs = self.emoji_handler.split_text(seg.text)
                    for es in emoji_subs:
                        # Emoji 片段不继承 code 属性，避免等宽字体渲染问题
                        es.bold = seg.bold
                        es.italic = seg.italic
                        es.strike = seg.strike
                        es.code = False if es.is_emoji else seg.code

                        # 行级/列表属性显式继承，避免 0 值被 or 短路污染
                        es.heading = seg.heading
                        es.quote = seg.quote
                        es.code_block = seg.code_block
                        es.horizontal_rule = seg.horizontal_rule
                        es.list_item = seg.list_item
                        es.list_ordered = seg.list_ordered
                        es.list_level = seg.list_level
                        es.list_index = seg.list_index
                        es.list_continuation = seg.list_continuation
                        # 链接/图片信息必须随 emoji 拆分一起传递，否则链接会丢失蓝色与下划线
                        es.url = seg.url
                        es.is_image = seg.is_image
                        es.quote_depth = seg.quote_depth

                        segments.append(es)
                elif not seg.is_emoji:
                    segments.append(seg)

            # 计算宽度并分词
            line_emoji_size = self._line_emoji_size(segments, real_font_size, emoji_size)
            line_segments = []
            current_x = 0
            list_is_item = any(seg.list_item for seg in segments)
            list_continuation_active = False

            line_layout = self._build_line_layout(
                segments=segments,
                text_area_width=text_area_width,
                font=font,
                scale=scale,
                min_content_width=max(20, emoji_size),
            )
            effective_width = line_layout["effective_width"]

            # 行内代码整段放不下时，layout 分支会整段跳过（内容丢失），
            # 因此先按列宽切成多段，让每段都能独立参与原子换行。
            segments = self._split_oversized_inline_code(segments, effective_width, real_font_size)

            for seg in segments:
                if getattr(seg, "is_newline", False):
                    if line_segments:
                        if list_is_item and list_continuation_active:
                            for prev_seg, _ in line_segments:
                                prev_seg.list_continuation = True
                        render_items.append(_mk_item(line_segments))
                        line_segments = []
                        current_x = 0
                    else:
                        render_items.append(_mk_item([], is_empty=True))
                    continue

                if seg.code_block:
                    # 代码块行整体作为一个布局单元：宽度由块级等宽列布局决定，绝不在行内换行
                    line_segments.append((seg, 0))
                    continue

                # 标题片段进入字符级换行处理
                if seg.is_emoji:
                    # 添加 2px 安全余量
                    if current_x + line_emoji_size > effective_width - 2 and current_x > 0:
                        if list_is_item:
                            if list_continuation_active:
                                for prev_seg, _ in line_segments:
                                    prev_seg.list_continuation = True
                            list_continuation_active = True
                        render_items.append(_mk_item(line_segments))
                        line_segments = []
                        current_x = 0
                    line_segments.append((seg, line_emoji_size))
                    current_x += line_emoji_size
                elif seg.no_wrap:
                    seg_width = sum(self._get_char_render_width(font, c, seg.bold) for c in seg.text)
                    if current_x + seg_width > effective_width - 2 and current_x > 0:
                        if list_is_item:
                            if list_continuation_active:
                                for prev_seg, _ in line_segments:
                                    prev_seg.list_continuation = True
                            list_continuation_active = True
                        render_items.append(_mk_item(line_segments))
                        line_segments = []
                        current_x = 0
                    line_segments.append((seg, seg_width))
                    current_x += seg_width
                elif seg.code and not seg.code_block:
                    # 行内代码整体不拆行：放不下时整段换行，避免把代码从中间劈开
                    code_cell = self._code_cell(real_font_size)
                    seg_width = sum(_char_cells(c) for c in seg.text) * code_cell
                    if seg_width <= effective_width - 2:
                        if current_x + seg_width > effective_width - 2 and current_x > 0:
                            if list_is_item:
                                if list_continuation_active:
                                    for prev_seg, _ in line_segments:
                                        prev_seg.list_continuation = True
                                list_continuation_active = True
                            render_items.append(_mk_item(line_segments))
                            line_segments = []
                            current_x = 0
                        line_segments.append((seg, seg_width))
                        current_x += seg_width
                        continue
                    # 单段代码比整行还宽：退回逐字换行
                else:
                    # 确定用于计算宽度的字体
                    calc_font = font
                    is_bold = seg.bold or bool(seg.heading)
                    if seg.heading:
                        calc_font = self._load_font(self._heading_size(real_font_size, seg.heading))
                    elif seg.code or seg.code_block:
                        code_font = self._load_mono_font(real_font_size)
                        if code_font:
                            calc_font = code_font
                    cell = self._code_cell(real_font_size) if (seg.code and not seg.code_block) else 0

                    chars = list(seg.text)
                    for i, char in enumerate(chars):
                        # 行内代码按等宽列宽计算，与绘制阶段保持一致
                        if cell:
                            char_width = _char_cells(char) * cell
                        else:
                            char_width = self._get_char_render_width(calc_font, char, is_bold)
                        # 添加 2px 安全余量，避免极端字符切边
                        need_wrap = current_x + char_width > effective_width - 2 and current_x > 0
                        if need_wrap and char in NO_LINE_START:
                            need_wrap = False

                        if not need_wrap and i == len(chars) - 2 and line_segments:
                            next_char = chars[i + 1]
                            next_width = (next_char and _char_cells(next_char) * cell) if cell else \
                                self._get_char_render_width(calc_font, next_char, is_bold)
                            if current_x + char_width + next_width > effective_width - 2:
                                render_items.append(_mk_item(line_segments))
                                line_segments = []
                                current_x = 0
                                need_wrap = False

                        if need_wrap:
                            # 优先在词边界断行，避免把标识符/URL/行内代码从中间劈开
                            split_index, split_width = self._last_word_break(
                                line_segments, effective_width * 0.25)
                            if split_index:
                                head = line_segments[:split_index]
                                tail = line_segments[split_index:]
                                while tail and tail[0][0].text == " ":
                                    split_width += tail[0][1]
                                    tail = tail[1:]
                                if list_is_item and list_continuation_active:
                                    for prev_seg, _ in head:
                                        prev_seg.list_continuation = True
                                render_items.append(_mk_item(head))
                                line_segments = tail
                                current_x -= split_width
                                if list_is_item:
                                    list_continuation_active = True
                                need_wrap = False
                            else:
                                if list_is_item and list_continuation_active:
                                    for prev_seg, _ in line_segments:
                                        prev_seg.list_continuation = True
                                render_items.append(_mk_item(line_segments))
                                line_segments = []
                                current_x = 0
                                if list_is_item:
                                    list_continuation_active = True
                        line_segments.append((TextSegment(text=char,
                                                           bold=seg.bold,
                                                           italic=seg.italic,
                                                           code=seg.code,
                                                           strike=seg.strike,
                                                           heading=seg.heading,
                                                           quote=seg.quote,
                                                           quote_depth=seg.quote_depth,
                                                           list_item=seg.list_item,
                                                           list_ordered=seg.list_ordered,
                                                           list_level=seg.list_level,
                                                           list_index=seg.list_index,
                                                           list_continuation=list_continuation_active,
                                                           url=seg.url,
                                                           is_image=seg.is_image), char_width))
                        current_x += char_width

            if line_segments:
                if list_is_item and list_continuation_active:
                    for prev_seg, _ in line_segments:
                        prev_seg.list_continuation = True
                render_items.append(_mk_item(line_segments))

        # 收尾：如果文本以表格结束，补结构化表格数据
        if ctx.in_table and ctx.table_rows:
            table_segments = _serialize_table(ctx)
            if table_segments and table_segments[0].table_rows:
                render_items.append(_mk_item([], is_table=True, table_data=table_segments[0].table_rows))
            ctx.in_table = False
            ctx.table_rows.clear()
            ctx.table_header_parsed = False

        # 代码块整体自适应：按最宽行决定字号，保证 ASCII 图不被逐字折断
        code_padding = 6 * scale
        self._plan_code_blocks(render_items, max(64, text_area_width - 2 * code_padding), real_font_size)

        # 计算画布高度
        total_height = 0
        for item in render_items:
            segments = item["segments"]
            if item["is_hr"]:
                line_h = int(line_pixel_height * 0.8)
            elif item["is_table"]:
                line_h = self._calc_table_height(item["table_data"], table_line_height, font,
                                                 text_area_width, scale)
            elif item["is_empty"]:
                line_h = int(line_pixel_height * 0.5)
            elif item["code_size"]:
                line_h = self._code_line_height(item["code_size"])
            else:
                line_h = line_pixel_height

                # 计算该行中的最大字体高度（用于标题行自适应）
                max_font_height = font_height
                has_emoji = any(seg.is_emoji for seg, _ in segments)
                for seg, _ in segments:
                    if seg.heading:
                        heading_size = self._heading_size(real_font_size, seg.heading)
                        heading_font = self._load_font(heading_size)
                        h_height = self._get_font_height(heading_font, heading_size)
                        max_font_height = max(max_font_height, h_height)

                # 如果行中包含 emoji，确保行高能容纳 emoji
                if has_emoji:
                    max_font_height = max(max_font_height, emoji_size)

                # 如果最大字体高度大于基础字体高度，调整行高
                if max_font_height > font_height:
                    # 保持 line_height 系数，用最大字体高度重新计算
                    line_h = int(max_font_height * line_height)
                    # 确保至少不小于原行高
                    line_h = max(line_h, line_pixel_height)

            item["line_h"] = line_h
            total_height += line_h

        canvas_height = total_height + real_padding_y * 2

        # 创建画布
        bg_rgb = self._hex_to_rgb(bg_color, "#ffffff")
        text_rgb = self._hex_to_rgb(text_color, "#333333")
        canvas = Image.new("RGBA", (real_width, canvas_height), (*bg_rgb, 255))
        draw = ImageDraw.Draw(canvas)
        palette = self._build_palette(bg_rgb, text_rgb, scale)

        # 代码块背景：整块一次性绘制，避免逐行圆角矩形把代码切成多个盒子
        run_top = None
        cursor_y = real_padding_y
        for item in render_items:
            if item["code_size"]:
                if run_top is None:
                    run_top = cursor_y
            elif run_top is not None:
                self._draw_code_block_bg(draw, run_top, cursor_y, content_left, content_right, scale, palette)
                run_top = None
            cursor_y += item["line_h"]
        if run_top is not None:
            self._draw_code_block_bg(draw, run_top, cursor_y, content_left, content_right, scale, palette)

        # 绘制
        y = real_padding_y
        for item in render_items:
            segments = item["segments"]
            current_line_height = item["line_h"]

            if item["is_hr"]:
                # 绘制分割线
                hr_y = y + int(current_line_height * 0.5)
                draw.line([(content_left, hr_y), (content_right, hr_y)],
                         fill=(200, 200, 200), width=2)
                y += current_line_height
                continue

            if item["is_table"]:
                y = self._draw_table(draw, item["table_data"], content_left, y, text_area_width,
                                    font, real_font_size, table_line_height,
                                    scale, palette)
                continue

            if item["is_empty"]:
                y += current_line_height
                continue

            if item["code_size"]:
                # 代码块：等宽列布局，禁止行内换行，缺字回退到中文字体
                code_size = item["code_size"]
                code_cjk_size = max(code_size, self._code_cell(code_size) * 2)
                code_metrics_font = self._load_font(code_cjk_size)
                code_baseline = (y + (current_line_height - self._get_font_height(code_metrics_font, code_cjk_size)) // 2
                                 + self._font_ascent(code_metrics_font))
                self._draw_mono_run(draw, [seg for seg, _ in segments],
                                    content_left + code_padding, code_baseline, code_size, palette)
                y += current_line_height
                continue

            is_list_continuation = any(seg.list_continuation for seg, _ in segments)

            line_segments_only = [seg for seg, _ in segments]
            line_layout = self._build_line_layout(
                segments=line_segments_only,
                text_area_width=text_area_width,
                font=font,
                scale=scale,
                min_content_width=max(20, emoji_size),
            )
            is_list_line = bool(line_layout["list_bullet_text"])

            # 引用左边框（支持多级嵌套）
            quote_bar_width = line_layout["quote_bar_width"]
            quote_gap = 4 * scale
            for depth_index in range(line_layout["quote_depth"]):
                bar_x = content_left + depth_index * (quote_bar_width + quote_gap)
                draw.rectangle([bar_x, y, bar_x + quote_bar_width, y + current_line_height],
                               fill=palette["bar"])

            x = content_left + line_layout["quote_offset"]

            # 行基线：以本行最大字号为准，正文/行内代码/标题/emoji 统一按基线对齐
            base_size = real_font_size
            for seg, _w in segments:
                if seg.heading:
                    base_size = max(base_size, self._heading_size(real_font_size, seg.heading))
            base_font = self._load_font(base_size)
            baseline = (y + (current_line_height - self._get_font_height(base_font, base_size)) // 2
                        + self._font_ascent(base_font))
            line_emoji_size = self._line_emoji_size(segments, real_font_size, emoji_size)

            if is_list_line:
                x += line_layout["list_indent"]
                if not is_list_continuation:
                    draw.text((x, baseline - self._font_ascent(font)),
                              line_layout["list_bullet_text"], font=font, fill=palette["bullet"])
                x += line_layout["list_bullet_width"]

            idx = 0
            while idx < len(segments):
                seg, w = segments[idx]

                if seg.is_emoji:
                    emoji_img = self.emoji_handler.render_emoji(seg.text, line_emoji_size, fallback_font=emoji_font)
                    if emoji_img:
                        emoji_y = baseline - line_emoji_size + int(line_emoji_size * 0.1)
                        canvas.paste(emoji_img, (x, emoji_y), emoji_img)
                    else:
                        draw.text((x, baseline - self._font_ascent(font)), seg.text,
                                  font=font, fill=text_rgb)
                    x += w
                    idx += 1
                    continue

                if seg.code and not seg.code_block:
                    # 行内代码：合并连续片段，按等宽列网格绘制并加底色
                    run_segments = []
                    run_width = 0
                    while idx < len(segments) and segments[idx][0].code and not segments[idx][0].code_block:
                        run_segments.append(segments[idx][0])
                        run_width += segments[idx][1]
                        idx += 1
                    pad = max(1, int(2 * scale))
                    mono_chip, _chip_cell = self._code_mono(real_font_size)
                    draw.rounded_rectangle(
                        [x - pad, baseline - self._font_ascent(mono_chip) - 2 * scale,
                         x + run_width + pad, baseline + int(real_font_size * 0.16)],
                        radius=2 * scale, fill=palette["inline_code_bg"])
                    self._draw_mono_run(draw, run_segments, x, baseline, real_font_size, palette)
                    x += run_width
                    continue

                size = self._heading_size(real_font_size, seg.heading) if seg.heading else real_font_size
                is_bold = seg.bold or bool(seg.heading)
                draw_font = self._load_font(size, bold=is_bold)
                text_y = baseline - self._font_ascent(draw_font)

                draw_color = text_rgb
                if seg.quote:
                    draw_color = palette["quote_text"]
                if seg.strike:
                    draw_color = palette["strike"]
                if seg.italic and not seg.code and not seg.code_block:
                    draw_color = self._blend(draw_color, bg_rgb, 0.25)
                if seg.url:
                    draw_color = palette["link"]

                stroke = max(1, scale // 2) if (is_bold and not self._has_real_bold()) else 0
                draw.text((x, text_y), seg.text, font=draw_font, fill=draw_color,
                          stroke_width=stroke, stroke_fill=draw_color)

                if seg.url:
                    underline_y = baseline + max(1, int(size * 0.10))
                    draw.line([(x, underline_y), (x + w, underline_y)],
                              fill=palette["link"], width=max(1, scale))

                if seg.strike:
                    strike_y = baseline - int(size * 0.30)
                    draw.line([(x, strike_y), (x + w, strike_y)],
                              fill=palette["strike"], width=max(1, scale))

                x += w
                idx += 1

            y += current_line_height

        return self._save_image(canvas, bg_rgb)

    def _code_mono(self, size: int) -> Tuple[ImageFont.FreeTypeFont, int]:
        """代码块等宽字体与单列宽度（像素）。"""
        mono = self._load_mono_font(size)
        if mono is not None and self._is_monospace_font(mono):
            return mono, max(1, int(round(mono.getlength("M"))))
        # 没有可用等宽字体：退回正文字体，逐字按列摆放（不再整串绘制）
        fallback = self._load_font(size)
        return fallback, max(1, int(round(fallback.getlength("M"))))

    def _code_line_height(self, size: int) -> int:
        """代码块行高：略大于字号，保持整块紧凑。"""
        return max(1, int(size * 1.35))

    def _is_code_item(self, item: Dict[str, Any]) -> bool:
        segments = item.get("segments") or []
        return bool(segments) and all(seg.code_block for seg, _ in segments)

    def _code_cells(self, item: Dict[str, Any]) -> int:
        return sum(_char_cells(ch) for seg, _ in item["segments"] for ch in seg.text)

    def _split_code_items(self, block: List[Dict[str, Any]], fit_cells: int) -> List[Dict[str, Any]]:
        """最小字号下仍超宽的代码行按列切分（保持等宽对齐，不做逐字断行）。"""
        result: List[Dict[str, Any]] = []
        for item in block:
            text = "".join(seg.text for seg, _ in item["segments"])
            if sum(_char_cells(ch) for ch in text) <= fit_cells:
                result.append(item)
                continue
            # 优先在空格/制表符处切分，避免把单词或标识符从中间劈开
            pos = 0
            length = len(text)
            while pos < length:
                cells = 0
                end = pos
                last_space = -1
                while end < length and cells + _char_cells(text[end]) <= fit_cells:
                    cells += _char_cells(text[end])
                    if text[end] in (" ", "\t"):
                        last_space = end
                    end += 1
                if end < length and last_space >= pos:
                    end = last_space + 1
                if end <= pos:
                    end = min(length, pos + 1)
                result.append(_mk_item([(TextSegment(text=text[pos:end], code_block=True, no_wrap=True), 0)]))
                pos = end
        return result

    def _plan_code_blocks(self, items: List[Dict[str, Any]], text_area_width: int,
                          real_font_size: int) -> None:
        """按最宽行给每个连续代码块选一个字号，必要时按列切分超宽行。

        ASCII 图（表格线、箭头）靠列对齐才有意义，因此代码块不做逐字换行：
        先整体缩放，缩放到底仍放不下才按列切分。
        """
        if not items:
            return

        min_size = max(12, int(real_font_size * 0.35))
        _, base_cell = self._code_mono(real_font_size)
        ratio = max(0.3, base_cell / float(max(1, real_font_size)))

        index = 0
        while index < len(items):
            if not self._is_code_item(items[index]):
                index += 1
                continue
            end = index
            while end < len(items) and self._is_code_item(items[end]):
                end += 1

            block = items[index:end]
            max_cells = max(1, max(self._code_cells(item) for item in block))
            needed = int(text_area_width / (max_cells * ratio))
            size = max(min_size, min(real_font_size, needed))

            # 列宽取整会带来 1~2% 误差，逐档下调字号直到最宽行真的放得下
            def _fit_cells(px: int) -> int:
                return max(8, int((text_area_width - 2) / max(1, self._code_cell(px))))

            while size > min_size and max_cells > _fit_cells(size):
                size -= 1

            fit_cells = _fit_cells(size)
            block = self._split_code_items(block, fit_cells)
            for item in block:
                item["code_size"] = size

            items[index:end] = block
            index += len(block)

    def _last_word_break(self, line_segments: List[Tuple[TextSegment, int]],
                         min_width: float) -> Tuple[int, int]:
        """返回本行最后一个可断行位置：(下标, 该位置之前的宽度)。

        纯 CJK 行每个宽字符都是断点，结果等价于逐字换行（无行为变化）；
        拉丁文/标识符则退回到最近的空格、下划线或连字符之后。
        """
        acc = 0.0
        best_index = 0
        best_width = 0.0
        for index, (seg, width) in enumerate(line_segments):
            acc += width
            text = seg.text
            if len(text) == 1 and (text in _BREAK_AFTER or _char_cells(text) == 2):
                if acc >= min_width:
                    best_index = index + 1
                    best_width = acc
        if best_index >= len(line_segments):
            return 0, 0
        return best_index, int(best_width)

    def _draw_code_block_bg(self, draw: ImageDraw.ImageDraw, top: int, bottom: int,
                            left: int, right: int, scale: int,
                            palette: Dict[str, Any]) -> None:
        """绘制整块代码背景（圆角矩形，圆角只在块的首尾）。"""
        draw.rounded_rectangle([left, top - 2 * scale, right, bottom + 2 * scale],
                               radius=6 * scale, fill=palette["code_bg"])

    def _draw_code_line(self, draw: ImageDraw.ImageDraw, segments: List[Tuple[TextSegment, int]],
                        x: int, y: int, size: int, line_height: int,
                        text_rgb: Tuple[int, int, int]) -> None:
        """按等宽列网格绘制一行代码：宽字符占 2 列，缺字回退到中文字体。"""
        mono, cell = self._code_mono(size)
        cjk_size = max(size, cell * 2)
        cjk_font = self._load_font(cjk_size)
        mono_h = self._get_font_height(mono, size)
        cjk_h = self._get_font_height(cjk_font, cjk_size)

        col = 0
        run = ""
        run_start = 0
        for seg, _w in segments:
            for ch in seg.text:
                if _char_cells(ch) == 2:
                    if run:
                        draw.text((x + run_start * cell, y + (line_height - mono_h) // 2),
                                  run, font=mono, fill=text_rgb)
                        run = ""
                    draw.text((x + col * cell, y + (line_height - cjk_h) // 2),
                              ch, font=cjk_font, fill=text_rgb)
                    col += 2
                else:
                    if not run:
                        run_start = col
                    run += ch
                    col += 1
        if run:
            draw.text((x + run_start * cell, y + (line_height - mono_h) // 2),
                      run, font=mono, fill=text_rgb)

    def _get_font_height(self, font: ImageFont.FreeTypeFont, fallback: int) -> int:
        """安全获取字体高度"""
        try:
            ascent, descent = font.getmetrics()
            if ascent is None or descent is None:
                return fallback
            return ascent + descent
        except Exception:
            return fallback

    def _line_emoji_size(self, segments: List[Tuple[TextSegment, int]],
                         real_font_size: int, emoji_size: int) -> int:
        """行内 emoji 尺寸：随本行最大标题字号放大，普通行沿用默认值。"""
        heading_size = 0
        for item in segments:
            seg = item[0] if isinstance(item, (tuple, list)) else item
            if getattr(seg, "heading", 0):
                heading_size = max(heading_size, self._heading_size(real_font_size, seg.heading))
        return int(heading_size * 1.1) if heading_size else emoji_size

    def _build_line_layout(self,
                           segments: List[TextSegment],
                           text_area_width: int,
                           font: ImageFont.FreeTypeFont,
                           scale: int,
                           min_content_width: int) -> Dict[str, Any]:
        """统一计算行布局参数，确保换行与绘制阶段口径一致。"""
        quote_bar_width = 3 * scale
        quote_depth = max((int(getattr(seg, "quote_depth", 0) or 0) for seg in segments), default=0)
        quote_offset = quote_depth * (quote_bar_width + 4 * scale) if quote_depth else 0

        list_ordered = False
        list_level = 0
        list_index = 0
        list_bullet_text = ""
        list_bullet_width = 0

        for seg in segments:
            if seg.list_item:
                list_ordered = seg.list_ordered
                list_level = max(0, seg.list_level)
                list_index = max(0, seg.list_index)
                if list_ordered:
                    list_bullet_text = f"{list_index:>2}."
                else:
                    bullet_glyphs = ("•", "◦", "▪")
                    list_bullet_text = bullet_glyphs[min(list_level, len(bullet_glyphs) - 1)]
                # 序号统一按两位数字定宽，保证 1. / 10. 之后的正文起始列一致
                measure_text = "99." if list_ordered else list_bullet_text
                list_bullet_width = sum(self._get_char_render_width(font, c) for c in measure_text) + int(font.getlength(" "))
                break

        list_indent_per_level = 20 * scale
        raw_list_indent = list_level * list_indent_per_level

        available_for_list = max(0, text_area_width - quote_offset - list_bullet_width - min_content_width)
        list_indent = min(raw_list_indent, available_for_list)

        content_start_offset = quote_offset + list_indent + list_bullet_width
        effective_width = max(1, text_area_width - content_start_offset)

        return {
            "quote_bar_width": quote_bar_width,
            "quote_depth": quote_depth,
            "quote_offset": quote_offset,
            "list_ordered": list_ordered,
            "list_level": list_level,
            "list_index": list_index,
            "list_bullet_text": list_bullet_text,
            "list_bullet_width": list_bullet_width,
            "list_indent": list_indent,
            "effective_width": effective_width,
        }

    def _get_char_render_width(self, font: ImageFont.FreeTypeFont, char: str,
                               is_bold: bool = False) -> int:
        """获取字符的实际渲染宽度

        使用 font.getbbox() 获取真实边界框宽度，避免字符实际像素宽度大于 advance width
        导致右侧被裁切。对于粗体字符，额外添加 2px 宽度补偿。

        Args:
            font: 字体对象
            char: 单个字符
            is_bold: 是否为粗体（用于宽度补偿）

        Returns:
            字符宽度（像素）
        """
        cache_key = (id(font), char, is_bold)
        cached = self._char_width_cache.get(cache_key)
        if cached is not None:
            self._char_width_cache.move_to_end(cache_key)
            return cached

        try:
            # 尝试使用 getbbox 获取实际渲染边界
            bbox = font.getbbox(char)
            if bbox:
                left, top, right, bottom = bbox
                width = right - left
            else:
                width = int(font.getlength(char))
        except Exception:
            width = int(font.getlength(char))

        # 粗体补偿：粗体绘制时使用多次偏移（±1 像素），需要额外空间
        if is_bold:
            width += 2

        self._char_width_cache[cache_key] = width
        self._char_width_cache.move_to_end(cache_key)
        if len(self._char_width_cache) > self._char_width_cache_limit:
            self._char_width_cache.popitem(last=False)
        return width

    def wrap_text_segments(
            self,
            segments: List[TextSegment],
            font: ImageFont.FreeTypeFont,
            mono_font: Optional[ImageFont.FreeTypeFont],
            max_width: int,
    ) -> List[List[Tuple[TextSegment, int]]]:
        """公开不换行的片段排版入口，供表格布局使用。"""
        return self._wrap_text_segments_for_render(segments, font, mono_font, max_width)

    def _wrap_text_segments_for_render(
            self,
            segments: List[TextSegment],
            font: ImageFont.FreeTypeFont,
            mono_font: Optional[ImageFont.FreeTypeFont],
            max_width: int,
    ) -> List[List[Tuple[TextSegment, int]]]:
        """将带样式的片段按宽度换行（用于卡片渲染）"""
        if max_width <= 0:
            calc_font = mono_font or font
            line = [(seg, sum(self._get_char_render_width(calc_font, c, seg.bold) for c in seg.text))
                    for seg in segments if seg.text]
            return [line] if line else [[]]

        lines: List[List[Tuple[TextSegment, int]]] = []
        current: List[Tuple[TextSegment, int]] = []
        current_width = 0
        last_break = 0          # 最近一个可断行位置（下标）
        last_break_width = 0    # 该位置之前的累计宽度

        for seg in segments:
            text = seg.text or ""
            if not text:
                continue

            calc_font = mono_font or font if seg.code else font
            code_cell = self._code_cell(getattr(font, "size", None) or 0) if seg.code else 0

            for char in text:
                if code_cell:
                    char_width = _char_cells(char) * code_cell
                else:
                    char_width = self._get_char_render_width(calc_font, char, seg.bold)
                need_wrap = current and (current_width + char_width > max_width - 2)
                if need_wrap and char in NO_LINE_START:
                    need_wrap = False

                if need_wrap:
                    # 优先在词边界断行，避免把标识符/URL 从中间劈开
                    if (last_break > 0 and last_break < len(current)
                            and last_break_width >= max_width * 0.25):
                        lines.append(current[:last_break])
                        current = current[last_break:]
                        current_width -= last_break_width
                    else:
                        lines.append(current)
                        current = []
                        current_width = 0
                    last_break = 0
                    last_break_width = 0

                current.append((TextSegment(
                    text=char,
                    bold=seg.bold,
                    italic=seg.italic,
                    code=seg.code,
                    strike=seg.strike,
                    url=seg.url,
                    is_image=seg.is_image,
                ), char_width))
                current_width += char_width

                # 记录可断行位置：空格/标点之后，或任意宽字符之后
                if char in _BREAK_AFTER or _char_cells(char) == 2:
                    last_break = len(current)
                    last_break_width = current_width

        if current:
            lines.append(current)

        if not lines:
            lines.append([])

        return lines

    def _draw_segment_line(
        self,
        draw: ImageDraw.ImageDraw,
        line: List[Tuple[TextSegment, int]],
        x: int,
        y: int,
        line_height: int,
        font: ImageFont.FreeTypeFont,
        mono_font: Optional[ImageFont.FreeTypeFont],
        font_size: int,
        scale: int,
        palette: Dict[str, Any],
        override_color: Optional[Tuple[int, int, int]] = None,
    ) -> int:
        """绘制已排版好的单行片段（表格单元格）：基线对齐 + 行内代码等宽列 + 主题配色。"""
        if not line:
            return x

        baseline = (y + (line_height - self._get_font_height(font, font_size)) // 2
                    + self._font_ascent(font))
        draw_x = x
        idx = 0

        while idx < len(line):
            seg, w = line[idx]

            if seg.code and not seg.code_block:
                run_segments = []
                run_width = 0
                while idx < len(line) and line[idx][0].code and not line[idx][0].code_block:
                    run_segments.append(line[idx][0])
                    run_width += line[idx][1]
                    idx += 1
                pad = max(1, int(2 * scale))
                mono_chip, _chip_cell = self._code_mono(font_size)
                draw.rounded_rectangle(
                    [draw_x - pad, baseline - self._font_ascent(mono_chip) - 2 * scale,
                     draw_x + run_width + pad, baseline + int(font_size * 0.16)],
                    radius=2 * scale, fill=palette["inline_code_bg"])
                self._draw_mono_run(draw, run_segments, draw_x, baseline, font_size, palette)
                draw_x += run_width
                continue

            draw_color = override_color or palette["text"]
            if override_color is None:
                if seg.quote:
                    draw_color = palette["quote_text"]
                if seg.strike:
                    draw_color = palette["strike"]
                if seg.italic and not seg.code:
                    draw_color = self._blend(draw_color, palette["bg"], 0.25)
                if seg.url:
                    draw_color = palette["link"]

            is_bold = bool(seg.bold)
            stroke = max(1, scale // 2) if (is_bold and not self._has_real_bold()) else 0
            draw_font = self._load_font(font_size, bold=is_bold)
            draw.text((draw_x, baseline - self._font_ascent(draw_font)), seg.text,
                      font=draw_font, fill=draw_color, stroke_width=stroke, stroke_fill=draw_color)

            if seg.url:
                underline_y = baseline + max(1, int(font_size * 0.10))
                draw.line([(draw_x, underline_y), (draw_x + w, underline_y)],
                          fill=palette["link"], width=max(1, scale))
            if seg.strike:
                strike_y = baseline - int(font_size * 0.30)
                draw.line([(draw_x, strike_y), (draw_x + w, strike_y)],
                          fill=palette["strike"], width=max(1, scale))

            draw_x += w
            idx += 1

        return draw_x

    def _calc_table_height(self, table_data: List[TableRow], line_height, font,
                           content_width: int, scale: int) -> int:
        """计算表格高度（卡片式布局）"""
        return calc_table_card_height(
            self,
            table_data,
            line_height,
            font,
            self._load_mono_font(getattr(font, "size", None) or 0),
            content_width,
            scale,
            bool(self._get_config("hide_table_first_column_label", False)),
        )

    def _draw_table(self, draw, table_data: List[TableRow], x, y, content_width,
                   font, font_size, line_height, scale,
                   palette: Dict[str, Any]) -> int:
        """绘制表格（卡片式布局）"""
        mono_font = self._load_mono_font(getattr(font, "size", None) or 0)
        return draw_table_cards(
            self,
            draw,
            table_data,
            x,
            y,
            content_width,
            font,
            mono_font,
            font_size,
            line_height,
            scale,
            palette,
            bool(self._get_config("hide_table_first_column_label", False)),
        )

    def _save_image(self, canvas, bg_rgb) -> str:
        """保存图片：格式可配置，默认 PNG 以获得更锐利的文字边缘。"""
        fmt = str(self._get_config("output_format", "png") or "png").strip().lower()
        if fmt not in ("png", "jpeg", "jpg", "webp"):
            fmt = "png"
        quality = max(1, min(100, int(self._get_config("output_quality", 95) or 95)))
        suffix = ".png" if fmt == "png" else (".webp" if fmt == "webp" else ".jpg")
        tmp = tempfile.NamedTemporaryFile(prefix="text2img_", suffix=suffix, delete=False)
        canvas_rgb = Image.new("RGB", canvas.size, bg_rgb)
        canvas_rgb.paste(canvas, mask=canvas.split()[3] if canvas.mode == 'RGBA' else None)
        if fmt == "png":
            canvas_rgb.save(tmp.name, format="PNG", optimize=True)
        elif fmt == "webp":
            canvas_rgb.save(tmp.name, format="WEBP", quality=quality, method=6)
        else:
            canvas_rgb.save(tmp.name, format="JPEG", quality=quality, subsampling=0)
        return tmp.name
