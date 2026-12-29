"""羽化黑幕的画布手柄、命中测试与非破坏性变换。"""
from __future__ import annotations

import math
from dataclasses import astuple, dataclass, replace

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QTransform


# 沿局部坐标轴的手柄方向。旋转后仍以对边或对角为锚点。
HANDLES = {
    "tl": (-1, -1), "tc": (0, -1), "tr": (1, -1), "mr": (1, 0),
    "br": (1, 1), "bc": (0, 1), "bl": (-1, 1), "ml": (-1, 0),
}


def _include_placed_masks(area, masks):
    """平滑变换的采样舍入与裁剪起点有关。完整覆盖相交的黑幕及其连带区域。"""
    while True:
        original = area
        for bounds in masks:
            if bounds.intersects(area) and not area.contains(bounds):
                area = area.united(bounds)
        if area == original:
            return area


@dataclass(frozen=True)
class MaskFrame:
    x: float
    y: float
    width: float
    height: float
    angle: float = 0.0

    @classmethod
    def original(cls, stroke):
        xs, ys = zip(*stroke.points)
        if stroke.shape == "rect":
            left, top = math.floor(min(xs)), math.floor(min(ys))
            w = max(1, math.ceil(max(xs)) - left)
            h = max(1, math.ceil(max(ys)) - top)
        else:
            left, top = min(xs) - stroke.radius, min(ys) - stroke.radius
            w = max(xs) - min(xs) + stroke.radius * 2
            h = max(ys) - min(ys) + stroke.radius * 2
        return cls(left + w / 2, top + h / 2, w, h)

    @classmethod
    def from_stroke(cls, stroke):
        return cls(*stroke.placement) if stroke.placement else cls.original(stroke)

    def transform(self):
        return QTransform().translate(self.x, self.y).rotate(self.angle)

    def rect(self):
        return QRectF(-self.width / 2, -self.height / 2, self.width, self.height)

    def bounds(self):
        return self.transform().mapRect(self.rect())

    def local(self, point):
        return self.transform().inverted()[0].map(point)

    def handles(self, scale):
        points = {h: QPointF(i * self.width / 2, j * self.height / 2)
                  for h, (i, j) in HANDLES.items()}
        points["rot"] = QPointF(0, -self.height / 2 - 30 / scale)
        return points

    def hit(self, point, scale, selected=True):
        p = self.local(point)
        if selected:
            handles = self.handles(scale)
            closest = min(handles, key=lambda h: (p - handles[h]).manhattanLength())
            d = p - handles[closest]
            near_center = math.hypot(p.x(), p.y()) < min(6 / scale, self.width / 4, self.height / 4)
            if not near_center and math.hypot(d.x(), d.y()) * scale <= 10:
                return closest
        return "move" if self.rect().contains(p) else None

    def dragged(self, handle, start, end, shift=False):
        delta = end - start
        if handle == "move":
            return replace(self, x=self.x + delta.x(), y=self.y + delta.y())
        if handle == "rot":
            a = math.atan2(end.y() - self.y, end.x() - self.x)
            b = math.atan2(start.y() - self.y, start.x() - self.x)
            angle = self.angle + math.degrees(a - b)
            if shift:
                angle = 15 * round(angle / 15)
            return replace(self, angle=(angle + 180) % 360 - 180)
        i, j = HANDLES[handle]
        d = self.local(end) - self.local(start)
        w = max(1.0, self.width + i * d.x())
        h = max(1.0, self.height + j * d.y())
        if shift:
            # 将拖动投影到原来的对角线，不随横纵方向的细微抖动突变。
            factor = (i*i*w*self.width + j*j*h*self.height) / (i*i*self.width**2 + j*j*self.height**2)
            factor = max(factor, 1 / min(self.width, self.height))
            w, h = self.width * factor, self.height * factor
        center = self.transform().map(QPointF(i * (w - self.width) / 2, j * (h - self.height) / 2))
        return MaskFrame(center.x(), center.y(), w, h, self.angle)


