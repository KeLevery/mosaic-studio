"""漫画对话框与手绘爱心。几何形状都以原图像素为单位，预览和导出共用。"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainterPath, QPen, QTransform


PINK = "#FF559F"
DIALOGS = ("mist", "speech")
_HORIZONTAL_PADDING = {"mist": (5.1, 1.65), "speech": (3.25, 1.48)}


def dialog_line_capacity(width, size, char_width, kind):
    """按左右留白反算行宽。不能从圆泡的最终直径估算，否则多折一行反而会变得更宽。"""
    pad, ratio = _HORIZONTAL_PADDING[kind]
    usable = min(width - pad * size, width / ratio)
    return max(1, round(usable / char_width))


def dialog_shape(body, size, kind, tail):
    """按字面范围留白，使用略方的椭圆轮廓和内收的弧形尾尖。"""
    w, h = body.width(), body.height()
    pad, ratio = _HORIZONTAL_PADDING[kind]
    w = max(w + pad * size, ratio * w)
    if kind == "mist":
        h = max(h + 6.3 * size, h * 1.77, w * 1.08)
        w = max(w, min(h * 0.89, w * 1.24))
    else:
        h = max(h + 3.3 * size, 1.63 * h)
    p = QPainterPath()
    p.moveTo(.5, 0)
    k = .319 if kind == "mist" else .332
    p.cubicTo(.5+k, 0, 1, .5-k, 1, .5)
    p.cubicTo(1, .5+k, .5+k, 1, .5, 1)
    p.cubicTo(.5-k, 1, 0, .5+k, 0, .5)
    p.cubicTo(0, .5-k, .5-k, 0, .5, 0)
    p.closeSubpath()
    if kind == "speech" and tail != "none":
        # 与气泡同向填充，弧线相交处不留拼接缝。
        p.setFillRule(Qt.WindingFill)
        p.moveTo(.13, .766)
        p.lineTo(.214, .817)
        p.cubicTo(.175, .888, .121, .941, .04, .977)
        p.cubicTo(.088, .907, .122, .85, .13, .766)
        p.closeSubpath()
    tr = QTransform().translate(body.center().x(), body.center().y())
    tr.scale(-w if tail.endswith("r") else w, -h if tail.startswith("t") else h)
    tr.translate(-.5, -.5)
    return tr.map(p)


def paint_mist(painter, path, color):
    """半透明白底、下沉的柔影和软边，保留可透出的背景色。"""
    b = path.boundingRect()
    span = min(b.width(), b.height())
    center = b.center()
    painter.setPen(Qt.NoPen)
    for i in range(14, 0, -1):
        scale = 1 + i * .014
        tr = QTransform().translate(center.x(), center.y() + span * .026)
        tr.scale(scale, scale).translate(-center.x(), -center.y())
        painter.setBrush(QColor(21, 9, 17, round(11 * (1 - i/15))))
        painter.drawPath(tr.map(path))
    paint = QColor(color)
    paint.setAlpha(44)
    painter.setBrush(paint)
    for i in range(-2, 3):
        scale = 1 + .004 * i
        tr = QTransform().translate(center.x(), center.y())
        tr.scale(scale, scale).translate(-center.x(), -center.y())
        painter.drawPath(tr.map(path))


def sketch_heart(cx, cy, width, height, tilt=0):
    """手写风格的偏心双瓣和拉长的心尖。"""
    p = QPainterPath()
    p.moveTo(.045, .51)
    p.cubicTo(-.065, .36, -.55, -.17, -.461, -.34)
    p.cubicTo(-.393, -.485, -.136, -.263, -.024, -.065)
    p.cubicTo(.055, -.34, .251, -.60, .378, -.479)
    p.cubicTo(.52, -.346, .231, .119, .045, .51)
    p.closeSubpath()
    return QTransform().translate(cx, cy).rotate(tilt).scale(width, height).map(p)


def paint_sketch_heart(painter, path, hollow, color, border, stroke):
    size = min(path.boundingRect().width(), path.boundingRect().height())
    width = max(1.0, size * (.139 if hollow else .067))
    passes = [(border, stroke), (color, 0)] if stroke else [(color, 0)]
    for ink, extra in passes:
        painter.setPen(QPen(QColor(ink), width + 2 * extra, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush if hollow else QColor(ink))
        painter.drawPath(path)


def hand_glyph(path, size, index, tilt=13):
    """错落的笔势固定在字序上，切图、撤销与导出使用完全相同的几何。"""
    center = path.boundingRect().center()
    factor = tilt / 13
    angle = (-13, 9, -5, 12, -8)[index % 5] * factor
    offset = (-.045, .07, -.025, .05, .0)[index % 5] * size
    tr = QTransform().translate(center.x() + offset, center.y()).rotate(angle)
    tr.shear(-.105 * min(factor, 1), 0).translate(-center.x(), -center.y())
    return tr.map(path)


def accents(bounds, size, ink=None, dot=None, vertical=True, clearance=0.):
    """手绘排版按实际字面避让笔画。普通样式保留旧草稿的原始锚点。"""
    x, y = bounds.center().x(), bounds.center().y()
    if ink is not None:
        if dot is not None:
            # 让下心左瓣贴在问号/叹号的点上，挪开心时原标点仍完整。
            lower = pen_heart(dot.x() + .13*size, dot.y() + .126*size, .31*size, .41*size, -12)
            left = pen_heart(bounds.left() + .055*size, y + .299*size, .253*size, .36*size, -14)
            right = pen_heart(bounds.right() + .22*size, y + .405*size, .286*size, .434*size, 7)
        else:
            top = bounds.top() + .088*size if vertical else y - .22*size
            left = pen_heart(bounds.left() + .14*size, top, .299*size, .53*size, -6)
            right = pen_heart(bounds.right() + .146*size, y + .19*size, .276*size, .402*size, 12)
            lower = pen_heart(x - .023*size, bounds.bottom() + .33*size + clearance, .334*size, .49*size, -6)
        guard = size * (.06 if dot is not None else .079) + clearance
        for hp, side in ((left, -1), (right, 1)):
            for _ in range(10):
                area = hp.boundingRect().adjusted(-guard, -guard, guard, guard)
                if not ink.intersects(area):
                    break
                hp.translate(side * .048 * size, 0)
        return [left, right, lower]
    return [
        sketch_heart(bounds.left() - .074*size, y + .04*size, .31*size, .39*size, -16),
        sketch_heart(bounds.right() + .095*size, y + .13*size, .34*size, .44*size, 8),
        sketch_heart(x + .1*size, bounds.bottom() + .25*size, .38*size, .44*size, -10),
    ]


def pen_heart(cx, cy, w, h, angle):
    """细长的两瓣向内收尖，右侧略高，像连续两笔画出的心形。"""
    p = QPainterPath()
    p.moveTo(.088, .49)
    p.cubicTo(-.037, .374, -.399, -.104, -.439, -.297)
    p.cubicTo(-.49, -.538, -.191, -.401, .036, .024)
    p.cubicTo(.062, -.289, .27, -.64, .405, -.482)
    p.cubicTo(.531, -.334, .191, .142, .149, .441)
    p.quadTo(.14, .534, .088, .49)
    p.closeSubpath()
    return QTransform().translate(cx, cy).rotate(angle).scale(w, h).map(p)
