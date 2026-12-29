"""mosaic_engine.py — 基于 Qt 光栅引擎的打码渲染核心。

思路与 Krita / GIMP 的「效果层 + 蒙版」一致：
    1. 小范围操作只算笔迹附近的马赛克 / 高斯模糊，大面积操作复用整幅效果图；
    2. 每一笔只在蒙版上画「笔尖印章」（支持羽化），蒙版取 max 累积，不会越叠越硬；
    3. 打码层 = 下笔前的层  +  效果图 × 本笔蒙版，只重算脏矩形。
这样马赛克块永远对齐整图网格、块内取的是完整块的平均色，羽化边缘平滑过渡，
叠涂不会互相抹掉，拖动耗时只与新增的一小段有关。
"""
from __future__ import annotations

import math
from collections.abc import Callable

from PIL import Image, ImageDraw, ImageFilter
from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPen, QRadialGradient

from mosaic_core import MIN_STROKE_RADIUS
from mosaic_mask import MaskFrame

PREMUL = QImage.Format_ARGB32_Premultiplied
TILE = 256
TILE_LIMIT = 16       # 256×256 的预乘 RGBA 图块，每层最多约 4 MiB
MAX_DAB_RADIUS = 510  # 预渲染的 RGB32 笔尖最多 1023 × 1023，约 4 MiB


# --------------------------------------------------------------------------- 效果图

def pixelate_full(img: Image.Image, block: int) -> Image.Image:
    """全局网格马赛克：每个 block×block 块取块内平均色（按 alpha 加权，透明图不发黑边）。"""
    b = max(2, int(block))
    w, h = img.size
    # reduce() 是精确的 b×b 盒式平均（边缘不满一块时只平均实际像素），
    # 在预乘 alpha 空间做，透明边缘不会混出黑边
    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    small = rgba.convert("RGBa").reduce(b)
    big = small.resize((small.width * b, small.height * b), Image.NEAREST)
    return big.crop((0, 0, w, h)).convert("RGBA")


def blur_full(img: Image.Image, radius: float) -> Image.Image:
    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    return rgba.filter(ImageFilter.GaussianBlur(max(0.5, float(radius))))


def pil_to_premul(img: Image.Image) -> QImage:
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    q = QImage(img.tobytes("raw", "RGBA"), img.width, img.height, img.width * 4,
               QImage.Format_RGBA8888)
    return q.convertToFormat(PREMUL)


def qimage_to_pil(qimg: QImage) -> Image.Image:
    q = qimg.convertToFormat(QImage.Format_RGBA8888)
    return Image.frombuffer(
        "RGBA", (q.width(), q.height()), q.constBits(), "raw", "RGBA", q.bytesPerLine(), 1
    ).copy()


# --------------------------------------------------------------------------- 路径平滑

def _quad(p0, c, p1, step):
    """二次贝塞尔采样成折线（不含起点）。"""
    L = math.hypot(c[0] - p0[0], c[1] - p0[1]) + math.hypot(p1[0] - c[0], p1[1] - c[1])
    n = max(1, int(L / max(0.5, step)))
    out = []
    for i in range(1, n + 1):
        t = i / n
        u = 1 - t
        out.append((u * u * p0[0] + 2 * u * t * c[0] + t * t * p1[0],
                    u * u * p0[1] + 2 * u * t * c[1] + t * t * p1[1]))
    return out


def _mid(a, b):
    return ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)


# --------------------------------------------------------------------------- 引擎

