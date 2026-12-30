"""手绘漫画字。以笔画中心线构造轮廓，再按实际墨迹排版，不依赖随机状态或设备像素比。"""
from __future__ import annotations

from functools import lru_cache
import math
import unicodedata

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QPainterPath, QPolygonF, QTransform

import mosaic_lettering as old
import mosaic_manga as manga
from mosaic_ink_catalog import HIRAGANA, KATAKANA, HANZI

PENS = {"auto": "自动笔型", "soft": "圆头软笔", "fine": "细尖蘸笔", "bold": "疾书粗笔", "classic": "旧版笔触"}
FLOWS = {"auto": "自动排版", "natural": "自然错落", "arc": "弧线", "fade": "渐弱", "rush": "冲刺", "straight": "直排"}
MAX_SEED = 65535
# 根据字效选择笔型和节奏，面板中手动选的笔型和节奏优先。
_DEFAULTS = {
    "whisper": ("fine", "fade"), "shiver": ("fine", "natural"),
    "cream": ("soft", "arc"), "spark": ("soft", "arc"), "echo": ("fine", "arc"),
    "hollow": ("soft", "natural"), "ink": ("bold", "rush"), "tone": ("bold", "natural"),
    "burst": ("bold", "rush"), "aside": ("fine", "straight"),
}
_SMALL = dict(zip("ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶ",
                  "あいうえおつやゆよわかけアイウエオツヤユヨワカケ"))
_DOTS = (((72, 9, 5), (77, 15, 9), (80, 22, 3)),
         ((85, 4, 5), (91, 10, 9), (94, 16, 3)))
_RING = (((84, 5, 6), (77, 9, 7), (76, 17, 7), (82, 22, 7),
          (90, 21, 6), (94, 13, 7), (91, 6, 6), (84, 5, 6)),)
_FORMS = {**old._STROKES, **old._MANGA_STROKES, **HIRAGANA, **KATAKANA, **HANZI}


def enabled(item):
    return item.hand and item.brush_ink and item.ink_kind != "classic"


def profile(item):
    pen, flow = _DEFAULTS.get(item.manga_style, ("soft", "natural"))
    return (pen if item.ink_kind == "auto" else item.ink_kind,
            flow if item.ink_flow == "auto" else item.ink_flow)


@lru_cache(maxsize=512)
def strokes_for(ch):
    """浊音先给右上方让位，再添加两点或圆圈。拗音由同一大字的骨架缩写。"""
    canonical = old._EQUIVALENT.get(ch, _SMALL.get(ch, ch))
    parts = unicodedata.normalize("NFD", canonical)
    if len(parts) == 2 and parts[1] in ("\u3099", "\u309a") and parts[0] in _FORMS:
        base = _FORMS[parts[0]]
        accent = _RING if parts[1] == "\u309a" else _DOTS
        # 仅挪动靠近附点的笔画，保留下半部饱满的字面。
        def shift(x, y, width):
            amount = max(0., min(1., (x - 42)/28)) * max(0., min(1., (51-y)/30))
            return x - 9*amount, y + 15*amount, width
        return tuple(tuple(shift(*p) for p in s) for s in base) + accent
    return _FORMS.get(canonical)


def _bend(nodes, phase, power):
    """用连续的小幅偏移改变运笔轨迹。同一笔迹重新排版时不改变笔画。"""
    result = []
    for i, (x, y, width) in enumerate(nodes):
        dx = 1.25*math.sin(phase + y*.052) + .78*math.sin(phase*2 + x*.088)
        dy = 1.16*math.cos(phase - x*.068) + .60*math.sin(phase*3 + y*.13)
        force = 1 + power*(.10*math.sin(phase + i*1.7) + .065*math.cos(phase*1.4))
        result.append((x + dx*power, y + dy*power, width*force))
    return result


def _ribbon(nodes, kind, phase):
    """椭圆笔尖贴着曲线行走，按切线方向、入笔和提锋位置计算两侧边界。"""
    pts = old.samples_along(nodes)
    tilt, flat, weight = {"soft": (-.44, .86, 1.13), "fine": (-.64, .62, .94),
                           "bold": (-.49, .64, 1.54)}[kind]
    tilt += .10*math.sin(phase)
    cs, sn = math.cos(tilt), math.sin(tilt)
    left, right = [], []
    for i, (x, y, width) in enumerate(pts):
        a, b = pts[max(i-1, 0)], pts[min(i+1, len(pts)-1)]
        dx, dy = b[0]-a[0], b[1]-a[1]
        t = i/(len(pts)-1)
        # 把曲线法向量旋入笔尖坐标系，求椭圆上该法向的切点。
        angle = math.atan2(dx*cs + dy*sn, dx*sn - dy*cs)
        theta = math.atan2(flat*math.sin(angle), math.cos(angle))
        pressure = 1 + .11*math.sin(phase + 4.7*t) - .09*math.cos(7.1*t)
        if kind == "fine":
            pressure *= .64 + .36*math.sin(math.pi*t)**.52
        if nodes[-1][2] <= 5 or kind == "bold":
            pressure *= 1 - (.74 if nodes[-1][2] <= 5 else .42)*t**5
        r = max(.23, width*weight*pressure*.5)
        u, v = r*math.cos(theta), flat*r*math.sin(theta)
        nx, ny = cs*u - sn*v, sn*u + cs*v
        left.append(QPointF(x+nx, y+ny))
        right.append(QPointF(x-nx, y-ny))
        if i == 0:
            start = x, y, r, theta + math.pi
        if i == len(pts)-1:
            end = x, y, r, theta

    def cap(x, y, r, angle):
        for j in range(1, 9):
            theta = angle - math.pi*j/9
            u, v = r*math.cos(theta), flat*r*math.sin(theta)
            yield QPointF(x+cs*u-sn*v, y+sn*u+cs*v)

    return QPolygonF(left + list(cap(*end)) + right[::-1] + list(cap(*start)))


