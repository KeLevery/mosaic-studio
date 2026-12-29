"""日漫字效。预览、画布、草稿和导出共用字形、图案与矢量装饰。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPainterPath, QPen, QTransform


@dataclass(frozen=True)
class Style:
    key: str
    name: str
    sample: str
    tip: str
    family: str
    ink: str
    rim: str
    second: str
    weight: float
    border: float
    tilt: int
    space: int
    hearts: bool = False


STYLES = (
    Style("peach", "蜜桃软笔", "好喜欢", "桃粉渐变，白边与三颗可单独移动的爱心",
          "Yozai", "#FF87AD", "#FFFFFF", "#FA277B", .034, .060, 14, 101, True),
    Style("whisper", "轻声耳语", "悄悄…", "细笔轻落，字尾渐小，带轻柔气息线",
          "Xiaolai", "#903B5E", "#FFF9FC", "#EA86A5", .002, .028, 8, 92),
    Style("pulse", "怦然心跳", "ドキッ", "粉红反白字，错位重影与心跳线",
          "Xiaolai", "#FFF9FB", "#F02B74", "", .027, .049, 17, 97, True),
    Style("shiver", "害羞颤音", "えっ？", "摇晃的细线、两侧颤线和淡紫残影",
          "Yozai", "#55286C", "#FFFAFF", "#A85BB6", .008, .044, 19, 104),
    Style("cream", "奶油圆字", "ふわっ", "圆润的奶油色笔画、焦糖色立体边和小气泡",
          "Xiaolai", "#FFFEF0", "#A8492D", "#FFDB7D", .062, .045, 12, 101),
    Style("spark", "星光闪闪", "キラッ", "紫蓝渐变，斜向高光和四角星",
          "Yozai", "#65D4FF", "#FFFFFF", "#8244DF", .037, .049, 12, 99),
    Style("hollow", "空心速写", "ぎゅっ", "露出画面的空心笔画，叠加手绘斜线",
          "Xiaolai", "#25202D", "#FFFFFF", "", .012, .024, 12, 99),
    Style("echo", "涟漪回声", "ゆら～", "起伏的重心和逐渐消散的多层轮廓",
          "Yozai", "#10476E", "#E9F9FF", "#348D9C", .014, .034, 8, 101),
    Style("ink", "浓墨疾书", "唰！", "倾斜粗笔、飞白和速度线",
          "ZCOOL KuaiLe", "#17151C", "#FFFFFF", "", .004, .041, 16, 99),
    Style("tone", "黑白网点", "ドン！", "网点纸填色，黑描边和硬投影",
          "Xiaolai", "#FFFFFF", "#17151D", "", .046, .042, 11, 102),
    Style("burst", "爆裂冲击", "嘭！", "橙红粗字、黑色厚边、爆发碎片和冲击线",
          "Yozai", "#FFB020", "#23172B", "#FF2747", .031, .044, 19, 102),
    Style("aside", "细墨旁白", "秘密", "收敛的黑白小字，竖排右侧或横排上方加傍点",
          "Xiaolai", "#27232D", "#FFFFFF", "", .002, .037, 2, 112),
)
LOOKS = {style.key: style for style in STYLES}
PALETTES = {"original": "原色", "sakura": "樱粉", "mono": "黑白"}
MAX_AMOUNT = 160
SMALL_KANA = "ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶ"
TURN_VERTICAL = "ー―—─…‥〜～~「」『』（）()【】〔〕［］"


def preset(key, size, vertical, palette="original", *, ink_kind="auto", ink_flow="auto", ink_seed=0):
    s = LOOKS[key]
    ink, rim, second = s.ink, s.rim, s.second
    heart = "#FFBCD7" if key == "pulse" else "#FF468F"
    reverse = key in ("pulse", "cream", "tone")
    if palette == "sakura":
        ink = "#FFF9FC" if reverse else "#FF599A"
        rim = "#DD296C" if reverse else "#FFFFFF"
        if key == "burst":
            rim = "#712042"
        second = ("#FFC5E0" if reverse else "#E80064") if s.second else ""
        heart = "#FFC1DC" if reverse else "#FD4189"
    elif palette == "mono":
        reverse = reverse or key == "burst"
        ink = "#FFFFFF" if reverse else "#191919"
        rim = "#171717" if reverse else "#FFFFFF"
        second = ("#ACACAC" if reverse else "#535353") if s.second else ""
        heart = "#FFFFFF" if reverse else "#202020"
    alternate = "#909090" if palette == "mono" else "#FFA7CC" if reverse else "#A458CF"
    return dict(manga_style=key, manga_amount=100, manga_marks=True, manga_palette=palette,
                family=s.family, color=ink, color2=second or alternate,
                fill_mode="grad" if second else "solid", bold=False,
                stroke_color=rim, stroke_w=max(1, min(20, round(size * s.border))),
                tilt=s.tilt, spacing=s.space, vertical=vertical,
                hand=True, brush_ink=(key != "aside" or ink_kind != "classic"), accents=s.hearts,
                ink_kind=ink_kind, ink_flow=ink_flow, ink_seed=ink_seed,
                heart_style="sketch", heart_color=heart)


def _accent(item, original, pink="#B61754", gray="#242424"):
    if item.manga_palette == "mono":
        return gray
    if item.manga_palette == "sakura":
        return pink
    return original


def strength(item):
    return item.manga_amount / 100 if item.manga_style in LOOKS else 0.


def heart_clearance(item):
    """为厚描边和向右下方伸出的阴影多留一点空隙。"""
    heavy = item.manga_style in ("pulse", "cream", "burst", "tone")
    return item.size * strength(item) * (.105 if heavy else .05)


def weight(item, normal):
    f = strength(item)
    if not f:
        return normal
    target = LOOKS[item.manga_style].weight * item.size
    return max(0., normal + f * (target - normal))


def shape(path, ch, index, count, item, *, pen_layout=False):
    """作用于单字轮廓，保留现有换行、字重、输入内容和心形锚点。"""
    if path.isEmpty():
        return path
    key, f = item.manga_style, strength(item)
    size, vertical = item.size, item.vertical
    b = path.boundingRect()
    c = b.center()
    angle = 90 if vertical and ch in TURN_VERTICAL else 0
    x = y = slant = 0.
    sx = sy = 1.
    phase = index % 4
    if item.hand and f:
        if key == "peach":
            sx = 1 + f * (.03, -.04, .05, -.01)[phase]
            y = f * (.01, .034, -.02, .025)[phase]
        elif key == "whisper":
            along = 0. if pen_layout else min(index / max(count-1, 1), 1)
            sx = 1 - f * (.09 + .22 * along)
            sy = 1 - f * (.02 + .23 * along)
            x, y = (.09*f*along, -.1*f*along) if vertical else (0, .10*f*along)
        elif key == "pulse":
            sy = 1 + f * (.12, -.13, .035, -.12)[phase]
            sx = 1 + f * (.035, -.08, .09, -.02)[phase]
            slant = -.08*f
        elif key == "shiver":
            sx = 1 - .17*f
            sy = 1 + f * (-.06, .09, -.12, .04)[phase]
            x = f * (.035, -.055, -.025, .075)[phase]
        elif key == "cream":
            sx = 1 + .05*f
            sy = 1 - f * (.044, .12, .008, .08)[phase]
            slant = .11*f
        elif key == "spark":
            slant = -.085*f
            sy = 1 + f * (.08, -.08, .015, -.01)[phase]
        elif key == "hollow":
            sx = 1 + .035*f
            slant = -.04*f
        elif key == "echo":
            wave = f * .143 * math.sin(index*1.84 - .45)
            x, y = (wave, 0) if vertical else (0, wave)
            slant = wave
        elif key in ("ink", "tone", "burst"):
            emph = (.094, -.073, .057, -.065)[phase]
            sy = 1 + f * (emph + (.082 if key == "ink" else .01))
            sx = 1 + f * (emph - (.098 if key == "ink" else 0))
            slant = f * {"ink": -.22, "tone": -.067, "burst": -.15}[key]
        elif key == "aside":
            sx, sy = 1 - .1*f, 1 - .035*f
    if not pen_layout and ch in SMALL_KANA:
        # 不同字体的小假名尺寸不一致，小字在竖排靠右上、横排靠下。
        limit = (.58 if ch in "ッっ" else .67) * size
        k = min(1., limit/max(b.width(), b.height()))
        sx *= k
        sy *= k
        if vertical:
            x += .14
            y -= .105
        else:
            x -= .09
    if not pen_layout and vertical and ch in "、。．，":
        x += .21
        y -= .19
    tr = QTransform().translate(c.x() + x*size, c.y() + y*size)
    tr.shear(slant, 0).scale(sx, sy).rotate(angle).translate(-c.x(), -c.y())
    return tr.map(path)


def _color(value, opacity=1.):
    c = QColor(value)
    c.setAlphaF(max(0., min(1., opacity)))
    return c


def _stroke(p, path, color, width, fill=False):
    if width <= 0:
        return
    p.setPen(QPen(color, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(color if fill else Qt.NoBrush)
    p.drawPath(path)


def _layer(p, path, color, width, dx=0, dy=0, opacity=1., fill=True):
    p.save()
    p.translate(dx, dy)
    _stroke(p, path, _color(color, opacity), width, fill)
    p.restore()


def _scale(item):
    # 线宽沿用画布的原图像素，避免横向拉伸时投影、笔迹膨胀。
    return item.size * min(1.25, item.scale_x, item.scale_y)


def underpaint(p, item, pen_width):
    """基础文字之前画描边、回声和投影。"""
    f = strength(item)
    if not f:
        return
    key, path = item.manga_style, item._text_path
    d = _scale(item) * f
    width = 2*item.stroke_w + pen_width
    if key in ("peach", "spark", "whisper"):
        tint = {"peach": "#DD2267", "spark": "#6335C7", "whisper": "#FFEBF4"}[key]
        tint = (_accent(item, tint, "#FFDEEC", "#FFFFFF") if key == "whisper"
                else _accent(item, tint))
        for halo, opacity in ((.16, .065), (.10, .115), (.055, .18)):
            _layer(p, path, tint, width + halo*d, 0, .02*d, opacity*min(f, 1))
        if key != "whisper":
            _layer(p, path, tint, width+.03*d, .02*d, .035*d, min(1, .86*f))
    elif key == "shiver":
        for j, cp in enumerate(item._char_paths):
            flip = 1 if j % 2 else -1
            for side in (1, -1):
                _layer(p, cp, item.color, width+.025*d, .051*d*side, .022*d*flip*side, .29*f, False)
    elif key == "echo":
        for i in range(3, 0, -1):
            dx, dy = (.096, .02) if item.vertical else (.022, .089)
            _layer(p, path, item.stroke_color, .042*d, dx*i*d, dy*i*d, (.48-.097*i)*f, False)
            _layer(p, path, item.color, .019*d, dx*i*d, dy*i*d, (.68-.15*i)*f, False)
    elif key in ("pulse", "cream", "tone", "burst"):
        dx, dy, ink = {"pulse": (.045, .064, "#B01357"), "cream": (.014, .086, "#ED8740"),
                       "tone": (.061, .070, "#191620"), "burst": (.078, .099, "#23172B")}[key]
        ink = _accent(item, ink, "#8C123E", "#161616")
        _layer(p, path, "#FFFFFF", width+.07*d, dx*d, dy*d)
        _layer(p, path, "#FFFFFF", width+.07*d)
        for k in (1., .66, .33):
            _layer(p, path, ink, width+.006*d, dx*d*k, dy*d*k)
    elif key == "ink":
        _layer(p, path, _accent(item, "#1D1820"), width+.024*d, -.045*d, .047*d, .85)
    elif key == "hollow":
        _layer(p, path, item.stroke_color, width+.012*d, opacity=.85, fill=False)


@lru_cache(maxsize=6)
def _texture(kind, color):
    """用可平铺的笔刷限定网点和排线的开销，图案锚定在文字坐标系。"""
    tile = QImage(48, 48, QImage.Format_ARGB32_Premultiplied)
    tile.fill(Qt.transparent)
    painter = QPainter(tile)
    try:
        painter.setRenderHint(QPainter.Antialiasing)
        if kind == "dots":
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color))
            for x, y in ((12, 12), (36, 36)):
                painter.drawEllipse(QPointF(x, y), 9.7, 9.7)
        else:
            painter.setPen(QPen(QColor(color), 5.2))
            for v in (-24, 0, 24, 48, 72):
                painter.drawLine(v-48, 48, v+48, 0)
    finally:
        painter.end()
    return tile


def _spike(x, y, dx, dy, width):
    """从粗端到尖端的一笔。"""
    path = QPainterPath()
    r = .5*width / max(.001, math.hypot(dx, dy))
    a, b = dy*r, -dx*r
    path.moveTo(x+a, y+b)
    path.lineTo(x+dx, y+dy)
    path.lineTo(x-a, y-b)
    path.closeSubpath()
    return path


def overpaint(p, item):
    """普通字色、渐变和多色填充均可继续用，图案只覆盖着墨部分。"""
    f = strength(item)
    if not f:
        return
    key, path = item.manga_style, item._text_path
    d = _scale(item)
    p.save()
    try:
        if key in ("tone", "hollow"):
            brush = QBrush(_texture("dots" if key == "tone" else "lines",
                                    _accent(item, "#1A1820", "#DB196E", "#191919")))
            unit = max(3.2, d * (.093 if key == "tone" else .12)) / 48.
            brush.setTransform(QTransform().scale(unit, unit))
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.setOpacity(min(1., f*.94))
            p.fillPath(path, brush)
        elif key in ("peach", "cream", "spark", "ink"):
            p.setClipPath(path, Qt.IntersectClip)
            p.setOpacity(min(1., f))
            for j, cp in enumerate(item._char_paths):
                r = cp.boundingRect()
                x, y, w, h = r.left(), r.top(), r.width(), r.height()
                if key == "ink":
                    for k in range(6):
                        t = .1 + .8 * ((j*19 + k*37) % 71) / 71
                        sliver = _spike(x+w*.09, y+t*h, .88*w, -.29*h, d*(.007+.003*(k%3)))
                        p.fillPath(sliver, _color(item.stroke_color, .87))
                else:
                    angle = -.30 if key == "spark" else -.085
                    for at, width, alpha in ((.31, .09, .39), (.416, .022, .56)):
                        if key == "peach":
                            width *= .57
                            alpha *= .66
                        stripe = QPainterPath()
                        stripe.moveTo(x, y+at*h)
                        stripe.lineTo(x+w, y+(at+angle)*h)
                        stripe.lineTo(x+w, y+(at+angle+width)*h)
                        stripe.lineTo(x, y+(at+width)*h)
                        stripe.closeSubpath()
                        p.fillPath(stripe, _color("#FFFFFF", alpha))
    finally:
        p.restore()


def _star(x, y, r):
    path = QPainterPath(QPointF(x, y-r))
    path.quadTo(x+.10*r, y-.10*r, x+.76*r, y)
    path.quadTo(x+.10*r, y+.10*r, x, y+r)
    path.quadTo(x-.10*r, y+.10*r, x-.76*r, y)
    path.quadTo(x-.10*r, y-.10*r, x, y-r)
    return path


def _wave(x, y, length, amp):
    path = QPainterPath(QPointF(x, y))
    for i in range(3):
        stride = length/3
        path.cubicTo(x-amp, y+stride*.4, x+amp, y+stride*.6, x, y+stride)
        y += stride
    return path


def ornaments(item):
    """只生成与字效关联的小笔画，爱心由单独的可编辑路径负责。"""
    f = strength(item)
    if not f or not item.manga_marks or not item._char_paths:
        return []
    key = item.manga_style
    size = _scale(item)
    d = size * min(1.32, f**.65)
    r = item._text_path.boundingRect()
    l, t, w, h = r.left(), r.top(), r.width(), r.height()
    right, bottom = l+w, t+h
    pad = item.stroke_w + .045*size
    line = max(.4, .026*d)
    ink = item.color
    white = "#FFFFFF"
    if key in ("pulse", "cream", "tone", "burst"):
        ink = item.stroke_color
    parts = []

    def mark(path, color=ink, pen=0., edge=white):
        parts.append((path, color, pen, edge))

    if key in ("peach", "spark"):
        for i, (x, y, rad) in enumerate(((right+pad+.11*d, t+.14*h, .174),
                                         (right+pad+.26*d, t-.025*d, .076),
                                         (l-pad-.09*d, bottom-.14*h, .128))):
            if key == "peach":
                if i == 2:
                    continue
                mark(_star(x, y, rad*d*.73), _accent(item, "#FF85B7", "#FF599A"))
            else:
                mark(_star(x, y, rad*d), _accent(item, "#FFDF64", "#FFBCDA", white) if i != 1 else white,
                     0., _accent(item, "#6546A3"))
    elif key == "whisper":
        x, y = right+pad, bottom-.46*d
        for i in (0, 1):
            ax = x + i*.102*d
            p = QPainterPath(QPointF(ax, y+.29*d))
            p.cubicTo(ax+.22*d, y+.21*d, ax-.06*d, y+.09*d, ax+.13*d, y-.015*d)
            mark(p, item.color2, line*.72)
    elif key == "pulse":
        x, y = right+pad, t+.13*h
        p = QPainterPath(QPointF(x, y))
        for dx, dy in ((.105, -.025), (.122, -.146), (.219, .054), (.245, -.068), (.38, -.108)):
            p.lineTo(x+dx*d, y+dy*d)
        mark(p, ink, line*1.32)
    elif key == "shiver":
        for i in range(2):
            gap = pad + (.055+i*.095)*d
            for sign in (-1, 1):
                x = l-gap if sign < 0 else right+gap
                y = t+.08*h if sign < 0 else bottom-.08*h-.6*d
                mark(_wave(x, y+.072*d*i, (.63-.14*i)*d, .085*d), ink, line*.88)
    elif key == "cream":
        for x, y, radius in ((right+pad+.12*d, t+.23*d, .081),
                             (right+pad+.04*d, t+.015*d, .042),
                             (l-pad-.08*d, bottom-.21*d, .06)):
            path = QPainterPath()
            path.addEllipse(QPointF(x, y), radius*d, radius*d)
            mark(path, ink, line)
    elif key == "echo":
        for i in range(2):
            x = l-pad-.11*d-i*.096*d
            y = t+h*.39
            path = QPainterPath(QPointF(x, y-.24*d))
            path.cubicTo(x-.15*d, y-.13*d, x-.15*d, y+.13*d, x, y+.24*d)
            mark(path, item.color2, line*.85)
    elif key == "aside":
        for cp in item._char_paths:
            b = cp.boundingRect()
            if item.vertical:
                x, y = b.right()+pad+.08*d, b.center().y()
            else:
                x, y = b.center().x(), b.top()-pad-.075*d
            dot = QPainterPath()
            dot.addEllipse(QRectF(-.032*d, -.065*d, .064*d, .13*d))
            mark(QTransform().translate(x, y).rotate(37).map(dot))
    elif key in ("ink", "hollow"):
        for k, length in enumerate((.26, .49, .34)):
            x = l-pad+.019*d*k
            y = bottom-.40*d+.094*d*k
            mark(_spike(x, y, -length*d, .48*length*d, .034*d))
        if key == "ink":
            mark(_spike(right+pad, t+.14*d, .44*d, -.22*d, .074*d))
            mark(_spike(right+pad+.018*d, t+.26*d, .27*d, -.13*d, .036*d))
    elif key in ("tone", "burst"):
        for x, y, side in ((right+pad, t+.13*h, 1), (l-pad, bottom-.16*h, -1)):
            for i, (dx, dy) in enumerate(((.11, -.34), (.315, -.24), (.34, -.025))):
                width = .088 if i == 1 else .062
                if key == "tone":
                    mark(_spike(x+side*dx*d, y+side*dy*d,
                                -side*.76*dx*d, -side*.76*dy*d, width*d))
                else:
                    p = _spike(x+side*dx*d*.34, y+side*dy*d*.34,
                               side*dx*d*1.23, side*dy*d*1.23, width*d*1.55)
                    mark(p, item.color if i == 1 else ink)
    return parts


def visual_bounds(item):
    """预留墨迹、投影和装饰的空间。调整手柄、缓存和低倍率预览都使用此范围。"""
    f = strength(item)
    if not f or item._text_path.isEmpty():
        return QRectF()
    d = _scale(item)*f
    pad = item.stroke_w + .04*item.size + .035*d
    extra = {"echo": (.31, .30), "ink": (.07, .07), "tone": (.105, .122),
             "cream": (.07, .135), "burst": (.123, .15), "pulse": (.10, .11)}
    dx, dy = extra.get(item.manga_style, (.115, .115))
    bounds = item._text_path.boundingRect().adjusted(-pad-.065*d, -pad-.065*d,
                                                     pad+dx*d, pad+dy*d)
    for path, _, width, _ in item._manga_marks:
        edge = .5*width + .028*d + 1
        bounds = bounds.united(path.boundingRect().adjusted(-edge, -edge, edge, edge))
    return bounds


def paint_marks(p, item):
    if not item._manga_marks:
        return
    p.save()
    rim = _scale(item) * .036 * strength(item)
    for path, color, width, edge in item._manga_marks:
        _stroke(p, path, QColor(edge), width + rim, not width)
        if width:
            _stroke(p, path, QColor(color), width)
        else:
            p.fillPath(path, QColor(color))
    p.restore()

