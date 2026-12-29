"""mosaic_core.py — 打码笔迹数据结构与 PNG 文本块工具（无 GUI 依赖）

对外接口：
    Stroke                 一笔涂抹 / 框选 / 擦除的数据
    read_png_text_chunks() 读取 PNG 里的 tEXt/zTXt/iTXt 块
    inject_text_chunks()   把文本块注入到新 PNG
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

PNG_SIG = b"\x89PNG\r\n\x1a\n"
PNG_TEXT_TYPES = {b"tEXt", b"zTXt", b"iTXt"}

# 面板显示屏幕半径，笔迹保存原图半径。2000% 下最小为 4 / 20，
# 超长图适应窗口时可能比滚轮缩放的 5% 下限还小。
MIN_STROKE_RADIUS = 0.2
MAX_STROKE_RADIUS = 100_000.0


def stroke_radius(value: float) -> float:
    return max(MIN_STROKE_RADIUS, min(MAX_STROKE_RADIUS, value))


@dataclass
class Stroke:
    """一笔打码或擦除。points 使用原图像素坐标；shape='rect' 时为对角两点。"""

    effect: str = "pixel"                 # "pixel" 块状马赛克 / "blur" 高斯模糊 / "black" 羽化黑幕（纯黑遮罩）/ "erase" 橡皮擦
    points: list[tuple[float, float]] | tuple[tuple[float, float], ...] = field(default_factory=list)
    radius: float = 20.0                  # 笔刷半径（原图像素）
    block: int = 12                       # 块大小，仅 pixel 有效
    blur: float = 16.0                    # 模糊半径，仅 blur 有效
    feather: float = 0.0                  # 羽化 0~100%（笔刷/框选边缘柔和程度）
    shape: str = "free"                   # "free" 自由涂抹 / "rect" 矩形框选
    # 黑幕的目标中心、宽高和顺时针角度。保留原始笔迹，反复调整不会逐次损失画质。
    placement: tuple[float, float, float, float, float] | None = None

    def copy(self) -> "Stroke":
        points = self.points if isinstance(self.points, tuple) else list(self.points)
        return Stroke(self.effect, points, self.radius, self.block, self.blur,
                      self.feather, self.shape, self.placement)


# --------------------------------------------------------------------------- PNG 元数据

def _png_chunks(data: bytes):
    if not data.startswith(PNG_SIG):
        return []
    out, pos = [], 8
    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            break
        out.append((ctype, data[pos:end]))
        pos = end
        if ctype == b"IEND":
            break
    return out


def read_png_text_chunks(path: Path) -> list[bytes]:
    """取出原图里的文本块（ComfyUI 的 prompt / workflow 就在这）。"""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return []
    return [chunk for ctype, chunk in _png_chunks(data) if ctype in PNG_TEXT_TYPES]


def inject_text_chunks(new_png: bytes, text_chunks: list[bytes]) -> bytes:
    """把文本块插到 IHDR 之后。"""
    if not text_chunks or not new_png.startswith(PNG_SIG):
        return new_png
    out = bytearray(new_png[:8])
    for idx, (_ctype, chunk) in enumerate(_png_chunks(new_png)):
        out += chunk
        if idx == 0:
            for tc in text_chunks:
                out += tc
    return bytes(out)
