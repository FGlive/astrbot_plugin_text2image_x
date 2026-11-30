"""一次性预取全量 Twemoji emoji 资产（72x72），让 emoji 渲染不再依赖网络。

用法：
    python tools/prefetch_emoji.py                    # 增量补齐到 .emoji-cache/raw/
    python tools/prefetch_emoji.py --check            # 只统计覆盖率，不下载
    python tools/prefetch_emoji.py --zip ziti/twemoji-72x72.zip
                                                      # 打包离线资产包（随插件分发，首用自动解压）
    python tools/prefetch_emoji.py --limit 50 --workers 8   # 冒烟测试

覆盖集合来自 emoji.EMOJI_DATA 中 status == 2 的簇，即插件真正会走 emoji 渲染路径的那批字符
（含旗帜、ZWJ、键帽、肤色修饰等组合序列）。下载会校验 PNG，避免把 CDN 的假 200（例如已下线
的 twemoji.maxcdn.com 返回 "Hello World!!" 文本）写进缓存。
"""

import argparse
import json
import sys
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import emoji as emoji_lib  # noqa: E402

from core.emoji import EmojiHandler, RAW_PACK_NAME, emoji_asset_names, is_valid_image_bytes  # noqa: E402

CDN_BASES = EmojiHandler.CDN_BASES

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) astrbot-text2image-x"
DEFAULT_CACHE_DIR = PLUGIN_ROOT / ".emoji-cache" / "raw"


def fully_qualified_clusters():
    """插件会渲染的 emoji 簇全集（fully-qualified）"""
    return sorted(key for key, value in emoji_lib.EMOJI_DATA.items() if value.get("status") == 2)


def find_existing(raw_dir, names):
    for name in names:
        path = raw_dir / f"{name}.png"
        if path.is_file() and path.stat().st_size > 0:
            return name
    return None


def fetch_one(cluster, raw_dir, timeout, attempts):
    """下载单个簇；返回 (状态, 命中的文件名)"""
    names = emoji_asset_names(cluster)
    hit = find_existing(raw_dir, names)
    if hit is not None:
        return ("cached", hit)

    for _ in range(attempts):
        for name in names:
            for base in CDN_BASES:
                url = f"{base}/{name}.png"
                try:
                    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(request, timeout=timeout) as response:
                        data = response.read()
                except Exception:
                    continue
                if not is_valid_image_bytes(data):
                    continue
                try:
                    (raw_dir / f"{name}.png").write_bytes(data)
                except OSError:
                    continue
                return ("ok", name)
    return ("fail", None)


def main(argv=None):
    parser = argparse.ArgumentParser(description="预取全量 Twemoji emoji 资产")
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR),
                        help="资产包目录（默认 <插件>/.emoji-cache/raw）")
    parser.add_argument("--workers", type=int, default=24, help="并发线程数（默认 24）")
    parser.add_argument("--timeout", type=int, default=15, help="单请求超时秒数（默认 15）")
    parser.add_argument("--attempts", type=int, default=2, help="每个簇的轮次（默认 2）")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个簇（调试用）")
    parser.add_argument("--check", action="store_true", help="只检查覆盖率，不下载")
    parser.add_argument("--zip-only", action="store_true", help="不下载，直接把现有资产打包")
    parser.add_argument("--zip", default="", help=f"打包成资产包（例如 ziti/{RAW_PACK_NAME}）")
    parser.add_argument("--quiet", action="store_true", help="只在结束时输出汇总")
    args = parser.parse_args(argv)

    raw_dir = Path(args.cache_dir)
    clusters = fully_qualified_clusters()
    if args.limit:
        clusters = clusters[:args.limit]

    if args.zip_only:
        files = sorted(raw_dir.glob("*.png")) if raw_dir.is_dir() else []
        if not files:
            print(f"[prefetch] 目录为空，无法打包: {raw_dir}")
            return 1
        if not args.zip:
            print("[prefetch] --zip-only 需要同时指定 --zip <路径>")
            return 1
        zip_path = Path(args.zip)
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for path in files:
                archive.write(path, arcname=path.name)
        print(f"[prefetch] 已打包 {len(files)} 个文件 -> {zip_path} "
              f"({zip_path.stat().st_size / 1048576:.2f} MB)")
        return 0

    if args.check:
        missing = [c for c in clusters if find_existing(raw_dir, emoji_asset_names(c)) is None]
        files = list(raw_dir.glob("*.png")) if raw_dir.is_dir() else []
        print(json.dumps({
            "clusters": len(clusters),
            "covered": len(clusters) - len(missing),
            "missing": len(missing),
            "raw_files": len(files),
            "raw_bytes": sum(p.stat().st_size for p in files),
            "missing_samples": ["-".join("%x" % ord(ch) for ch in c) for c in missing[:10]],
        }, ensure_ascii=False))
        return 0

    raw_dir.mkdir(parents=True, exist_ok=True)
    print(f"[prefetch] 目标目录: {raw_dir}，簇数: {len(clusters)}，线程: {args.workers}")

    started = time.time()
    downloaded = cached = failed = 0
    downloaded_bytes = 0
    failures = []
    done = 0

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for status, name in pool.map(
            lambda c: fetch_one(c, raw_dir, args.timeout, args.attempts), clusters
        ):
            done += 1
            if status == "ok":
                downloaded += 1
                if name:
                    try:
                        downloaded_bytes += (raw_dir / f"{name}.png").stat().st_size
                    except OSError:
                        pass
            elif status == "cached":
                cached += 1
            else:
                failed += 1
                failures.append(name)
            if not args.quiet and done % 200 == 0:
                print(f"[prefetch] {done}/{len(clusters)} 新下载={downloaded} 已有={cached} 失败={failed} "
                      f"用时={time.time() - started:.0f}s", flush=True)

    files = list(raw_dir.glob("*.png"))
    summary = {
        "clusters": len(clusters),
        "downloaded": downloaded,
        "cached": cached,
        "failed": failed,
        "downloaded_bytes": downloaded_bytes,
        "raw_files": len(files),
        "raw_bytes": sum(p.stat().st_size for p in files),
        "elapsed_s": round(time.time() - started, 1),
    }
    print("[prefetch] " + json.dumps(summary, ensure_ascii=False))

    if args.zip:
        zip_path = Path(args.zip)
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for path in sorted(files):
                archive.write(path, arcname=path.name)
        print(f"[prefetch] 已打包 {len(files)} 个文件 -> {zip_path} "
              f"({zip_path.stat().st_size / 1048576:.2f} MB)")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
