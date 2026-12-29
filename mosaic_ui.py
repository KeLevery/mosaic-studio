"""工作台的矢量工具图标与漫画预设缩略图。"""
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap

import mosaic_comic as comic


STYLE = """
QToolBar { padding: 6px 10px; spacing: 3px; background:#20242c; }
QToolButton { padding: 7px 9px; color:#e0e5ef; }
QToolButton::menu-indicator { image:none; }
QToolButton:checked { background:#354867; color:white; }
QMenu { background:#252c36; border:1px solid #454f60; padding:5px; }
QMenu::item { padding:8px 20px; border-radius:4px; }
QMenu::item:selected { background:#31528a; }
QMenu::item:disabled { color:#8590a0; }
QMenu::separator { height:1px; background:#3c4453; margin:4px; }
QFrame#panel { background:#20242b; }
QTabWidget::pane { border:0; border-top:1px solid #363f4b; top:0; }
QTabBar::tab { color:#9eaabb; font-size:13px; font-weight:600; padding:9px 11px;
                border-bottom:2px solid transparent; background:#20242b; }
QTabBar::tab:selected { color:#8db7ff; border-bottom:2px solid #649bff; }
QTabBar::tab:hover:!selected { color:#fff; background:#2b313c; }
QGroupBox { border-color:#353c48; margin-top:12px; background:#21252b; padding:7px; }
QGroupBox::title { color:#a9b6c8; font-size:12px; font-weight:600; }
QLabel#hint { color:#a1aebe; font-size:11px; }
QLabel#sectionTitle { color:#aebbd0; font-size:12px; }
QPushButton#preset { border-radius:7px; padding:3px 7px; text-align:left; font-size:12px; }
QPushButton#preset:hover { background:#354461; border-color:#6b95dc; }
QPushButton#mangaPicker { color:#ffbfda; background:#402e42; border:1px solid #79506c;
                          font-weight:600; padding:4px 7px; text-align:left; }
QPushButton#mangaPicker:hover { background:#553952; border-color:#da8eb5; }
QPushButton#mangaSwitch { color:#ffc6de; font-size:18px; padding:0; }
QPushButton#soundPicker { color:#bad9ff; background:#28394f; border:1px solid #49688f;
                           padding:4px 8px; font-weight:600; }
QPushButton#soundPicker:hover { background:#314966; border-color:#81ace3; }
QPushButton#quick { border-radius:5px; padding:5px 2px; }
QFrame#start, QFrame#start QLabel { background:transparent; }
QLabel#startTitle { color:#e9edf5; font-size:22px; font-weight:600; }
QLabel#startInfo { color:#a5b0c0; font-size:13px; }
QPushButton#link { background:transparent; color:#8fb8ff; border:0; }
QPushButton#link:hover { color:#c1d8ff; }
QStatusBar QLabel { background:transparent; padding:3px 6px; color:#a5b1c2; }
QStatusBar QLabel#progress { color:#9bc5ff; }
QListWidget#files::item:selected { background:#2c3f5c; color:#f1f7ff; }
QLabel#exportNote { color:#ffce8a; background:#352e27; border-radius:6px; padding:9px; }
"""


def icon(name):
    pix = QPixmap(72, 72)
    pix.setDevicePixelRatio(3.)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor("#b5c7e0"), 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))

    def line(*points):
        path = QPainterPath(QPointF(*points[0]))
        for pt in points[1:]:
            path.lineTo(*pt)
        p.drawPath(path)

    if name == "image":
        p.drawRoundedRect(QRectF(2, 3, 20, 18), 3, 3)
        p.drawEllipse(QPointF(8, 9), 1.6, 1.6)
        line((3, 18), (9, 13), (12, 16), (17, 10), (22, 15))
    elif name == "folder":
        line((2, 18), (2, 5), (9, 5), (11, 8), (21, 8), (21, 11))
        line((2, 19), (5, 11), (22, 11), (19, 19), (2, 19))
    elif name == "draft":
        p.drawRoundedRect(QRectF(4, 2, 16, 20), 3, 3)
        for y, end in ((7, 16), (12, 16), (17, 12)):
            line((8, y), (end, y))
    elif name in ("undo", "redo"):
        if name == "redo":
            p.translate(24, 0)
            p.scale(-1, 1)
        line((9, 4), (3, 10), (9, 16))
        path = QPainterPath(QPointF(3, 10))
        path.cubicTo(15, 10, 19, 9, 21, 19)
        p.drawPath(path)
    elif name in ("mist", "speech"):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#b8c1d2" if name == "mist" else "#ffffff"))
        path = comic.dialog_shape(QRectF(5, 8, 14, 8), 1.8, name, "bl")
        p.drawPath(path)
        p.setPen(QPen(QColor("#394253"), 1.6, Qt.SolidLine, Qt.RoundCap))
        line((7, 10), (17, 10))
        line((9, 14), (15, 14))
    elif name == "manga":
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#FF98C5"))
        for x, y, r in ((10, 12, 9), (19, 5, 3.6), (18.5, 18.5, 2.9)):
            path = QPainterPath(QPointF(x, y-r))
            path.quadTo(x+.13*r, y-.13*r, x+.84*r, y)
            path.quadTo(x+.13*r, y+.13*r, x, y+r)
            path.quadTo(x-.13*r, y+.13*r, x-.84*r, y)
            path.quadTo(x-.13*r, y-.13*r, x, y-r)
            p.drawPath(path)
    elif name == "pink":
        f = QFont("KaiTi")
        f.setPixelSize(18)
        path = QPainterPath()
        path.addText(2, 19, f, "呀")
        path = comic.hand_glyph(path, 18, 0)
        p.setPen(QPen(Qt.white, 2.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(path)
        p.setPen(QPen(QColor(comic.PINK), .9))
        p.setBrush(QColor(comic.PINK))
        p.drawPath(path)
    elif name in ("trail", "outline", "solid"):
        hearts = [(7, 8, 10, True), (17, 16, 9, False), (17, 4, 5, False)] if name == "trail" else [
            (12, 12, 18, name == "outline")]
        for x, y, s, hollow in hearts:
            comic.paint_sketch_heart(p, comic.sketch_heart(x, y, s, s, -19),
                                     hollow, "#ff74b5", "white", 0)
    elif name in ("focus", "fit"):
        for _ in range(4):
            line((3, 9), (3, 3), (9, 3))
            p.translate(24, 0)
            p.rotate(90)
        if name == "fit":
            p.drawRect(QRectF(8, 8, 8, 8))
    elif name == "logo":
        p.setPen(Qt.NoPen)
        for i, color in enumerate(("#4386fa", "#88b6ff", "#b5d3ff", "#f580b2")):
            p.setBrush(QColor(color))
            p.drawRoundedRect(QRectF(2 + (i % 2)*11, 2 + (i//2)*11, 9, 9), 2, 2)
    p.end()
    return QIcon(pix)
