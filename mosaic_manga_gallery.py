"""可用实际台词试排的日漫字效选择器。点选前不改画布或撤销记录。"""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QTransform
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QDialog, QGridLayout, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

import mosaic_accents as hearts
import mosaic_ink as ink
import mosaic_manga as manga
from mosaic_word_picker import choose_word
from mosaic_words import WRITINGS


PHRASES = (
    ("心情反应", ("ドキッ", "ドキドキ", "きゅん", "ぽっ", "びくっ", "えっ？", "ふふっ", "わくわく")),
    ("轻柔动作", ("ぎゅっ", "そっと", "ふわっ", "すっ", "ぽんっ", "なでなで", "こっそり", "ゆらゆら")),
    ("声响气氛", ("キラッ", "シュッ", "ドン！", "バンッ", "ガタン", "ざわ…", "シーン…", "ゴゴゴ…")),
    ("中文拟声", ("怦怦", "扑通", "咚咚", "哗啦", "咔嚓", "噗嗤", "嘭！", "咻～")),
)


class InkControls(QWidget):
    """试排和图层面板共用同一组笔型、排版和笔迹编号。"""
    changed = Signal()

    def __init__(self, compact=False):
        super().__init__()
        self.seed = 0
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4 if compact else 8)
        self.pen = QComboBox()
        self.flow = QComboBox()
        for name, combo, choices in (("笔型", self.pen, ink.PENS), ("排版", self.flow, ink.FLOWS)):
            combo.setAccessibleName(name)
            for key, title in choices.items():
                combo.addItem(title, key)
            combo.setFixedHeight(27 if compact else 30)
            combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            combo.currentIndexChanged.connect(self._change)
            row.addWidget(combo, 1)
        self.pen.setToolTip("自动笔型会跟随字效。软笔圆润，细尖笔有明显提按，粗笔适合冲击音。旧版笔触保留原有字形。")
        self.flow.setToolTip("根据墨迹安排字距，可沿弧线排列、逐渐收小或向前冲刺。每一行单独排版。")
        self.remix = QPushButton("换笔迹")
        self.remix.setAutoDefault(False)
        self.remix.setFixedHeight(27 if compact else 30)
        self.remix.setToolTip("换一组轻重、起收笔和错落变化。当前笔迹会随草稿保存。")
        self.remix.clicked.connect(self._next)
        row.addWidget(self.remix)
        if compact:
            self.setStyleSheet("QComboBox { padding: 2px 4px; } QPushButton { padding:2px 6px; }")

    def load(self, kind, flow, seed):
        for combo, value in ((self.pen, kind), (self.flow, flow)):
            previous = combo.blockSignals(True)
            combo.setCurrentIndex(max(0, combo.findData(value)))
            combo.blockSignals(previous)
        self.seed = seed
        self._sync()

    def options(self):
        return dict(ink_kind=self.pen.currentData(), ink_flow=self.flow.currentData(), ink_seed=self.seed)

    def _next(self):
        self.seed = (self.seed+1) % (ink.MAX_SEED+1)
        self._change()

    def _sync(self):
        enhanced = self.pen.currentData() != "classic"
        self.flow.setEnabled(enhanced)
        self.remix.setEnabled(enhanced)

    def _change(self):
        self._sync()
        self.changed.emit()


