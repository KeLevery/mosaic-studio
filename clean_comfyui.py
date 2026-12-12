#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键去除图片中的 ComfyUI / Stable Diffusion 生成信息。
去除内容：提示词(prompt)、工作流(workflow)、EXIF、XMP、注释等元数据。
支持格式：PNG / JPG / JPEG / WEBP
特点：纯 Python 标准库，无需 pip 安装任何依赖；默认不改动原图。

用法示例：
    python clean_comfyui.py                      # 处理当前目录及子目录所有图片
    python clean_comfyui.py 图片.png 文件夹路径   # 处理指定文件/文件夹（可拖到 bat 上）
    python clean_comfyui.py --inplace 图片.png   # 原地覆盖原图
    python clean_comfyui.py --output D:/out 图   # 统一输出到指定目录
    python clean_comfyui.py --dry-run 文件夹     # 只预览，不写文件
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

EXTS = {".png", ".jpg", ".jpeg", ".webp"}
OUT_DIR_NAME = "已清理"

# PNG 中需要去掉的 ancillary chunk（prompt / workflow 都在 tEXt 里）
PNG_META_CHUNKS = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}
PNG_SIG = b"\x89PNG\r\n\x1a\n"


def clean_png(data: bytes) -> tuple[bytes, list[str]]:
    """去掉 PNG 的文本/EXIF/时间块，保留图像数据与颜色配置。"""
    if not data.startswith(PNG_SIG):
        raise ValueError("不是有效的 PNG 文件")

    out = bytearray(PNG_SIG)
    removed: list[str] = []
    pos = 8
    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise ValueError("PNG 数据块长度异常，文件可能损坏")
        chunk = data[pos:end]
        if ctype in PNG_META_CHUNKS:
            removed.append(ctype.decode("ascii"))
        else:
            out += chunk  # 原始字节直接复制，CRC 天然有效
        pos = end
        if ctype == b"IEND":
            break
    return bytes(out), removed


def clean_jpeg(data: bytes) -> tuple[bytes, list[str]]:
    """去掉 JPEG 的 APPn/COM 段（EXIF、XMP、软件备注等），保留 ICC 色彩配置。"""
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("不是有效的 JPEG 文件")

    out = bytearray(data[:2])
    removed: list[str] = []
    pos, n = 2, len(data)
    standalone = {0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8}

    while pos + 1 < n:
        if data[pos] != 0xFF:
            break  # 已进入扫描数据区
        seg_start = pos
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1

        if marker == 0x00 or marker in standalone:
            out += data[seg_start:pos]
            continue
        if pos + 2 > n:
            break
        seglen = struct.unpack(">H", data[pos : pos + 2])[0]
        seg_end = pos + seglen  # 长度字段本身占 2 字节
        if seg_end > n or seglen < 2:
            raise ValueError("JPEG 段长度异常，文件可能损坏")

        if 0xE0 <= marker <= 0xEF or marker == 0xFE:
            # APP2 里如果是 ICC_PROFILE 就保留，避免偏色
            if marker == 0xE2 and data[pos + 2 : pos + 12] == b"ICC_PROFILE":
                out += data[seg_start:seg_end]
            else:
                removed.append(f"APP{marker - 0xE0:X}" if marker != 0xFE else "COM")
        else:
            out += data[seg_start:seg_end]

        pos = seg_end
        if marker == 0xDA:  # SOS：后面的扫描数据原样保留
            out += data[pos:]
            break
    return bytes(out), removed


def clean_webp(data: bytes) -> tuple[bytes, list[str]]:
    """去掉 WebP 容器里的 EXIF / XMP 块。"""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("不是有效的 WebP 文件")

    out = bytearray(data[:12])
    removed: list[str] = []
    pos, n = 12, len(data)
    while pos + 8 <= n:
        cid = data[pos : pos + 4]
        size = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        end = pos + 8 + size + (size & 1)  # 奇数长度需补齐
        if end > n:
            raise ValueError("WebP 块长度异常，文件可能损坏")
        if cid.strip() in (b"EXIF", b"XMP"):
            removed.append(cid.decode("ascii", "replace").strip())
        else:
            out += data[pos:end]
        pos = end
    out[4:8] = struct.pack("<I", len(out) - 8)  # 重写 RIFF 长度
    return bytes(out), removed


def clean_file(path: Path) -> tuple[bytes, list[str]]:
    data = path.read_bytes()
    suffix = path.suffix.lower()
    if suffix == ".png":
        return clean_png(data)
    if suffix in (".jpg", ".jpeg"):
        return clean_jpeg(data)
    if suffix == ".webp":
        return clean_webp(data)
    raise ValueError(f"不支持的格式: {suffix}")


def collect_images(inputs: list[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in inputs:
        p = Path(raw).expanduser()
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and f.suffix.lower() in EXTS and OUT_DIR_NAME not in f.parts:
                    if f.resolve() not in seen:
                        seen.add(f.resolve())
                        files.append(f)
        elif p.is_file() and p.suffix.lower() in EXTS:
            if p.resolve() not in seen:
                seen.add(p.resolve())
                files.append(p)
        else:
            print(f"[跳过] 不是图片或路径不存在: {p}")
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description="去除图片中的 ComfyUI/SD 元数据（提示词、工作流等）")
    parser.add_argument("paths", nargs="*", help="图片文件或文件夹，可多个；留空则处理当前目录")
    parser.add_argument("--inplace", action="store_true", help="原地覆盖原图（默认输出到「已清理」子文件夹）")
    parser.add_argument("--output", help="统一输出到指定目录")
    parser.add_argument("--dry-run", action="store_true", help="只预览会清理哪些内容，不写文件")
    args = parser.parse_args()

    inputs = args.paths if args.paths else ["."]
    files = collect_images(inputs)
    if not files:
        print("没有找到可处理的图片（支持 png/jpg/jpeg/webp）。")
        return 0

    out_root = Path(args.output).expanduser().resolve() if args.output else None
    used_names: set[str] = set()
    ok = failed = saved_total = 0

    print(f"共找到 {len(files)} 张图片\n")
    for src in files:
        try:
            cleaned, removed = clean_file(src)
            original_size = src.stat().st_size
            if not removed:
                print(f"[无需处理] {src.name} （未发现元数据）")
                continue

            if args.inplace:
                dst = src
            elif out_root:
                dst = out_root / src.name
                stem, suffix = dst.stem, dst.suffix
                i = 1
                while dst.name.lower() in used_names:
                    dst = out_root / f"{stem}_{i}{suffix}"
                    i += 1
                used_names.add(dst.name.lower())
            else:
                dst = src.parent / OUT_DIR_NAME / src.name

            label = ", ".join(sorted(set(removed)))
            saved = original_size - len(cleaned)
            saved_total += saved
            print(f"[已清理] {src.name}  去除: {label}  {original_size:,} → {len(cleaned):,} 字节 (省 {saved:,})")

            if not args.dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(cleaned)
                if args.inplace:
                    print(f"          已覆盖原图: {dst}")
                else:
                    print(f"          输出: {dst}")
            ok += 1
        except Exception as e:
            failed += 1
            print(f"[失败] {src}: {e}")

    mode = "预览" if args.dry_run else "完成"
    print(f"\n{mode}：成功 {ok} 张，失败 {failed} 张，共减少 {saved_total:,} 字节。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
