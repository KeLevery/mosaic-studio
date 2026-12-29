"""打码工坊草稿。保存编辑参数和原图位置，不复制原图或导出目录。"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile

from mosaic_core import MAX_STROKE_RADIUS, MIN_STROKE_RADIUS, Stroke
import mosaic_accents as hearts
import mosaic_manga as manga
import mosaic_ink as ink
import mosaic_glyphs as glyphs


SUFFIX = ".mosaic.json"
FORMAT = "mosaic-studio/1"
MAX_SIZE = 64 * 1024 * 1024


def stamp(path: Path):
    st = path.stat()
    return st.st_size, st.st_mtime_ns


def _reference(src, folder):
    try:
        return os.path.relpath(src, folder)
    except ValueError:  # 不同盘符
        return str(src.absolute())


def save(path, files, index, edits, source_stamps):
    """把已提交的画布状态写入同目录临时文件，写完后再替换旧草稿。"""
    if not path.name.lower().endswith(SUFFIX) or path in files:
        raise ValueError(f"请用 {SUFFIX} 作为文件后缀")
    pages = []
    for src in files:
        current = stamp(src)
        if src in source_stamps and current != source_stamps[src]:
            raise ValueError(f"原图已变化，无法确认图层是否仍对齐。请检查 {src.name}")
        page = {"file": _reference(src, path.parent), "stamp": current}
        if src in edits:
            state, _, _, seq = edits[src]
            page.update(layers=state[0], active=state[1], texts=state[2], seq=seq)
        pages.append(page)
    payload = {"format": FORMAT, "index": index, "pages": pages}
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         suffix=".tmp", delete=False) as f:
            temp = Path(f.name)
            json.dump(payload, f, ensure_ascii=False, allow_nan=False,
                      default=vars, separators=(",", ":"))
            if f.tell() > MAX_SIZE:
                raise ValueError("草稿超过 64 MB，请分组保存")
            f.flush()
            os.fsync(f.fileno())
        temp.replace(path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def _number(value, lo=-1e7, hi=1e7):
    if type(value) not in (int, float) or not math.isfinite(value) or not lo <= value <= hi:
        raise ValueError("草稿中的坐标或参数无效")
    return value


def _decode_stroke(data):
    s = Stroke(**data)
    if s.effect not in ("pixel", "blur", "erase", "black") or s.shape not in ("rect", "free"):
        raise ValueError("无法识别草稿中的笔迹")
    if not s.points or (s.shape == "rect" and len(s.points) != 2):
        raise ValueError("笔迹缺少坐标")
    s.points = [(_number(x), _number(y)) for x, y in s.points]
    if s.shape == "free":
        s.points = tuple(s.points)
    _number(s.radius, MIN_STROKE_RADIUS, MAX_STROKE_RADIUS)
    _number(s.block, 2, 128)
    _number(s.feather, 0, 100)
    _number(s.blur, 0, 100)
    if s.placement is not None:
        x, y, w, h, a = s.placement
        minimum = min(1., 2 * s.radius) if s.shape == "free" else 1.
        s.placement = (_number(x), _number(y), _number(w, minimum), _number(h, minimum), _number(a))
    return s


def _decode_edit(page, text_defaults):
    layers = []
    for layer in page["layers"]:
        if not isinstance(layer["name"], str) or not isinstance(layer["visible"], bool):
            raise ValueError("草稿中的图层数据无效")
        layers.append(dict(name=layer["name"], visible=layer["visible"], z=_number(layer["z"]),
                           strokes=[_decode_stroke(s) for s in layer["strokes"]]))
    active, seq = page["active"], page["seq"]
    if type(active) is not int or not 0 <= active < len(layers) or type(seq) is not int:
        raise ValueError("草稿中的图层顺序无效")
    texts = page["texts"]
    if not isinstance(texts, list):
        raise ValueError("文字图层格式无效")
    for t in texts:
        if not isinstance(t, dict):
            raise ValueError("无法读取文字图层")
        t.setdefault("brush_ink", False)
        t.setdefault("ink_kind", "classic")
        t.setdefault("ink_flow", "auto")
        t.setdefault("ink_seed", 0)
        if not isinstance(t.get("text"), str):
            raise ValueError("文字图层内容无效")
        t["glyph_edits"] = glyphs.decode(t.get("glyph_edits", ()), t["text"])
        t.setdefault("manga_style", "")
        t.setdefault("manga_amount", 100)
        t.setdefault("manga_marks", True)
        t.setdefault("manga_palette", "original")
        t["accent_edits"] = hearts.decode(t.get("accent_edits", hearts.DEFAULT))
        for name, default in text_defaults.items():
            v = t[name]
            if type(default) in (int, float):
                _number(v)
            elif not isinstance(v, type(default)):
                raise ValueError("文字样式参数无效")
        _number(t["size"], 1, 400)
        if t["ink_kind"] not in ink.PENS or t["ink_flow"] not in ink.FLOWS:
            raise ValueError("草稿中的手写笔型或排版方式无效")
        if type(t["ink_seed"]) is not int or not 0 <= t["ink_seed"] <= ink.MAX_SEED:
            raise ValueError("草稿中的笔迹编号无效")
        if t["manga_style"] and t["manga_style"] not in manga.LOOKS:
            raise ValueError("无法识别草稿里的日漫字效")
        if t["manga_palette"] not in manga.PALETTES:
            raise ValueError("无法识别草稿里的字效配色")
        if type(t["manga_amount"]) is not int or not 0 <= t["manga_amount"] <= manga.MAX_AMOUNT:
            raise ValueError("草稿中的字效强度无效")
        _number(t["spacing"], 65, 200)
        _number(t["tilt"], 0, 35)
        if any(type(t[name]) is not int for name in ("tilt", "spacing", "chars")):
            raise ValueError("草稿中的文字间距或角度无效")
        _number(t["chars"], 1, 100000)
        _number(t["stroke_w"], 0, 100)
        _number(t["bubble_w"], 0, 100)
    return (layers, active, texts), [], [], seq


def load(path, extensions, text_defaults):
    """全部验证成功后才把新一组数据交给画布，不读取草稿中的输出设置。"""
    if path.stat().st_size > MAX_SIZE:
        raise ValueError("草稿超过 64 MB")
    doc = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError("请选择打码工坊保存的草稿")
    files, edits, stamps = [], {}, {}
    for page in doc["pages"]:
        ref = page["file"]
        if not isinstance(ref, str) or ref.startswith(("\\\\", "//")):
            raise ValueError("请使用本地原图")
        src = Path(os.path.abspath(path.parent / ref))
        if src.suffix.lower() not in extensions or src in stamps:
            raise ValueError("草稿含重复图片或不支持的图片格式")
        actual = stamp(src)
        if tuple(page["stamp"]) != actual:
            raise ValueError(f"原图已变化，未载入草稿。请恢复原图后再试。\n{src}")
        stamps[src] = actual
        if "layers" in page:
            edits[src] = _decode_edit(page, text_defaults)
        files.append(src)
    index = doc["index"]
    if type(index) is not int or not 0 <= index < len(files):
        raise ValueError("草稿缺少图片或页码无效")
    return files, index, edits, stamps
