"""漫画手写笔触。笔画使用连续变化的笔宽，排版只依赖文字和参数。"""
from functools import lru_cache
import math

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QPainterPath, QPolygonF, QTransform


# 节点为 100 单位字框内的 (x, y, 笔宽)。横画有轻微弧度，落笔和收笔的力度各不相同。
_STROKES = {
    "去": (
        ((25, 29, 6), (37, 27, 8), (63, 24, 9), (74, 25, 5)),
        ((56, 7, 10), (54, 17, 11), (49, 38, 9), (47, 47, 7)),
        ((7, 53, 5), (20, 51, 8), (56, 48, 10), (80, 47, 8), (94, 49, 4)),
        ((50, 52, 9), (45, 62, 11), (34, 74, 10), (25, 82, 8), (27, 84, 7),
         (47, 80, 9), (67, 73, 8), (73, 72, 5)),
        ((63, 64, 5), (70, 70, 8), (78, 83, 11), (80, 90, 6)),
    ),
    "惹": (
        ((21, 20, 5), (38, 18, 8), (62, 16, 8), (80, 16, 4)),
        ((37, 8, 8), (38, 18, 10), (40, 26, 5)),
        ((64, 5, 8), (60, 16, 10), (54, 26, 5)),
        ((11, 39, 4), (36, 35, 8), (62, 33, 8), (88, 34, 4)),
        ((47, 26, 8), (42, 37, 10), (30, 50, 9), (13, 61, 4)),
        ((35, 49, 8), (36, 57, 8), (37, 64, 6)),
        ((35, 49, 5), (50, 46, 7), (68, 46, 8), (65, 54, 9), (61, 61, 6)),
        ((37, 63, 6), (49, 61, 7), (64, 60, 6)),
        ((24, 70, 6), (20, 76, 9), (12, 81, 6)),
        ((37, 70, 7), (34, 78, 10), (35, 85, 9), (46, 90, 8), (64, 88, 8), (68, 82, 3)),
        ((49, 69, 6), (53, 72, 8), (56, 76, 5)),
        ((74, 66, 5), (81, 71, 9), (85, 79, 7)),
    ),
    "哦": (
        ((6, 39, 7), (8, 49, 10), (10, 69, 6)),
        ((8, 41, 6), (17, 37, 8), (25, 37, 7), (24, 52, 8), (21, 65, 7)),
        ((10, 67, 6), (18, 64, 8), (23, 63, 5)),
        ((54, 13, 8), (46, 19, 9), (33, 24, 5)),
        ((28, 40, 5), (51, 37, 8), (73, 35, 9), (91, 37, 4)),
        ((47, 20, 6), (46, 41, 8), (46, 71, 10), (44, 85, 9), (34, 78, 3)),
        ((27, 67, 6), (39, 60, 9), (55, 51, 4)),
        ((62, 9, 8), (63, 30, 10), (68, 58, 9), (77, 79, 8), (87, 86, 8), (93, 74, 3)),
        ((85, 46, 7), (77, 58, 9), (63, 71, 9), (53, 76, 3)),
        ((78, 12, 6), (82, 17, 9), (85, 24, 5)),
    ),
    "？": (
        ((28, 33, 5), (23, 26, 8), (29, 16, 9), (42, 11, 8), (59, 12, 9),
         (71, 19, 11), (73, 30, 10), (65, 40, 9), (53, 50, 7), (50, 65, 6)),
        ((51, 87, 9), (50, 89, 8)),
    ),
    "！": (
        ((55, 11, 11), (53, 24, 12), (49, 50, 7), (48, 64, 5)),
        ((48, 87, 9), (47, 89, 8)),
    ),
    "～": (
        ((10, 55, 4), (24, 40, 8), (40, 39, 10), (61, 52, 10), (77, 52, 7), (91, 37, 4)),
    ),
}
_EQUIVALENT = {"?": "？", "!": "！", "~": "～"}