class PreviewCard(QPushButton):
    def __init__(self, style, number, active):
        super().__init__(style.name)
        self.style_info = style
        self.number = number
        self.active = active
        self.light = False
        self.item = None
        self._preview_key = None
        self._preview = None
        self.setAccessibleName(f"{style.name}，{style.tip}")
        self.setToolTip(style.tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setAutoDefault(False)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(132, 104)

    def sizeHint(self):
        return QSize(180, 184)

    def _render_preview(self, frame):
        """每张卡片只保留当前尺寸的一个高清预览，悬停和焦点切换只需重绘边框。"""
        ratio = self.devicePixelRatioF()
        key = self.item, self.size(), self.light, ratio
        if key == self._preview_key:
            return self._preview
        image = QImage(self.size()*ratio, QImage.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(ratio)
        image.fill(QColor("#EDE9E6" if self.light else "#353C4A"))
        p = QPainter(image)
        try:
            p.setRenderHint(QPainter.Antialiasing)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            area = frame.adjusted(10, 9, -10, -41)
            angle = self.item.rotation()
            b = QTransform().rotate(angle).mapRect(self.item.content_bounds())
            k = min(area.width()/max(b.width(), 1), area.height()/max(b.height(), 1))
            p.translate(area.center())
            p.scale(k, k)
            p.translate(-b.center())
            p.rotate(angle)
            self.item.paint(p, None)
        finally:
            p.end()
        self._preview_key, self._preview = key, image
        return image

    def paintEvent(self, event):
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.Antialiasing)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            frame = QRectF(self.rect()).adjusted(1, 1, -1, -1)
            clip = QPainterPath()
            clip.addRoundedRect(frame, 9, 9)
            p.setClipPath(clip)
            hover = self.underMouse() or self.hasFocus()
            if self.item is not None:
                p.drawImage(0, 0, self._render_preview(frame))
            else:
                p.fillRect(frame, QColor("#EDE9E6" if self.light else "#353C4A"))
            foot = QRectF(0, self.height()-32, self.width(), 32)
            p.fillRect(foot, QColor("#343C4F" if hover else "#272D38"))
            p.setClipping(False)
            p.setPen(QColor("#FFB6D4" if self.active else "#F1F4FC"))
            font = self.font()
            font.setPixelSize(13)
            font.setBold(True)
            p.setFont(font)
            p.drawText(foot.adjusted(12, 0, -6, 0), Qt.AlignVCenter | Qt.AlignLeft, self.text())
            font.setBold(False)
            font.setPixelSize(11)
            p.setFont(font)
            p.setPen(QColor("#FFA5CC" if self.active else "#A9B3C4"))
            p.drawText(foot.adjusted(0, 0, -12, 0), Qt.AlignVCenter | Qt.AlignRight,
                       "当前" if self.active else f"{self.number:02d}")
            border = "#F48AB7" if self.active else "#96B7FB" if hover else "#434C5E"
            p.setPen(QPen(QColor(border), 2 if hover or self.active else 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(frame, 9, 9)
        finally:
            p.end()


class Gallery(QDialog):
    def __init__(self, parent, item_factory, current=None, favorites=None):
        super().__init__(parent)
        self.setWindowTitle("日漫字效")
        self.setObjectName("mangaGallery")
        self.item_factory = item_factory
        self.favorites = favorites if favorites is not None else set()
        self.original = current.text if current is not None and current.text.strip() else ""
        self.layer = current.to_dict() if self.original else None
        self._last_preview = None
        self.choice = None
        self.setStyleSheet("""
            QDialog#mangaGallery { background: #1C2028; }
            QLabel { background: transparent; }
            QLabel#galleryTitle { color: #F8FAFF; font-size: 20px; font-weight: 600; }
            QLabel#galleryNote { color: #ACB8CC; font-size: 12px; }
            QLineEdit { padding: 6px 10px; border-radius: 6px; }
            QPushButton { padding: 5px 12px; }
            QPushButton:checked { background: #385278; border-color: #658AC6; }
            QPushButton#soundWords { padding: 5px 21px 5px 10px; }
            QPushButton#soundWords::menu-indicator { subcontrol-origin: padding; right: 6px; }
            QMenu::item { font-size: 14px; padding: 7px 22px; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 16)
        layout.setSpacing(10)
        top = QHBoxLayout()
        title = QLabel("日漫字效")
        title.setObjectName("galleryTitle")
        top.addWidget(title)
        self.note = QLabel()
        self.note.setObjectName("galleryNote")
        top.addSpacing(6)
        top.addWidget(self.note, 1)
        self.swatches = QButtonGroup(self)
        self.tones = {}
        for key, name in manga.PALETTES.items():
            button = self._toggle(name)
            if key == "sakura":
                button.setStyleSheet("QPushButton { color: #FFB6D3; }"
                                     "QPushButton:checked { background:#673453; border-color:#D37CA2; }")
            self.swatches.addButton(button)
            self.tones[key] = button
            top.addWidget(button)
        active = current.manga_palette if current and current.manga_style else "original"
        self.tones[active].setChecked(True)
        top.addSpacing(6)
        self.light = self._toggle("浅底预览")
        top.addWidget(self.light)
        layout.addLayout(top)
        bar = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText("输入中日文试排，留空看示例")
        self.input.setClearButtonEnabled(True)
        self.input.setFixedHeight(32)
        self.examples = self._toggle("看示例")
        if self.original:
            self.input.setText(self.original.replace("\n", "  "))
            self.input.setReadOnly(True)
            self.input.setClearButtonEnabled(False)
            self.input.setToolTip("套用字效会保留原文与换行。要改内容，请双击画布上的文字。")
        if not self.original:
            self.examples.hide()
        bar.addWidget(self.input, 1)
        if not self.original:
            self.library = QPushButton(f"拟声词库 · {len(WRITINGS)}")
            self.library.setAutoDefault(False)
            self.library.setFixedHeight(32)
            self.library.setToolTip("按中文场景或假名找词，点日文或中文试排")
            self.library.clicked.connect(self._open_library)
            bar.addWidget(self.library)
            self.words = QPushButton("常用拟声")
            self.words.setObjectName("soundWords")
            self.words.setAutoDefault(False)
            self.words.setFixedHeight(32)
            self.words.setToolTip("选择日文或中文拟声词填入试排框，再选字效。可继续修改文字。")
            menu = QMenu(self.words)
            for category, phrases in PHRASES:
                group = menu.addMenu(category)
                for word in phrases:
                    action = group.addAction(word)
                    action.triggered.connect(lambda _checked=False, text=word: self._use_word(text))
            self.words.setMenu(menu)
            bar.addWidget(self.words)
        bar.addWidget(self.examples)
        self.directions = QButtonGroup(self)
        self.v_button = self._toggle("竖排")
        self.h_button = self._toggle("横排")
        for button in (self.v_button, self.h_button):
            self.directions.addButton(button)
            bar.addWidget(button)
        (self.v_button if current is None or current.vertical else self.h_button).setChecked(True)
        layout.addLayout(bar)
        writing = QHBoxLayout()
        self.ink_controls = InkControls()
        if current and (current.brush_ink or current.manga_style):
            self.ink_controls.load(current.ink_kind, current.ink_flow, current.ink_seed)
        self.ink_controls.setMinimumWidth(316)
        self.ink_controls.setMaximumWidth(410)
        writing.addWidget(QLabel("手写"))
        writing.addWidget(self.ink_controls, 1)
        self.pen_note = QLabel()
        self.pen_note.setObjectName("galleryNote")
        writing.addWidget(self.pen_note)
        writing.addStretch()
        self.full = self._toggle("预览全文")
        self.full.setToolTip("预览较长的台词及原有换行，最多显示 28 字。套用时始终保留全文。")
        writing.addWidget(self.full)
        layout.addLayout(writing)
        grid = QGridLayout()
        grid.setSpacing(9)
        self.cards = {}
        for i, style in enumerate(manga.STYLES):
            card = PreviewCard(style, i+1, current is not None and current.manga_style == style.key)
            card.clicked.connect(lambda checked=False, key=style.key: self._choose(key))
            self.cards[style.key] = card
            grid.addWidget(card, i//4, i%4)
        layout.addLayout(grid, 1)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(80)
        self.timer.timeout.connect(self.refresh)
        self.input.textChanged.connect(lambda: self.timer.start())
        self.examples.toggled.connect(self.refresh)
        self.full.toggled.connect(self.refresh)
        self.ink_controls.changed.connect(self.refresh)
        self.swatches.buttonClicked.connect(self.refresh)
        self.v_button.toggled.connect(self.refresh)
        self.light.toggled.connect(self._set_light)
        self.refresh()
        screen = self.screen().availableGeometry()
        self.resize(min(850, screen.width()-48), min(740, screen.height()-72))

    @staticmethod
    def _toggle(text):
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.setCheckable(True)
        button.setFixedHeight(32)
        return button

    @property
    def vertical(self):
        return self.v_button.isChecked()

    @property
    def palette_key(self):
        return next(key for key, button in self.tones.items() if button.isChecked())

    def _set_light(self, on):
        for card in self.cards.values():
            card.light = on
            card.update()

    def _open_library(self):
        word = choose_word(self, self.favorites)
        if word:
            self._use_word(word)

    def _use_word(self, text):
        self.input.selectAll()
        self.input.insert(text)
        self.input.setFocus()
        self.refresh()

    def refresh(self):
        self.timer.stop()
        phrase = "" if self.examples.isChecked() else self.original or self.input.text().strip()
        long_text = len(phrase) > 4 and phrase not in WRITINGS
        self.full.setVisible(long_text)
        limit = 28 if self.full.isChecked() else 4
        preview = phrase[:limit].strip() if long_text else phrase
        options = self.ink_controls.options()
        self.pen_note.setText("原排版" if options["ink_kind"] == "classic"
                              else f"笔迹 {self.ink_controls.seed+1:02d}")
        info = "点选套用，保留原文" if self.original else "点选款式，插入可编辑文字"
        if long_text and len(phrase) > limit:
            info += f"  ·  仅预览前 {limit} 字"
        self.note.setText(info)
        key = preview, self.vertical, self.palette_key, options
        if key == self._last_preview:
            return
        self._last_preview = key
        for card in self.cards.values():
            style = card.style_info
            # 完整试排沿用被选图层的旋转、拉伸、分行、逐字位置及三颗心。
            # 截断的短预览和示例词没有相同的字序，不能套用原文的逐字记录。
            if self.layer and preview == self.original:
                preset = manga.preset(style.key, self.layer["size"], self.vertical, self.palette_key, **options)
                if self.layer["accent_edits"] != hearts.DEFAULT:
                    preset["accents"] = self.layer["accents"]
                card.item = self.item_factory.from_dict({**self.layer, **preset})
            else:
                card.item = self.item_factory(text=preview or style.sample, size=72, chars=7, bubble_w=0,
                                              **manga.preset(style.key, 72, self.vertical,
                                                             self.palette_key, **options))
            card.update()

    def _choose(self, key):
        self.timer.stop()
        self.choice = key
        self.accept()

    def phrase(self):
        return self.original or self.input.text().strip() or manga.LOOKS[self.choice].sample

    def keyPressEvent(self, event):
        card = self.focusWidget()
        arrows = {Qt.Key_Left: -1, Qt.Key_Right: 1, Qt.Key_Up: -4, Qt.Key_Down: 4}
        if isinstance(card, PreviewCard):
            if event.key() in arrows:
                cards = list(self.cards.values())
                cards[(cards.index(card) + arrows[event.key()]) % len(cards)].setFocus()
                event.accept()
                return
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                card.click()
                event.accept()
                return
        super().keyPressEvent(event)