@lru_cache(maxsize=1024)
def outline(ch, kind, variant):
    """缓存无字号、无旋转的矢量字形。返回值仅用作变换的源路径。"""
    strokes = strokes_for(ch)
    if not strokes:
        return None
    path = QPainterPath()
    path.setFillRule(Qt.WindingFill)
    power = .62 if len(strokes) >= 12 else .76 if len(strokes) >= 6 else 1.15
    # 繁密的口字旁和内框要给笔锋留白，避免刻意加粗时封死。
    density = max(.70, 1 - max(0, len(strokes)-7) * (.025 if kind == "bold" else .017))
    for i, nodes in enumerate(strokes):
        phase = variant*2.38 + ord(ch)*.131 + i*2.71
        points = _bend(nodes, phase, power)
        if density < 1.:
            points = [(x, y, width * density) for x, y, width in points]
        path.addPolygon(_ribbon(points, kind, phase))
        path.closeSubpath()
    path.translate(-path.boundingRect().center())
    return path


def ink_weight(item, weight):
    """保留收锋，字重主要由笔尖产生，轮廓只补足小字号需要的厚度。"""
    if not enabled(item):
        return weight
    kind, _ = profile(item)
    ratio = {"soft": .40, "fine": .17, "bold": .28}[kind]
    return min(item.size*.016, weight*ratio) + (item.size*.012 if item.bold else 0.)


def _pose(flow, t, count, phase, size):
    """返回字面缩放、基线位移和倾角。每一行独立起笔、收笔。"""
    if count <= 1 or flow == "straight":
        return 1., 0., 0.
    if flow == "arc":
        amp = min(.76, (count-1)*.158)
        return (1 - .14*abs(2*t-1), 4*amp*t*(1-t)*size, 22*(2*t-1))
    if flow == "fade":
        return 1.06-.39*t, size*(.09*math.sin(t*4.9) - .17*t), 5*math.sin(5*t)
    if flow == "rush":
        return .71+.47*t, min(1.12, .20*(count-1))*size*t, -10.
    return 1. + .067*math.sin(phase), size*.054*math.cos(phase), 0.


def _glyph(item, font, ch, index, t, count, kind, flow):
    size = item.size
    variant = (index*11 + item.ink_seed*7) % 37
    source = outline(ch, kind, variant)
    if source is None:
        # 任意输入沿用用户所选字体，并按相同的种子模拟轻微提按。
        path, _ = old._font_source(font, ch, size, variant)
        path = path.translated(-path.boundingRect().center())
    else:
        path = QTransform.fromScale(size/100., size/100.).map(source)

    phase = index*2.41 + item.ink_seed*1.83 + .21
    vertical = item.vertical
    scale, cross, tangent = _pose(flow, t, count, phase, size)
    if flow != "straight":
        tilt = item.tilt
        tangent += (tilt*.55*math.sin(phase-1.37) + tilt*.18*math.sin(index*5.41+item.ink_seed))
        if ch == "哦":
            tangent = -tilt * 1.19
        elif ch in "去惹":
            tangent *= .27
        if ch in manga.TURN_VERTICAL:
            tangent *= .24
        cross += size*.033*math.sin(phase*1.79)
        slant = min(1.4, tilt/13)*(-.15 + .042*math.sin(phase+1.12))
    else:
        slant = 0.
    sx, sy = scale, scale
    if ch in _SMALL:
        factor = .63 if ch in "ッっ" else .72
        sx, sy = scale*factor, scale*factor
        cross += size*scale*(.14 if vertical else -.16)
    elif ch in "?!？！":
        sx *= .81
        sy *= .85
    elif ch in "、。":
        cross += size*scale*(.23 if vertical else -.24)
    if item.manga_style in manga.LOOKS:
        path = manga.shape(path, ch, index, count, item, pen_layout=True)
    elif vertical and ch in manga.TURN_VERTICAL:
        path = QTransform().rotate(90).map(path)
    tr = QTransform().translate(cross if vertical else 0., 0. if vertical else -cross)
    tr.rotate(tangent).shear(slant, 0.).scale(sx, sy)
    return tr.map(path)