# 只给日漫字效使用的笔画。浊点和小假名随所在单字一起倾斜，旧版草稿保持原来的轮廓。
_DAKUTEN = (
    ((70, 16, 6), (74, 23, 9), (79, 29, 4)),
    ((83, 9, 6), (89, 15, 9), (92, 21, 4)),
)
_TO = (
    ((31, 8, 12), (32, 27, 12), (31, 66, 14), (30, 92, 8)),
    ((33, 39, 6), (52, 44, 10), (69, 53, 13), (80, 62, 7)),
)
_KI = (
    ((16, 35, 5), (31, 33, 8), (50, 29, 9), (66, 25, 5)),
    ((13, 54, 6), (42, 49, 10), (64, 45, 8), (82, 40, 4)),
    ((36, 9, 11), (43, 27, 8), (55, 51, 11), (68, 65, 6), (52, 62, 2)),
    ((27, 66, 5), (20, 75, 9), (26, 85, 10), (44, 90, 11), (64, 88, 7)),
)
_MANGA_STROKES = {
    "ト": _TO, "ド": _TO + _DAKUTEN, "き": _KI, "ぎ": _KI + _DAKUTEN,
    "キ": (
        ((16, 34, 6), (32, 31, 11), (63, 24, 12), (79, 23, 5)),
        ((9, 64, 7), (25, 59, 12), (70, 49, 13), (92, 47, 5)),
        ((38, 9, 10), (44, 25, 13), (50, 52, 11), (58, 78, 13), (64, 94, 6)),
    ),
    "ッ": (
        ((12, 25, 8), (19, 37, 14), (21, 49, 6)),
        ((39, 14, 9), (44, 27, 13), (45, 41, 7)),
        ((87, 18, 13), (81, 39, 15), (68, 60, 15), (48, 76, 10), (25, 86, 4)),
    ),
    "っ": (
        ((8, 41, 7), (25, 32, 12), (53, 23, 11), (75, 25, 13), (86, 41, 14),
         (81, 59, 13), (62, 73, 9), (38, 80, 3)),
    ),
    "ゅ": (
        ((15, 22, 8), (11, 46, 12), (16, 65, 7), (21, 50, 7), (38, 29, 9),
         (61, 21, 10), (82, 28, 12), (89, 45, 14), (81, 60, 12), (62, 66, 10),
         (44, 60, 8), (36, 50, 3)),
        ((53, 8, 9), (59, 28, 11), (60, 58, 12), (54, 77, 9), (42, 89, 3)),
    ),
    "ン": (
        ((16, 21, 6), (28, 26, 13), (40, 37, 8)),
        ((15, 76, 8), (28, 76, 15), (55, 62, 14), (76, 43, 10), (91, 22, 3)),
    ),
    "ラ": (
        ((29, 18, 7), (49, 15, 11), (73, 14, 8)),
        ((12, 42, 7), (29, 40, 12), (64, 36, 10), (82, 38, 12), (74, 58, 14),
         (58, 77, 10), (37, 90, 4)),
    ),
    "ハ": (
        ((32, 27, 10), (29, 42, 14), (19, 64, 11), (6, 78, 3)),
        ((60, 22, 5), (73, 37, 10), (86, 58, 15), (92, 73, 7)),
    ),
    "ん": (
        ((46, 10, 10), (37, 24, 12), (18, 63, 10), (10, 85, 8), (26, 62, 7),
         (41, 51, 10), (52, 56, 10), (53, 73, 11), (59, 84, 13), (73, 81, 11),
         (91, 60, 3)),
    ),
    "ふ": (
        ((37, 10, 6), (52, 15, 10), (60, 23, 8), (49, 30, 2)),
        ((45, 37, 6), (41, 45, 10), (54, 59, 12), (61, 74, 11), (56, 85, 9),
         (44, 86, 7), (34, 80, 2)),
        ((9, 76, 6), (15, 68, 12), (24, 59, 4)),
        ((73, 52, 5), (85, 61, 11), (90, 73, 7)),
    ),
    "わ": (
        ((30, 10, 10), (27, 34, 11), (24, 68, 10), (25, 90, 5)),
        ((8, 37, 6), (22, 33, 10), (36, 29, 6), (23, 52, 9), (8, 74, 7)),
        ((25, 55, 5), (49, 34, 8), (69, 29, 10), (84, 39, 13), (87, 57, 12),
         (77, 73, 10), (57, 82, 3)),
    ),
    "ー": (((7, 54, 7), (24, 52, 11), (46, 50, 9), (79, 46, 8), (93, 47, 4)),),
    "〜": _STROKES["～"],
}


def samples_along(nodes):
    """为旧版圆头和手写笔尖提供相同的中心线与压感插值。"""
    samples = []
    for i, (b, c) in enumerate(zip(nodes, nodes[1:])):
        a, d = nodes[max(0, i-1)], nodes[min(len(nodes)-1, i+2)]
        count = max(4, math.ceil(math.dist(b[:2], c[:2]) / 3))
        for k in range(count):
            t = k / count
            # Catmull-Rom 曲线穿过笔迹的每个落点。
            samples.append(tuple(y + .5*t*((z-x) + t*((2*x-5*y+4*z-u) +
                                    t*(-x+3*y-3*z+u))) for x, y, z, u in zip(a, b, c, d)))
    samples.append(nodes[-1])
    return samples


def _sweep(nodes):
    """将中心线两侧按压力展开，首尾为圆头，转折处用重叠的短笔段衔接。"""
    samples = samples_along(nodes)
    left, right, angles = [], [], []
    for i, (x, y, width) in enumerate(samples):
        a, b = samples[max(0, i-1)], samples[min(i+1, len(samples)-1)]
        angle = math.atan2(b[1]-a[1], b[0]-a[0])
        angles.append(angle)
        nx, ny = -math.sin(angle)*width*.5, math.cos(angle)*width*.5
        left.append(QPointF(x+nx, y+ny))
        right.append(QPointF(x-nx, y-ny))

    def cap(node, angle):
        x, y, w = node
        for k in range(1, 10):
            a = angle + math.pi * (.5 - k/10)
            yield QPointF(x + w*.5*math.cos(a), y + w*.5*math.sin(a))

    return QPolygonF(left + list(cap(nodes[-1], angles[-1])) + right[::-1] +
                     list(cap(nodes[0], angles[0] + math.pi)))


