"""Emoji 处理器"""

import json
import time
from collections import OrderedDict
from io import BytesIO
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import emoji
import grapheme
from PIL import Image, ImageDraw, ImageFont

from .styles import TextSegment

try:
    from astrbot.api import logger
except Exception:  # 兼容独立测试/未安装 AstrBot 的环境
    import logging
    logger = logging.getLogger("astrbot_plugin_text2image_x.emoji")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s - %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)


# 内置离线资产包（放 ziti 目录）：首次使用时解压到 <cache>/raw/
RAW_PACK_NAME = "twemoji-72x72.zip"
RAW_DIR_NAME = "raw"
# 资产包内 PNG 的原生尺寸（Twemoji 只提供 72x72，渲染时按需缩放）
RAW_ASSET_SIZE = 72


def is_valid_image_bytes(data: bytes) -> bool:
    """校验下载内容确实是一张可解码的图片。

    Twemoji 的部分历史 CDN（如已下线的 twemoji.maxcdn.com）对不存在的文件返回
    HTTP 200 + 一段文本（"Hello World!! ..."），只看状态码会把假数据写进缓存。
    """
    if not data:
        return False
    try:
        with Image.open(BytesIO(data)) as img:
            img.verify()
        return True
    except Exception:
        return False


def emoji_asset_names(emoji_text: str) -> List[str]:
    """生成 Twemoji 资产文件名（不含 .png），按命中概率排序。

    规范化规则：先移除变体选择符 FE0F（保留 ZWJ），再尝试原始序列、完全清理序列，
    以及单字符的 fe0f 变体——不同 Twemoji 版本的命名并不一致。
    """
    no_fe0f = [c for c in emoji_text if c != '\ufe0f']
    stripped_all = [c for c in emoji_text if c not in ('\ufe0f', '\u200d')]

    formats: List[str] = []

    def _add(name: str) -> None:
        if name and name not in formats:
            formats.append(name)

    _add('-'.join(f'{ord(c):x}' for c in no_fe0f))
    _add('-'.join(f'{ord(c):x}' for c in emoji_text))
    _add('-'.join(f'{ord(c):x}' for c in stripped_all))

    if len(stripped_all) == 1:
        base = f'{ord(stripped_all[0]):x}'
        _add(base)
        _add(f'{base}-fe0f')

    return formats


def _is_emoji_presentation(cluster: str) -> bool:
    """返回值决定一个 grapheme cluster 是否进入彩色 emoji 渲染路径。

    只接受 fully-qualified（status == 2）的 emoji。©/®/™/↔/❤/☺ 这类
    text-presentation 符号（status == 4）在 Unicode 里是 emoji，但正常排版
    应按普通文字绘制——否则正文里的版权/商标符号会被当成 emoji，一旦 CDN
    不可达就变成占位框。
    """
    if not emoji.is_emoji(cluster):
        return False

    data_map = getattr(emoji, "EMOJI_DATA", None)
    if not data_map:
        return True  # 旧版本 emoji 库没有 EMOJI_DATA，退回旧行为

    data = data_map.get(cluster) or data_map.get(cluster[0])
    if not data:
        return True
    return data.get("status") == 2


