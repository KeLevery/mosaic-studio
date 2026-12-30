"""中日漫画拟声词选择器。选择只返回文字，画布由字效试排窗口确认后更新。"""
from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QListWidget, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout)

from mosaic_words import GROUPS, WRITINGS, find_sounds, fold, plain_word


class WordPicker(QDialog):
    def __init__(self, parent, favorites):
        super().__init__(parent)
        self.favorites = favorites
        self.choice = None
        self.setWindowTitle("拟声词库")
        self.setObjectName("wordPicker")
        self.setStyleSheet("""
            QDialog#wordPicker { background: #1C2028; }
            QLabel { background: transparent; }
            QLabel#wordTitle { color:#F5F7FF; font-size:20px; font-weight:600; }
            QLabel#wordCount, QLabel#wordHint { color:#ABB8CA; font-size:12px; }
            QLabel#wordStatus { color:#E8EEF8; font-size:13px; font-weight:600; }
            QLineEdit { padding:6px 9px; border-radius:6px; }
            QListWidget { background:#232934; border:1px solid #374050; border-radius:8px; padding:4px; }
            QListWidget::item { padding:4px 10px; margin:1px; border-radius:5px; color:#C9D3E3; }
            QListWidget::item:hover { background:#303949; }
            QListWidget::item:selected { color:#FFFFFF; background:#3A506F; }
            QTableWidget { color:#D2DAE8; background:#232934; alternate-background-color:#282F3C;
                           border:1px solid #374050; border-radius:8px; outline:0; padding:3px; }
            QHeaderView, QHeaderView::section { color:#AEBBD1; background:#1D232E;
                                               border:0; font-size:12px; font-weight:500; }
            QTableWidget::item { border:1px solid transparent; border-radius:5px; }
            QTableWidget::item:hover { background:#414E64; }
            QTableWidget::item:selected { background:#3B4E68; color:#FFFFFF; border-color:#7791B9; }
            QPushButton#resetFilter { padding:5px 10px; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 15, 16, 12)
        layout.setSpacing(10)
        top = QHBoxLayout()
        title = QLabel("拟声词库")
        title.setObjectName("wordTitle")
        top.addWidget(title)
        count = QLabel(f"{len(GROUPS)} 类  ·  {len(WRITINGS)} 种写法")
        count.setObjectName("wordCount")
        top.addWidget(count)
        top.addSpacing(12)
        self.search = QLineEdit()
        self.search.setMinimumHeight(34)
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("搜索场景、中文或日文")
        self.search.setToolTip("支持中文场景、平假名、片假名和罗马字。可省略标点，用空格组合关键词。")
        top.addWidget(self.search, 1)
        layout.addLayout(top)

        body = QHBoxLayout()
        body.setSpacing(10)
        self.groups = QListWidget()
        self.groups.setFixedWidth(132)
        self.groups.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.groups.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.groups.setAccessibleName("场景分类")
        self.groups.addItems(["全部场景", "我的收藏", *GROUPS])
        self.groups.setCurrentRow(0)
        body.addWidget(self.groups)
        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName("点日文或中文试排，点星号收藏本组")
        self.table.setHorizontalHeaderLabels(["场景", "日文", "中文", "收藏"])
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(44)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setMinimumSectionSize(40)
        header.setFixedHeight(32)
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(3, 54)
        self.table.viewport().setCursor(Qt.PointingHandCursor)
        body.addWidget(self.table, 1)
        self.empty = QLabel()
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setStyleSheet("background:#232934; color:#C3D1E6; border-radius:8px; padding:16px;")
        body.addWidget(self.empty, 1)
        layout.addLayout(body, 1)

        footer = QHBoxLayout()
        self.status = QLabel()
        self.status.setObjectName("wordStatus")
        footer.addWidget(self.status)
        footer.addSpacing(6)
        hint = QLabel("点日文或中文试排  ·  回车选取  ·  Esc 返回")
        hint.setObjectName("wordHint")
        footer.addWidget(hint, 1)
        self.reset = QPushButton("清空筛选")
        self.reset.setObjectName("resetFilter")
        self.reset.setAutoDefault(False)
        self.reset.clicked.connect(self.clear_filters)
        footer.addWidget(self.reset)
        layout.addLayout(footer)
        self.setMinimumSize(596, 390)
        screen = self.screen().availableGeometry()
        self.resize(min(742, screen.width() - 48), min(636, screen.height() - 72))
        self.table.cellClicked.connect(self.pick_cell)
        self.groups.currentRowChanged.connect(self.refresh)
        self.search.textChanged.connect(self.refresh)
        self.search.installEventFilter(self)
        self.table.installEventFilter(self)
        self.shortcut = QShortcut(QKeySequence.Find, self)
        self.shortcut.activated.connect(self.focus_search)
        self.refresh()
        self.focus_search()

    def focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def clear_filters(self):
        self.groups.setCurrentRow(0)
        self.search.clear()
        self.focus_search()

    def refresh(self):
        index = self.groups.currentRow()
        group = GROUPS[index - 2] if index >= 2 else ""
        query = self.search.text()
        scope = group or ("我的收藏" if index == 1 else "")
        self.search.setPlaceholderText(f"在「{scope}」中搜索" if scope else "搜心跳、雨声、ドキ、dokidoki…")
        self._favorite_count()
        self.rows = find_sounds(query, group, self.favorites if index == 1 else None)
        self.status.setText(f"{len(self.rows)} 组")
        self.reset.setEnabled(bool(query or index))
        self.empty.setText("还没有收藏。点词条右侧的 ☆ 收藏一组写法。" if index == 1 and not self.favorites
                           else "没有找到匹配的写法。换个关键词，或清空筛选后再试。")
        self.empty.setVisible(not self.rows)
        self.table.setVisible(bool(self.rows))
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(self.rows))
        for row, sound in enumerate(self.rows):
            for col, text in enumerate((sound.scene, sound.ja, sound.zh)):
                cell = QTableWidgetItem(text)
                cell.setTextAlignment(Qt.AlignCenter)
                if col == 0:
                    cell.setToolTip(f"{sound.group} · {sound.scene}")
                else:
                    reading = f"  ·  {sound.romaji}" if col == 1 else ""
                    cell.setToolTip(f"用「{text}」试排{reading}")
                    font = self.font()
                    font.setPixelSize(17)
                    font.setBold(True)
                    cell.setFont(font)
                    cell.setForeground(QColor("#FFACD1" if col == 1 else "#ACD2FF"))
                self.table.setItem(row, col, cell)
            self._star(row)
        if self.rows:
            self.table.setCurrentCell(0, self._first_column())
            self.table.scrollToTop()
        self.table.setUpdatesEnabled(True)

    def _first_column(self):
        zh = self.rows[0].zh
        return 2 if fold(self.search.text()) in (fold(zh), plain_word(zh)) else 1

    def _favorite_count(self):
        self.groups.item(1).setText(f"我的收藏  {len(self.favorites)}")

    def _star(self, row):
        active = self.rows[row].ja in self.favorites
        star = QTableWidgetItem("★" if active else "☆")
        star.setTextAlignment(Qt.AlignCenter)
        font = self.font()
        font.setPixelSize(19)
        star.setFont(font)
        star.setForeground(QColor("#F4C377" if active else "#8996AB"))
        star.setToolTip("取消收藏" if active else "收藏这一组中日文写法")
        self.table.setItem(row, 3, star)

    def pick_cell(self, row, col):
        if not 0 <= row < len(self.rows):
            return
        sound = self.rows[row]
        if col == 3:
            self.favorites.symmetric_difference_update((sound.ja,))
            if self.groups.currentRow() == 1:
                self.refresh()
                if self.rows:
                    self.table.setCurrentCell(min(row, len(self.rows) - 1), 3)
            else:
                self._star(row)
                self._favorite_count()
        elif col == 0:
            self.table.setCurrentCell(row, 1)
        elif col in (1, 2):
            self.choice = sound.ja if col == 1 else sound.zh
            self.accept()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress:
            key = event.key()
            if key in (Qt.Key_Enter, Qt.Key_Return):
                if obj is self.search and self.rows:
                    self.pick_cell(0, self._first_column())
                else:
                    self.pick_cell(self.table.currentRow(), self.table.currentColumn())
                return True
            if obj is self.search and key == Qt.Key_Down and self.rows:
                self.table.setCurrentCell(0, self._first_column())
                self.table.setFocus()
                return True
        return super().eventFilter(obj, event)


def choose_word(parent, favorites):
    picker = WordPicker(parent, favorites)
    try:
        if picker.exec() == QDialog.Accepted:
            return picker.choice
    finally:
        picker.deleteLater()