class BlackMaskEditor:
    """手柄只在视图前景绘制，图层内容仍由原来的打码引擎按笔迹顺序合成。"""

    def __init__(self, canvas):
        self.canvas = canvas
        self.layer = None
        self.index = -1
        self.drag = None

    @property
    def enabled(self):
        c = self.canvas
        return c.tool == "mask" or (c.tool == "rect" and c.effect == "black")

    @property
    def selected(self):
        layer = self.layer
        if (layer in self.canvas.mosaic_layers and 0 <= self.index < len(layer.strokes)
                and layer.strokes[self.index].effect == "black"):
            return layer.strokes[self.index]
        return None

    def update(self):
        self.canvas.viewport().update()
        self.canvas.mask_selected.emit(self.selected)

    def clear(self):
        if self.layer is not None:
            self.finish()
            self.layer, self.index = None, -1
            self.update()

    def select(self, layer, index):
        self.finish()
        self.layer, self.index = layer, index
        self.canvas.scene().clearSelection()
        self.canvas.active_mosaic = layer
        self.canvas.layers_changed.emit()
        self.update()

    def candidates(self):
        for layer in sorted(self.canvas.mosaic_layers, key=lambda ml: -ml.item.zValue()):
            if layer.item.isVisible():
                for index in reversed(range(len(layer.strokes))):
                    s = layer.strokes[index]
                    if s.effect == "black" and s.points:
                        yield layer, index, s

    def select_latest(self):
        if self.selected:
            return
        for layer, index, _ in self.candidates():
            self.select(layer, index)
            break

    def draw(self, painter):
        s = self.selected
        if not self.enabled or not s or self.canvas._peeking or not self.layer.item.isVisible():
            return
        frame = MaskFrame.from_stroke(s)
        scale = self.canvas.zoom_factor()
        handles = frame.handles(scale)
        painter.save()
        painter.translate(frame.x, frame.y)
        painter.rotate(frame.angle)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(0, 0, 0, 150), 3 / scale))
        painter.drawRect(frame.rect())
        blue = QColor("#509BFF")
        painter.setPen(QPen(blue, 1.5 / scale))
        painter.drawRect(frame.rect())
        painter.drawLine(handles["tc"], handles["rot"])
        for name, point in handles.items():
            if name == "rot":
                painter.setBrush(blue)
                painter.setPen(QPen(Qt.white, 1.5 / scale))
                painter.drawEllipse(point, 6 / scale, 6 / scale)
            else:
                r = 4.5 / scale
                painter.setBrush(Qt.white)
                painter.drawRect(QRectF(point.x() - r, point.y() - r, 2*r, 2*r))
        painter.restore()

    def hit(self, pos):
        if not self.enabled or self.canvas._peeking:
            return None
        scale = self.canvas.zoom_factor()
        if self.selected and self.layer.item.isVisible():
            handle = MaskFrame.from_stroke(self.selected).hit(pos, scale)
            if handle:
                return self.layer, self.index, handle
        for layer, index, stroke in self.candidates():
            frame = MaskFrame.from_stroke(stroke)
            if frame.hit(pos, scale, False):
                return layer, index, "move"
        return None

    def press(self, pos, modifiers):
        if not self.enabled:
            return False
        self.canvas._end_peek()
        hit = None if modifiers & Qt.AltModifier else self.hit(pos)
        if not hit:
            self.clear()
            return self.canvas.tool == "mask"
        layer, index, handle = hit
        self.select(layer, index)
        self.drag = dict(handle=handle, start=pos, frame=MaskFrame.from_stroke(self.selected),
                         original=self.selected.placement, previous=QRect())
        return True

    def move(self, pos, modifiers):
        d = self.drag
        if d is None:
            hit = self.hit(pos)
            handle = hit[2] if hit else None
            cursor = {"move": Qt.SizeAllCursor, "rot": Qt.CrossCursor, "ml": Qt.SizeHorCursor,
                      "mr": Qt.SizeHorCursor, "tc": Qt.SizeVerCursor, "bc": Qt.SizeVerCursor,
                      "tl": Qt.SizeFDiagCursor, "br": Qt.SizeFDiagCursor,
                      "tr": Qt.SizeBDiagCursor, "bl": Qt.SizeBDiagCursor}
            default = Qt.CrossCursor if self.canvas.tool == "rect" else Qt.ArrowCursor
            self.canvas.viewport().setCursor(cursor.get(handle, default))
            return
        if "before" not in d and (pos - d["start"]).manhattanLength() * self.canvas.zoom_factor() < 2:
            return
        ml = self.layer
        s = self.selected
        first = "before" not in d
        if first:
            d["before"] = self.canvas._state()
            d["stamp"] = ml.engine.black_stamp(s)
            d["placed"] = [ml.engine.black_bounds(other) for other in ml.strokes[self.index+1:]
                           if other.effect == "black" and other.placement]
            ml.engine.rebuild(ml.strokes[:self.index], local_only=True)
            d["background"] = ml.engine.layer.copy()
        old_frame = MaskFrame.from_stroke(s)
        frame = d["frame"].dragged(d["handle"], d["start"], pos, bool(modifiers & Qt.ShiftModifier))
        if not first and frame == old_frame:
            return
        s.placement = astuple(frame)
        previous = d["previous"]
        if not first and d["placed"]:
            area = previous.united(ml.engine.black_bounds(s, d["stamp"]))
            previous = _include_placed_masks(area, d["placed"])
        current = ml.engine.draw_black_stamp(s, d["stamp"], d["background"], previous)
        d["previous"] = current
        dirty = previous.united(current)
        # 首帧重建过整层。后续只恢复原位置和新位置，未触及的擦除与羽化保持原样。
        if self.index+1 < len(ml.strokes) and (first or not dirty.isEmpty()):
            ml.engine.replay(ml.strokes[self.index+1:], local_only=True, clip=None if first else dirty)
        if first:
            ml.item.update()
        elif not dirty.isEmpty():
            ml.item.update(QRectF(dirty))
        outline = old_frame.bounds().united(frame.bounds())
        screen = self.canvas.mapFromScene(outline).boundingRect()
        self.canvas.viewport().update(screen.adjusted(-42, -42, 42, 42))

    def finish(self, cancel=False):
        d, self.drag = self.drag, None
        if not d or "before" not in d:
            return
        if cancel or MaskFrame.from_stroke(self.selected) == d["frame"]:
            self.selected.placement = d["original"]
            self.layer.engine.rebuild(self.layer.strokes)
            self.layer.item.update()
        else:
            self.canvas.snapshot(d["before"])
            self.changed(rebuild=False)
        self.update()

    def changed(self, rebuild=True):
        ml = self.layer
        if rebuild:
            ml.engine.rebuild(ml.strokes, local_only=True)
            ml.item.update()
        self.canvas.sync_mosaic_sources(above_z=ml.item.zValue())
        self.canvas.mark_edited()

    def modify(self, *, angle=None, dx=0, dy=0, reset=False, remove=False, feather=None,
               x=None, y=None, width=None, height=None):
        self.finish()
        s = self.selected
        if s is None:
            return
        frame = MaskFrame.from_stroke(s)
        placement = s.placement
        if reset:
            placement = None
        elif dx or dy or any(v is not None for v in (angle, x, y, width, height)):
            placement = astuple(MaskFrame(
                frame.x + dx if x is None else x, frame.y + dy if y is None else y,
                frame.width if width is None else max(1, width),
                frame.height if height is None else max(1, height),
                frame.angle if angle is None else angle))
        if not remove and placement == s.placement and (feather is None or feather == s.feather):
            return
        self.canvas.snapshot()
        if remove:
            self.layer.strokes.pop(self.index)
        else:
            s.placement = placement
            if feather is not None:
                s.feather = float(feather)
        self.changed()
        if remove:
            self.clear()
        else:
            self.update()