class MosaicEngine:
    def __init__(self, base: Image.Image, shared_cache: dict[tuple, QImage] | None = None):
        # 采样源只读，多个图层可以复用画布的 RGBA 原图。
        self.base = base if base.mode == "RGBA" else base.convert("RGBA")
        self.w, self.h = self.base.size
        self.layer = QImage(self.w, self.h, PREMUL)
        self.layer.fill(0)
        # 文字、框选和矩形黑幕都不需要整幅自由笔刷蒙版。
        self._mask = None
        self._mask_rect = QRect()
        self._shared = shared_cache is not None
        self._fx_cache: dict[tuple, QImage] = shared_cache if shared_cache is not None else {}
        self._read_region: Callable[[QRect], Image.Image] | None = None
        self._tiles: dict[tuple, QImage] = {}
        self._before: dict[tuple[int, int], QImage] | None = None
        self._live = True
        self._s = None
        self._fx: QImage | None = None
        self._fx_off = (0, 0)
        self._pts: list[tuple[float, float]] = []
        self._carry = 0.0           # 印章间距的余量，保证跨段间距均匀
        self._last_dab = None
        self._dab_img: QImage | None = None
        self._dab_half = 0
        self._stroke_rect = QRect()
        self._full = QRect(0, 0, self.w, self.h)

    # ------------------------------------------------------------ 效果缓存
    def set_source(self, source: Image.Image, shared_cache: dict[tuple, QImage] | None = None,
                   *, read_region: Callable[[QRect], Image.Image] | None = None):
        """有下层内容时只在需要取样的区域合成，绝不把合成后的效果写入原图缓存。"""
        self.base = source if source.mode == "RGBA" else source.convert("RGBA")
        self._read_region = read_region
        self._tiles.clear()
        if read_region is not None:
            shared_cache = None
        if shared_cache is not None:
            self._fx_cache = shared_cache
            self._shared = True
        elif self._shared:
            # 脱离共享缓存，避免把原图共享缓存清空
            self._fx_cache = {}
            self._shared = False
        else:
            self._fx_cache.clear()

    def _source_region(self, x0, y0, x1, y1):
        if self._read_region is not None:
            return self._read_region(QRect(x0, y0, x1-x0, y1-y0))
        if x0 == y0 == 0 and (x1, y1) == (self.w, self.h):
            return self.base
        return self.base.crop((x0, y0, x1, y1))

    def use_regions(self):
        return self._read_region is not None or self.w*self.h > 1024*1024

    def effect_image(self, effect: str, block: int, blur: float) -> QImage:
        if effect == "black":
            key = ("black",)
        elif effect == "blur":
            key = ("blur", round(float(blur), 1))
        else:
            key = ("pixel", int(block))
        q = self._fx_cache.get(key)
        if q is None:
            if effect == "black":
                # 羽化黑幕：纯黑遮罩，只靠蒙版控制形状与羽化，不依赖原图像素
                q = QImage(self.w, self.h, PREMUL)
                q.fill(QColor(0, 0, 0, 255))
            else:
                source = self._source_region(0, 0, self.w, self.h)
                pil = blur_full(source, blur) if effect == "blur" else pixelate_full(source, block)
                q = pil_to_premul(pil)
            # 对高分辨率图片按字节限制缓存，至少保留当前效果。
            limit = min(6, max(1, (128 * 1024 * 1024) // max(1, q.sizeInBytes())))
            while len(self._fx_cache) >= limit:
                self._fx_cache.pop(next(iter(self._fx_cache)))
            self._fx_cache[key] = q
        return q

    def _stroke_dirty_rect(self, s) -> QRect:
        """估算单笔（自由涂抹或矩形框选）可能触及的图像范围。"""
        if not s.points:
            return QRect()
        xs = [p[0] for p in s.points]
        ys = [p[1] for p in s.points]
        if getattr(s, "shape", "free") == "rect":
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            feather = max(0.0, min(100.0, float(getattr(s, "feather", 0.0))))
            pad = int(math.ceil(max(1.0, feather * 0.35) * 2.5)) + 2 if feather > 0 else 2
        else:
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            pad = int(math.ceil(max(1.0, float(s.radius)))) + 4
        return QRect(
            int(math.floor(x0)) - pad,
            int(math.floor(y0)) - pad,
            int(math.ceil(x1)) - int(math.floor(x0)) + 2 * pad + 1,
            int(math.ceil(y1)) - int(math.floor(y0)) + 2 * pad + 1,
        ).intersected(self._full)

    def _local_effect(self, s, rect: QRect) -> tuple[QImage, tuple[int, int]]:
        """效果边界按整图对齐。高斯模糊向四周扩出完整滤波半径，避免局部取样产生接缝。"""
        if rect.isEmpty():
            return QImage(), (0, 0)
        if s.effect == "black":
            return self.effect_image("black", s.block, s.blur), (0, 0)
        key = ("blur", round(float(s.blur), 1)) if s.effect == "blur" else ("pixel", int(s.block))
        cached = self._fx_cache.get(key)
        if cached is not None:
            return cached, (0, 0)

        if s.effect == "blur":
            pad = int(math.ceil(max(1.0, float(s.blur)) * 3.0)) + 2
            x0 = max(0, rect.x() - pad)
            y0 = max(0, rect.y() - pad)
            x1 = min(self.w, rect.right() + 1 + pad)
            y1 = min(self.h, rect.bottom() + 1 + pad)
            if (x1 - x0) * (y1 - y0) >= self.w * self.h * 0.6:
                return self.effect_image(s.effect, s.block, s.blur), (0, 0)
            pil = blur_full(self._source_region(x0, y0, x1, y1), s.blur)
            return pil_to_premul(pil), (x0, y0)

        b = max(2, int(s.block))
        # 对齐到整图全局 block 网格，保证块位置与整图计算 100% 逐像素一致
        x0 = (rect.x() // b) * b
        y0 = (rect.y() // b) * b
        x1 = min(self.w, -(-(rect.right() + 1) // b) * b)
        y1 = min(self.h, -(-(rect.bottom() + 1) // b) * b)
        if (x1 - x0) * (y1 - y0) >= self.w * self.h * 0.6:
            return self.effect_image(s.effect, s.block, s.blur), (0, 0)
        pil = pixelate_full(self._source_region(x0, y0, x1, y1), b)
        return pil_to_premul(pil), (x0, y0)

    # ------------------------------------------------------------ 笔画
    def begin(self, stroke, live: bool = True, local_only: bool = False):
        self._s = stroke
        if stroke.effect in ("erase", "black"):
            # 擦除不需要效果图；羽化黑幕直接填纯黑，也不需要效果图
            self._fx = None
            self._fx_off = (0, 0)
        elif live and self.use_regions():
            # 落笔时还不知道整条轨迹，等实际触及图块时再生成效果。
            self._fx = None
        elif local_only or self.use_regions():
            self._fx, self._fx_off = self._local_effect(stroke, self._stroke_dirty_rect(stroke))
        else:
            self._fx = self.effect_image(stroke.effect, stroke.block, stroke.blur)
            self._fx_off = (0, 0)
        self._before = {} if live else None
        self._live = live
        self._pts = []
        self._carry = 0.0
        self._last_dab = None
        self._dab_img = self._make_dab(float(stroke.radius), self._hardness())
        self._stroke_rect = QRect()

    def _ensure_mask(self, rect):
        """小笔画按图块分配蒙版。增长时只迁移本笔已有墨迹，离屏回放可提前取外接框。"""
        if self._mask is not None and self._mask_rect.contains(rect):
            return
        bounds = self._stroke_rect.united(rect)
        if not self._live and self._stroke_rect.isEmpty():
            bounds = bounds.united(self._stroke_dirty_rect(self._s))
        x = bounds.left()//TILE*TILE
        y = bounds.top()//TILE*TILE
        w = (bounds.right()//TILE+1)*TILE - x
        h = (bounds.bottom()//TILE+1)*TILE - y
        area = QRect(x, y, w, h).intersected(self._full)
        mask = QImage(area.size(), QImage.Format_RGB32)
        mask.fill(Qt.black)
        if not self._stroke_rect.isEmpty():
            p = QPainter(mask)
            p.drawImage(self._stroke_rect.topLeft() - area.topLeft(), self._mask,
                        self._stroke_rect.translated(-self._mask_rect.topLeft()))
            p.end()
        self._mask, self._mask_rect = mask, area

    @staticmethod
    def _dab_brush(c: QPointF, r: float, hard: float) -> QBrush:
        g = QRadialGradient(c, r)
        g.setColorAt(0.0, QColor(255, 255, 255))
        g.setColorAt(hard, QColor(255, 255, 255))
        for k in (0.2, 0.4, 0.6, 0.8):
            t = hard + (1 - hard) * k
            v = int(255 * (1 - (3 * k * k - 2 * k * k * k)))
            g.setColorAt(t, QColor(v, v, v))
        g.setColorAt(1.0, QColor(0, 0, 0))
        return QBrush(g)

    def _make_dab(self, r: float, hard: float) -> QImage | None:
        """常规羽化笔尖预渲染一次，超大笔尖只绘制与蒙版相交的部分。"""
        if hard >= 0.999 or not 1 <= r <= MAX_DAB_RADIUS:
            return None
        half = int(math.ceil(r)) + 1
        size = half * 2 + 1
        img = QImage(size, size, QImage.Format_RGB32)
        img.fill(Qt.black)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        c = QPointF(half + 0.5, half + 0.5)
        p.setBrush(self._dab_brush(c, r, hard))
        p.drawEllipse(c, r, r)
        p.end()
        self._dab_half = half
        return img

    def add_point(self, p) -> QRect:
        """追加一个原始点，返回需要重绘的脏矩形（图像坐标）。"""
        pts = self._pts
        pts.append((float(p[0]), float(p[1])))
        n = len(pts)
        if n == 1:
            seg = [pts[0]]
            self._last_dab = None
        elif n == 2:
            seg = [pts[0], _mid(pts[0], pts[1])]
        else:
            a = _mid(pts[-3], pts[-2])
            seg = [a] + _quad(a, pts[-2], _mid(pts[-2], pts[-1]), self._step())
        return self._stamp(seg)

    def finish(self, clip=None) -> QRect:
        """收尾：把最后半段画到真正的终点，并释放临时数据。"""
        rect = QRect()
        if len(self._pts) >= 2:
            rect = self._stamp([_mid(self._pts[-2], self._pts[-1]), self._pts[-1]])
        if not self._live and not self._stroke_rect.isEmpty():
            self._compose(self._stroke_rect, clip)
        if self._mask is not None and self._mask.sizeInBytes() > 4 * 1024 * 1024:
            self._mask = None
            self._mask_rect = QRect()
        elif not self._stroke_rect.isEmpty():
            p = QPainter(self._mask)
            p.setCompositionMode(QPainter.CompositionMode_Source)
            p.fillRect(self._stroke_rect.translated(-self._mask_rect.topLeft()), Qt.black)
            p.end()
        self._before = None
        self._s = None
        self._fx = None
        self._fx_off = (0, 0)
        self._dab_img = None
        return rect

    def apply_rect(self, stroke, local_only: bool = False, *, clip=None) -> QRect:
        """一次应用矩形框选打码/模糊/擦除（支持羽化），返回脏矩形。"""
        if len(stroke.points) < 2:
            return QRect()
        if stroke.effect == "black" and stroke.placement:
            return self.draw_black_stamp(stroke, self.black_stamp(stroke), clip=clip)
        (x0, y0), (x1, y1) = stroke.points[0], stroke.points[-1]
        if x0 > x1:
            x0, x1 = x1, x0
        if y0 > y1:
            y0, y1 = y1, y0
        ix0, iy0 = int(math.floor(x0)), int(math.floor(y0))
        ix1, iy1 = int(math.ceil(x1)), int(math.ceil(y1))
        inner = QRect(ix0, iy0, max(1, ix1 - ix0), max(1, iy1 - iy0)).intersected(self._full)
        if inner.isEmpty():
            return QRect()

        feather = max(0.0, min(100.0, float(getattr(stroke, "feather", 0.0))))
        if feather == 0.0:
            # 硬边矩形等同于全不透明蒙版，无需再分配 alpha 图和等尺寸的中间层。
            target = inner.intersected(clip) if clip is not None else inner
            if target.isEmpty():
                return QRect()
            if stroke.effect not in ("black", "erase"):
                fx, (ox, oy) = self._rect_effect(stroke, target, local_only)
            p = QPainter(self.layer)
            try:
                if stroke.effect in ("black", "erase"):
                    p.setCompositionMode(QPainter.CompositionMode_Source)
                    p.fillRect(target, Qt.black if stroke.effect == "black" else Qt.transparent)
                else:
                    p.drawImage(target.topLeft(), fx, target.translated(-ox, -oy))
            finally:
                p.end()
            return inner

        max_r = max(1.0, min(inner.width(), inner.height()) * 0.25)
        fr = min(max_r, max(1.0, feather * 0.35))
        pad = int(math.ceil(fr * 2.5))
        dirty = inner.adjusted(-pad, -pad, pad, pad).intersected(self._full)
        mask_pil = Image.new("L", (dirty.width(), dirty.height()), 0)
        lx0 = inner.x() - dirty.x()
        ly0 = inner.y() - dirty.y()
        ImageDraw.Draw(mask_pil).rectangle(
            (lx0, ly0, lx0 + inner.width() - 1, ly0 + inner.height() - 1), fill=255
        )
        mask_pil = mask_pil.filter(ImageFilter.GaussianBlur(fr))
        raw = mask_pil.tobytes()
        amask = QImage(raw, dirty.width(), dirty.height(), dirty.width(), QImage.Format_Alpha8)

        if stroke.effect == "erase":
            self._paint_patch(dirty, amask, QPainter.CompositionMode_DestinationOut, clip)
            return dirty

        if stroke.effect == "black":
            fx, ox, oy = None, 0, 0
        else:
            fx, (ox, oy) = self._rect_effect(stroke, dirty, local_only)
        tmp = QImage(dirty.size(), PREMUL)
        if fx is None:
            # 羽化黑幕：纯黑 × 羽化蒙版
            tmp.fill(QColor(0, 0, 0, 255))
        else:
            tmp.fill(0)
            tp = QPainter(tmp)
            tp.setCompositionMode(QPainter.CompositionMode_Source)
            tp.drawImage(0, 0, fx, dirty.x() - ox, dirty.y() - oy, dirty.width(), dirty.height())
            tp.end()
        tp = QPainter(tmp)
        tp.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        tp.drawImage(0, 0, amask)
        tp.end()

        self._paint_patch(dirty, tmp, QPainter.CompositionMode_SourceOver, clip)
        return dirty

    def _rect_effect(self, stroke, rect, local_only):
        if local_only or self.use_regions():
            return self._local_effect(stroke, rect)
        return self.effect_image(stroke.effect, stroke.block, stroke.blur), (0, 0)

    def _black_area(self, stroke):
        source = MaskFrame.original(stroke)
        if stroke.shape == "rect" and stroke.feather <= 0:
            return source, source.bounds().toAlignedRect()
        margin = 3 + math.ceil(0.9 * stroke.feather) if stroke.shape == "rect" else 4
        rect = source.bounds().toAlignedRect().adjusted(-margin, -margin, margin, margin)
        # 笔迹可能延伸到画布很远以外，避免分配无界的临时图。
        rect = rect.intersected(self._full.adjusted(-margin, -margin, margin, margin))
        return source, rect

    def black_stamp(self, stroke):
        """只栅格化原笔迹的局部区域。拖动期间重复使用同一张蒙版。"""
        source, rect = self._black_area(stroke)
        if stroke.shape == "rect" and stroke.feather <= 0:
            # 硬边矩形直接画矢量轮廓，放大几倍后仍能保持实黑和锐利边缘。
            return source, rect, None
        if rect.isEmpty():
            return source, rect, QImage()
        local = stroke.copy()
        local.placement = None
        local.points = [(x - rect.x(), y - rect.y()) for x, y in stroke.points]
        scratch = MosaicEngine(Image.new("RGBA", (rect.width(), rect.height())))
        scratch.replay([local])
        return source, rect, scratch.layer

    def _stamp_position(self, stroke, source, rect):
        frame = MaskFrame.from_stroke(stroke)
        transform = frame.transform()
        transform.scale(frame.width / source.width, frame.height / source.height)
        transform.translate(-source.x, -source.y)
        dirty = transform.mapRect(QRectF(rect)).toAlignedRect().adjusted(-2, -2, 2, 2)
        return transform, dirty.intersected(self._full)

    def black_bounds(self, stroke, stamp=None):
        source, rect = self._black_area(stroke) if stamp is None else stamp[:2]
        return self._stamp_position(stroke, source, rect)[1]

    def draw_black_stamp(self, stroke, stamp, before=None, previous=None, *, clip=None) -> QRect:
        source, rect, image = stamp
        transform, dirty = self._stamp_position(stroke, source, rect)
        if clip is not None and not clip.intersects(dirty):
            return QRect()
        painter = QPainter(self.layer)
        if clip is not None and not clip.contains(dirty):
            painter.setClipRect(clip)
        if before is not None:
            restore = dirty.united(previous)
            if not restore.isEmpty():
                painter.setCompositionMode(QPainter.CompositionMode_Source)
                painter.drawImage(restore.topLeft(), before, restore)
                painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
        painter.setTransform(transform)
        if image is None:
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setPen(Qt.NoPen)
            painter.setBrush(Qt.black)
            painter.drawRect(QRectF(rect))
        else:
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.drawImage(rect.topLeft(), image)
        painter.end()
        return dirty

    def rebuild(self, strokes, local_only: bool = False):
        self.layer.fill(0)
        self.replay(strokes, local_only)

    def replay(self, strokes, local_only: bool = False, *, clip=None):
        """拖动旧黑幕时，仅在被还原的区域内重放同层后续笔画，避免重复叠加羽化。"""
        for s in strokes:
            if not s.points:
                continue
            if s.effect == "black" and s.placement:
                if clip is None or clip.intersects(self.black_bounds(s)):
                    self.draw_black_stamp(s, self.black_stamp(s), clip=clip)
                continue
            if clip is not None and not self._stroke_dirty_rect(s).intersects(clip):
                continue
            if getattr(s, "shape", "free") == "rect":
                self.apply_rect(s, local_only=local_only, clip=clip)
                continue
            self.begin(s, live=False, local_only=local_only)
            for pt in s.points:
                self.add_point(pt)
            self.finish(clip)

    def stroke_preview_rect(self) -> QRect:
        return QRect(self._stroke_rect)

    # ------------------------------------------------------------ 内部
    def _hardness(self) -> float:
        return max(0.0, min(1.0, 1.0 - float(getattr(self._s, "feather", 0.0)) / 100.0))

    def _step(self) -> float:
        r = float(self._s.radius)
        return max(1.0, r * (0.12 if self._hardness() < 0.999 else 0.5))

    def _stamp(self, seg) -> QRect:
        s = self._s
        r = max(MIN_STROKE_RADIUS, float(s.radius))
        hard = self._hardness()
        xs = [q[0] for q in seg]
        ys = [q[1] for q in seg]
        pad = r + 2
        rect = QRect(int(math.floor(min(xs) - pad)), int(math.floor(min(ys) - pad)),
                     int(math.ceil(max(xs) - min(xs) + 2 * pad)) + 1,
                     int(math.ceil(max(ys) - min(ys) + 2 * pad)) + 1).intersected(self._full)
        if rect.isEmpty():
            return QRect()

        self._ensure_mask(rect)
        p = QPainter(self._mask)
        p.translate(-self._mask_rect.left(), -self._mask_rect.top())
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setCompositionMode(QPainter.CompositionMode_Lighten)
        if hard >= 0.999 or r < 1:
            # 不足一个原图像素时保留亚像素位置，避免笔尖贴图取整造成跳动。
            if r < 1 and hard < 0.999:
                p.setOpacity((1 + hard) / 2)
            # 硬笔刷：圆头粗线，一次画完一整段
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(Qt.white))
            if len(seg) == 1:
                p.drawEllipse(QPointF(*seg[0]), r, r)
            else:
                pen = QPen(Qt.white, 2 * r, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
                p.setPen(pen)
                p.setBrush(Qt.NoBrush)
                p.drawPolyline([QPointF(*q) for q in seg])
        else:
            # 软笔刷：沿路径等距盖预渲染的羽化印章；Lighten = 逐像素取最大值，
            # 重叠处不会越叠越实，羽化宽度始终一致
            step = self._step()
            dab_img = self._dab_img
            if dab_img is not None:
                half = self._dab_half

                def dab(x, y):
                    p.drawImage(round(x) - half, round(y) - half, dab_img)
            else:
                # 5% 缩放时，300 px 的笔尖对应 12000 px 直径。直接在局部蒙版上
                # 画径向渐变，避免为画布外的部分分配数百 MiB 的印章。
                half = math.ceil(r) + 1
                size = 2 * half + 1

                def dab(x, y):
                    cx, cy = round(x), round(y)
                    area = rect.intersected(QRect(cx - half, cy - half, size, size))
                    if not area.isEmpty():
                        p.fillRect(area, self._dab_brush(QPointF(cx + .5, cy + .5), r, hard))

            if self._last_dab is None:
                dab(*seg[0])
                self._last_dab = seg[0]
                self._carry = 0.0
            prev = seg[0]
            for q in seg[1:]:
                dx, dy = q[0] - prev[0], q[1] - prev[1]
                L = math.hypot(dx, dy)
                if L <= 1e-6:
                    continue
                t = step - self._carry
                while t <= L:
                    x, y = prev[0] + dx * t / L, prev[1] + dy * t / L
                    dab(x, y)
                    self._last_dab = (x, y)
                    t += step
                self._carry = L - (t - step)
                prev = q
        p.end()

        self._stroke_rect = self._stroke_rect.united(rect)
        if self._live:
            self._compose(rect)
        return rect

    def _parts(self, rect):
        """返回相交图块和本次落笔需更新的区段，所有坐标都以原图为准。"""
        for y in range(rect.top()//TILE*TILE, rect.bottom()+1, TILE):
            for x in range(rect.left()//TILE*TILE, rect.right()+1, TILE):
                tile = QRect(x, y, min(TILE, self.w-x), min(TILE, self.h-y))
                yield tile, tile.intersected(rect)

    def _effect_tile(self, tile):
        s = self._s
        key = (s.effect, s.blur if s.effect == "blur" else s.block, tile.x(), tile.y())
        image = self._tiles.pop(key, None)
        if image is None:
            fx, (ox, oy) = self._local_effect(s, tile)
            image = fx.copy(tile.translated(-ox, -oy))
            if len(self._tiles) >= TILE_LIMIT:
                self._tiles.pop(next(iter(self._tiles)))
        self._tiles[key] = image
        return image

    def _paint_patch(self, rect, patch, mode, clip=None):
        """一笔中只备份真正碰过的图块，重复经过时从落笔前的像素重新计算羽化。"""
        restore = []
        if self._before is not None:
            for tile, part in self._parts(rect):
                key = tile.x(), tile.y()
                if key not in self._before:
                    self._before[key] = self.layer.copy(tile)
                else:
                    restore.append((part.topLeft(), self._before[key], part.translated(-tile.topLeft())))
        p = QPainter(self.layer)
        try:
            if clip is not None:
                p.setClipRect(clip)
            if restore:
                p.setCompositionMode(QPainter.CompositionMode_Source)
                for dest, source, area in restore:
                    p.drawImage(dest, source, area)
            p.setCompositionMode(mode)
            p.drawImage(rect.topLeft(), patch)
        finally:
            p.end()

    def _compose(self, rect: QRect, clip=None):
        """layer[rect] = before[rect]  over  (fx × mask)[rect]（或擦除模式下 DestinationOut）"""
        local = rect.translated(-self._mask_rect.topLeft())
        gray = self._mask.copy(local).convertToFormat(QImage.Format_Grayscale8)
        amask = QImage(gray.constBits(), gray.width(), gray.height(),
                       gray.bytesPerLine(), QImage.Format_Alpha8)

        if self._s.effect == "erase":
            self._paint_patch(rect, amask, QPainter.CompositionMode_DestinationOut, clip)
            return

        ox, oy = self._fx_off
        tmp = QImage(rect.size(), PREMUL)
        if self._s.effect == "black":
            tmp.fill(QColor(0, 0, 0, 255))
        else:
            tmp.fill(0)
            tp = QPainter(tmp)
            try:
                tp.setCompositionMode(QPainter.CompositionMode_Source)
                if self._fx is not None:
                    tp.drawImage(0, 0, self._fx, rect.x()-ox, rect.y()-oy, rect.width(), rect.height())
                else:
                    for tile, part in self._parts(rect):
                        tp.drawImage(part.topLeft() - rect.topLeft(), self._effect_tile(tile),
                                     part.translated(-tile.topLeft()))
            finally:
                tp.end()
        tp = QPainter(tmp)
        tp.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        tp.drawImage(0, 0, amask)
        tp.end()

        self._paint_patch(rect, tmp, QPainter.CompositionMode_SourceOver, clip)
