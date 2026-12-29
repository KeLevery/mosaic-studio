"""可用实际台词试排的日漫字效选择器。点选前不改画布或撤销记录。"""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QButtonGroup, QDialog, QGridLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMenu, QPushButton, QSizePolicy, QVBoxLayout)

import mosaic_manga as manga
from mosaic_word_picker import choose_word
from mosaic_words import WRITINGS


PHRASES = (
    ("心情反应", ("ドキッ", "ドキドキ", "きゅん", "ぽっ", "びくっ", "えっ？", "ふふっ", "わくわく")),
    ("轻柔动作", ("ぎゅっ", "そっと", "ふわっ", "すっ", "ぽんっ", "なでなで", "こっそり", "ゆらゆら")),
    ("声响气氛", ("キラッ", "シュッ", "ドン！", "バンッ", "ガタン", "ざわ…", "シーン…", "ゴゴゴ…")),
    ("中文拟声", ("怦怦", "扑通", "咚咚", "哗啦", "咔嚓", "噗嗤", "嘭！", "咻～")),
)


class PreviewCard(QPushButton):
    def __init__(self, style, number, active):
        super().__init__(style.name)
        self.style_info = style
        self.number = number
        self.active = active
        self.light = False
        self.item = None
        self.setAccessibleName(f"{style.name}，{style.tip}")
        self.setToolTip(style.tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setAutoDefault(False)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(132, 115)

    def sizeHint(self):
        return QSize(180, 184)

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
            p.fillRect(frame, QColor("#EDE9E6" if self.light else "#353C4A"))
            foot = QRectF(0, self.height()-32, self.width(), 32)
            p.fillRect(foot, QColor("#343C4F" if hover else "#272D38"))
            if self.item is not None:
                p.save()
                area = frame.adjusted(10, 9, -10, -41)
                b = self.item._rect
                k = min(area.width()/max(b.width(), 1), area.height()/max(b.height(), 1))
                p.translate(area.center())
                p.scale(k, k)
                p.translate(-b.center())
                self.item.paint(p, None)
                p.restore()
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
        self.swatches.buttonClicked.connect(self.refresh)
        self.v_button.toggled.connect(self.refresh)
        self.light.toggled.connect(self._set_light)
        self.refresh()
        screen = self.screen().availableGeometry()
        self.resize(min(836, screen.width()-48), min(704, screen.height()-72))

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
        phrase = "" if self.examples.isChecked() else self.input.text().strip()
        preview = phrase if phrase in WRITINGS else phrase[:4].strip()
        info = "点选套用，保留原文" if self.original else "点选款式，插入可编辑文字"
        if len(phrase) > 4 and phrase not in WRITINGS:
            info += "  ·  仅预览前 4 字"
        self.note.setText(info)
        for card in self.cards.values():
            style = card.style_info
            card.item = self.item_factory(text=preview or style.sample, size=72,
                                          **manga.preset(style.key, 72, self.vertical, self.palette_key))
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