class EmojiHandler:
    """Emoji 处理器 - 优先使用 Twemoji CDN，离线/失败时回退到本地彩色字体或占位图"""

    SEPARATOR_CHARS = '━─═—_-~·•'

    # Twemoji CDN 源（按可用性排序）
    # - jdecked/twemoji 是 twitter/twemoji 归档后的维护镜像（v15.1，覆盖 Emoji 15）
    # - twemoji.maxcdn.com 已下线，对缺失文件返回 200 + "Hello World!!" 文本，必须移除
    CDN_BASES = [
        "https://cdn.jsdelivr.net/gh/jdecked/twemoji@v15.1.0/assets/72x72",
        "https://abs.twimg.com/emoji/v2/72x72",
        "https://cdn.jsdelivr.net/gh/twitter/twemoji@v14.0.2/assets/72x72",
    ]

    def __init__(self, font_dir: Path = None, cache_dir: Path = None,
                 timeout: int = 10, failed_ttl: int = 3600,
                 emoji_mode: str = "auto",
                 fallback_font_provider: Optional[Callable[[int], Optional[ImageFont.FreeTypeFont]]] = None):
        """
        初始化 Emoji 处理器

        Args:
            font_dir: 字体目录（保留兼容性，未使用）
            cache_dir: Emoji 磁盘缓存目录，默认为插件根目录下的 .emoji-cache
            timeout: 下载超时时间（秒），默认 10 秒
            failed_ttl: 失败缓存 TTL（秒），默认 3600 秒
            emoji_mode: cdn/auto/font，见 _conf_schema.json 说明
            fallback_font_provider: 返回指定 size 彩色 emoji 字体的回调；在 auto/font 模式下使用
        """

        # 确定缓存目录
        if cache_dir is None and font_dir is not None:
            cache_dir = font_dir.parent / ".emoji-cache"
        elif cache_dir is None:
            cache_dir = Path.cwd() / ".emoji-cache"

        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)

        self._timeout = timeout
        self._failed_ttl = failed_ttl

        mode = str(emoji_mode).lower().strip()
        if mode not in {"cdn", "auto", "font"}:
            logger.warning(f"[Emoji] 未知 emoji_mode '{emoji_mode}'，使用默认值 auto")
            mode = "auto"
        self._mode = mode
        self._fallback_font_provider = fallback_font_provider

        self._cache: OrderedDict[str, Image.Image] = OrderedDict()
        self._cache_max_items = 512

        # 失败缓存：内存 + 持久化 JSON
        self._failed: Dict[str, float] = {}
        self._failed_file = self._cache_dir / "failed.json"
        self._failed_cleanup_interval = max(120, min(self._failed_ttl, 3600))
        self._last_failed_cleanup = 0.0
        self._load_failed_cache()

        # 仅内存的“短时失败”缓存：网络抖动不应像 404 一样粘住一小时
        self._transient: Dict[str, float] = {}
        self._transient_ttl = max(30, min(self._failed_ttl, 120))

        # 占位图按尺寸缓存
        self._placeholders: Dict[int, Image.Image] = {}

        # 本地 72x72 资产包：任意 emoji_size 都由它缩放而来，避免按尺寸重复下载
        self._raw_dir = self._cache_dir / RAW_DIR_NAME
        self._raw_pack_checked = False
        self._font_dir = Path(font_dir) if font_dir is not None else None

    @property
    def use_fallback_font(self) -> bool:
        """当前模式是否允许使用本地彩色 emoji 字体兜底"""
        return self._mode in {"auto", "font"}

    @property
    def mode(self) -> str:
        return self._mode

    def split_text(self, text: str) -> List[TextSegment]:
        """将文本拆分为普通文字和 emoji（使用 grapheme cluster 分词）"""
        result = []
        plain_buf: List[str] = []

        for cluster in grapheme.graphemes(text):
            if _is_emoji_presentation(cluster):
                if plain_buf:
                    result.extend(self._split_separators("".join(plain_buf)))
                    plain_buf = []
                result.append(TextSegment(text=cluster, is_emoji=True))
            else:
                plain_buf.append(cluster)

        if plain_buf:
            result.extend(self._split_separators("".join(plain_buf)))

        return result

    def _split_separators(self, text: str) -> List[TextSegment]:
        """拆分连续分隔符"""
        if not text:
            return []

        result = []
        i = 0
        while i < len(text):
            char = text[i]
            j = i + 1
            while j < len(text) and text[j] == char:
                j += 1

            if j - i >= 3 and char in self.SEPARATOR_CHARS:
                result.append(TextSegment(text=text[i:j], no_wrap=True))
            else:
                result.append(TextSegment(text=text[i:j]))
            i = j
        return result

    def _ensure_raw_pack(self) -> Optional[Path]:
        """确保本地 72x72 资产包可用：优先已有 raw 目录，其次解压内置 zip。

        zip 内的文件会被摊平到 raw 目录，这样按 <codepoints>.png 直接命中。
        """
        if self._raw_pack_checked:
            return self._raw_dir if self._raw_dir.is_dir() else None
        self._raw_pack_checked = True

        try:
            if self._raw_dir.is_dir() and any(self._raw_dir.iterdir()):
                return self._raw_dir
        except OSError:
            pass

        zip_candidates: List[Path] = []
        if self._font_dir is not None:
            zip_candidates.append(self._font_dir / RAW_PACK_NAME)
        zip_candidates.append(self._cache_dir.parent / "ziti" / RAW_PACK_NAME)

        for zip_path in zip_candidates:
            if not zip_path.is_file():
                continue
            import zipfile
            try:
                self._raw_dir.mkdir(parents=True, exist_ok=True)
                extracted = 0
                with zipfile.ZipFile(zip_path) as zf:
                    for info in zf.infolist():
                        name = Path(info.filename).name
                        if info.is_dir() or not name.lower().endswith(".png"):
                            continue
                        with zf.open(info) as src, open(self._raw_dir / name, "wb") as dst:
                            dst.write(src.read())
                        extracted += 1
                logger.info(f"[Emoji] 解压内置 emoji 资产包: {zip_path.name} ({extracted} 个) -> {self._raw_dir}")
                return self._raw_dir
            except Exception as e:
                logger.warning(f"[Emoji] 解压内置 emoji 资产包失败: {zip_path} - {e}")

        logger.debug("[Emoji] 未找到本地 emoji 资产包，回退到 CDN")
        return None

    def _load_from_raw(self, emoji_text: str, size: int) -> Optional[Image.Image]:
        """从本地资产包取 72x72 原图并缩放到目标尺寸（任意尺寸复用同一张图）。"""
        raw_dir = self._ensure_raw_pack()
        if raw_dir is None:
            return None

        for name in emoji_asset_names(emoji_text):
            path = raw_dir / f"{name}.png"
            if not path.is_file():
                continue
            try:
                with Image.open(path) as raw:
                    img = raw.convert("RGBA").resize((size, size), Image.LANCZOS)
            except Exception as e:
                logger.warning(f"[Emoji] 资产包文件损坏，已移除: {path.name} - {e}")
                try:
                    path.unlink()
                except OSError:
                    pass
                continue

            codepoints = '_'.join(f'{ord(c):04X}' for c in emoji_text)
            self._remember_cache(f"{emoji_text}_{size}", img)
            try:
                img.save(self._cache_dir / f"{codepoints}_{size}.png", "PNG")
            except Exception:
                pass
            logger.debug(f"[Emoji] 资产包命中: {path.name} -> {size}px")
            return img.copy()

        return None

    def render_emoji(self, emoji_text: str, size: int,
                     fallback_font: Optional[ImageFont.FreeTypeFont] = None) -> Optional[Image.Image]:
        """获取 emoji 图片，支持 CDN、本地字体、占位图多级兜底"""

        if not emoji_text:
            return None

        cache_key = f"{emoji_text}_{size}"
        now = time.time()

        if now - self._last_failed_cleanup >= self._failed_cleanup_interval:
            self._cleanup_failed_cache(now)

        # 1. 内存缓存
        if cache_key in self._cache:
            logger.debug(f"[Emoji] 内存缓存命中: {cache_key}")
            self._cache.move_to_end(cache_key)
            return self._cache[cache_key].copy()

        # 1.5 本地资产包（纯本地、离线可用，任意尺寸缩放复用）
        raw_image = self._load_from_raw(emoji_text, size)
        if raw_image is not None:
            return raw_image

        # font 模式：完全不走网络
        if self._mode == "font":
            return self._degrade(emoji_text, size, fallback_font)

        # 2. 失败缓存检查：永久失败（404）与网络类失败（短 TTL）分开
        failed_time = self._failed.get(emoji_text)
        if failed_time is not None and now - failed_time < self._failed_ttl:
            logger.debug(f"[Emoji] 永久失败缓存命中: {repr(emoji_text)} (TTL 未过期)")
            return self._degrade(emoji_text, size, fallback_font)

        transient_time = self._transient.get(emoji_text)
        if transient_time is not None and now - transient_time < self._transient_ttl:
            logger.debug(f"[Emoji] 短时失败缓存命中: {repr(emoji_text)}")
            return self._degrade(emoji_text, size, fallback_font)

        # 3. 磁盘缓存
        codepoints = '_'.join(f'{ord(c):04X}' for c in emoji_text)
        cache_filename = f"{codepoints}_{size}.png"
        cache_file_path = self._cache_dir / cache_filename

        if cache_file_path.exists():
            try:
                with open(cache_file_path, 'rb') as f:
                    img = Image.open(f).convert("RGBA").resize((size, size), Image.LANCZOS)
                self._remember_cache(cache_key, img)
                logger.debug(f"[Emoji] 磁盘缓存命中: {cache_file_path}")
                return img.copy()
            except Exception as e:
                logger.warning(f"[Emoji] 磁盘缓存读取失败: {cache_file_path} - {e}")

        # 4. CDN 下载
        urls = self._get_twemoji_urls(emoji_text)
        last_error = None
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}

        only_404 = True

        for url in urls:
            try:
                req = Request(url, headers=headers)
                with urlopen(req, timeout=self._timeout) as response:
                    img_data = response.read()
                # 有的 CDN 对缺失文件返回 200 + 文本，必须校验后才能落盘
                if not is_valid_image_bytes(img_data):
                    last_error = ValueError(f"响应不是有效图片: {url}")
                    logger.debug(f"[Emoji] CDN 返回非图片内容，已忽略: {url}")
                    continue
                img = Image.open(BytesIO(img_data)).convert("RGBA").resize((size, size), Image.LANCZOS)

                # 下载成功：清掉失败标记，避免“恢复后仍然出占位图”
                if self._failed.pop(emoji_text, None) is not None:
                    self._save_failed_cache(now)
                self._transient.pop(emoji_text, None)

                self._remember_cache(cache_key, img)
                try:
                    img.save(cache_file_path, "PNG")
                    logger.debug(f"[Emoji] 磁盘缓存写入成功: {cache_file_path}")
                except Exception as e:
                    logger.warning(f"[Emoji] 磁盘缓存写入失败: {cache_file_path} - {e}")

                return img.copy()
            except Exception as e:
                last_error = e
                if not (isinstance(e, HTTPError) and getattr(e, "code", None) == 404):
                    only_404 = False
                logger.debug(f"[Emoji] CDN 下载失败: {url} - {e}")
                continue

        # 5. 记录失败：仅当所有源都返回 404 才视为永久缺失；其余按短 TTL 重试
        codepoints_str = ' '.join(f'U+{ord(c):04X}' for c in emoji_text)
        if only_404:
            logger.warning(f"[Emoji] 获取失败(永久): {repr(emoji_text)} ({codepoints_str}) - {last_error}")
            self._failed[emoji_text] = now
            self._save_failed_cache(now)
        else:
            logger.warning(f"[Emoji] 获取失败(临时): {repr(emoji_text)} ({codepoints_str}) - {last_error}")
            self._transient[emoji_text] = now

        # 6. 本地字体兜底 / 占位图 / cdn 模式返回 None
        return self._degrade(emoji_text, size, fallback_font)

    # ------------------------------------------------------------------ #
    # 本地字体 / 占位图辅助
    # ------------------------------------------------------------------ #

    def _degrade(self, emoji_text: str, size: int,
                 fallback_font: Optional[ImageFont.FreeTypeFont]) -> Optional[Image.Image]:
        """网络路径不可用时的降级：本地彩色字体 → 占位图（cdn 模式返回 None）。"""
        if self._mode in {"auto", "font"}:
            img = self._try_font_fallback(emoji_text, size, fallback_font)
            if img is not None:
                return img.copy()
            return self._get_placeholder(size).copy()
        return None

    def _try_font_fallback(self, emoji_text: str, size: int,
                           fallback_font: Optional[ImageFont.FreeTypeFont]) -> Optional[Image.Image]:
        """尝试使用本地彩色 emoji 字体渲染"""
        font = fallback_font
        if font is None and self._fallback_font_provider:
            font = self._fallback_font_provider(size)
        if font is None:
            return None
        return self._render_with_font(emoji_text, size, font)

    def _render_with_font(self, emoji_text: str, size: int,
                          font: ImageFont.FreeTypeFont) -> Optional[Image.Image]:
        """把 emoji 字符用彩色字体居中画到 size×size 透明画布上"""
        try:
            try:
                width = int(font.getlength(emoji_text))
            except Exception:
                bbox = font.getbbox(emoji_text)
                width = (bbox[2] - bbox[0]) if bbox else size

            metrics = font.getmetrics()
            if metrics:
                ascent, descent = metrics
                height = ascent + descent
            else:
                height = size

            # 位图 emoji 字体（CBDT/CBLC，如 NotoColorEmoji）只能按固定 strike 尺寸加载，
            # 因此先画到原生尺寸画布，再缩放到目标尺寸，避免直接按目标尺寸加载失败或被裁切。
            native = int(getattr(font, "size", size) or size)
            canvas_size = max(size, native)
            img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)

            x = max(0, (canvas_size - width) // 2)
            y = max(0, (canvas_size - height) // 2)

            draw.text((x, y), emoji_text, font=font, embedded_color=True)
            if canvas_size != size:
                img = img.resize((size, size), Image.LANCZOS)
            return img
        except Exception as e:
            logger.debug(f"[Emoji] 本地字体渲染失败: {repr(emoji_text)} - {e}")
            return None

    def _get_placeholder(self, size: int) -> Image.Image:
        """生成中性占位块（保持布局占位，但不再画"?"）。

        以前这里画一个问号，用户会误以为是主字体缺字形；实际上它是 emoji
        图片没取到时的兜底块。改用半透明灰块，只表达“这里是一张缺失的图”。
        """
        if size in self._placeholders:
            return self._placeholders[size]

        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        pad = max(1, size // 10)
        radius = max(2, size // 6)
        fill = (150, 150, 150, 26)
        outline = (150, 150, 150, 90)
        line_width = max(1, size // 22)

        draw.rounded_rectangle(
            [pad, pad, size - pad, size - pad],
            radius=radius,
            fill=fill,
            outline=outline,
            width=line_width,
        )

        self._placeholders[size] = img
        return img

    # ------------------------------------------------------------------ #
    # 失败缓存持久化
    # ------------------------------------------------------------------ #

    def _load_failed_cache(self):
        """从 failed.json 加载失败记录"""
        if not self._failed_file.exists():
            return
        try:
            with open(self._failed_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            entries = data.get("entries", {})
            now = time.time()
            loaded: Dict[str, float] = {}
            for k, ts in entries.items():
                if isinstance(ts, (int, float)) and now - float(ts) < self._failed_ttl:
                    loaded[str(k)] = float(ts)
            self._failed = loaded
            logger.info(f"[Emoji] 已加载持久失败缓存: {len(self._failed)} 条")
        except Exception as e:
            logger.warning(f"[Emoji] 加载失败缓存失败: {e}")

    def _save_failed_cache(self, now: float):
        """将失败记录写回 failed.json"""
        try:
            tmp = self._failed_file.with_suffix(".json.tmp")
            data = {"version": 1, "entries": self._failed}
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            tmp.replace(self._failed_file)
        except Exception as e:
            logger.warning(f"[Emoji] 保存失败缓存失败: {e}")

    def _cleanup_failed_cache(self, now: float):
        """清理过期失败记录并持久化"""
        expired = [k for k, ts in self._failed.items() if now - ts >= self._failed_ttl]
        if expired:
            for key in expired:
                self._failed.pop(key, None)
            self._save_failed_cache(now)
        self._last_failed_cleanup = now

    # ------------------------------------------------------------------ #
    # CDN URL 生成
    # ------------------------------------------------------------------ #

    def _get_twemoji_urls(self, emoji_text: str) -> list:
        """生成所有可能的 Twemoji URL（格式优先，其次换源）"""
        urls = []
        for name in emoji_asset_names(emoji_text):
            for base in self.CDN_BASES:
                urls.append(f"{base}/{name}.png")
        return urls

    def _remember_cache(self, key: str, image: Image.Image):
        """记录内存缓存并控制上限"""
        self._cache[key] = image
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_max_items:
            self._cache.popitem(last=False)