_OPEN = "「『（【《〈〔［“‘(["
_CLOSE = "ー〜～~…‥、。，．！？；：!?.,;:」』）】》〉〕］”’)]"
_PAUSE = "〜～~…‥、。，．！？；：!?,;:」』”"


def _wrap(line, widths, limit):
    """用累计字宽找合法断点。行内有合适的停顿时，优先让下一句另起一行。"""
    if widths[-1] <= limit:
        yield line
        return
    cuts = [0]
    for i in range(1, len(line)):
        ch = line[i][1]
        if ch not in _SMALL and ch not in _CLOSE and line[i-1][1] not in _OPEN:
            cuts.append(i)
    cuts.append(len(line))
    start, last = 0, len(cuts)-1
    while start < last:
        end = start+1
        offset = widths[cuts[start]]
        # 小假名和长音跟着前面的字走，句末标点允许挂在行尾。
        while end < last and widths[cuts[end]+1] - offset <= limit:
            if line[cuts[end]][1] in _OPEN and widths[cuts[end+1]] - offset > limit:
                break
            end += 1
        if end < last:
            remaining = (math.ceil((widths[-1]-offset)/limit) - 1) * limit
            for stop in range(end, start, -1):
                if widths[cuts[stop]] - offset < limit*.48:
                    break
                if line[cuts[stop]-1][1] in _PAUSE and widths[-1] - widths[cuts[stop]] <= remaining:
                    end = stop
                    break
            # 末尾只剩一个音节时，给它留一个同伴，保留明确的句末停顿。
            if (end == last-1 and end-start >= 3 and line[cuts[end]-1][1] not in _PAUSE
                    and widths[-1]-widths[cuts[end-1]] <= limit):
                end -= 1
        yield line[cuts[start]:cuts[end]]
        start = end


def _lines(tokens, per, vertical, fm, char_w, heart_d):
    """先保留手动换行，再按组断行。手绘字格不依赖设备字体的宽度。"""
    limit = max(1, per) + .005
    line, widths = [], [0.]
    for kind, ch in tokens:
        if kind == "nl":
            yield from _wrap(line, widths, limit)
            line, widths = [], [0.]
            continue
        if kind == "heart":
            width = heart_d/char_w
        elif ch in _SMALL:
            width = .65
        elif not ch.strip():
            width = .54
        else:
            width = 1. if vertical or strokes_for(ch) else fm.horizontalAdvance(ch)/char_w
        line.append((kind, ch))
        widths.append(widths[-1] + width)
    if line:
        yield from _wrap(line, widths, limit)


def _translate(path, along, cross, vertical):
    if vertical:
        path.translate(cross, along)
    else:
        path.translate(along, -cross)


def _pair_gap(previous, path, size, vertical, gap, extent):
    """按真实墨迹收紧字距，同时检查落点与额外余量，避免略过浊点等细小笔画。"""
    def clear(distance):
        shifted = path.translated(0, distance) if vertical else path.translated(distance, 0)
        return not previous.intersects(shifted)

    for tuck in (.11*size, .05*size):
        delta = gap - min(tuck, extent*.25)
        if clear(delta-.052*size) and (delta >= 0 or clear(delta)):
            return delta
    return gap


def compose(item, tokens, per, font, fm, char_w, heart_d, make_heart):
    """排版结果供预览、气泡、单颗爱心、框选重排和导出共用。"""
    kind, flow = profile(item)
    vertical, size = item.vertical, item.size
    index, cross_edge = 0, None
    baseline = 0.
    order = _lines(tokens, per, vertical, fm, char_w, heart_d)
    for row, line in enumerate(order):
        count = sum(1 for k, ch in line if k == "char" and ch.strip())
        along = 0.
        previous = None
        placed = []
        row_start = index
        for k, ch in line:
            if not ch.strip():
                along += size*.54
                previous = None
                continue
            if k == "heart":
                path = make_heart(0., 0.)
            else:
                t = (index-row_start)/max(1, count-1)
                path = _glyph(item, font, ch, index, t, count, kind, flow)
                index += 1
            box = path.boundingRect()
            extent = box.height() if vertical else box.width()
            _translate(path, along - (box.top() if vertical else box.left()), 0., vertical)
            if previous is not None:
                base = .092 if ch in _SMALL else .114
                gap = max(.03*size, size*(base + (item.spacing-100)*.006) + .56*item.stroke_w)
                delta = (gap if flow == "straight" or count > 80 else
                         _pair_gap(previous, path, size, vertical, gap, extent))
                _translate(path, delta, 0., vertical)
                along += delta
            along += extent
            previous = path
            placed.append((k, ch, path))
        if placed:
            rects = [p.boundingRect() for _, _, p in placed]
            near = max(r.right() if vertical else -r.top() for r in rects)
            far = min(r.left() if vertical else -r.bottom() for r in rects)
            if cross_edge is not None:
                baseline = min(baseline, cross_edge - near - .16*size)
            cross_edge = baseline + far
            for k, ch, path in placed:
                _translate(path, 0., baseline, vertical)
                yield row, k, ch, path
        baseline -= size*(1.22 if vertical else 1.28)*item.spacing/100.