@lru_cache(maxsize=40)
def _letter(ch):
    path = QPainterPath()
    path.setFillRule(Qt.WindingFill)
    for nodes in (_STROKES[ch] if ch in _STROKES else _MANGA_STROKES[ch]):
        path.addPolygon(_sweep(nodes))
        path.closeSubpath()
    return path


def dot_center(ch, path):
    """手绘的问号、叹号都以独立圆点收尾。使用变换后的实际位置。"""
    if ch in ("?", "？", "!", "！"):
        return path.toSubpathPolygons()[-1].boundingRect().center()
    return None


def _vary_pressure(path, contours, size, phase):
    """沿轮廓的法线轻微改变笔宽，封闭轮廓首尾使用同一位移。"""
    if not contours:
        return

    def signed_area(c):
        return sum(a[1]*b[2] - a[2]*b[1] for a, b in zip(c, c[1:] + c[:1]))

    # 字体的外围走向不同。按最大轮廓取方向，字内留白与外轮廓反向伸缩。
    strength = math.copysign(.011, max(map(signed_area, contours), key=abs))
    for contour in contours:
        if len(contour) < 4:
            continue
        closed = contour[0][1:] == contour[-1][1:]
        points = contour[:-1] if closed else contour
        for j, (idx, x, y) in enumerate(points):
            a, b = points[j-1], points[(j+1) % len(points)]
            dx, dy = b[1]-a[1], b[2]-a[2]
            force = (-.23 + .59*math.sin(10*x + 5*y + phase)
                     + .37*math.cos(4*x - 14*y - phase) + .15*math.sin(13*y + 9*x))
            w = strength * force / max(.00001, math.hypot(dx, dy))
            px, py = (x + w*dy)*size, (y - w*dx)*size
            path.setElementPositionAt(idx, px, py)
            if closed and j == 0:
                path.setElementPositionAt(contour[-1][0], px, py)


@lru_cache(maxsize=384)
def _font_source(font, ch, size, index):
    """按字形缓存耗时的轮廓变化。换行、改倾角或拖动排版框时只重新定位。"""
    source = QPainterPath()
    source.addText(0, 0, font, ch)
    center = source.boundingRect().center()
    source.translate(-center)
    phase = (index * 2.17 + ord(ch) * .113) % math.tau
    contours = []
    for i in range(source.elementCount()):
        point = source.elementAt(i)
        if point.isMoveTo():
            contours.append([])
        x, y = point.x / size, point.y / size
        xx = x + .028*math.sin(5*y + phase) + .012*math.sin(8*x - 3*y + phase) + .044*x*y
        yy = y + .021*math.sin(5*x - phase) + .013*math.sin(8*y + 2*x + phase) - .061*x*y
        source.setElementPositionAt(i, xx*size, yy*size)
        contours[-1].append((i, xx, yy))
    _vary_pressure(source, contours, size, phase)
    return source, center


def glyph(font, ch, size, index, tilt, vertical, anchor, manga=False):
    """竖排按字格中心定位，横排沿用所选字体的基线。只变换副本，缓存不随位置变化。"""
    original = ch
    ch = _EQUIVALENT.get(original, original)
    center = anchor
    factor = tilt / 13
    slant = (-.95, .46, -.23, .69, -.37, .28, -.64)[index % 7]
    angle = slant * tilt
    dx = (-.06, .062, -.034, .018, -.044, .052)[index % 6]
    dy = (.0, -.032, .016, -.01, -.015)[index % 5]
    width = (1., .94, .98, .96, 1.02)[index % 5]
    height = (.96, 1., .94, .99, .95)[index % 5]
    if ch in _STROKES or (manga and ch in _MANGA_STROKES):
        if not vertical:
            native = QPainterPath()
            native.addText(0, 0, font, original)
            center = anchor + native.boundingRect().center()
        scale = size / 100
        if ch == "去":
            angle = -tilt * .13
            dx, dy, width = .034, -.012, 1.02
        elif ch == "惹":
            angle = tilt * .07
            dx, dy, width = -.095, .06, .93
        elif ch == "哦":
            angle = -tilt * 1.36
        elif ch in "？！":
            angle = tilt * .72
            width, height = .79, .73
            dy = -.095
        elif ch in "っッゅ":
            width, height = .69, .70
        elif ch in "ー〜～":
            angle *= .32 if manga else 1
        source = QTransform().scale(scale, scale).translate(-50, -50).map(_letter(ch))
    else:
        source, offset = _font_source(font, ch, size, index)
        if not vertical:
            center = anchor + offset
    if not vertical:
        dx *= .24
        dy *= .65
    tr = QTransform().translate(center.x()+size*dx, center.y()+size*dy).rotate(angle)
    tr.shear(-.156 * min(factor, 1.2), .016*math.cos(index)).scale(width, height)
    return tr.map(source)

