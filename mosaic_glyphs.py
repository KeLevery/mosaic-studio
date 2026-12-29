"""单字排版。位置以字号为单位保存，独立于整层的旋转、缩放和装饰。"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (QColor, QKeySequence, QPainter, QPainterPath, QPen,
                           QShortcut, QTransform)
from PySide6.QtWidgets import (QComboBox, QDialog, QDoubleSpinBox, QHBoxLayout, QLabel,
                               QPushButton, QSpinBox, QVBoxLayout, QWidget)


HEART_CHARS = frozenset("♥♡❤💕💗💖💓💞💘💝💟❣💔🧡💛💚💙💜🖤🤍🩷🩵🩶")
DEFAULT = (0., 0., 100, 0)
MIN_SCALE, MAX_SCALE = 15, 400
MAX_SHIFT = 24


def characters(text):
    return "".join(c for c in text if c.strip() and c not in HEART_CHARS and c not in "\ufe0f\ufe0e")


def decode(values, text):
    """每个已修改字保存序号、相对横移和纵移、缩放百分比、转角。"""
    if not isinstance(values, (list, tuple)):
        raise ValueError("逐字排版数据无效")
    if not values:
        return ()
    count = len(characters(text))
    edits = {}
    for i, x, y, scale, angle in values:
        if (type(i) is not int or not 0 <= i < count or i in edits
                or not all(type(n) in (int, float) and -MAX_SHIFT <= n <= MAX_SHIFT for n in (x, y))
                or type(scale) is not int or not MIN_SCALE <= scale <= MAX_SCALE
                or type(angle) is not int or not -180 <= angle <= 180):
            raise ValueError("逐字排版的序号、坐标、大小或角度无效")
        edits[i] = (x, y, scale, angle)
    return tuple((i, *values) for i, values in sorted(edits.items()) if values != DEFAULT)


def remap(edits, before, after):
    """等长改字保留位置。插字或删字后，未改动的前缀和后缀仍跟着原字。"""
    if not edits or before == after:
        return edits
    a, b = characters(before), characters(after)
    delta = len(b) - len(a)
    if not delta:
        return edits
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    end = len(a)
    while end > start and end+delta > start and a[end-1] == b[end+delta-1]:
        end -= 1
    return tuple((i if i < start else i+delta, *params)
                 for i, *params in edits if i < start or i >= end)


def unit(item):
    return max(1., item.size * item.scale_x), max(1., item.size * item.scale_y)


def transform(item, original, paths):
    if not item.glyph_edits:
        return original, paths
    result = list(paths)
    w, h = unit(item)
    for index, x, y, percent, angle in item.glyph_edits:
        cp = paths[index]
        center = cp.boundingRect().center()
        tr = QTransform().translate(center.x()+w*x, center.y()+h*y)
        tr.rotate(angle).scale(percent/100., percent/100.).translate(-center.x(), -center.y())
        result[index] = tr.map(cp)
    path = QPainterPath()
    path.setFillRule(original.fillRule())
    for cp in result:
        path.addPath(cp)
    return path, result


def _limit(x):
    return min(MAX_SHIFT, max(-MAX_SHIFT, x))


class LetterView(QWidget):
    """使用独立图元预览。一次拖动期间固定视图，让笔画始终跟手。"""
    picked = Signal(int)
    changed = Signal(object)
    finished = Signal()
    cancelled = Signal()
    nudged = Signal(int, int)

    def __init__(self, item):
        super().__init__()
        self.item = item
        self.index = 0
        self.drag = None
        self.light = False
        self.setMinimumSize(430, 220)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.fit()

    def fit(self):
        self.bounds = QTransform().rotate(self.item.rotation()).mapRect(self.item.content_bounds())
        self.update()

    def matrix(self):
        rect = self.rect().adjusted(44, 54, -44, -38)
        c = rect.center()
        k = min(rect.width()/max(1., self.bounds.width()), rect.height()/max(1., self.bounds.height()))
        tr = QTransform().translate(c.x(), c.y()).scale(k, k)
        tr.translate(-self.bounds.center().x(), -self.bounds.center().y()).rotate(self.item.rotation())
        return tr

    def frame(self):
        bounds = self.matrix().map(self.item._char_paths[self.index]).boundingRect()
        dx, dy = max(6., 14.-bounds.width()/2), max(6., 14.-bounds.height()/2)
        box = bounds.adjusted(-dx, -dy, dx, dy)
        return box, QPointF(box.center().x(), box.top()-21), box.bottomRight()

    def paintEvent(self, event):
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#E7E3DE" if self.light else "#353C4C"))
            p.drawRoundedRect(QRectF(self.rect()), 8, 8)
            p.setPen(QPen(QColor(90, 105, 135, 60), 1))
            for x in range(self.width()//2 % 24, self.width(), 24):
                p.drawLine(x, 2, x, self.height()-2)
            for y in range(self.height()//2 % 24, self.height(), 24):
                p.drawLine(2, y, self.width()-2, y)
            p.save()
            p.setTransform(self.matrix())
            self.item.paint(p, None)
            p.restore()
            box, knob, grip = self.frame()
            p.setBrush(Qt.NoBrush)
            for line, color in ((2.6, "#1E4F96"), (1.1, "#A2D4FF")):
                p.setPen(QPen(QColor(color), line))
                p.drawRect(box)
                p.drawLine(QPointF(knob.x(), box.top()), knob)
            p.setPen(QPen(QColor("#236CCA"), 1.5))
            p.setBrush(Qt.white)
            p.drawRect(QRectF(grip.x()-5, grip.y()-5, 10, 10))
            p.setBrush(QColor("#7CBBFF"))
            p.drawEllipse(knob, 6., 6.)
        finally:
            p.end()

    def _hit(self, p):
        box, knob, grip = self.frame()
        if (p-knob).manhattanLength() <= 12:
            return self.index, "rotate"
        if (p-grip).manhattanLength() <= 12:
            return self.index, "scale"
        inverse, _ = self.matrix().inverted()
        local = inverse.map(p)
        hits = [(not path.contains(local), (path.boundingRect().center()-local).manhattanLength(), i)
                for i, path in enumerate(self.item._char_paths) if path.boundingRect().contains(local)]
        if hits:
            return min(hits)[2], "move"
        return (self.index, "move") if box.contains(p) else (None, None)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        p = event.position()
        index, mode = self._hit(p)
        if index is None:
            return
        self.picked.emit(index)
        self.setFocus()
        initial = next((data[1:] for data in self.item.glyph_edits if data[0] == index), DEFAULT)
        self.drag = mode, p, self.frame()[0].center(), initial

    def _move(self, p):
        mode, start, center, (x, y, scale, angle) = self.drag
        u, v = start-center, p-center
        if mode == "move":
            inv, _ = self.matrix().inverted()
            delta = inv.map(p) - inv.map(start)
            w, h = unit(self.item)
            x, y = _limit(x+delta.x()/w), _limit(y+delta.y()/h)
        elif mode == "scale":
            factor = QPointF.dotProduct(u, v) / max(1., QPointF.dotProduct(u, u))
            scale = min(MAX_SCALE, max(MIN_SCALE, round(scale*factor)))
        else:
            turn = math.degrees(math.atan2(v.y(), v.x()) - math.atan2(u.y(), u.x()))
            angle = (angle + round(turn) + 180) % 360 - 180
        self.changed.emit((x, y, scale, angle))

    def mouseMoveEvent(self, event):
        if self.drag:
            self._move(event.position())
        else:
            _, mode = self._hit(event.position())
            self.setCursor({"move": Qt.SizeAllCursor, "rotate": Qt.PointingHandCursor,
                            "scale": Qt.SizeFDiagCursor}.get(mode, Qt.ArrowCursor))

    def mouseReleaseEvent(self, event):
        if self.drag and event.button() == Qt.LeftButton:
            self._move(event.position())
            self.drag = None
            self.finished.emit()

    def keyPressEvent(self, event):
        if self.drag and event.key() == Qt.Key_Escape:
            self.drag = None
            self.cancelled.emit()
            return
        arrows = {Qt.Key_Left: (-1, 0), Qt.Key_Right: (1, 0),
                  Qt.Key_Up: (0, -1), Qt.Key_Down: (0, 1)}
        if event.key() in arrows and event.modifiers() in (Qt.NoModifier, Qt.ShiftModifier):
            dx, dy = arrows[event.key()]
            step = 10 if event.modifiers() == Qt.ShiftModifier else 1
            self.nudged.emit(dx*step, dy*step)
            return
        super().keyPressEvent(event)


class LetterDialog(QDialog):
    """整个预览过程不写回画布，按应用才产生一条主界面撤销记录。"""
    def __init__(self, parent, source):
        super().__init__(parent)
        self.setWindowTitle("逐字调整")
        self.setObjectName("letterEditor")
        self.setStyleSheet("""
            QDialog#letterEditor { background:#1D222B; }
            QLabel { background:transparent; }
            QLabel#letterTitle { font-size:18px; font-weight:600; color:#F4F7FF; }
            QLabel#letterHint { font-size:12px; color:#B5C7E0; }
            QPushButton { padding:5px 10px; }
            QPushButton#letterSave:enabled { background:#306ADD; color:white; border-color:#4780F0; }
            QPushButton:checked { background:#334C77; border-color:#6593D6; }
            QSpinBox, QDoubleSpinBox { padding:4px 2px 4px 6px; }
        """)
        self.item = type(source).from_dict(source.to_dict())
        self.original = self.accepted_edits = self.item.glyph_edits
        self.past, self.future = [], []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        def button(text, action):
            b = QPushButton(text)
            b.setAutoDefault(False)
            b.clicked.connect(action)
            return b

        top = QHBoxLayout()
        title = QLabel("逐字调整")
        title.setObjectName("letterTitle")
        top.addWidget(title)
        self.selector = QComboBox()
        self.selector.setMinimumWidth(94)
        self.selector.setAccessibleName("选择要调整的字")
        self.selector.addItems([f"{i+1:02d}   {ch}" for i, ch in enumerate(characters(self.item.text))])
        top.addWidget(self.selector)
        top.addStretch()
        self.b_undo = button("撤销", self.undo)
        self.b_redo = button("重做", self.redo)
        top.addWidget(self.b_undo)
        top.addWidget(self.b_redo)
        self.b_light = button("浅底", self._toggle_light)
        self.b_light.setCheckable(True)
        top.addWidget(self.b_light)
        self.b_fit = button("适应", self._fit)
        top.addWidget(self.b_fit)
        layout.addLayout(top)

        self.view = LetterView(self.item)
        layout.addWidget(self.view, 1)
        hint = QLabel("点击选字，拖动移位。上方圆点旋转，右下方块缩放。方向键微调，按住 Shift 每次移动 10 像素。")
        hint.setWordWrap(True)
        hint.setObjectName("letterHint")
        layout.addWidget(hint)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.x_spin, self.y_spin = QDoubleSpinBox(), QDoubleSpinBox()
        self.scale_spin, self.angle_spin = QSpinBox(), QSpinBox()
        w, h = unit(self.item)
        self.spins = (self.x_spin, self.y_spin, self.scale_spin, self.angle_spin)
        for spin, name, low, high, suffix in (
                (self.x_spin, "横移", -w*MAX_SHIFT, w*MAX_SHIFT, " px"),
                (self.y_spin, "纵移", -h*MAX_SHIFT, h*MAX_SHIFT, " px"),
                (self.scale_spin, "大小", MIN_SCALE, MAX_SCALE, "%"),
                (self.angle_spin, "旋转", -180, 180, "°")):
            controls.addWidget(QLabel(name))
            spin.setAccessibleName(name)
            if isinstance(spin, QDoubleSpinBox):
                spin.setDecimals(1)
            spin.setRange(low, high)
            spin.setSuffix(suffix)
            spin.setKeyboardTracking(False)
            spin.setMinimumWidth(76)
            spin.valueChanged.connect(self._spin_change)
            controls.addWidget(spin, 1)
        layout.addLayout(controls)
        footer = QHBoxLayout()
        self.reset_one = button("复位此字", self._reset_one)
        self.reset_all = button("全部复位", self._reset_all)
        footer.addWidget(self.reset_one)
        footer.addWidget(self.reset_all)
        footer.addStretch()
        self.overlap = QLabel()
        self.overlap.setStyleSheet("color:#FFCB87")
        self.overlap.setToolTip("可以故意叠写，也可以用方向键微调位置。")
        footer.addWidget(self.overlap)
        footer.addWidget(button("取消", self.reject))
        self.apply = button("应用调整", self.accept)
        self.apply.setObjectName("letterSave")
        footer.addWidget(self.apply)
        layout.addLayout(footer)
        self.selector.currentIndexChanged.connect(self._select)
        self.view.picked.connect(self.selector.setCurrentIndex)
        self.view.changed.connect(self._preview)
        self.view.finished.connect(self._commit)
        self.view.cancelled.connect(lambda: self._restore(self.accepted_edits))
        self.view.nudged.connect(self._nudge)
        for seq, action in (("Ctrl+Z", self.undo), ("Ctrl+Shift+Z", self.redo), ("Ctrl+Y", self.redo)):
            QShortcut(QKeySequence(seq), self).activated.connect(action)
        self._sync()
        screen = self.screen().availableGeometry()
        self.resize(min(770, screen.width()-48), min(612, screen.height()-72))
        self.view.setFocus()

    def _select(self, index):
        self.view.index = index
        self.view.update()
        self._sync()

    def _toggle_light(self, enabled):
        self.view.light = enabled
        self.view.update()

    def _fit(self):
        self.view.fit()

    def _value(self):
        return next((data[1:] for data in self.item.glyph_edits if data[0] == self.view.index), DEFAULT)

    def _sync(self):
        x, y, scale, angle = self._value()
        w, h = unit(self.item)
        for spin, value in zip(self.spins, (x*w, y*h, scale, angle)):
            prev = spin.blockSignals(True)
            spin.setValue(value)
            spin.blockSignals(prev)
        self.reset_one.setEnabled(self._value() != DEFAULT)
        self.reset_all.setEnabled(bool(self.item.glyph_edits))
        self.apply.setEnabled(self.item.glyph_edits != self.original)
        self.b_undo.setEnabled(bool(self.past))
        self.b_redo.setEnabled(bool(self.future))
        paths = self.item._char_paths
        current = paths[self.view.index]
        hit = next((i+1 for i, path in enumerate(paths)
                    if i != self.view.index and current.intersects(path)), None)
        self.overlap.setText(f"与第 {hit} 字重叠" if hit else "")

    def _restore(self, edits):
        self.item.set_glyph_edits(edits)
        self.view.update()
        self._sync()

    def _preview(self, value):
        index = self.view.index
        edits = [record for record in self.item.glyph_edits if record[0] != index]
        if value != DEFAULT:
            edits.append((index, *value))
        self._restore(tuple(sorted(edits)))

    def _commit(self):
        if self.item.glyph_edits == self.accepted_edits:
            return
        self.past.append((self.view.index, self.accepted_edits))
        self.past = self.past[-80:]
        self.future.clear()
        self.accepted_edits = self.item.glyph_edits
        self._sync()
        if not QRectF(self.view.rect()).contains(self.view.frame()[0].adjusted(-8, -30, 8, 8)):
            self.view.fit()

    def _travel(self, stack, reverse):
        if not stack or self.view.drag:
            return
        index, edits = stack.pop()
        reverse.append((index, self.accepted_edits))
        self.accepted_edits = edits
        self.selector.setCurrentIndex(index)
        self._restore(edits)
        self.view.fit()

    def undo(self):
        self._travel(self.past, self.future)

    def redo(self):
        self._travel(self.future, self.past)

    def _spin_change(self, value):
        # 只回写用户改过的那一项，避免其余相对偏移因面板小数位数而累积误差。
        index = self.spins.index(self.sender())
        values = list(self._value())
        values[index] = _limit(value/unit(self.item)[index]) if index < 2 else value
        self._preview(tuple(values))
        self._commit()

    def _nudge(self, dx, dy):
        if self.view.drag:
            return
        x, y, scale, angle = self._value()
        w, h = unit(self.item)
        self._preview((_limit(x+dx/w), _limit(y+dy/h), scale, angle))
        self._commit()

    def _reset_one(self):
        self._preview(DEFAULT)
        self._commit()
        self.view.fit()

    def _reset_all(self):
        self._restore(())
        self._commit()
        self.view.fit()
