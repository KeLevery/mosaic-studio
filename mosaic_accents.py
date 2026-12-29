"""文字点缀心的局部坐标、命中和单颗变换。与文字排版框分开计算。"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainterPath, QPen, QTransform

# 每项为相对默认锚点的横纵偏移（单位为字号）与缩放百分比，0 表示隐藏。
DEFAULT = ((0., 0., 100),) * 3
MIN_SIZE = 1
MAX_SIZE = 500
MAX_OFFSET = 10000


def decode(values):
    if len(values) != 3:
        raise ValueError("点缀爱心数据不完整")
    result = []
    for x, y, scale in values:
        if not all(type(v) in (int, float) and -MAX_OFFSET <= v <= MAX_OFFSET for v in (x, y)):
            raise ValueError("点缀爱心坐标无效")
        if type(scale) is not int or not 0 <= scale <= MAX_SIZE:
            raise ValueError("点缀爱心大小无效")
        result.append((x, y, scale))
    return tuple(result)


def unit(item):
    """局部坐标已包含拉宽/拉长，旋转和平移由图元的场景变换负责。"""
    return max(1., item.size * item.scale_x), max(1., item.size * item.scale_y)


def pixels(item, i):
    x, y, scale = item.accent_edits[i]
    w, h = unit(item)
    return x*w, y*h, scale


def offset(value):
    return max(-MAX_OFFSET, min(MAX_OFFSET, value))


def adjusted(item, i, path):
    dx, dy, percent = pixels(item, i)
    if percent == 0:
        return QPainterPath()
    if not dx and not dy and percent == 100:
        return path
    center = path.boundingRect().center()
    tr = QTransform().translate(center.x() + dx, center.y() + dy)
    tr.scale(percent / 100, percent / 100).translate(-center.x(), -center.y())
    return tr.map(path)


def box(item, i):
    p = item._accent_paths[i]
    if p.isEmpty():
        return QRectF()
    r = p.boundingRect()
    sc = item._hscale()
    # 画布缩得很小时，保留心形中心的移动区域，避免与右下角的缩放手柄重叠。
    margin = max(2.5/sc, border(item, i) + 1)
    dx = max(margin, 7/sc - r.width()/2)
    dy = max(margin, 7/sc - r.height()/2)
    return r.adjusted(-dx, -dy, dx, dy)


def border(item, i):
    return item.stroke_w * .82 * (item.accent_edits[i][2] / 100)**.7


def grip(item, i):
    r = box(item, i)
    size = 5 / item._hscale()
    return QRectF(r.right() - size*.56, r.bottom() - size*.56, 2*size, 2*size)


def hit(item, local):
    i = item.accent_index
    if i is not None and not item._accent_paths[i].isEmpty():
        pad = 2 / item._hscale()
        if grip(item, i).adjusted(-pad, -pad, pad, pad).contains(local):
            return i, "scale"
    candidates = []
    for j, path in enumerate(item._accent_paths):
        if not path.isEmpty() and box(item, j).contains(local):
            d = local - path.boundingRect().center()
            candidates.append((i != j, not path.contains(local), d.manhattanLength(), j))
    if candidates:
        return min(candidates)[-1], "move"
    return None


def paint_selection(item, painter):
    i = item.accent_index
    r = box(item, i)
    if r.isEmpty():
        return
    painter.save()
    sc = item._hscale()
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(QColor("#1157aa"), 2.5/sc))
    painter.drawRect(r)
    painter.setPen(QPen(QColor("#bde7ff"), 1.2/sc))
    painter.drawRect(r)
    painter.setPen(QPen(QColor("#2074df"), 1.6/sc))
    painter.setBrush(Qt.white)
    painter.drawRect(grip(item, i))
    painter.restore()


class Drag:
    def __init__(self, item, pick, pos):
        self.item = item
        self.i, self.kind = pick
        self.initial = item.accent_edits[self.i]
        self.center = item._accent_paths[self.i].boundingRect().center()
        self.start = item.mapFromScene(pos)
        self.before = None

    def move(self, canvas, pos):
        p = self.item.mapFromScene(pos)
        d = p - self.start
        if self.before is None:
            if d.manhattanLength() * canvas.zoom_factor() < 2:
                return
            self.before = canvas._state()
        x, y, percent = self.initial
        if self.kind == "scale":
            # 以心形中心为定点，按沿手柄对角线的投影缩放。
            axis = self.start - self.center
            factor = 1 + QPointF.dotProduct(axis, d) / max(1., QPointF.dotProduct(axis, axis))
            percent = max(MIN_SIZE, min(MAX_SIZE, round(percent * factor)))
        else:
            w, h = unit(self.item)
            x, y = offset(x + d.x()/w), offset(y + d.y()/h)
        self.item.set_accent(self.i, (x, y, percent))
        canvas.accent_changed.emit(self.item)

    def finish(self, canvas, cancel):
        if self.before is None:
            return
        if cancel:
            self.item.set_accent(self.i, self.initial)
        elif self.initial != self.item.accent_edits[self.i]:
            canvas.snapshot(self.before)
            canvas.notify_text_changed(self.item)
        canvas.accent_changed.emit(self.item)

