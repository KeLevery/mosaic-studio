"""mosaic_studio.py — 打码工坊（PySide6）

给漫画/图片打码并嵌字，一次导出两份：
    xxx_马赛克.png          带马赛克版（不含 ComfyUI 信息）
    xxx_无信息.png          不带马赛克且清除 ComfyUI / EXIF 信息的纯净版

快捷键：
    1 / R / E / 2  笔刷 / 框选 / 橡皮擦 / 嵌字
    B / F          块状马赛克 / 高斯模糊
    按住 `         临时隐藏打码层，对比原图
    [ / ]          笔刷变小 / 变大
    Ctrl+滚轮       调笔刷     滚轮  缩放画布
    中键拖动        平移      0     适应窗口
    Ctrl+Z / Ctrl+Shift+Z  撤销 / 重做
    Ctrl+S / Ctrl+Shift+S  导出当前 / 批量导出
    ← / →          上一张 / 下一张
    Ctrl+↑ / ↓     上一个 / 下一个同级文件夹
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import sys
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image, ImageOps
from PySide6.QtCore import (
    QBuffer, QEvent, QIODevice, QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QCursor, QFont, QFontMetricsF, QIcon, QImage, QImageReader, QKeySequence,
    QPainter, QPainterPath, QPainterPathStroker, QPen, QPixmap, QPolygonF,
    QShortcut, QTransform,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox, QDialog,
    QFileDialog,
    QFrame, QFontComboBox, QGraphicsItem, QGraphicsPathItem, QGraphicsPixmapItem,
    QGraphicsRectItem, QGraphicsScene, QGraphicsView,
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QSlider, QSpinBox, QSplitter, QStatusBar,
    QStyleOptionGraphicsItem, QToolBar, QToolButton, QVBoxLayout, QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clean_comfyui
import mosaic_core as core
from mosaic_engine import MosaicEngine, pil_to_premul, qimage_to_pil

PAD = 100000  # 场景四周的留白，让画布可以自由平移
TEXT_Z0 = 100   # 文字图层从这个 z 开始，默认在马赛克层（z=10）之上

APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))

APP_NAME = "打码工坊"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
SETTINGS_PATH = APP_DIR / "mosaic_studio_settings.json"


def _nat_key(name: str):
    """自然排序键：让「第2话」排在「第10话」前面。"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _scan_folder_images(folder: Path) -> list[Path]:
    """用 os.scandir 快速扫描文件夹内支持的图片（剪枝跳过「打码」与隐藏目录），按自然顺序排序。"""
    out: list[Path] = []
    stack = [str(folder)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if name != "打码" and not name.startswith("."):
                                stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            dot = name.rfind(".")
                            if dot != -1 and name[dot:].lower() in IMAGE_EXTS:
                                out.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    out.sort(key=lambda p: [_nat_key(part) for part in p.relative_to(folder).parts])
    return out


def _folder_has_direct_images(folder: Path) -> bool:
    try:
        with os.scandir(folder) as it:
            for entry in it:
                name = entry.name
                dot = name.rfind(".")
                if dot != -1 and name[dot:].lower() in IMAGE_EXTS and entry.is_file(follow_symlinks=False):
                    return True
    except OSError:
        return False
    return False


def _image_has_transparency(img: Image.Image) -> bool:
    """快速判断图片是否存在真正的半透明像素（无透明则按 3 通道 RGB 存 PNG，速度更快）。"""
    if img.mode not in ("RGBA", "LA", "PA"):
        return False
    try:
        ext = img.getextrema()
        return ext[-1][0] < 255
    except Exception:
        return True


def _qimage_to_png_bytes(qimg: QImage, has_alpha: bool = False) -> bytes:
    """极速无损 PNG 编码（compress_level=1，3 通道 RGB 优先，天然不含任何元数据块）。"""
    if has_alpha:
        q = qimg.convertToFormat(QImage.Format_RGBA8888)
        im = Image.frombuffer(
            "RGBA", (q.width(), q.height()), q.constBits(), "raw", "RGBA", q.bytesPerLine(), 1
        )
    else:
        q = qimg.convertToFormat(QImage.Format_RGB888)
        im = Image.frombuffer(
            "RGB", (q.width(), q.height()), q.constBits(), "raw", "RGB", q.bytesPerLine(), 1
        )
    buf = io.BytesIO()
    im.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def _open_image_oriented(path: Path) -> Image.Image:
    """打开图片并按 EXIF 方向标记自动转正（与缩略图方向保持一致）。"""
    img = Image.open(path)
    img.load()
    return ImageOps.exif_transpose(img)


def _has_exif_orientation(path: Path) -> bool:
    """检查图片是否带有非默认 EXIF 旋转标记（Orientation != 1）。"""
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            return bool(exif and exif.get(274, 1) not in (1, None))
    except Exception:
        return False

# 文字选中后的控制柄（数值为屏幕像素，绘制时按视图缩放反算）
HANDLE_R = 7.6        # 缩放柄半径
ROT_OFF = 28.0        # 旋转柄离框顶的距离
HANDLE_MIN_SCALE = 0.18  # 低于该缩放时不再放大手柄，避免超出 boundingRect
FONT_CHOICES = [
    ("黑体（漫画常用）", "SimHei"),
    ("微软雅黑", "Microsoft YaHei"),
    ("雅黑 UI", "Microsoft YaHei UI"),
    ("宋体", "SimSun"),
    ("楷体", "KaiTi"),
    ("等线", "DengXian"),
]

# --------------------------------------------------------------------- 主题

QSS = """
QWidget { background: #21252b; color: #d7dce2; font-family: "Microsoft YaHei UI"; font-size: 12px; }
QMainWindow, QDialog { background: #1b1f24; }
QToolBar { background: #24292f; border: none; border-bottom: 1px solid #31373f; padding: 8px 14px; spacing: 4px; }
QToolBar::separator { background: #3a4149; width: 1px; margin: 6px 8px; }
QToolButton { background: transparent; border: 1px solid transparent; border-radius: 6px;
              padding: 7px 13px; color: #dfe5ec; font-size: 12.5px; }
QToolButton:hover { background: #333a44; color: #ffffff; }
QToolButton:pressed { background: #28303a; }
QToolButton:disabled { color: #5c646e; }
QPushButton { background: #2e3540; border: 1px solid #3b434f; border-radius: 6px;
              padding: 6px 14px; color: #d7dce2; }
QPushButton:hover { background: #38404c; border-color: #4a5462; }
QPushButton:pressed { background: #2a3039; }
QPushButton:checked { background: #2f6feb; border-color: #2f6feb; color: #ffffff; }
QPushButton:disabled { color: #5c646e; background: #262b32; border-color: #2f353d; }
QPushButton#primary { background: #2f6feb; border: none; color: #ffffff; font-weight: 600; padding: 7px 20px; }
QPushButton#primary:hover { background: #3b7bf5; }
QPushButton#primary:pressed { background: #2560d4; }
QPushButton#primary:disabled { background: #33405a; color: #8a94a6; }
QLabel#hint { color: #7d8695; font-size: 11px; }
QLabel#sectionTitle { color: #8b95a3; font-size: 11px; font-weight: 600; }
QListWidget { background: #1e2228; border: none; border-right: 1px solid #2c323a; outline: none; }
QListWidget::item { padding: 7px 8px; border-radius: 6px; margin: 2px 6px; color: #b9c1cb; }
QListWidget::item:hover { background: #272d35; }
QListWidget::item:selected { background: #2c3a52; color: #ffffff; }
QGroupBox { border: 1px solid #31373f; border-radius: 8px; margin-top: 13px; padding: 8px; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 10px;
                   padding: 0 5px; color: #8b95a3; font-size: 11px; font-weight: 600; }
QSlider::groove:horizontal { height: 4px; background: #39404b; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #2f6feb; border-radius: 2px; }
QSlider::handle:horizontal { width: 13px; height: 13px; margin: -5px 0; border-radius: 7px;
                             background: #e4e9ef; border: 1px solid #1b1f24; }
QSlider::handle:horizontal:hover { background: #ffffff; }
QComboBox, QSpinBox, QLineEdit, QPlainTextEdit {
    background: #262c34; border: 1px solid #3a424e; border-radius: 6px; padding: 4px 7px;
    color: #dde3ea; selection-background-color: #2f6feb; selection-color: #ffffff; }
QComboBox:focus, QSpinBox:focus, QLineEdit:focus, QPlainTextEdit:focus { border-color: #2f6feb; }
QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: top right;
                       width: 22px; border: none; border-left: 1px solid #3a424e;
                       background: #2f3742; border-top-right-radius: 5px;
                       border-bottom-right-radius: 5px; }
QComboBox::drop-down:hover { background: #3a4452; }
QComboBox::down-arrow { width: 10px; height: 10px; image: url("__DOWN__"); }
QComboBox QAbstractItemView { background: #262c34; border: 1px solid #3a424e;
                              selection-background-color: #2f6feb; outline: none; }
QSpinBox::up-button, QSpinBox::down-button { width: 16px; background: #2f3742; border: none; }
QSpinBox::up-button:hover, QSpinBox::down-button:hover { background: #3a4452; }
QSpinBox::up-arrow { width: 8px; height: 8px; image: url("__UP__"); }
QSpinBox::down-arrow { width: 8px; height: 8px; image: url("__DOWN__"); }
QListWidget#layers { border: 1px solid #333a43; border-radius: 6px; }
QListWidget#layers::item { padding: 4px 6px; margin: 1px 3px; }
QPushButton#mini { padding: 2px 6px; font-size: 11.5px; min-width: 0px; }
QPushButton#compact { padding: 3px 10px; min-width: 0px; }
QCheckBox { spacing: 7px; color: #b9c1cb; }
QCheckBox::indicator { width: 14px; height: 14px; border-radius: 4px;
                       border: 1px solid #4a5462; background: #262c34; }
QCheckBox::indicator:checked { background: #2f6feb; border-color: #2f6feb; }
QScrollArea { border: none; background: transparent; }
QScrollBar:vertical { width: 9px; background: transparent; margin: 2px; }
QScrollBar::handle:vertical { background: #3d4450; border-radius: 4px; min-height: 32px; }
QScrollBar::handle:vertical:hover { background: #4b5361; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QScrollBar:horizontal { height: 9px; background: transparent; margin: 2px; }
QScrollBar::handle:horizontal { background: #3d4450; border-radius: 4px; min-width: 32px; }
QStatusBar { background: #24292f; border-top: 1px solid #31373f; color: #8b95a3; }
QStatusBar::item { border: none; }
QSplitter::handle { background: #2c323a; width: 1px; }
QFrame#panel { background: #24292f; }
QProgressBar { background: #262c34; border: 1px solid #3a424e; border-radius: 5px;
               text-align: center; color: #dde3ea; height: 18px; }
QProgressBar::chunk { background: #2f6feb; border-radius: 4px; }
QPlainTextEdit#inlineEdit { background: #1a1e24; border: 2px solid #2f6feb; border-radius: 7px;
                            padding: 5px 7px; color: #eef3fa; font-size: 13px;
                            selection-background-color: #2f6feb; }
"""


# --------------------------------------------------------------------- 图像转换

def pil_to_qimage(img: Image.Image) -> QImage:
    img = img.convert("RGBA")
    data = img.tobytes("raw", "RGBA")
    qimg = QImage(data, img.width, img.height, img.width * 4, QImage.Format_RGBA8888)
    return qimg.copy()


def pil_to_pixmap(img: Image.Image) -> QPixmap:
    return QPixmap.fromImage(pil_to_qimage(img))


class RasterItem(QGraphicsItem):
    """直接持有 QImage 的位图图层（原图 / 打码层），只重绘露出的区域。
    放大到 100% 以上用最近邻显示（像素清晰，马赛克块边缘锐利，和 PS 一样），缩小时用平滑插值。"""

    def __init__(self, img: QImage, name: str = ""):
        super().__init__()
        self.img = img
        self.name = name
        self.owner = None
        self._rect = QRectF(0, 0, img.width(), img.height())
        # 没有这个标志 exposedRect 永远是整张图，每次局部刷新都会重画全图
        self.setFlag(QGraphicsItem.ItemUsesExtendedStyleOption, True)
        self.setAcceptedMouseButtons(Qt.NoButton)

    def boundingRect(self):
        return self._rect

    def paint(self, painter, option, widget=None):
        r = option.exposedRect.intersected(self._rect)
        if r.isEmpty():
            return
        zoom = max(0.01, painter.worldTransform().m11())
        # 按屏幕像素换算安全外扩，覆盖 QGraphicsView 局部刷新（含高 DPI 缩放）的裁剪边缘，
        # 彻底避免画布深色背景透出形成笔刷黑边
        pad = max(3, int(math.ceil(4.0 / zoom)))
        r = QRectF(r.toAlignedRect()).adjusted(-pad, -pad, pad, pad).intersected(self._rect)
        painter.setRenderHint(QPainter.Antialiasing, False)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, zoom < 1.0)
        painter.drawImage(r, self.img, r)


class MosaicLayer:
    """独立的打码图层：各自持有笔画、渲染引擎与画布图元，按层级采样下方所有可见图层。"""

    def __init__(self, name: str, base_img: Image.Image, z: float = 10.0, visible: bool = True,
                 shared_cache: dict | None = None):
        self.name = name
        self.strokes: list[core.Stroke] = []
        self.engine = MosaicEngine(base_img, shared_cache=shared_cache)
        self.item = RasterItem(self.engine.layer, name)
        self.item.owner = self
        self.item.setZValue(z)
        self.item.setVisible(visible)
        self._uses_base = True
        self._src_dirty = False

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "strokes": [s.copy() for s in self.strokes],
            "z": self.item.zValue(),
            "visible": self.item.isVisible(),
        }


class LayerListWidget(QListWidget):
    """支持拖拽排序的图层列表（原图背景始终锁定在最底端）。"""

    reordered = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSelectionMode(QAbstractItemView.SingleSelection)

    def dropEvent(self, e):
        super().dropEvent(e)
        # 锁定背景层永远在最底行，收集新的从上到下图层顺序
        bg_row = -1
        for i in range(self.count()):
            if self.item(i).data(Qt.UserRole) is None:
                bg_row = i
                break
        if bg_row != -1 and bg_row != self.count() - 1:
            bg = self.takeItem(bg_row)
            self.addItem(bg)
        order = []
        for i in range(self.count()):
            it = self.item(i).data(Qt.UserRole)
            if it is not None:
                order.append(it)
        if order:
            self.reordered.emit(order)


class _PanelWheelGuard(QObject):
    """在右侧滚动面板中，未聚焦的下拉框/数字框/滑块不抢滚轮，避免滚动面板时误改字体或参数。"""

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Wheel and not obj.hasFocus():
            ev.ignore()
            return True
        return False


# --------------------------------------------------------------------- 文字图元

BUBBLES = [
    ("无气泡", "none"),
    ("椭圆对话", "dialog"),
    ("圆角方框", "round"),
    ("爆炸拟声", "boom"),
    ("云朵思考", "cloud"),
    ("旁白方框", "caption"),
]

TAILS = [("左下", "bl"), ("右下", "br"), ("左上", "tl"), ("右上", "tr"), ("无", "none")]

TEXT_COLORS = ["#FFFFFF", "#000000", "#FFD400", "#FF4D4D", "#FF8A00",
               "#4DA3FF", "#3DDC84", "#FF7BC8"]
BUBBLE_COLORS = ["#FFFFFF", "#FFF4C8", "#FFE3EE", "#E4F1FF", "#2B2B2B"]


def bubble_path(rect: QRectF, kind: str, tail: str = "bl") -> QPainterPath:
    """按气泡类型生成路径。rect 已经是气泡主体的范围。"""
    p = QPainterPath()
    w, h = rect.width(), rect.height()
    if w <= 1 or h <= 1:
        return p

    if kind == "round":
        r = min(w, h) * 0.20
        p.addRoundedRect(rect, r, r)
    elif kind == "caption":
        p.addRect(rect)
    elif kind == "boom":
        cx, cy = rect.center().x(), rect.center().y()
        rx, ry = w / 2, h / 2
        spikes = 10
        poly = QPolygonF()
        for i in range(spikes * 2):
            a = math.pi * i / spikes - math.pi / 2
            f = 1.0 if i % 2 == 0 else 0.56
            poly.append(QPointF(cx + math.cos(a) * rx * f, cy + math.sin(a) * ry * f))
        p.addPolygon(poly)
        p.setFillRule(Qt.WindingFill)
        p.closeSubpath()
        return p
    elif kind == "cloud":
        cx, cy = rect.center().x(), rect.center().y()
        # 先用几个大圆把中心填满，再加外缘的鼓包，最后并成实心云朵
        p.addEllipse(rect.adjusted(w * 0.10, h * 0.16, -w * 0.10, -h * 0.16))
        lumps = 9
        for i in range(lumps):
            a = 2 * math.pi * i / lumps
            lx = cx + math.cos(a) * w * 0.38
            ly = cy + math.sin(a) * h * 0.35
            p.addEllipse(QPointF(lx, ly), w * 0.18, h * 0.22)
        p.setFillRule(Qt.WindingFill)
        p = p.simplified()
        p.setFillRule(Qt.WindingFill)
    else:  # dialog
        p.addEllipse(rect)

    # 对话气泡的尖角尾巴
    if kind in ("dialog", "round", "cloud", "caption") and tail != "none":
        tri = QPainterPath()
        left = tail.endswith("l")
        bottom = tail.startswith("b")
        rx_ = rect.left() + w * (0.26 if left else 0.74)
        ry_ = rect.bottom() - h * 0.12 if bottom else rect.top() + h * 0.12
        tipx = rx_ + (-w * 0.18 if left else w * 0.18)
        tipy = rect.bottom() + h * 0.32 if bottom else rect.top() - h * 0.32
        tri.moveTo(rx_ - w * 0.085, ry_)
        tri.lineTo(rx_ + w * 0.085, ry_)
        tri.lineTo(tipx, tipy)
        tri.closeSubpath()
        p = p.united(tri)
    return p


class StrokeTextItem(QGraphicsItem):
    """可拖动、可选中、可双击编辑的文字；支持竖排、漫画气泡、描边。"""

    def __init__(self, text="", family="SimHei", size=40, color="#FFFFFF",
                 stroke_color="#000000", stroke_w=3, bold=True, chars=10,
                 vertical=False, bubble="none", bubble_fill="#FFFFFF",
                 bubble_stroke="#000000", bubble_w=4.0, bubble_pad=26.0,
                 tail="bl"):
        super().__init__()
        self.text = text
        self.family = family
        self.size = size
        self.color = color
        self.stroke_color = stroke_color
        self.stroke_w = stroke_w
        self.bold = bold
        self.chars = chars
        self.vertical = vertical
        self.bubble = bubble
        self.bubble_fill = bubble_fill
        self.bubble_stroke = bubble_stroke
        self.bubble_w = bubble_w
        self.bubble_pad = bubble_pad
        self.tail = tail
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self.setZValue(TEXT_Z0)
        # 拖动时直接贴缓存位图，不必每帧重新描边、填充路径
        self.setCacheMode(QGraphicsItem.DeviceCoordinateCache)
        self._text_path = QPainterPath()
        self._bubble = QPainterPath()
        self._rect = QRectF()
        self._init_geom = False

        # 拖拽控制柄（缩放 / 旋转）
        self._handle = None
        self._center0 = QPointF()
        self._d0 = 1.0
        self._size0 = 1.0
        self._sw0 = 0.0
        self._bp0 = 0.0
        self._bw0 = 0.0
        self._rot0 = 0.0
        self._rot_a0 = 0.0
        self.on_change = None      # 松手后回调，交给画布刷新右侧面板
        self._recalc()

    # ------------------------------------------------------------ 布局

    def _split_columns(self, per: int) -> list[str]:
        cols, buf = [], ""
        for ch in self.text:
            if ch == "\n":
                cols.append(buf)
                buf = ""
                continue
            buf += ch
            if len(buf) >= per:
                cols.append(buf)
                buf = ""
        if buf:
            cols.append(buf)
        return cols or [""]

    def _recalc(self):
        self.prepareGeometryChange()
        font = QFont(self.family)
        font.setPixelSize(max(6, int(self.size)))
        font.setBold(self.bold)
        fm = QFontMetricsF(font)
        char_w = fm.horizontalAdvance("国") or float(self.size)
        path = QPainterPath()

        if self.vertical:
            # 竖排：每列 chars 个字，列从右往左
            cols = self._split_columns(max(1, int(self.chars)))
            col_step = char_w * 1.20
            row_step = fm.height() * 1.04
            for ci, col in enumerate(cols):
                x = -ci * col_step
                for ri, ch in enumerate(col):
                    if ch.strip() == "":
                        continue
                    path.addText(x, fm.ascent() + ri * row_step, font, ch)
        else:
            max_w = max(char_w, char_w * max(1, int(self.chars)))
            head_punct = "，。、；：？！）】》」』’”"
            lines, cur = [], ""
            for ch in self.text:
                if ch == "\n":
                    lines.append(cur)
                    cur = ""
                    continue
                if cur and fm.horizontalAdvance(cur + ch) > max_w:
                    if ch in head_punct:
                        cur += ch          # 标点不落行首，跟着上一行
                    else:
                        lines.append(cur)
                        cur = ch
                else:
                    cur += ch
            lines.append(cur)
            line_h = fm.lineSpacing()
            for i, line in enumerate(lines):
                if line:
                    path.addText(0.0, fm.ascent() + i * line_h, font, line)

        self._text_path = path
        b = path.boundingRect()
        if b.width() <= 0 or b.height() <= 0:
            b = QRectF(0, 0, max(char_w, 8), fm.height())

        if self.bubble != "none":
            factor = 1.0
            if self.bubble == "boom":
                factor = 1.55
            elif self.bubble == "cloud":
                factor = 1.34
            pad = max(self.size * 0.45, float(self.bubble_pad)) * factor
            self._bubble = bubble_path(b.adjusted(-pad, -pad, pad, pad),
                                       self.bubble, self.tail)
            bb = self._bubble.boundingRect()
        else:
            self._bubble = QPainterPath()
            bb = b

        outer = max(float(self.stroke_w), 0.0) + max(float(self.bubble_w), 0.0) + 3.0
        self._rect = bb.united(b).adjusted(-outer, -outer, outer, outer)

        # 旋转原点固定在框中心；改字号/改字时保持视觉中心不跑
        prev = (self.pos() + self.transformOriginPoint()) if self._init_geom else None
        self._init_geom = True
        self.setTransformOriginPoint(self._rect.center())
        if prev is not None and self.rotation() != 0.0:
            self.setPos(prev - self._rect.center())

    def boundingRect(self):
        # 手柄画在框外，boundingRect 必须把它们包进去
        pad = self._handle_radius() + self._rot_offset() + 2.0
        return self._rect.adjusted(-pad, -pad, pad, pad)

    def shape(self):
        """命中区域：未选中就是文字框，选中后连手柄一起算进去，
        否则点时会被 scene 判成空白（把手取消了选择）。"""
        path = QPainterPath()
        if not self.isSelected():
            path.addRect(self._rect)
            return path
        r = self._handle_radius() * 1.55
        path.addRect(self._rect.adjusted(-r, -r, r, r))
        cx = self._rect.center().x()
        ry = self._rect.top() - self._rot_offset()
        path.addRect(QRectF(cx - r, ry - r, r * 2, r * 2))
        return path

    # ------------------------------------------------------------ 控制柄

    def _hscale(self) -> float:
        sc = 1.0
        if self.scene() is not None:
            views = self.scene().views()
            if views:
                sc = abs(views[0].transform().m11()) or 1.0
        return max(sc, HANDLE_MIN_SCALE)

    def _handle_radius(self) -> float:
        return HANDLE_R / self._hscale()

    def _rot_offset(self) -> float:
        return ROT_OFF / self._hscale()

    def _handle_points(self):
        r = self._rect
        cx = r.center()
        return [
            ("tl", r.topLeft()), ("tc", QPointF(cx.x(), r.top())),
            ("tr", r.topRight()), ("mr", QPointF(r.right(), cx.y())),
            ("br", r.bottomRight()), ("bc", QPointF(cx.x(), r.bottom())),
            ("bl", r.bottomLeft()), ("ml", QPointF(r.left(), cx.y())),
            ("rot", QPointF(cx.x(), r.top() - self._rot_offset())),
        ]

    def _hit_handle(self, p: QPointF):
        if not self.isSelected():
            return None
        r = self._handle_radius() * 1.45
        for name, pt in self._handle_points():
            if abs(p.x() - pt.x()) <= r and abs(p.y() - pt.y()) <= r:
                return name
        return None

    def refresh_handles(self):
        """视图缩放变化后，手柄的屏幕尺寸随之变化，需要重算外框。"""
        self.prepareGeometryChange()
        self.update()

    def paint(self, painter: QPainter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing, True)

        if self.bubble != "none" and not self._bubble.isEmpty():
            if self.bubble_fill:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(QColor(self.bubble_fill)))
                painter.drawPath(self._bubble)
            if self.bubble_w > 0:
                pen = QPen(QColor(self.bubble_stroke), self.bubble_w * 2.0)
                pen.setJoinStyle(Qt.RoundJoin)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(self._bubble)

        if not self._text_path.isEmpty():
            if self.stroke_w > 0:
                pen = QPen(QColor(self.stroke_color), self.stroke_w * 2.0)
                pen.setJoinStyle(Qt.RoundJoin)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(self._text_path)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(QColor(self.color)))
            painter.drawPath(self._text_path)

        if self.isSelected() and not getattr(self, "_no_handles", False):
            sc = self._hscale()
            painter.setPen(QPen(QColor(76, 141, 255), 1.2 / sc, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(self._rect)
            self._paint_handles(painter, sc)

    def _paint_handles(self, painter: QPainter, sc: float):
        r = self._handle_radius()
        pts = dict(self._handle_points())
        blue = QColor("#4c8dff")

        # 旋转柄与框顶的连线
        pen = QPen(blue, 1.1 / sc, Qt.DotLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawLine(pts["tc"], pts["rot"])

        pen = QPen(blue, 1.4 / sc)
        painter.setPen(pen)
        for name, pt in self._handle_points():
            if name == "rot":
                painter.setBrush(QBrush(blue))
                painter.drawEllipse(pt, r * 0.92, r * 0.92)
            else:
                s = r * 0.78
                painter.setBrush(QBrush(QColor("#12161b")))
                painter.drawRect(QRectF(pt.x() - s, pt.y() - s, s * 2, s * 2))

    # ------------------------------------------------------------ 拖拽缩放 / 旋转

    def _scene_center(self) -> QPointF:
        return self.pos() + self.transformOriginPoint()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            h = self._hit_handle(e.pos())
            if h:
                c = self._scene_center()
                self._handle = h
                self._center0 = c
                self._d0 = max(8.0, math.hypot(e.scenePos().x() - c.x(),
                                               e.scenePos().y() - c.y()))
                self._size0 = float(self.size)
                self._sw0 = float(self.stroke_w)
                self._bp0 = float(self.bubble_pad)
                self._bw0 = float(self.bubble_w)
                self._rot0 = float(self.rotation())
                self._rot_a0 = math.degrees(math.atan2(e.scenePos().y() - c.y(),
                                                       e.scenePos().x() - c.x()))
                self.setSelected(True)
                e.accept()
                return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._handle is not None:
            p = e.scenePos()
            c = self._center0
            if self._handle == "rot":
                a = math.degrees(math.atan2(p.y() - c.y(), p.x() - c.x()))
                rot = self._rot0 + (a - self._rot_a0)
                if e.modifiers() & Qt.ShiftModifier:
                    rot = round(rot / 15.0) * 15.0     # Shift 吸附 15°
                elif abs(rot) < 4.0:
                    rot = 0.0
                self.setRotation(rot)
                self.update()
            else:
                d = math.hypot(p.x() - c.x(), p.y() - c.y())
                f = d / self._d0
                size = max(8.0, min(400.0, self._size0 * f))
                k = size / self._size0
                self.set_style(size=size,
                               stroke_w=max(0.0, min(20.0, self._sw0 * k)),
                               bubble_pad=max(0.0, min(200.0, self._bp0 * k)),
                               bubble_w=max(0.0, min(40.0, self._bw0 * k)))
                # 等比缩放时保持中心不动
                self.setPos(c - self.transformOriginPoint())
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._handle is not None:
            self._handle = None
            if callable(self.on_change):
                self.on_change(self)
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def hoverMoveEvent(self, e):
        h = self._hit_handle(e.pos())
        if h == "rot":
            self.setCursor(Qt.CrossCursor)
        elif h:
            self.setCursor(Qt.SizeFDiagCursor if h in ("tl", "br") else
                           Qt.SizeBDiagCursor if h in ("tr", "bl") else
                           Qt.SizeVerCursor if h in ("tc", "bc") else
                           Qt.SizeHorCursor)
        elif self.isSelected():
            self.setCursor(Qt.SizeAllCursor)
        else:
            self.unsetCursor()
        super().hoverMoveEvent(e)

    # ------------------------------------------------------------ 编辑

    def set_text(self, text: str):
        self.text = text
        self._recalc()
        self.update()

    def set_style(self, **kw):
        for k, v in kw.items():
            if hasattr(self, k):
                setattr(self, k, v)
        self._recalc()
        self.update()

    def to_dict(self) -> dict:
        return {
            "text": self.text, "family": self.family, "size": self.size,
            "color": self.color, "stroke_color": self.stroke_color,
            "stroke_w": self.stroke_w, "bold": self.bold, "chars": self.chars,
            "vertical": self.vertical, "bubble": self.bubble,
            "bubble_fill": self.bubble_fill, "bubble_stroke": self.bubble_stroke,
            "bubble_w": self.bubble_w, "bubble_pad": self.bubble_pad,
            "tail": self.tail, "rot": self.rotation(),
            "x": self.pos().x(), "y": self.pos().y(),
            "z": self.zValue(), "visible": self.isVisible(),
        }

    @classmethod
    def from_dict(cls, d: dict):
        item = cls(
            text=d.get("text", ""), family=d.get("family", "SimHei"),
            size=d.get("size", 40), color=d.get("color", "#FFFFFF"),
            stroke_color=d.get("stroke_color", "#000000"),
            stroke_w=d.get("stroke_w", 3), bold=d.get("bold", True),
            chars=d.get("chars", 10), vertical=d.get("vertical", False),
            bubble=d.get("bubble", "none"), bubble_fill=d.get("bubble_fill", "#FFFFFF"),
            bubble_stroke=d.get("bubble_stroke", "#000000"),
            bubble_w=d.get("bubble_w", 4.0), bubble_pad=d.get("bubble_pad", 26.0),
            tail=d.get("tail", "bl"),
        )
        item.setPos(d.get("x", 0.0), d.get("y", 0.0))
        item.setRotation(float(d.get("rot", 0.0)))
        item.setZValue(float(d.get("z", TEXT_Z0)))
        item.setVisible(bool(d.get("visible", True)))
        return item


# --------------------------------------------------------------------- 画布

class Canvas(QGraphicsView):
    message = Signal(str)
    text_selected = Signal(object)
    text_edit_requested = Signal(object)
    text_new_requested = Signal(QPointF)
    brush_changed = Signal(int)
    zoom_changed = Signal(float)
    view_changed = Signal()
    layers_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform |
                            QPainter.TextAntialiasing)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.NoAnchor)
        self.setResizeAnchor(QGraphicsView.NoAnchor)
        self.setAlignment(Qt.AlignCenter)
        self.setBackgroundBrush(QBrush(QColor("#15181c")))
        self.setFrameShape(QFrame.NoFrame)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        # 画布可以自由拖到任意位置（图片比窗口小也能中键平移），不显示滚动条
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setViewportUpdateMode(QGraphicsView.SmartViewportUpdate)

        self.base_img: Image.Image | None = None
        self.src_path: Path | None = None
        self.src_has_alpha: bool = False
        self.mosaic_layers: list[MosaicLayer] = []
        self.active_mosaic: MosaicLayer | None = None
        self._mosaic_seq = 1
        self.texts: list[StrokeTextItem] = []
        self._undo: list[tuple] = []
        self._redo: list[tuple] = []

        self.tool = "brush"
        self.effect = "pixel"
        self.brush = 28
        self.block = 12
        self.blur_r = 16
        self.feather = 0
        self.text_style = dict(family="SimHei", size=40, color="#FFFFFF",
                               stroke_color="#000000", stroke_w=3, bold=True, chars=10,
                               vertical=False, bubble="none", bubble_fill="#FFFFFF",
                               bubble_stroke="#000000", bubble_w=4.0, bubble_pad=26.0,
                               tail="bl")

        self.img_item: RasterItem | None = None
        self.cursor_item = None
        self.cursor_ring = None
        self.rect_preview: QGraphicsRectItem | None = None

        self._base_fx_cache: dict = {}
        self._active: core.Stroke | None = None
        self._rect_start: QPointF | None = None
        self._peeking = False
        self._peek_vis: list[tuple] = []
        self._panning = False
        self._pan_from = QPointF()
        self._space = False
        self._drag_text = None
        self._drag_start = None
        self._drag_rot0 = 0.0
        self._drag_size0 = 40.0
        self._dirty = False
        self._auto_fit = True
        self._hint_text_new = False
        self._cursor_key = None

        self._make_cursor()

    def _restore_brush_cursor(self):
        self._cursor_key = None
        self._sync_cursor()

    # ---------------------------------------------------------------- 基础

    def _make_cursor(self):
        # 双环光标（超大笔刷退回场景内绘制时使用）
        outer = QPen(QColor(0, 0, 0, 170), 0)
        self.cursor_ring = self.scene().addEllipse(0, 0, 1, 1, outer, QBrush(Qt.NoBrush))
        self.cursor_ring.setZValue(1000)
        self.cursor_ring.setVisible(False)
        self.cursor_item = self.scene().addEllipse(0, 0, 1, 1, QPen(QColor(255, 255, 255, 220), 0),
                                                   QBrush(QColor(255, 255, 255, 26)))
        self.cursor_item.setZValue(1001)
        self.cursor_item.setVisible(False)

        # 框选打码实时预览框
        rpen = QPen(QColor("#28D7FF"), 1.6, Qt.DashLine)
        rpen.setCosmetic(True)
        self.rect_preview = self.scene().addRect(QRectF(), rpen, QBrush(QColor(40, 215, 255, 36)))
        self.rect_preview.setZValue(1002)
        self.rect_preview.setVisible(False)

    def _sync_cursor(self, scene_pos: QPointF | None = None):
        if self.cursor_item is None:
            return
        if self.base_img is None or self.tool not in ("brush", "eraser"):
            self.cursor_item.setVisible(False)
            if self.cursor_ring is not None:
                self.cursor_ring.setVisible(False)
            if not self._panning and not self._space:
                if self.tool == "rect" and self.base_img is not None:
                    self.viewport().setCursor(Qt.CrossCursor)
                else:
                    self.viewport().unsetCursor()
            return
        if self._panning or self._space:
            return
        # 和 Krita / GIMP 一样：笔刷/橡皮擦圆圈做成系统光标，由系统绘制，
        # 移动速度与窗口外完全一致，也不会触发画布重绘。
        d = int(round(2 * self.brush * self.zoom_factor()))
        eraser = (self.tool == "eraser")
        if d <= 240:
            self.cursor_item.setVisible(False)
            if self.cursor_ring is not None:
                self.cursor_ring.setVisible(False)
            key = (self.tool, d)
            if self._cursor_key != key:
                self._cursor_key = key
                self.viewport().setCursor(self._brush_cursor(d, eraser=eraser))
            return
        # 超大笔刷超出系统光标尺寸，退回场景内画圈 + 十字光标
        big_key = (self.tool, "big")
        if self._cursor_key != big_key:
            self._cursor_key = big_key
            self.viewport().setCursor(Qt.CrossCursor)
            inner_col = QColor(255, 107, 107, 235) if eraser else QColor(255, 255, 255, 220)
            fill_col = QColor(255, 107, 107, 28) if eraser else QColor(255, 255, 255, 26)
            self.cursor_item.setPen(QPen(inner_col, 0))
            self.cursor_item.setBrush(QBrush(fill_col))
        if scene_pos is None:
            scene_pos = self.mapToScene(self.viewport().mapFromGlobal(QCursor.pos()))
        r = float(self.brush)
        rect = QRectF(scene_pos.x() - r, scene_pos.y() - r, r * 2, r * 2)
        self.cursor_item.setRect(rect)
        self.cursor_item.setVisible(True)
        if self.cursor_ring is not None:
            self.cursor_ring.setRect(rect.adjusted(-0.6, -0.6, 0.6, 0.6))
            self.cursor_ring.setVisible(True)

    def _brush_cursor(self, d: int, eraser: bool = False) -> QCursor:
        dpr = self.devicePixelRatioF()
        d = max(4, d)
        size = d + 6
        pm = QPixmap(int(size * dpr), int(size * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        c = size / 2.0
        rad = d / 2.0
        p.setBrush(Qt.NoBrush)
        inner = QColor(255, 110, 110, 240) if eraser else QColor(255, 255, 255, 235)
        p.setPen(QPen(QColor(0, 0, 0, 200), 3))
        p.drawEllipse(QPointF(c, c), rad, rad)
        pen_in = QPen(inner, 1.4, Qt.DashLine if eraser else Qt.SolidLine)
        p.setPen(pen_in)
        p.drawEllipse(QPointF(c, c), rad, rad)
        # 中心小十字，小笔刷时也能精确定位
        for col, w in ((QColor(0, 0, 0, 200), 3), (inner, 1)):
            p.setPen(QPen(col, w))
            p.drawLine(QPointF(c - 3, c), QPointF(c + 3, c))
            p.drawLine(QPointF(c, c - 3), QPointF(c, c + 3))
        p.end()
        hs = int(round(c))
        return QCursor(pm, hs, hs)

    def _cancel_rect(self):
        self._rect_start = None
        if self.rect_preview is not None:
            self.rect_preview.setVisible(False)
            self.rect_preview.setRect(QRectF())

    def _begin_peek(self):
        if self._peeking or self.base_img is None:
            return
        self._peeking = True
        self._peek_vis = [(ml.item, ml.item.isVisible()) for ml in self.mosaic_layers]
        for it, _v in self._peek_vis:
            it.setVisible(False)
        self.message.emit("预览原图（松开 ` 键恢复打码）")

    def _end_peek(self):
        if not self._peeking:
            return
        self._peeking = False
        for it, v in self._peek_vis:
            it.setVisible(v)
        self._peek_vis.clear()

    @property
    def layer_item(self) -> RasterItem | None:
        return self.active_mosaic.item if self.active_mosaic is not None else None

    @property
    def engine(self) -> MosaicEngine | None:
        return self.active_mosaic.engine if self.active_mosaic is not None else None

    @property
    def strokes(self) -> list[core.Stroke]:
        return self.active_mosaic.strokes if self.active_mosaic is not None else []

    # ---------------------------------------------------------------- 载入

    def set_image(self, img: Image.Image, path: Path, offscreen: bool = False):
        self.src_has_alpha = _image_has_transparency(img)
        self.base_img = img.convert("RGBA")
        self.src_path = path
        self.mosaic_layers.clear()
        self.active_mosaic = None
        self._mosaic_seq = 1
        self.texts.clear()
        self._undo.clear()
        self._redo.clear()
        self._base_fx_cache = {}
        self._active = None
        self._rect_start = None
        self._peeking = False
        self._peek_vis.clear()
        self._drag_text = None
        self._dirty = False
        self._space = False
        self._panning = False
        self._hint_text_new = False

        sc = self.scene()
        sc.clear()
        self.cursor_item = None
        self.cursor_ring = None
        self.rect_preview = None
        if not offscreen:
            self._make_cursor()

        w, h = self.base_img.size
        self.img_item = RasterItem(pil_to_premul(self.base_img), "原图")
        self.img_item.setZValue(0)
        sc.addItem(self.img_item)

        ml = MosaicLayer("打码层 1", self.base_img, z=10.0, visible=True,
                         shared_cache=self._base_fx_cache)
        self._mosaic_seq = 2
        self.mosaic_layers.append(ml)
        self.active_mosaic = ml
        sc.addItem(ml.item)

        sc.setSceneRect(-PAD, -PAD, w + 2 * PAD, h + 2 * PAD)
        if not offscreen:
            QTimer.singleShot(0, self.fit)
            # 预热当前参数的效果图，第一笔不卡
            QTimer.singleShot(30, self.warm_effect)
            self.layers_changed.emit()

    def warm_effect(self):
        if self.active_mosaic is not None:
            if self.active_mosaic._src_dirty:
                self._refresh_single_mosaic_source(self.active_mosaic)
            self.active_mosaic.engine.effect_image(self.effect, self.block, self.blur_r)

    def fit(self):
        if self.base_img is None:
            return
        self._auto_fit = True
        w, h = self.base_img.size
        vw = max(1, self.viewport().width() - 8)
        vh = max(1, self.viewport().height() - 8)
        s = min(vw / w, vh / h, 1.0)
        self.setTransform(QTransform().scale(s, s))
        self.centerOn(w / 2, h / 2)
        self._sync_cursor()
        self._refresh_handles()
        self.zoom_changed.emit(self.zoom_factor())

    def zoom_100(self):
        self._auto_fit = False
        self.setTransform(QTransform())
        if self.base_img:
            w, h = self.base_img.size
            self.centerOn(w / 2, h / 2)
        self._sync_cursor()
        self._refresh_handles()
        self.zoom_changed.emit(self.zoom_factor())

    def zoom_factor(self) -> float:
        return self.transform().m11()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self._auto_fit and self.base_img is not None:
            self.fit()
        self._sync_cursor()
        self._refresh_handles()
        self.view_changed.emit()

    # ---------------------------------------------------------------- 打码渲染

    def _compute_below_source(self, target: MosaicLayer) -> tuple[Image.Image, bool]:
        """合成位于 target 下方的所有可见图层（原图 + 下方文字层/打码层），让上层马赛克真正打码下方文字。"""
        tz = target.item.zValue()
        below = [it for it in reversed(self.layer_stack())
                 if it.zValue() < tz and it.isVisible()]
        if not below:
            return self.base_img, True
        comp = self.img_item.img.copy()
        p = QPainter(comp)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        opt = QStyleOptionGraphicsItem()
        for it in below:
            if isinstance(it, RasterItem):
                p.drawImage(0, 0, it.img)
            elif isinstance(it, StrokeTextItem):
                p.save()
                p.setTransform(it.sceneTransform(), True)
                it._no_handles = True
                try:
                    it.paint(p, opt, None)
                finally:
                    it._no_handles = False
                p.restore()
        p.end()
        return qimage_to_pil(comp), False

    def _refresh_single_mosaic_source(self, ml: MosaicLayer, force: bool = False, local_only: bool = False):
        if self.base_img is None or self.img_item is None:
            return
        src, uses_base = self._compute_below_source(ml)
        if uses_base and ml._uses_base and not force and not ml._src_dirty:
            return
        ml.engine.set_source(src, shared_cache=self._base_fx_cache if uses_base else None)
        ml._uses_base = uses_base
        ml._src_dirty = False
        if ml.strokes:
            ml.engine.rebuild(ml.strokes, local_only=local_only)
            ml.item.update()

    def sync_mosaic_sources(self, above_z: float | None = None, force: bool = False, local_only: bool = False):
        """按从底到顶顺序刷新受影响的打码层（只刷新位于变动层之上的打码层）。"""
        if self.base_img is None:
            return
        for ml in sorted(self.mosaic_layers, key=lambda m: m.item.zValue()):
            if above_z is None or ml.item.zValue() > above_z or ml._src_dirty:
                self._refresh_single_mosaic_source(ml, force=force, local_only=local_only)

    def notify_text_changed(self, item: StrokeTextItem | None):
        """文字内容/样式/位置/旋转改动后，若上方有打码层则即时重算打码效果。"""
        if item is None:
            return
        z = item.zValue()
        if any(ml.item.zValue() > z for ml in self.mosaic_layers):
            self.sync_mosaic_sources(above_z=z, force=True)

    def _rebuild_layer(self):
        if self.active_mosaic is None:
            return
        self.active_mosaic.engine.rebuild(self.active_mosaic.strokes)
        self.active_mosaic.item.update()

    def _paint_point(self, pt):
        ml = self.active_mosaic
        if ml is None:
            return
        r = ml.engine.add_point(pt)
        if not r.isEmpty():
            ml.item.update(QRectF(r))

    def _finish_stroke(self):
        ml = self.active_mosaic
        if ml is None:
            return
        r = ml.engine.finish()
        if not r.isEmpty():
            ml.item.update(QRectF(r))

    def _clear_live(self):
        self._cancel_rect()

    def _refresh_handles(self):
        """缩放后手柄的屏幕尺寸要保持恒定，需重算各个文字的外框。"""
        for t in self.texts:
            t.refresh_handles()

    def _on_text_geometry_changed(self, item):
        """文字被拖着手柄缩放/旋转后：标脏 + 让右侧面板同步数值 + 刷新上方打码层。"""
        self._dirty = True
        self.notify_text_changed(item)
        self.text_selected.emit(item)

    def _sync_item_callbacks(self):
        for t in self.texts:
            t.on_change = self._on_text_geometry_changed

    # ---------------------------------------------------------------- 撤销

    def _state(self):
        act_idx = self.mosaic_layers.index(self.active_mosaic) if self.active_mosaic in self.mosaic_layers else 0
        return (
            [ml.to_dict() for ml in self.mosaic_layers],
            act_idx,
            [t.to_dict() for t in self.texts],
        )

    def snapshot(self):
        self._undo.append(self._state())
        if len(self._undo) > 40:
            self._undo.pop(0)
        self._redo.clear()

    def _restore(self, state, local_only: bool = False):
        self._end_peek()
        m_dicts, act_idx, texts = state
        for ml in self.mosaic_layers:
            self.scene().removeItem(ml.item)
        self.mosaic_layers.clear()
        for t in self.texts:
            self.scene().removeItem(t)
        self.texts.clear()

        for d in texts:
            item = StrokeTextItem.from_dict(d)
            item.on_change = self._on_text_geometry_changed
            self.scene().addItem(item)
            self.texts.append(item)

        for md in m_dicts:
            ml = MosaicLayer(md["name"], self.base_img, z=float(md["z"]), visible=bool(md["visible"]),
                             shared_cache=self._base_fx_cache)
            ml.strokes = [s.copy() for s in md["strokes"]]
            ml._src_dirty = True
            self.scene().addItem(ml.item)
            self.mosaic_layers.append(ml)

        if self.mosaic_layers:
            self.active_mosaic = self.mosaic_layers[max(0, min(act_idx, len(self.mosaic_layers) - 1))]
        else:
            ml = MosaicLayer("打码层 1", self.base_img, z=10.0, visible=True,
                             shared_cache=self._base_fx_cache)
            self.scene().addItem(ml.item)
            self.mosaic_layers.append(ml)
            self.active_mosaic = ml

        self.sync_mosaic_sources(force=True, local_only=local_only)
        if not local_only:
            self.scene().clearSelection()
            self.text_selected.emit(None)
            self.layers_changed.emit()

    def undo(self):
        if not self._undo:
            self.message.emit("没有可撤销的操作")
            return
        self._redo.append(self._state())
        self._restore(self._undo.pop())
        self.message.emit("已撤销")

    def redo(self):
        if not self._redo:
            self.message.emit("没有可重做的操作")
            return
        self._undo.append(self._state())
        self._restore(self._redo.pop())
        self.message.emit("已重做")

    # ---------------------------------------------------------------- 工具

    def set_tool(self, tool: str):
        self.tool = tool
        self._active = None
        self._clear_live()
        if tool == "text":
            self.setDragMode(QGraphicsView.RubberBandDrag)
        else:
            self.setDragMode(QGraphicsView.NoDrag)
        self._cursor_key = None
        self._sync_cursor()

    def set_brush(self, value: int):
        self.brush = max(4, min(300, int(value)))
        self.brush_changed.emit(self.brush)
        self._sync_cursor()

    # ---------------------------------------------------------------- 事件

    def _scene_pt(self, e) -> QPointF:
        """保留亚像素精度的场景坐标（mapToScene(QPoint) 会取整，放大时笔迹发锯齿）。"""
        inv, _ = self.viewportTransform().inverted()
        return inv.map(e.position())

    def wheelEvent(self, e):
        if self.base_img is None:
            return
        if e.modifiers() & Qt.ControlModifier:
            step = 3 if e.angleDelta().y() > 0 else -3
            self.set_brush(self.brush + step)
            e.accept()
            return
        factor = 1.15 if e.angleDelta().y() > 0 else 1 / 1.15
        self._auto_fit = False
        s = max(0.05, min(20.0, self.zoom_factor() * factor))
        anchor = self.transformationAnchor()
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setTransform(QTransform().scale(s, s))
        self.setTransformationAnchor(anchor)
        self._sync_cursor()
        self._refresh_handles()
        self.zoom_changed.emit(self.zoom_factor())
        self.view_changed.emit()
        e.accept()

    def mousePressEvent(self, e):
        if self.base_img is None:
            return super().mousePressEvent(e)

        if e.button() == Qt.MiddleButton or (e.button() == Qt.LeftButton and self._space):
            self._panning = True
            self._auto_fit = False
            self._pan_from = e.position().toPoint()
            self.viewport().setCursor(Qt.ClosedHandCursor)
            self.view_changed.emit()
            e.accept()
            return
        if e.button() == Qt.RightButton and self._rect_start is not None:
            self._cancel_rect()
            e.accept()
            return
        if e.button() == Qt.RightButton and self.tool in ("brush", "eraser"):
            return super().mousePressEvent(e)
        if e.button() != Qt.LeftButton:
            return super().mousePressEvent(e)

        sp = self._scene_pt(e)

        if self.tool in ("brush", "eraser"):
            if self.active_mosaic is None:
                return
            self._end_peek()
            self.snapshot()
            ml = self.active_mosaic
            if not ml.item.isVisible():
                ml.item.setVisible(True)
                self.layers_changed.emit()
                self.message.emit(f"已自动显示 {ml.name}")
            if ml._src_dirty:
                self._refresh_single_mosaic_source(ml)
            fx = "erase" if self.tool == "eraser" else self.effect
            self._active = core.Stroke(fx, [(sp.x(), sp.y())], self.brush,
                                       self.block, self.blur_r, float(self.feather))
            ml.engine.begin(self._active)
            self._paint_point((sp.x(), sp.y()))
            self._sync_cursor(sp)
            self._dirty = True
            e.accept()
            return

        if self.tool == "rect":
            if self.active_mosaic is None:
                return
            self._end_peek()
            self._rect_start = sp
            if self.rect_preview is not None:
                self.rect_preview.setRect(QRectF(sp, sp))
                self.rect_preview.setVisible(True)
            e.accept()
            return

        # 嵌字工具：单击只做点选 / 取消选中，绝不新建（新建靠双击空白或「＋ 新建文字」）
        hit = self._text_at(sp)
        if hit is not None:
            self.snapshot()
            self._drag_text = hit
            self._drag_start = hit.pos()
            self._drag_rot0 = hit.rotation()
            self._drag_size0 = hit.size
            self.scene().clearSelection()
            hit.setSelected(True)
            self.text_selected.emit(hit)
            return super().mousePressEvent(e)

        self.scene().clearSelection()
        self.text_selected.emit(None)
        if not self._hint_text_new:
            self._hint_text_new = True
            self.message.emit("双击空白处可新建文字（也可点右侧「＋ 新建文字」）")
        super().mousePressEvent(e)
        e.accept()

    def mouseMoveEvent(self, e):
        if self._panning:
            pos = e.position().toPoint()
            delta = pos - self._pan_from
            self._pan_from = pos
            h = self.horizontalScrollBar()
            v = self.verticalScrollBar()
            h.setValue(h.value() - delta.x())
            v.setValue(v.value() - delta.y())
            e.accept()
            return

        sp = self._scene_pt(e)
        if self._active is not None:
            last = self._active.points[-1]
            # 按屏幕距离采样：约 2 屏幕像素一个点，再由引擎做曲线平滑
            min_d = max(0.5, 2.0 / max(0.01, self.zoom_factor()))
            if (sp.x() - last[0]) ** 2 + (sp.y() - last[1]) ** 2 >= min_d ** 2:
                self._active.points.append((sp.x(), sp.y()))
                self._paint_point((sp.x(), sp.y()))
            self._sync_cursor(sp)
            e.accept()
            return

        if self._rect_start is not None and self.rect_preview is not None:
            self.rect_preview.setRect(QRectF(self._rect_start, sp).normalized())
            e.accept()
            return

        if self.tool in ("brush", "eraser"):
            self._sync_cursor(sp)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._panning:
            self._panning = False
            if self._space:
                self.viewport().setCursor(Qt.OpenHandCursor)
            else:
                self._restore_brush_cursor()
            e.accept()
            return

        if self._rect_start is not None:
            p0 = self._rect_start
            p1 = self._scene_pt(e)
            self._cancel_rect()
            if abs(p1.x() - p0.x()) >= 2.0 or abs(p1.y() - p0.y()) >= 2.0:
                ml = self.active_mosaic
                if ml is not None:
                    self.snapshot()
                    if not ml.item.isVisible():
                        ml.item.setVisible(True)
                        self.layers_changed.emit()
                        self.message.emit(f"已自动显示 {ml.name}")
                    if ml._src_dirty:
                        self._refresh_single_mosaic_source(ml)
                    s = core.Stroke(self.effect, [(p0.x(), p0.y()), (p1.x(), p1.y())],
                                    self.brush, self.block, self.blur_r, float(self.feather),
                                    shape="rect")
                    r = ml.engine.apply_rect(s)
                    if not r.isEmpty():
                        ml.strokes.append(s)
                        ml.item.update(QRectF(r))
                        if any(m.item.zValue() > ml.item.zValue() for m in self.mosaic_layers):
                            self.sync_mosaic_sources(above_z=ml.item.zValue(), force=True)
                        self._dirty = True
            e.accept()
            return

        if self._active is not None:
            self._finish_stroke()
            ml = self.active_mosaic
            if self._active.points and ml is not None:
                ml.strokes.append(self._active)
            self._active = None
            self._clear_live()
            if ml is not None and any(m.item.zValue() > ml.item.zValue() for m in self.mosaic_layers):
                self.sync_mosaic_sources(above_z=ml.item.zValue(), force=True)
            self._dirty = True
            e.accept()
            return

        super().mouseReleaseEvent(e)
        if self._drag_text is not None:
            same = (self._drag_text.pos() == self._drag_start
                    and self._drag_text.rotation() == self._drag_rot0
                    and abs(self._drag_text.size - self._drag_size0) < 0.01)
            if same and self._undo:
                self._undo.pop()  # 只是点选没改动，不占撤销记录
            elif not same:
                self.notify_text_changed(self._drag_text)
            self._drag_text = None
            self._drag_start = None

    def mouseDoubleClickEvent(self, e):
        if self.tool == "text" and e.button() == Qt.LeftButton:
            sp = self.mapToScene(e.position().toPoint())
            hit = self._text_at(sp)
            if hit is not None:
                hit.setSelected(True)
                self.text_selected.emit(hit)
                self.text_edit_requested.emit(hit)
            else:
                # 双击空白才新建，并且立刻进入就地编辑
                self.text_new_requested.emit(sp)
            e.accept()
            return
        super().mouseDoubleClickEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Space and not e.isAutoRepeat():
            self._space = True
            if self.base_img is not None:
                self.viewport().setCursor(Qt.OpenHandCursor)
                if self.cursor_item is not None:
                    self.cursor_item.setVisible(False)
                if self.cursor_ring is not None:
                    self.cursor_ring.setVisible(False)
            e.accept()
            return
        if e.key() == Qt.Key_QuoteLeft and not e.isAutoRepeat():
            self._begin_peek()
            e.accept()
            return
        if e.key() == Qt.Key_Escape and self._rect_start is not None:
            self._cancel_rect()
            e.accept()
            return
        if e.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_selected_text()
            e.accept()
            return
        super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_Space and not e.isAutoRepeat():
            self._space = False
            self._restore_brush_cursor()
            e.accept()
            return
        if e.key() == Qt.Key_QuoteLeft and not e.isAutoRepeat():
            self._end_peek()
            e.accept()
            return
        super().keyReleaseEvent(e)

    def leaveEvent(self, e):
        if self.cursor_item is not None:
            self.cursor_item.setVisible(False)
        if self.cursor_ring is not None:
            self.cursor_ring.setVisible(False)
        super().leaveEvent(e)

    def focusOutEvent(self, e):
        # 切走窗口时松开按键可能收不到 keyRelease，这里兜底
        self._space = False
        self._panning = False
        self._end_peek()
        self._cancel_rect()
        super().focusOutEvent(e)

    # ---------------------------------------------------------------- 文字

    def _default_text_style(self) -> dict:
        return dict(self.text_style)

    def _text_at(self, sp: QPointF):
        """返回 scene 点上最上层的文字图元，没有则 None。"""
        best = None
        for item in sorted(self.texts, key=lambda t: t.zValue(), reverse=True):
            if item.isVisible() and item.sceneBoundingRect().contains(sp):
                best = item
                break
        return best

    def add_text_at(self, sp: QPointF):
        """在指定位置新建一个空文字图元，返回该图元（不进入编辑）。"""
        if self.base_img is None:
            return None
        item = StrokeTextItem(text="", **self._default_text_style())
        item.setPos(sp)
        item.setZValue(self._next_text_z())
        item.on_change = self._on_text_geometry_changed
        self.scene().addItem(item)
        self.texts.append(item)
        self.scene().clearSelection()
        item.setSelected(True)
        self.text_selected.emit(item)
        self._dirty = True
        self.layers_changed.emit()
        return item

    def _top_layer_z(self) -> float:
        zs = [it.zValue() for it in self.layer_stack()]
        return max(zs) if zs else 10.0

    def _next_text_z(self) -> float:
        return max(TEXT_Z0 - 1, self._top_layer_z()) + 1

    # ---------------------------------------------------------------- 图层

    def layer_stack(self) -> list:
        """从上到下的图层列表：所有文字层与打码层（不含底部原图）。"""
        items = list(self.texts) + [ml.item for ml in self.mosaic_layers]
        return sorted(items, key=lambda it: it.zValue(), reverse=True)

    def add_mosaic_layer(self) -> MosaicLayer | None:
        """在最顶层新建一个打码层（可直接覆盖已有文字），并设为当前绘制目标。"""
        if self.base_img is None:
            return None
        self.snapshot()
        name = f"打码层 {self._mosaic_seq}"
        self._mosaic_seq += 1
        z = self._top_layer_z() + 1
        ml = MosaicLayer(name, self.base_img, z=z, visible=True)
        ml._src_dirty = True
        self.scene().addItem(ml.item)
        self.mosaic_layers.append(ml)
        self.active_mosaic = ml
        self._refresh_single_mosaic_source(ml, force=True)
        self._dirty = True
        self.layers_changed.emit()
        self.message.emit(f"已新建「{name}」（置于顶层，可直接打码覆盖下方文字）")
        return ml

    def set_active_mosaic(self, ml: MosaicLayer):
        if ml not in self.mosaic_layers:
            return
        self.active_mosaic = ml
        if ml._src_dirty:
            self._refresh_single_mosaic_source(ml)
        QTimer.singleShot(0, self.warm_effect)

    def apply_layer_order(self, top_to_bottom: list, record_undo: bool = False):
        if record_undo:
            self.snapshot()
        n = len(top_to_bottom)
        for i, it in enumerate(top_to_bottom):
            it.setZValue(10 + (n - i))
        self.sync_mosaic_sources(force=True)
        self._dirty = True
        self.layers_changed.emit()

    def move_layer(self, item, d: int):
        """d=-1 上移，+1 下移。"""
        stack = self.layer_stack()
        if item not in stack:
            return
        i = stack.index(item)
        j = i + d
        if not 0 <= j < len(stack):
            return
        stack[i], stack[j] = stack[j], stack[i]
        self.apply_layer_order(stack, record_undo=True)

    def set_layer_visible(self, item, visible: bool):
        if item.isVisible() == visible:
            return
        self.snapshot()
        item.setVisible(visible)
        if not visible and isinstance(item, StrokeTextItem):
            item.setSelected(False)
        self.sync_mosaic_sources(above_z=item.zValue(), force=True)
        self._dirty = True

    def delete_layer(self, item):
        if isinstance(item, StrokeTextItem):
            if item not in self.texts:
                return
            self.snapshot()
            z = item.zValue()
            self.scene().removeItem(item)
            self.texts.remove(item)
            self.sync_mosaic_sources(above_z=z, force=True)
            self.text_selected.emit(None)
            self._dirty = True
            self.layers_changed.emit()
            self.message.emit("已删除文字图层")
            return
        if isinstance(item, RasterItem) and isinstance(item.owner, MosaicLayer):
            ml = item.owner
            self.snapshot()
            z = ml.item.zValue()
            if len(self.mosaic_layers) > 1:
                self.scene().removeItem(ml.item)
                self.mosaic_layers.remove(ml)
                if self.active_mosaic is ml:
                    self.active_mosaic = max(self.mosaic_layers, key=lambda m: m.item.zValue())
                self.sync_mosaic_sources(above_z=z, force=True)
                self._dirty = True
                self.layers_changed.emit()
                self.message.emit(f"已删除 {ml.name}")
            else:
                ml.strokes.clear()
                ml.engine.rebuild([])
                ml.item.update()
                self._dirty = True
                self.message.emit(f"已清空 {ml.name}")

    def set_default_text_style(self, **kw):
        self.text_style.update(kw)

    def selected_text(self):
        sel = [t for t in self.texts if t.isSelected()]
        return sel[0] if sel else None

    def delete_selected_text(self):
        item = self.selected_text()
        if item is not None:
            self.delete_layer(item)

    # ---------------------------------------------------------------- 导出

    def render_full(self, include_mosaic: bool = True) -> QImage | None:
        if self.base_img is None:
            return None
        self._end_peek()
        self.scene().clearSelection()
        if self.cursor_item is not None:
            self.cursor_item.setVisible(False)
        if self.cursor_ring is not None:
            self.cursor_ring.setVisible(False)
        self._clear_live()
        saved_vis = None
        if not include_mosaic:
            saved_vis = [(ml.item, ml.item.isVisible()) for ml in self.mosaic_layers]
            for it, _v in saved_vis:
                it.setVisible(False)
        w, h = self.base_img.size
        out = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        out.fill(Qt.transparent)
        try:
            p = QPainter(out)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setRenderHint(QPainter.SmoothPixmapTransform, True)
            self.scene().render(p, QRectF(0, 0, w, h), QRectF(0, 0, w, h))
            p.end()
        finally:
            if saved_vis is not None:
                for it, v in saved_vis:
                    it.setVisible(v)
        self._sync_cursor()
        return out

    def render_png_bytes(self, include_mosaic: bool = True) -> bytes | None:
        img = self.render_full(include_mosaic=include_mosaic)
        if img is None:
            return None
        return _qimage_to_png_bytes(img, has_alpha=self.src_has_alpha)

    def has_visible_texts(self) -> bool:
        return any(t.isVisible() and t.text.strip() for t in self.texts)

    def export_edit_state(self):
        """打包当前图片的完整编辑状态（用于切图暂存与批量导出）。"""
        if self.base_img is None or not self.has_marks():
            return None
        return (self._state(), list(self._undo), list(self._redo), self._mosaic_seq)

    def restore_edit_state(self, saved, offscreen: bool = False):
        """恢复之前暂存的编辑状态。"""
        state, undo_list, redo_list, seq = saved
        self._mosaic_seq = seq
        self._restore(state, local_only=offscreen)
        if not offscreen:
            self._undo = list(undo_list)
            self._redo = list(redo_list)
            self._dirty = True

    def has_marks(self) -> bool:
        return any(ml.strokes for ml in self.mosaic_layers) or bool(self.texts)


# --------------------------------------------------------------------- 批量导出弹窗

class BatchExportDialog(QDialog):
    """选择本组中需要导出的图片，并一键批量导出（每张仍导出带信息 + 无信息两份）。"""

    def __init__(self, win: "MainWindow"):
        super().__init__(win)
        self.win = win
        self.setWindowTitle("批量导出本组图片")
        self.resize(520, 560)
        self._done_dir: Path | None = None

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(10)

        tip = QLabel("勾选要导出的图片（每张保存「带马赛克」与「不带马赛克无ComfyUI信息」两份）：")
        tip.setObjectName("hint")
        v.addWidget(tip)

        # 快捷选择按钮
        row_sel = QHBoxLayout()
        row_sel.setSpacing(6)
        b_all = QPushButton("全选")
        b_ed = QPushButton(f"仅已编辑 ({len(win._edits)})")
        b_un = QPushButton("仅未导出")
        b_inv = QPushButton("反选")
        for b in (b_all, b_ed, b_un, b_inv):
            b.setObjectName("mini")
            b.setFixedHeight(26)
            row_sel.addWidget(b)
        row_sel.addStretch(1)
        b_all.clicked.connect(self._sel_all)
        b_ed.clicked.connect(self._sel_edited)
        b_un.clicked.connect(self._sel_unexported)
        b_inv.clicked.connect(self._sel_invert)
        v.addLayout(row_sel)

        # 图片勾选列表
        self.lw = QListWidget()
        self.lw.setIconSize(QSize(40, 40))
        self.lw.setStyleSheet("QListWidget{border:1px solid #333a43; border-radius:6px;}")
        has_edited = bool(win._edits)
        for p in win.files:
            tags = []
            if p in win._edits:
                tags.append("已编辑")
            if p in win._exported:
                tags.append("已导出")
            if not tags:
                tags.append("未修改")
            li = QListWidgetItem(QIcon(win._thumb(p)), f"{p.name}   [{' · '.join(tags)}]")
            li.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            checked = (p in win._edits) if has_edited else True
            li.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            li.setData(Qt.UserRole, p)
            li.setSizeHint(QSize(0, 48))
            self.lw.addItem(li)
        self.lw.itemChanged.connect(self._update_summary)
        v.addWidget(self.lw, 1)

        # 输出目录
        row_dir = QHBoxLayout()
        row_dir.setSpacing(6)
        self.lbl_dir = QLabel()
        self.lbl_dir.setObjectName("hint")
        self.lbl_dir.setWordWrap(True)
        self._sync_dir_label()
        self.b_dir = QPushButton("更改目录")
        self.b_dir.setObjectName("mini")
        self.b_dir.setFixedHeight(26)
        self.b_dir.clicked.connect(self._pick_dir)
        row_dir.addWidget(self.lbl_dir, 1)
        row_dir.addWidget(self.b_dir)
        v.addLayout(row_dir)

        # 进度条
        self.prog = QProgressBar()
        self.prog.hide()
        v.addWidget(self.prog)

        # 底部操作
        row_bot = QHBoxLayout()
        row_bot.setSpacing(8)
        self.lbl_sum = QLabel("")
        self.lbl_sum.setObjectName("hint")
        row_bot.addWidget(self.lbl_sum, 1)
        self.b_open = QPushButton("打开输出目录")
        self.b_open.hide()
        self.b_open.clicked.connect(self._open_done_dir)
        self.b_cancel = QPushButton("取消")
        self.b_cancel.clicked.connect(self.reject)
        self.b_go = QPushButton("开始导出")
        self.b_go.setObjectName("primary")
        self.b_go.clicked.connect(self._run_export)
        row_bot.addWidget(self.b_open)
        row_bot.addWidget(self.b_cancel)
        row_bot.addWidget(self.b_go)
        v.addLayout(row_bot)

        self._update_summary()

    def _sync_dir_label(self):
        if self.win.output_root:
            self.lbl_dir.setText(f"输出到：{self.win.output_root}")
        else:
            self.lbl_dir.setText("输出到：各原图同级的「打码」文件夹")

    def _pick_dir(self):
        self.win.choose_output()
        self._sync_dir_label()

    def _selected_paths(self) -> list[Path]:
        out = []
        for i in range(self.lw.count()):
            li = self.lw.item(i)
            if li.checkState() == Qt.Checked:
                out.append(li.data(Qt.UserRole))
        return out

    def _set_checks(self, pred):
        self.lw.blockSignals(True)
        for i in range(self.lw.count()):
            li = self.lw.item(i)
            li.setCheckState(Qt.Checked if pred(li.data(Qt.UserRole), li) else Qt.Unchecked)
        self.lw.blockSignals(False)
        self._update_summary()

    def _sel_all(self):
        self._set_checks(lambda _p, _li: True)

    def _sel_edited(self):
        self._set_checks(lambda p, _li: p in self.win._edits)

    def _sel_unexported(self):
        self._set_checks(lambda p, _li: p not in self.win._exported)

    def _sel_invert(self):
        self._set_checks(lambda _p, li: li.checkState() != Qt.Checked)

    def _update_summary(self):
        n = len(self._selected_paths())
        self.lbl_sum.setText(f"已选 {n} / {self.lw.count()} 张")
        self.b_go.setEnabled(n > 0)

    def _open_done_dir(self):
        if self._done_dir and self._done_dir.exists():
            import os
            os.startfile(str(self._done_dir))

    def _run_export(self):
        targets = self._selected_paths()
        if not targets:
            return
        self.b_go.setEnabled(False)
        self.b_cancel.setEnabled(False)
        self.b_dir.setEnabled(False)
        self.lw.setEnabled(False)
        self.prog.setRange(0, len(targets))
        self.prog.setValue(0)
        self.prog.show()

        ok, errs, last_dir = self.win.export_batch_paths(
            targets,
            on_progress=lambda i, name: (
                self.prog.setValue(i),
                self.lbl_sum.setText(f"正在导出 ({i}/{len(targets)})：{name}"),
                QApplication.processEvents(),
            ),
        )
        self.prog.setValue(len(targets))
        self._done_dir = last_dir
        self.b_cancel.setEnabled(True)
        self.b_cancel.setText("完成")
        self.b_go.hide()
        if last_dir:
            self.b_open.show()
        if errs:
            self.lbl_sum.setText(f"导出完成：成功 {ok} 张，失败 {len(errs)} 张")
            QMessageBox.warning(self, APP_NAME, "部分图片导出失败：\n" + "\n".join(errs[:10]))
        else:
            self.lbl_sum.setText(f"全部完成：已导出 {ok} 张（共 {ok * 2} 个文件）")


# --------------------------------------------------------------------- 主窗口

class MainWindow(QMainWindow):
    _bg_export_error = Signal(str)
    _bg_export_done = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME}  ·  打码 / 嵌字 / 双输出")
        self.resize(1360, 880)
        self.setMinimumSize(1080, 700)
        self.setAcceptDrops(True)

        self._export_pool = ThreadPoolExecutor(
            max_workers=min(6, max(2, os.cpu_count() or 2)),
            thread_name_prefix="mosaic_exp",
        )
        self._bg_futures: list[Future] = []
        self._bg_export_error.connect(lambda msg: QMessageBox.critical(self, APP_NAME, f"后台导出失败：\n{msg}"))
        self._bg_export_done.connect(self._on_bg_export_done)

        self.files: list[Path] = []
        self.index = -1
        self._cur_dir: Path | None = None
        self._sibling_dirs: list[Path] = []
        self.output_root: Path | None = None
        self._last_open_dir: str = ""
        self._loading_settings = False
        self._edits: dict[Path, tuple] = {}
        self._exported: set[Path] = set()
        self._thumbs: dict[Path, QPixmap] = {}
        self._thumb_gen = 0
        self._thumb_queue: list[tuple[int, Path]] = []
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setInterval(15)
        self._thumb_timer.timeout.connect(self._pump_thumbs)
        ph = QPixmap(54, 54)
        ph.fill(QColor("#2b313a"))
        self._placeholder_icon = QIcon(ph)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._save_settings)

        self.canvas = Canvas(self)
        self.canvas.message.connect(self._status)
        self.canvas.text_selected.connect(self._on_text_selected)
        self.canvas.text_edit_requested.connect(self._open_inline_editor)
        self.canvas.text_new_requested.connect(self._new_text_at)
        self.canvas.brush_changed.connect(self._on_brush_changed)
        self.canvas.view_changed.connect(self._close_editor_on_view_change)

        self._build_ui()
        self._build_shortcuts()
        self._set_controls_enabled(False)
        self._build_inline_editor()
        self._load_settings()

    # ---------------------------------------------------------------- 内联编辑

    def _build_inline_editor(self):
        self._editing = None
        self._edit_before = ""
        editor = QPlainTextEdit(self.canvas.viewport())
        editor.setObjectName("inlineEdit")
        editor.setFixedSize(264, 80)
        editor.setPlaceholderText("输入文字，Enter 完成")
        editor.hide()
        editor.installEventFilter(self)
        editor.textChanged.connect(self._inline_text_changed)
        self.inline_edit = editor

    def _new_text_at(self, sp):
        """双击空白处：新建文字并立即就地输入。"""
        item = self.canvas.add_text_at(sp)
        if item is None:
            return
        self.b_text.setChecked(True)
        self._open_inline_editor(item)
        self._status("新建文字：直接打字，Enter 完成，Esc 放弃")

    def _new_text_center(self):
        """「＋ 新建文字」按钮：在当前视口中心放一个。"""
        if self.canvas.base_img is None:
            self._status("先打开一张图片")
            return
        self.b_text.setChecked(True)
        self.canvas.set_tool("text")
        sp = self.canvas.mapToScene(self.canvas.viewport().rect().center())
        self._new_text_at(sp)

    def _open_inline_editor(self, item):
        """双击文字后就地弹出编辑框，边打边看效果。"""
        if item is None:
            return
        if self._editing is not None and self._editing is not item:
            self._close_inline_editor()
        self.b_text.setChecked(True)
        self.canvas.set_tool("text")
        item.setSelected(True)
        self.canvas.snapshot()
        self._editing = item
        self._edit_before = item.text
        self.inline_edit.blockSignals(True)
        self.inline_edit.setPlainText(item.text)
        self.inline_edit.blockSignals(False)

        vp = self.canvas.viewport()
        rect = self.canvas.mapFromScene(item.sceneBoundingRect()).boundingRect()
        w, h = self.inline_edit.width(), self.inline_edit.height()
        x = max(8, min(int(rect.left()), vp.width() - w - 8))
        y = int(rect.top()) - h - 10
        if y < 8:
            y = min(int(rect.bottom()) + 10, vp.height() - h - 8)
        self.inline_edit.move(x, max(8, y))
        self.inline_edit.show()
        self.inline_edit.raise_()
        self.inline_edit.setFocus()
        self.inline_edit.selectAll()
        self._status("就地改字：Enter 完成，Shift+Enter 换行，Esc 取消")

    def _inline_text_changed(self):
        if self._editing is not None:
            self._editing.set_text(self.inline_edit.toPlainText())
            self.canvas.notify_text_changed(self._editing)
            self._update_layer_names()

    def _close_editor_on_view_change(self):
        """缩放/改窗口大小时编辑框会错位，直接收掉，文字保留。"""
        if getattr(self, "_editing", None) is not None:
            self._close_inline_editor()

    def _drop_text(self, item):
        """把文字图元彻底移出场景（空文字 / 取消新建）。"""
        z = item.zValue()
        self.canvas.scene().removeItem(item)
        if item in self.canvas.texts:
            self.canvas.texts.remove(item)
        self.canvas.sync_mosaic_sources(above_z=z, force=True)
        self.canvas.text_selected.emit(None)
        self._refresh_layers()

    def _close_inline_editor(self, cancel: bool = False):
        item = self._editing
        if item is None:
            self.inline_edit.hide()
            return
        text = self.inline_edit.toPlainText()
        self._editing = None
        if cancel:
            item.set_text(self._edit_before)
            if self._edit_before.strip() == "":
                self._drop_text(item)          # 取消新建 → 不留空图元
            else:
                self.canvas.notify_text_changed(item)
        else:
            item.set_text(text)
            if text.strip() == "":
                self._drop_text(item)
            else:
                self.canvas.notify_text_changed(item)
        self.inline_edit.hide()
        self.canvas.setFocus()

    def eventFilter(self, obj, ev):
        if obj is getattr(self, "inline_edit", None):
            if ev.type() == QEvent.KeyPress:
                if ev.key() in (Qt.Key_Return, Qt.Key_Enter) and \
                        not (ev.modifiers() & Qt.ShiftModifier):
                    self._close_inline_editor()
                    return True
                if ev.key() == Qt.Key_Escape:
                    self._close_inline_editor(cancel=True)
                    return True
            elif ev.type() == QEvent.FocusOut:
                self._close_inline_editor()
        return super().eventFilter(obj, ev)

    # ---------------------------------------------------------------- 布局

    def _build_ui(self):
        # 顶部工具栏
        bar = QToolBar()
        bar.setMovable(False)
        self.addToolBar(bar)

        def act(text, slot, tip="", checkable=False):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip or text)
            b.clicked.connect(slot)
            if checkable:
                b.setCheckable(True)
            bar.addWidget(b)
            return b

        act("打开图片", self.open_files, "打开图片  Ctrl+O")
        act("打开文件夹", self.open_folder, "打开整个文件夹")
        bar.addSeparator()
        act("‹ 上一张", self.prev_image, "上一张  ←")
        act("下一张 ›", self.next_image, "下一张  →")
        bar.addSeparator()
        act("适应窗口", self.canvas.fit, "适应窗口  0")
        act("100%", self.canvas.zoom_100, "实际像素  Ctrl+0")
        bar.addSeparator()
        act("撤销", self.canvas.undo, "撤销  Ctrl+Z")
        act("重做", self.canvas.redo, "重做  Ctrl+Shift+Z")

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bar.addWidget(spacer)

        self.btn_batch = QPushButton("批量导出")
        self.btn_batch.setToolTip("选择并批量导出本组图片（支持先逐张打码再一次性导出）  Ctrl+Shift+S")
        self.btn_batch.clicked.connect(self.open_batch_export)
        bar.addWidget(self.btn_batch)

        self.btn_export = QPushButton("导出两份")
        self.btn_export.setObjectName("primary")
        self.btn_export.setToolTip("导出当前张：带马赛克版 + 不带马赛克无ComfyUI信息版  Ctrl+S")
        self.btn_export.clicked.connect(self.export_current)
        bar.addWidget(self.btn_export)

        # 左侧：同级文件夹快切 + 文件列表
        self.file_list = QListWidget()
        self.file_list.setIconSize(QSize(54, 54))
        self.file_list.setMinimumWidth(190)
        self.file_list.setMaximumWidth(260)
        self.file_list.currentRowChanged.connect(self._on_row_changed)

        left = QWidget()
        left.setStyleSheet("QWidget{background:#1e2228;}")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(0)

        fbox = QFrame()
        fbox.setStyleSheet("QFrame{background:#22272e; border-bottom:1px solid #2c323a;}")
        fl = QVBoxLayout(fbox)
        fl.setContentsMargins(10, 8, 10, 9)
        fl.setSpacing(6)

        frow = QHBoxLayout()
        frow.setSpacing(4)
        self.lbl_folder_head = QLabel("文件夹")
        self.lbl_folder_head.setObjectName("sectionTitle")
        self.lbl_folder_head.setStyleSheet("border:none; background:transparent;")
        frow.addWidget(self.lbl_folder_head, 1)
        self.b_folder_prev = QPushButton("‹")
        self.b_folder_next = QPushButton("›")
        self.b_folder_refresh = QPushButton("↻")
        self.b_folder_prev.setToolTip("上一个同级文件夹  Ctrl+↑")
        self.b_folder_next.setToolTip("下一个同级文件夹  Ctrl+↓")
        self.b_folder_refresh.setToolTip("刷新同级文件夹列表")
        for b in (self.b_folder_prev, self.b_folder_next, self.b_folder_refresh):
            b.setFixedSize(26, 22)
            b.setStyleSheet(
                "QPushButton{background:#2e3540; border:1px solid #3b434f; border-radius:4px;"
                " padding:0px; min-width:24px; color:#d7dce2; font-size:13px;}"
                "QPushButton:hover{background:#38404c; border-color:#4a5462;}"
                "QPushButton:disabled{color:#5c646e; background:#262b32; border-color:#2f353d;}"
            )
            frow.addWidget(b)
        self.b_folder_prev.clicked.connect(self.prev_folder)
        self.b_folder_next.clicked.connect(self.next_folder)
        self.b_folder_refresh.clicked.connect(self._refresh_cur_folders)
        self.b_folder_prev.setEnabled(False)
        self.b_folder_next.setEnabled(False)
        self.b_folder_refresh.setEnabled(False)
        fl.addLayout(frow)

        self.cb_folder = QComboBox()
        self.cb_folder.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cb_folder.setMinimumContentsLength(6)
        self.cb_folder.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.cb_folder.setMinimumWidth(0)
        self.cb_folder.view().setMinimumWidth(250)
        self.cb_folder.setPlaceholderText("未选择文件夹")
        self.cb_folder.setToolTip("快速切换同一父目录下的其它文件夹")
        self.cb_folder.activated.connect(self._on_folder_picked)
        fl.addWidget(self.cb_folder)
        ll.addWidget(fbox)

        self.lbl_files_head = QLabel("文件")
        self.lbl_files_head.setObjectName("sectionTitle")
        self.lbl_files_head.setContentsMargins(14, 9, 10, 5)
        ll.addWidget(self.lbl_files_head)
        ll.addWidget(self.file_list, 1)
        left.setFixedWidth(236)

        # 右侧属性面板
        right = self._build_panel()
        right.setFixedWidth(316)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(left)
        split.addWidget(self.canvas)
        split.addWidget(right)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setStretchFactor(2, 0)
        split.setHandleWidth(1)
        self.setCentralWidget(split)

        # 空状态提示
        self.empty = QLabel("把图片或文件夹拖到这里\n\n或者点左上角「打开图片」", self.canvas)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setStyleSheet("color:#5a6370; font-size:14px; background:transparent;")
        self.empty.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.empty.hide()

        sb = QStatusBar()
        self.setStatusBar(sb)
        self.lbl_file = QLabel("未打开图片")
        self.lbl_info = QLabel("")
        self.lbl_zoom = QLabel("")
        self.lbl_brush = QLabel("")
        for w in (self.lbl_file, self.lbl_info):
            sb.addWidget(w)
        for w in (self.lbl_brush, self.lbl_zoom):
            sb.addPermanentWidget(w)

        self.canvas.zoom_changed.connect(self._on_zoom_changed)
        self._on_zoom_changed(1.0)

    def _build_panel(self) -> QWidget:
        self._wheel_guard = _PanelWheelGuard(self)
        self._in_layer_click = False
        panel = QFrame()
        panel.setObjectName("panel")
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        v = QVBoxLayout(inner)
        v.setContentsMargins(0, 0, 6, 0)
        v.setSpacing(9)

        # —— 工具
        g_tool = QGroupBox("工具")
        gl = QGridLayout(g_tool)
        gl.setContentsMargins(10, 8, 10, 10)
        gl.setSpacing(6)
        self.b_brush = QPushButton("笔刷打码")
        self.b_rect = QPushButton("框选打码")
        self.b_eraser = QPushButton("橡皮擦")
        self.b_text = QPushButton("嵌字")
        self.b_brush.setToolTip("自由涂抹打码  快捷键 1（按住 ` 键可临时对比原图）")
        self.b_rect.setToolTip("拖拽矩形快速打码（支持羽化，右键/Esc 取消）  快捷键 R")
        self.b_eraser.setToolTip("局部擦除当前打码层的马赛克（支持羽化）  快捷键 E")
        self.b_text.setToolTip("双击空白新建文字，双击已有文字编辑  快捷键 2")
        self.g_tool = QButtonGroup(self)
        self.g_tool.setExclusive(True)
        for b in (self.b_brush, self.b_rect, self.b_eraser, self.b_text):
            b.setObjectName("compact")
            b.setCheckable(True)
            b.setMinimumHeight(30)
            self.g_tool.addButton(b)
        self.b_brush.setChecked(True)
        gl.addWidget(self.b_brush, 0, 0)
        gl.addWidget(self.b_rect, 0, 1)
        gl.addWidget(self.b_eraser, 1, 0)
        gl.addWidget(self.b_text, 1, 1)
        self.b_brush.clicked.connect(lambda: self._set_tool("brush"))
        self.b_rect.clicked.connect(lambda: self._set_tool("rect"))
        self.b_eraser.clicked.connect(lambda: self._set_tool("eraser"))
        self.b_text.clicked.connect(lambda: self._set_tool("text"))
        v.addWidget(g_tool)

        # —— 打码
        g_mosaic = QGroupBox("打码")
        ml = QVBoxLayout(g_mosaic)
        ml.setContentsMargins(10, 8, 10, 10)
        ml.setSpacing(8)

        row_fx = QHBoxLayout()
        row_fx.setSpacing(6)
        self.b_pixel = QPushButton("块状马赛克")
        self.b_blur = QPushButton("高斯模糊")
        for b in (self.b_pixel, self.b_blur):
            b.setCheckable(True)
            b.setMinimumHeight(30)
        self.g_fx = QButtonGroup(self)
        self.g_fx.setExclusive(True)
        self.g_fx.addButton(self.b_pixel)
        self.g_fx.addButton(self.b_blur)
        self.b_pixel.setChecked(True)
        self.b_pixel.clicked.connect(lambda: self._set_effect("pixel"))
        self.b_blur.clicked.connect(lambda: self._set_effect("blur"))
        row_fx.addWidget(self.b_pixel)
        row_fx.addWidget(self.b_blur)
        ml.addLayout(row_fx)

        self.sl_brush, self.sp_brush = self._slider_row(ml, "笔刷大小", 4, 200, 28, " px")
        self.sl_block, self.sp_block = self._slider_row(ml, "马赛克块", 3, 64, 12, " px")
        self.sl_blur, self.sp_blur = self._slider_row(ml, "模糊强度", 1, 60, 16, " px")
        self.sl_feather, self.sp_feather = self._slider_row(ml, "羽化", 0, 100, 0, " %")
        self.sl_feather.setToolTip("笔刷边缘柔和程度：0% = 硬边，100% = 从中心柔和渐隐")
        self.sl_feather.valueChanged.connect(lambda x: (setattr(self.canvas, "feather", x),
                                                        self._schedule_save()))

        # 改块大小 / 模糊半径后稍等一下预热整图缓存，下笔不卡
        self._warm_timer = QTimer(self)
        self._warm_timer.setSingleShot(True)
        self._warm_timer.setInterval(200)
        self._warm_timer.timeout.connect(self.canvas.warm_effect)
        self.sl_block.valueChanged.connect(lambda _x: (self._warm_timer.start(), self._schedule_save()))
        self.sl_blur.valueChanged.connect(lambda _x: (self._warm_timer.start(), self._schedule_save()))

        self.sl_brush.valueChanged.connect(lambda x: self.canvas.set_brush(x))
        self.sp_brush.valueChanged.connect(lambda x: self.canvas.set_brush(x))
        self.sl_block.valueChanged.connect(lambda x: (setattr(self.canvas, "block", x),
                                                       self.sp_block.setValue(x)))
        self.sp_block.valueChanged.connect(lambda x: (setattr(self.canvas, "block", x),
                                                      self.sl_block.setValue(x)))
        self.sl_blur.valueChanged.connect(lambda x: (setattr(self.canvas, "blur_r", float(x)),
                                                     self.sp_blur.setValue(x)))
        self.sp_blur.valueChanged.connect(lambda x: (setattr(self.canvas, "blur_r", float(x)),
                                                     self.sl_blur.setValue(x)))
        v.addWidget(g_mosaic)

        # —— 图层
        g_layer = QGroupBox("图层（越靠上优先级越高）")
        ly = QVBoxLayout(g_layer)
        ly.setContentsMargins(8, 8, 8, 8)
        ly.setSpacing(6)
        lbl_ly = QLabel("可拖拽排序或点上移/下移；打码层放文字上方即可打码覆盖文字")
        lbl_ly.setObjectName("hint")
        lbl_ly.setWordWrap(True)
        ly.addWidget(lbl_ly)
        self.layer_list = LayerListWidget()
        self.layer_list.setObjectName("layers")
        self.layer_list.setFixedHeight(152)
        self.layer_list.setToolTip("拖拽行可调整上下层级；勾选控制显示/隐藏；点打码层可切换当前绘制目标")
        self.layer_list.itemChanged.connect(self._on_layer_item_changed)
        self.layer_list.currentRowChanged.connect(self._on_layer_row)
        self.layer_list.reordered.connect(self._on_layers_reordered)
        ly.addWidget(self.layer_list)
        row_ly = QHBoxLayout()
        row_ly.setSpacing(4)
        self.b_layer_add = QPushButton("＋打码层")
        self.b_layer_add.setToolTip("在最顶层新建一个打码层，可直接涂抹覆盖已有文字")
        self.b_layer_up = QPushButton("▲上移")
        self.b_layer_down = QPushButton("▼下移")
        self.b_layer_del = QPushButton("删除")
        self.b_layer_del.setToolTip("删除选中图层（仅剩一个打码层时清空其内容）")
        for b in (self.b_layer_add, self.b_layer_up, self.b_layer_down, self.b_layer_del):
            b.setObjectName("mini")
            b.setMinimumWidth(0)
            b.setFixedHeight(26)
            row_ly.addWidget(b, 1)
        self.b_layer_add.clicked.connect(self._add_mosaic_layer)
        self.b_layer_up.clicked.connect(lambda: self._move_layer(-1))
        self.b_layer_down.clicked.connect(lambda: self._move_layer(1))
        self.b_layer_del.clicked.connect(self._delete_current_layer)
        ly.addLayout(row_ly)
        v.addWidget(g_layer)
        self.canvas.layers_changed.connect(self._refresh_layers)

        # —— 文字
        self.g_text = QGroupBox("文字")
        tl = QVBoxLayout(self.g_text)
        tl.setContentsMargins(10, 8, 10, 10)
        tl.setSpacing(7)

        row_new = QHBoxLayout()
        row_new.setSpacing(6)
        self.b_new_text = QPushButton("＋ 新建文字")
        self.b_new_text.setMinimumHeight(30)
        self.b_new_text.setToolTip("新建一个文字（也可以直接在画布空白处双击）")
        self.b_new_text.clicked.connect(self._new_text_center)
        row_new.addWidget(self.b_new_text)
        tl.addLayout(row_new)

        self.txt_content = QPlainTextEdit()
        self.txt_content.setPlaceholderText("在这里输入要嵌的文字…（也可双击画布上的文字直接改）")
        self.txt_content.setFixedHeight(52)
        self.txt_content.textChanged.connect(self._apply_text)
        tl.addWidget(self.txt_content)

        # 排版方向 + 加粗
        row_dir = QHBoxLayout()
        row_dir.setSpacing(6)
        row_dir.addWidget(QLabel("排版"))
        self.b_h = QPushButton("横排")
        self.b_v = QPushButton("竖排")
        for b in (self.b_h, self.b_v):
            b.setObjectName("compact")
            b.setCheckable(True)
            b.setFixedHeight(26)
        self.b_h.setChecked(True)
        self.b_h.clicked.connect(lambda: self._set_vertical(False))
        self.b_v.clicked.connect(lambda: self._set_vertical(True))
        row_dir.addWidget(self.b_h)
        row_dir.addWidget(self.b_v)
        row_dir.addStretch(1)
        self.ck_bold = QCheckBox("加粗")
        self.ck_bold.setChecked(True)
        self.ck_bold.toggled.connect(self._apply_text)
        row_dir.addWidget(self.ck_bold)
        tl.addLayout(row_dir)

        grid = QGridLayout()
        grid.setSpacing(6)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.addWidget(QLabel("字体"), 0, 0)
        self.cb_font = QFontComboBox()
        self.cb_font.setEditable(False)         # 点击任意位置直接弹出所有系统字体列表（带实时字形预览）
        self.cb_font.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cb_font.setMinimumContentsLength(6)
        self.cb_font.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.cb_font.setMinimumWidth(0)
        self.cb_font.view().setMinimumWidth(230)
        self.cb_font.setMaxVisibleItems(18)
        self.cb_font.setCurrentFont(QFont("SimHei"))
        self.cb_font.setToolTip("点击展开系统全部字体（带实时字形预览）；下方可一键切常用字体")
        self.cb_font.currentFontChanged.connect(lambda _f: self._apply_text())
        grid.addWidget(self.cb_font, 0, 1)

        quick = QHBoxLayout()
        quick.setSpacing(4)
        for short, fam in (("黑体", "SimHei"), ("雅黑", "Microsoft YaHei"),
                           ("宋体", "SimSun"), ("楷体", "KaiTi"), ("等线", "DengXian")):
            b = QPushButton(short)
            b.setObjectName("mini")
            b.setFixedHeight(23)
            b.setStyleSheet(f"QPushButton{{padding:1px 6px; font-family:'{fam}';}}")
            b.setToolTip(f"切换为 {fam}")
            b.clicked.connect(lambda _=False, f=fam: self.cb_font.setCurrentFont(QFont(f)))
            quick.addWidget(b)
        quick.addStretch(1)
        grid.addLayout(quick, 1, 0, 1, 2)

        grid.addWidget(QLabel("字号"), 2, 0)
        self.sp_size = QSpinBox()
        self.sp_size.setRange(8, 400)
        self.sp_size.setValue(40)
        self.sp_size.valueChanged.connect(self._apply_text)
        grid.addWidget(self.sp_size, 2, 1)

        self.lbl_chars = QLabel("每行字数")
        grid.addWidget(self.lbl_chars, 3, 0)
        self.sp_chars = QSpinBox()
        self.sp_chars.setRange(1, 80)
        self.sp_chars.setValue(10)
        self.sp_chars.valueChanged.connect(self._apply_text)
        grid.addWidget(self.sp_chars, 3, 1)

        grid.addWidget(QLabel("描边"), 4, 0)
        self.sp_stroke = QSpinBox()
        self.sp_stroke.setRange(0, 20)
        self.sp_stroke.setValue(3)
        self.sp_stroke.valueChanged.connect(self._apply_text)
        grid.addWidget(self.sp_stroke, 4, 1)

        grid.addWidget(QLabel("旋转"), 5, 0)
        row_rot = QHBoxLayout()
        row_rot.setSpacing(4)
        self.sp_rot = QSpinBox()
        self.sp_rot.setRange(-180, 180)
        self.sp_rot.setValue(0)
        self.sp_rot.setSuffix(" °")
        self.sp_rot.setToolTip("也可以拖动文字框上方的圆点旋转（Shift 吸附 15°）")
        self.sp_rot.valueChanged.connect(self._apply_rotation)
        row_rot.addWidget(self.sp_rot, 1)
        self.b_rot0 = QPushButton("归零")
        self.b_rot0.setObjectName("mini")
        self.b_rot0.setFixedWidth(46)
        self.b_rot0.setFixedHeight(26)
        self.b_rot0.setToolTip("把旋转角度恢复为 0")
        self.b_rot0.clicked.connect(self._reset_rotation)
        row_rot.addWidget(self.b_rot0)
        grid.addLayout(row_rot, 5, 1)
        tl.addLayout(grid)

        tl.addWidget(self._mini_label("字色"))
        self._color_swatches(tl, "color", TEXT_COLORS, stroke=True)

        row_bub = QHBoxLayout()
        row_bub.setSpacing(6)
        self.cb_bubble = QComboBox()
        self.cb_bubble.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.cb_bubble.setMinimumWidth(0)
        for label, key in BUBBLES:
            self.cb_bubble.addItem(label, key)
        self.cb_bubble.currentIndexChanged.connect(self._apply_text)
        self.cb_tail = QComboBox()
        self.cb_tail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.cb_tail.setMinimumWidth(0)
        for label, key in TAILS:
            self.cb_tail.addItem(label, key)
        self.cb_tail.currentIndexChanged.connect(self._apply_text)
        row_bub.addWidget(self.cb_bubble, 3)
        row_bub.addWidget(self.cb_tail, 2)
        tl.addLayout(row_bub)

        tl.addWidget(self._mini_label("气泡色"))
        self._color_swatches(tl, "bubble_fill", BUBBLE_COLORS)

        self.lbl_text_tip = QLabel("嵌套文字：双击空白处新建并就地打字；单击空白只取消选中；双击已有文字直接改")
        self.lbl_text_tip.setObjectName("hint")
        self.lbl_text_tip.setWordWrap(True)
        tl.addWidget(self.lbl_text_tip)

        v.addWidget(self.g_text)

        # —— 导出
        g_out = QGroupBox("导出")
        ol = QVBoxLayout(g_out)
        ol.setContentsMargins(10, 8, 10, 10)
        ol.setSpacing(8)
        self.lbl_out = QLabel("输出到：原图同级的「打码」文件夹")
        self.lbl_out.setObjectName("hint")
        self.lbl_out.setWordWrap(True)
        ol.addWidget(self.lbl_out)
        row_o = QHBoxLayout()
        row_o.setSpacing(4)
        b_choose = QPushButton("更改目录")
        b_choose.setObjectName("mini")
        b_choose.setFixedHeight(28)
        b_choose.clicked.connect(self.choose_output)
        self.b_out_reset = QPushButton("恢复默认")
        self.b_out_reset.setObjectName("mini")
        self.b_out_reset.setFixedHeight(28)
        self.b_out_reset.setToolTip("恢复输出到原图同级的「打码」文件夹")
        self.b_out_reset.setEnabled(False)
        self.b_out_reset.clicked.connect(self._reset_output)
        b_open = QPushButton("打开目录")
        b_open.setObjectName("mini")
        b_open.setFixedHeight(28)
        b_open.clicked.connect(self.open_output)
        row_o.addWidget(b_choose, 1)
        row_o.addWidget(self.b_out_reset, 1)
        row_o.addWidget(b_open, 1)
        ol.addLayout(row_o)
        self.ck_auto = QCheckBox("导出后自动下一张")
        self.ck_auto.setChecked(True)
        self.ck_auto.toggled.connect(lambda _x: self._schedule_save())
        ol.addWidget(self.ck_auto)
        self.lbl_count = QLabel("")
        self.lbl_count.setObjectName("hint")
        ol.addWidget(self.lbl_count)
        v.addWidget(g_out)

        v.addStretch(1)
        # 防止滚动右侧面板时误触未聚焦的下拉框/数字框/滑块
        for cls in (QComboBox, QSpinBox, QSlider):
            for w in inner.findChildren(cls):
                w.setFocusPolicy(Qt.StrongFocus)
                w.installEventFilter(self._wheel_guard)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)
        return panel

    def _slider_row(self, layout, label, lo, hi, val, suffix):
        row = QGridLayout()
        row.setSpacing(6)
        cap = QLabel(label)
        slider = QSlider(Qt.Horizontal)
        slider.setRange(lo, hi)
        slider.setValue(val)
        spin = QSpinBox()
        spin.setRange(lo, hi)
        spin.setValue(val)
        spin.setSuffix(suffix)
        spin.setFixedWidth(74)
        row.addWidget(cap, 0, 0)
        row.addWidget(spin, 0, 1)
        row.addWidget(slider, 1, 0, 1, 2)
        layout.addLayout(row)
        slider.valueChanged.connect(spin.setValue)
        spin.valueChanged.connect(slider.setValue)
        return slider, spin

    def _build_shortcuts(self):
        def sc(seq, fn, typing_ok=False):
            def run():
                if not typing_ok and self._typing():
                    return
                fn()
            s = QShortcut(QKeySequence(seq), self)
            s.activated.connect(run)
            return s

        sc("Ctrl+O", self.open_files, typing_ok=True)
        sc("Ctrl+S", self.export_current, typing_ok=True)
        sc("Ctrl+Shift+S", self.open_batch_export, typing_ok=True)
        sc("Ctrl+Z", self.canvas.undo)
        sc("Ctrl+Shift+Z", self.canvas.redo)
        sc("Ctrl+Y", self.canvas.redo)
        sc("0", self.canvas.fit)
        sc("Ctrl+0", self.canvas.zoom_100, typing_ok=True)
        sc("1", lambda: self._set_tool("brush", True))
        sc("R", lambda: self._set_tool("rect", True))
        sc("E", lambda: self._set_tool("eraser", True))
        sc("2", lambda: self._set_tool("text", True))
        sc("B", lambda: self._set_effect("pixel"))
        sc("F", lambda: self._set_effect("blur"))
        sc("[", lambda: self._nudge_brush(-3))
        sc("]", lambda: self._nudge_brush(3))
        sc("Left", self.prev_image)
        sc("Right", self.next_image)
        sc("Ctrl+Up", self.prev_folder)
        sc("Ctrl+Down", self.next_folder)

    def _typing(self) -> bool:
        """焦点在文字输入控件里时，单键快捷键不应抢键。"""
        w = QApplication.focusWidget()
        return isinstance(w, (QPlainTextEdit, QLineEdit, QSpinBox, QComboBox))

    # ---------------------------------------------------------------- 交互

    def _set_controls_enabled(self, on: bool):
        for w in (self.b_brush, self.b_rect, self.b_eraser, self.b_text,
                  self.b_pixel, self.b_blur,
                  self.sl_brush, self.sp_brush, self.sl_block, self.sp_block,
                  self.sl_blur, self.sp_blur, self.sl_feather, self.sp_feather,
                  self.b_layer_add, self.b_layer_up, self.b_layer_down, self.b_layer_del,
                  self.btn_batch, self.btn_export):
            w.setEnabled(on)

    def _set_tool(self, tool: str, from_hotkey: bool = False):
        if from_hotkey and self._typing():
            return
        self.b_brush.setChecked(tool == "brush")
        self.b_rect.setChecked(tool == "rect")
        self.b_eraser.setChecked(tool == "eraser")
        self.b_text.setChecked(tool == "text")
        self.canvas.set_tool(tool)
        tips = {
            "brush": "笔刷打码：按住左键涂抹（按住 ` 键可临时对比原图）",
            "rect": "框选打码：按住左键拖拽矩形，松手打码（右键/Esc 取消）",
            "eraser": "橡皮擦：局部擦除当前打码层的马赛克（[ / ] 调大小）",
            "text": "嵌字：双击空白处新建文字，双击文字就地修改",
        }
        self._status(tips.get(tool, ""))
        if tool == "text":
            # 焦点留给画布，否则双击会被右侧输入框抢走
            self.canvas.setFocus()

    def _set_effect(self, effect: str):
        self.canvas.effect = effect
        self.b_pixel.setChecked(effect == "pixel")
        self.b_blur.setChecked(effect == "blur")
        self._warm_timer.start()
        self._schedule_save()
        self._status("当前：块状马赛克" if effect == "pixel" else "当前：高斯模糊")

    def _nudge_brush(self, d: int):
        self.canvas.set_brush(self.canvas.brush + d)

    def _on_brush_changed(self, v: int):
        self.sp_brush.blockSignals(True)
        self.sl_brush.blockSignals(True)
        self.sl_brush.setValue(v)
        self.sp_brush.setValue(v)
        self.sp_brush.blockSignals(False)
        self.sl_brush.blockSignals(False)
        self.lbl_brush.setText(f"笔刷 {v}px")
        self._schedule_save()
        self._status(f"笔刷大小 {v} px")

    def _status(self, text: str):
        self.statusBar().showMessage(text, 4000)

    # ---------------------------------------------------------------- 图层面板

    def _layer_label(self, it) -> str:
        if isinstance(it, StrokeTextItem):
            t = it.text.replace("\n", " ").strip()
            return "T   " + ((t[:12] + "…") if len(t) > 12 else (t or "（空文字）"))
        ml = getattr(it, "owner", None)
        name = ml.name if ml is not None else "打码层"
        mark = "  ●绘制" if (ml is not None and ml is self.canvas.active_mosaic) else ""
        return f"▦   {name}{mark}"

    def _refresh_layers(self):
        lw = self.layer_list
        prev_it = lw.currentItem().data(Qt.UserRole) if lw.currentItem() is not None else None
        lw.blockSignals(True)
        lw.clear()
        sel = self.canvas.selected_text()
        target = sel if sel is not None else prev_it
        if target is None and self.canvas.active_mosaic is not None:
            target = self.canvas.active_mosaic.item
        cur = -1
        for i, it in enumerate(self.canvas.layer_stack()):
            li = QListWidgetItem(self._layer_label(it))
            # ItemIsDragEnabled 允许拖动排序，不加 ItemIsDropEnabled 避免吞并覆盖别的图层
            li.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable | Qt.ItemIsDragEnabled)
            li.setCheckState(Qt.Checked if it.isVisible() else Qt.Unchecked)
            li.setData(Qt.UserRole, it)
            if isinstance(it, RasterItem) and getattr(it, "owner", None) is self.canvas.active_mosaic:
                f = li.font()
                f.setBold(True)
                li.setFont(f)
            lw.addItem(li)
            if it is target:
                cur = i
        if self.canvas.base_img is not None:
            bg = QListWidgetItem("🔒  原图（背景）")
            bg.setFlags(Qt.ItemIsEnabled)
            lw.addItem(bg)
        lw.setCurrentRow(cur)
        lw.blockSignals(False)

    def _update_layer_names(self):
        self.layer_list.blockSignals(True)
        for i in range(self.layer_list.count()):
            li = self.layer_list.item(i)
            it = li.data(Qt.UserRole)
            if it is not None:
                li.setText(self._layer_label(it))
                f = li.font()
                f.setBold(isinstance(it, RasterItem) and getattr(it, "owner", None) is self.canvas.active_mosaic)
                li.setFont(f)
        self.layer_list.blockSignals(False)

    def _on_layer_item_changed(self, li):
        it = li.data(Qt.UserRole)
        if it is None:
            return
        vis = (li.checkState() == Qt.Checked)
        self.canvas.set_layer_visible(it, vis)

    def _on_layer_row(self, row: int):
        li = self.layer_list.item(row) if row >= 0 else None
        it = li.data(Qt.UserRole) if li is not None else None
        if it is None:
            return
        if isinstance(it, StrokeTextItem):
            self._in_layer_click = True
            try:
                self.canvas.scene().clearSelection()
                it.setSelected(True)
                self.canvas.text_selected.emit(it)
            finally:
                self._in_layer_click = False
        elif isinstance(it, RasterItem) and isinstance(it.owner, MosaicLayer):
            self.canvas.set_active_mosaic(it.owner)
            self._update_layer_names()
            self._status(f"当前绘制图层：{it.owner.name}（切到笔刷即可在该层打码）")

    def _on_layers_reordered(self, order: list):
        self.canvas.apply_layer_order(order, record_undo=True)
        self._status("已调整图层上下优先级")

    def _add_mosaic_layer(self):
        ml = self.canvas.add_mosaic_layer()
        if ml is not None:
            self._set_tool("brush")
            for i in range(self.layer_list.count()):
                if self.layer_list.item(i).data(Qt.UserRole) is ml.item:
                    self.layer_list.blockSignals(True)
                    self.layer_list.setCurrentRow(i)
                    self.layer_list.blockSignals(False)
                    break

    def _delete_current_layer(self):
        li = self.layer_list.currentItem()
        it = li.data(Qt.UserRole) if li is not None else None
        if it is None:
            it = self.canvas.selected_text()
        if it is None:
            self._status("先在图层列表里选中一个图层")
            return
        self.canvas.delete_layer(it)

    def _move_layer(self, d: int):
        li = self.layer_list.currentItem()
        it = li.data(Qt.UserRole) if li is not None else None
        if it is None:
            self._status("先在图层列表里选中一个图层")
            return
        self.canvas.move_layer(it, d)
        for i in range(self.layer_list.count()):
            if self.layer_list.item(i).data(Qt.UserRole) is it:
                self.layer_list.blockSignals(True)
                self.layer_list.setCurrentRow(i)
                self.layer_list.blockSignals(False)
                break

    # ---------------------------------------------------------------- 文字属性

    def _on_text_selected(self, item):
        if not self._in_layer_click:
            self._refresh_layers()
        if item is None:
            return
        self.b_text.setChecked(True)
        self.canvas.set_tool("text")
        self._sync_style_panel(item)

    def _sync_style_panel(self, item):
        """把选中文字的属性同步到右侧控件（不触发回写）。"""
        widgets = (self.txt_content, self.cb_font, self.sp_size, self.sp_chars,
                   self.ck_bold, self.sp_stroke, self.sp_rot, self.cb_bubble,
                   self.cb_tail, self.b_h, self.b_v)
        for w in widgets:
            w.blockSignals(True)
        self.txt_content.setPlainText(item.text)
        self.cb_font.setCurrentFont(QFont(item.family))
        self.sp_size.setValue(int(round(item.size)))
        self.sp_chars.setValue(int(item.chars))
        self.ck_bold.setChecked(bool(item.bold))
        self.sp_stroke.setValue(int(round(item.stroke_w)))
        self.sp_rot.setValue(int(round(((item.rotation() + 180) % 360) - 180)))
        self.cb_bubble.setCurrentIndex(max(0, self.cb_bubble.findData(item.bubble)))
        self.cb_tail.setCurrentIndex(max(0, self.cb_tail.findData(item.tail)))
        self.b_v.setChecked(bool(item.vertical))
        self.b_h.setChecked(not item.vertical)
        for w in widgets:
            w.blockSignals(False)
        self.lbl_chars.setText("每列字数" if item.vertical else "每行字数")

    def _mini_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("sectionTitle")
        return lbl

    def _color_swatches(self, layout, field: str, colors: list[str], stroke: bool = False):
        """一排预设色块 + 自定义取色，点一下就生效。"""
        row = QHBoxLayout()
        row.setSpacing(5)
        for c in colors:
            b = QPushButton()
            b.setFixedSize(18, 18)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(c)
            b.setStyleSheet(
                f"QPushButton{{background:{c}; border:1px solid #5b6573; border-radius:9px;}}"
                f"QPushButton:hover{{border:2px solid #7fb0ff;}}")
            b.clicked.connect(lambda _=False, col=c, f=field: self._apply_color(f, col))
            row.addWidget(b)
        more = QPushButton("…")
        more.setFixedSize(26, 20)
        more.setStyleSheet("QPushButton{padding:0px; font-size:11px;}")
        more.setToolTip("自定义颜色")
        more.clicked.connect(lambda _=False, f=field: self._pick_color(f))
        row.addWidget(more)
        if stroke:
            edge = QPushButton("边")
            edge.setFixedSize(26, 20)
            edge.setStyleSheet("QPushButton{padding:0px; font-size:11px;}")
            edge.setToolTip("文字描边颜色")
            edge.clicked.connect(lambda _=False: self._pick_color("stroke_color"))
            row.addWidget(edge)
        row.addStretch(1)
        layout.addLayout(row)

    def _apply_color(self, field: str, color: str):
        item = self.canvas.selected_text()
        self.canvas.set_default_text_style(**{field: color})
        if item:
            self.canvas.snapshot()
            item.set_style(**{field: color})
            self.canvas.notify_text_changed(item)
        self._schedule_save()
        names = {"color": "字色", "stroke_color": "描边色", "bubble_fill": "气泡色",
                 "bubble_stroke": "气泡边框"}
        label = names.get(field, "颜色")
        self._status(f"{label} {color}" if item else f"新文字默认{label} {color}")

    def _pick_color(self, field: str):
        item = self.canvas.selected_text()
        if item:
            cur = getattr(item, field)
        else:
            cur = self.canvas.text_style.get(field, "#FFFFFF")
        c = QColorDialog.getColor(QColor(cur), self, "选择颜色")
        if not c.isValid():
            return
        self._apply_color(field, c.name().upper())

    def _set_vertical(self, vertical: bool):
        self.b_v.setChecked(vertical)
        self.b_h.setChecked(not vertical)
        self.lbl_chars.setText("每列字数" if vertical else "每行字数")
        self._apply_text()

    def _apply_text(self):
        item = self.canvas.selected_text()
        text = self.txt_content.toPlainText()
        vertical = self.b_v.isChecked()
        bubble = self.cb_bubble.currentData() or "none"
        style = dict(family=self.cb_font.currentFont().family() or "SimHei",
                     size=self.sp_size.value(), chars=self.sp_chars.value(),
                     bold=self.ck_bold.isChecked(), stroke_w=self.sp_stroke.value(),
                     vertical=vertical, bubble=bubble,
                     tail=self.cb_tail.currentData() or "bl")
        self.canvas.set_default_text_style(**style)
        if item:
            if item.text != text or item.vertical != vertical or item.bubble != bubble:
                self.canvas.snapshot()
            item.set_text(text)
            item.set_style(**style)
            self.canvas.notify_text_changed(item)
            self._dirty()
            self._update_layer_names()
        self._schedule_save()

    def _apply_rotation(self):
        item = self.canvas.selected_text()
        if item is None:
            return
        rot = float(self.sp_rot.value())
        if abs(item.rotation() - rot) < 0.01:
            return
        self.canvas.snapshot()
        item.setRotation(rot)
        item.update()
        self.canvas.notify_text_changed(item)
        self._dirty()

    def _reset_rotation(self):
        item = self.canvas.selected_text()
        if item is None:
            return
        self.canvas.snapshot()
        item.setRotation(0.0)
        item.update()
        self.canvas.notify_text_changed(item)
        self.sp_rot.blockSignals(True)
        self.sp_rot.setValue(0)
        self.sp_rot.blockSignals(False)
        self._dirty()

    def _dirty(self):
        self.lbl_count.setText("")

    # ---------------------------------------------------------------- 文件

    def open_files(self):
        start_dir = self._last_open_dir if self._last_open_dir and Path(self._last_open_dir).is_dir() else ""
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择图片", start_dir, "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
        if paths:
            chosen = [Path(p) for p in paths]
            self._cur_dir = chosen[0].parent
            self._last_open_dir = str(self._cur_dir)
            self._schedule_save()
            self.load_files(chosen)
            self._refresh_folders(self._cur_dir)

    def open_folder(self):
        start_dir = self._last_open_dir if self._last_open_dir and Path(self._last_open_dir).is_dir() else ""
        d = QFileDialog.getExistingDirectory(self, "选择文件夹", start_dir)
        if not d:
            return
        self.switch_folder(Path(d), warn_empty=True)

    # ---------------------------------------------------------------- 文件夹快切

    def _refresh_cur_folders(self):
        target = self._cur_dir or (Path(self._last_open_dir) if self._last_open_dir else None)
        if target and target.is_dir():
            self._refresh_folders(target, prefill_only=(self._cur_dir is None))
            self._status("已刷新同级文件夹列表")

    def _refresh_folders(self, active_dir: Path, prefill_only: bool = False):
        """扫描同一父目录下的所有含图子文件夹（若打开的是父目录本身，则列出其子文件夹）。"""
        if not active_dir or not active_dir.is_dir():
            return
        parent = active_dir if not _folder_has_direct_images(active_dir) else active_dir.parent
        candidates: list[tuple[Path, int, str]] = []

        if parent == active_dir:
            # 打开的是含多个子文件夹的总目录：第一项为「全部」，后面列各个子文件夹
            total = len(_scan_folder_images(active_dir))
            candidates.append((active_dir, total, f"全部（{active_dir.name}）"))
            try:
                subdirs = sorted(
                    (d for d in active_dir.iterdir()
                     if d.is_dir() and d.name != "打码" and not d.name.startswith(".")),
                    key=lambda d: _nat_key(d.name),
                )
            except OSError:
                subdirs = []
            for d in subdirs:
                cnt = len(_scan_folder_images(d))
                if cnt > 0:
                    candidates.append((d, cnt, d.name))
        else:
            try:
                subdirs = sorted(
                    (d for d in parent.iterdir()
                     if d.is_dir() and d.name != "打码" and not d.name.startswith(".")),
                    key=lambda d: _nat_key(d.name),
                )
            except OSError:
                subdirs = [active_dir]
            for d in subdirs:
                cnt = len(_scan_folder_images(d))
                if cnt > 0 or d == active_dir:
                    candidates.append((d, cnt, d.name))

        self._sibling_dirs = [c[0] for c in candidates]
        self.cb_folder.blockSignals(True)
        self.cb_folder.clear()
        sel_idx = -1
        for i, (d, cnt, label) in enumerate(candidates):
            self.cb_folder.addItem(f"{label} ({cnt})", d)
            self.cb_folder.setItemData(i, str(d), Qt.ToolTipRole)
            if d == active_dir:
                sel_idx = i
        self.cb_folder.setCurrentIndex(sel_idx)
        self.cb_folder.blockSignals(False)

        self.lbl_folder_head.setToolTip(f"父目录：{parent}")
        self.cb_folder.setToolTip(
            f"当前父目录：{parent}\n点击快速切换同级文件夹（快捷键 Ctrl+↑ / Ctrl+↓）"
        )
        has_list = len(self._sibling_dirs) > 0
        self.b_folder_refresh.setEnabled(has_list)
        if prefill_only:
            self.b_folder_prev.setEnabled(has_list)
            self.b_folder_next.setEnabled(has_list)
        else:
            self.b_folder_prev.setEnabled(sel_idx > 0)
            self.b_folder_next.setEnabled(0 <= sel_idx < len(self._sibling_dirs) - 1)

    def _confirm_switch_folder(self, action: str = "切换文件夹") -> bool:
        """若当前文件夹还有已编辑未导出的图片，切换/退出前提醒并允许先一键批量导出。"""
        if not self.files:
            return True
        self._save_current_edit()
        pending = [p for p in self._edits if p not in self._exported]
        if not pending:
            return True
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setIcon(QMessageBox.Question)
        box.setText(f"当前文件夹还有 {len(pending)} 张已编辑但未导出的图片。")
        box.setInformativeText(f"{action}后会丢失这些未导出的修改，要先批量导出吗？")
        b_exp = box.addButton("先批量导出", QMessageBox.AcceptRole)
        b_go = box.addButton("直接继续" if action == "切换文件夹" else "直接退出", QMessageBox.DestructiveRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is b_go:
            return True
        if clicked is b_exp:
            self.open_batch_export()
            still = [p for p in self._edits if p not in self._exported]
            return len(still) == 0
        return False

    def switch_folder(self, folder: Path, warn_empty: bool = False) -> bool:
        if not folder or not folder.is_dir():
            self._status("文件夹不存在")
            return False
        if self._cur_dir == folder and self.files:
            return True
        if not self._confirm_switch_folder():
            if self._cur_dir:
                self._refresh_folders(self._cur_dir)
            return False
        files = _scan_folder_images(folder)
        if not files:
            if warn_empty:
                QMessageBox.information(self, APP_NAME, "这个文件夹里没有支持的图片。")
            else:
                self._status(f"「{folder.name}」里没有支持的图片")
            if self._cur_dir:
                self._refresh_folders(self._cur_dir)
            return False
        self._cur_dir = folder
        self._last_open_dir = str(folder)
        self._schedule_save()
        self.load_files(files)
        self._refresh_folders(folder)
        self._status(f"已切换文件夹：{folder.name}（{len(files)} 张）")
        return True

    def _on_folder_picked(self, idx: int):
        if not (0 <= idx < self.cb_folder.count()):
            return
        folder = self.cb_folder.itemData(idx)
        if isinstance(folder, Path):
            self.switch_folder(folder)

    def prev_folder(self):
        if not self._sibling_dirs:
            return
        cur = self.cb_folder.currentIndex()
        if self._cur_dir is None and cur >= 0:
            self.switch_folder(self._sibling_dirs[cur])
            return
        if cur > 0:
            self.switch_folder(self._sibling_dirs[cur - 1])
        else:
            self._status("已经是第一个同级文件夹")

    def next_folder(self):
        if not self._sibling_dirs:
            return
        cur = self.cb_folder.currentIndex()
        if self._cur_dir is None and cur >= 0:
            self.switch_folder(self._sibling_dirs[cur])
            return
        if 0 <= cur < len(self._sibling_dirs) - 1:
            self.switch_folder(self._sibling_dirs[cur + 1])
        else:
            self._status("已经是最后一个同级文件夹")

    def load_files(self, files: list[Path], start: int = 0):
        self.files = files
        self.index = -1
        self._edits.clear()
        self._exported.clear()
        self._thumbs.clear()
        self._thumb_timer.stop()
        self._thumb_gen += 1
        self._thumb_queue = list(enumerate(files))

        self.file_list.blockSignals(True)
        self.file_list.clear()
        for p in files:
            item = QListWidgetItem(self._placeholder_icon, p.name)
            item.setToolTip(str(p))
            item.setSizeHint(QSize(0, 62))
            self.file_list.addItem(item)
        self.file_list.blockSignals(False)
        self.lbl_files_head.setText(f"文件（{len(files)}）")
        self._set_controls_enabled(True)
        self.empty.hide()
        self._load_index(start)
        if self._thumb_queue:
            self._thumb_timer.start()

    def _pump_thumbs(self):
        """分批异步解码左侧缩略图，避免大文件夹卡死界面。"""
        gen = self._thumb_gen
        for _ in range(6):
            if not self._thumb_queue or gen != self._thumb_gen:
                break
            row, p = self._thumb_queue.pop(0)
            it = self.file_list.item(row)
            if it is not None:
                it.setIcon(QIcon(self._thumb(p)))
        if not self._thumb_queue:
            self._thumb_timer.stop()

    def _save_current_edit(self):
        """把当前画布上的打码与文字状态暂存起来，切换图片不会丢失。"""
        if not (0 <= self.index < len(self.files)):
            return
        if self._editing is not None:
            self._close_inline_editor()
        cur = self.files[self.index]
        saved = self.canvas.export_edit_state()
        if saved is not None:
            self._edits[cur] = saved
            if self.canvas._dirty:
                self._exported.discard(cur)
        else:
            self._edits.pop(cur, None)

    def _refresh_file_badges(self):
        self.file_list.blockSignals(True)
        for row, p in enumerate(self.files):
            it = self.file_list.item(row)
            if it is None:
                continue
            if p in self._exported:
                mark = "✓ "
            elif p in self._edits:
                mark = "● "
            else:
                mark = ""
            it.setText(mark + p.name)
        self.file_list.blockSignals(False)

    def _thumb(self, path: Path) -> QPixmap:
        if path in self._thumbs:
            return self._thumbs[path]
        pm = QPixmap(54, 54)
        pm.fill(QColor("#2b313a"))
        try:
            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid():
                size.scale(QSize(54, 54), Qt.KeepAspectRatio)
                reader.setScaledSize(size)
            img = reader.read()
            if not img.isNull():
                pm = QPixmap.fromImage(img)
        except Exception:
            pass
        self._thumbs[path] = pm
        return pm

    def _load_index(self, i: int):
        if not (0 <= i < len(self.files)):
            return
        if self.index >= 0 and self.index != i:
            self._save_current_edit()
        self.index = i
        path = self.files[i]
        try:
            img = _open_image_oriented(path)
        except Exception as e:
            QMessageBox.warning(self, APP_NAME, f"打不开这张图片：\n{path}\n\n{e}")
            return
        if self._editing is not None:
            self._close_inline_editor()
        self.canvas.set_image(img, path)
        if path in self._edits:
            self.canvas.restore_edit_state(self._edits[path])
            self.canvas._dirty = False

        self.file_list.blockSignals(True)
        self.file_list.setCurrentRow(i)
        self.file_list.blockSignals(False)
        self._refresh_file_badges()
        self.file_list.scrollToItem(self.file_list.item(i))

        w, h = img.size
        self.lbl_file.setText(f"{path.name}   ·   {w} × {h}")
        self.lbl_info.setText("")
        self.lbl_zoom.setText("")
        self._sync_zoom_label()

    def _on_row_changed(self, row: int):
        if row >= 0 and row != self.index:
            self._load_index(row)

    def prev_image(self):
        if self.index > 0:
            self._load_index(self.index - 1)

    def next_image(self):
        if self.index + 1 < len(self.files):
            self._load_index(self.index + 1)

    def _sync_zoom_label(self):
        self._on_zoom_changed(self.canvas.zoom_factor())

    def _on_zoom_changed(self, z: float):
        self.lbl_zoom.setText(f"缩放 {z * 100:.0f}%")

    # ---------------------------------------------------------------- 导出

    def _out_dir(self, src: Path) -> Path:
        if self.output_root:
            return self.output_root
        return src.parent / "打码"

    def choose_output(self):
        start_dir = str(self.output_root) if self.output_root and self.output_root.is_dir() else self._last_open_dir
        d = QFileDialog.getExistingDirectory(self, "选择输出目录", start_dir or "")
        if d:
            self.output_root = Path(d)
            self.lbl_out.setText(f"输出到：{self.output_root}")
            self.b_out_reset.setEnabled(True)
            self._schedule_save()

    def _reset_output(self):
        self.output_root = None
        self.lbl_out.setText("输出到：原图同级的「打码」文件夹")
        self.b_out_reset.setEnabled(False)
        self._schedule_save()
        self._status("已恢复默认输出目录（原图同级的「打码」文件夹）")

    def open_output(self):
        if self.index < 0:
            return
        self._flush_bg_exports()
        d = self._out_dir(self.files[self.index])
        d.mkdir(parents=True, exist_ok=True)
        os.startfile(str(d))

    @staticmethod
    def _clean_original_bytes(src: Path) -> tuple[bytes, str]:
        """清除原图中的 ComfyUI / EXIF / XMP 元数据；PNG 无 EXIF 时直接纯字节清洗（不走 PIL 解码）。"""
        suf = src.suffix.lower()
        if suf == ".png":
            try:
                raw = src.read_bytes()
                # 绝大多数 PNG 无 eXIf 块，直接字节剥离元数据只需 ~2ms
                if b"eXIf" not in raw or not _has_exif_orientation(src):
                    return clean_comfyui.clean_png(raw)[0], ".png"
            except Exception:
                pass
        elif suf in clean_comfyui.EXTS and not _has_exif_orientation(src):
            try:
                data, _removed = clean_comfyui.clean_file(src)
                return data, suf
            except Exception:
                pass
        img = _open_image_oriented(src)
        buf = io.BytesIO()
        if suf in (".jpg", ".jpeg"):
            img.convert("RGB").save(buf, format="JPEG", quality=95)
            return buf.getvalue(), suf
        has_alpha = _image_has_transparency(img)
        img.convert("RGBA" if has_alpha else "RGB").save(buf, format="PNG", compress_level=1)
        return buf.getvalue(), ".png"

    @staticmethod
    def _strip_metadata(data: bytes, ext: str) -> bytes:
        """最终兜底清洗：确保从本工具导出的每一张图片都彻底不含任何元数据。"""
        suf = ext.lower()
        if suf == ".png":
            return clean_comfyui.clean_png(data)[0]
        if suf in (".jpg", ".jpeg"):
            return clean_comfyui.clean_jpeg(data)[0]
        if suf == ".webp":
            return clean_comfyui.clean_webp(data)[0]
        return data

    @classmethod
    def _encode_and_write_job(
        cls,
        src: Path,
        out_dir: Path,
        mosaic_qimg: QImage | None,
        clean_qimg: QImage | None,
        has_alpha: bool,
    ) -> tuple[Path, Path]:
        """线程安全的后台编码与写盘任务（释放 GIL，可多核并行）。"""
        out_dir.mkdir(parents=True, exist_ok=True)
        mosaic_path = out_dir / f"{src.stem}_马赛克.png"

        if mosaic_qimg is None:
            # 未修改原图：直接无损去元数据写出两份
            clean_bytes, clean_ext = cls._clean_original_bytes(src)
            clean_bytes = cls._strip_metadata(clean_bytes, clean_ext)
            if clean_ext == ".png":
                mosaic_png = clean_bytes
            else:
                img = _open_image_oriented(src)
                ha = _image_has_transparency(img)
                buf = io.BytesIO()
                img.convert("RGBA" if ha else "RGB").save(buf, format="PNG", compress_level=1)
                mosaic_png = buf.getvalue()
            clean_path = out_dir / f"{src.stem}_无信息{clean_ext}"
            mosaic_path.write_bytes(mosaic_png)
            clean_path.write_bytes(clean_bytes)
            return mosaic_path, clean_path

        mosaic_png = _qimage_to_png_bytes(mosaic_qimg, has_alpha=has_alpha)
        if clean_qimg is not None:
            clean_bytes = _qimage_to_png_bytes(clean_qimg, has_alpha=has_alpha)
            clean_ext = ".png"
        else:
            clean_bytes, clean_ext = cls._clean_original_bytes(src)
            clean_bytes = cls._strip_metadata(clean_bytes, clean_ext)

        clean_path = out_dir / f"{src.stem}_无信息{clean_ext}"
        mosaic_path.write_bytes(mosaic_png)
        clean_path.write_bytes(clean_bytes)
        return mosaic_path, clean_path

    def _on_bg_export_done(self, mosaic_name: str, clean_name: str):
        self._bg_futures = [f for f in self._bg_futures if not f.done()]
        rem = len(self._bg_futures)
        tail = f"（后台还有 {rem} 张写入中）" if rem else ""
        self._status(f"已导出 {mosaic_name} 与 {clean_name}{tail}")

    def _flush_bg_exports(self):
        if not self._bg_futures:
            return
        for f in list(self._bg_futures):
            try:
                f.result()
            except Exception:
                pass
        self._bg_futures.clear()

    def export_current(self):
        if self.index < 0 or self.canvas.base_img is None:
            self._status("先打开一张图片")
            return
        self._save_current_edit()
        src = self.files[self.index]
        out_dir = self._out_dir(src)
        has_alpha = self.canvas.src_has_alpha
        mosaic_qimg = self.canvas.render_full(include_mosaic=True)
        if mosaic_qimg is None:
            return
        clean_qimg = self.canvas.render_full(include_mosaic=False) if self.canvas.has_visible_texts() else None

        # PNG 压缩与写盘丢给后台线程池，主界面 ~5ms 内立刻响应并切下一张
        def _worker():
            mp, cp = self._encode_and_write_job(src, out_dir, mosaic_qimg, clean_qimg, has_alpha)
            self._bg_export_done.emit(mp.name, cp.name)
            return mp, cp

        fut = self._export_pool.submit(_worker)

        def _check(f: Future):
            exc = f.exception()
            if exc is not None:
                self._bg_export_error.emit(f"{src.name}：{exc}")

        fut.add_done_callback(_check)
        self._bg_futures.append(fut)

        self.canvas._dirty = False
        self._exported.add(src)
        self._refresh_file_badges()
        self.lbl_count.setText(f"已导出 {len(self._exported)} / {len(self.files)} 张")
        self._status(f"正在后台保存 {src.name}…")

        if self.ck_auto.isChecked() and self.index + 1 < len(self.files):
            self._load_index(self.index + 1)

    def open_batch_export(self):
        if not self.files:
            self._status("先打开一组图片")
            return
        self._flush_bg_exports()
        self._save_current_edit()
        self._refresh_file_badges()
        dlg = BatchExportDialog(self)
        dlg.exec()

    def export_batch_paths(self, targets: list[Path], on_progress=None) -> tuple[int, list[str], Path | None]:
        """流水线 + 多核并行批量导出：主线程只做局部快速合成，PNG 压缩与写盘多核并发。"""
        self._flush_bg_exports()
        self._save_current_edit()
        off = Canvas()
        ok = 0
        errs: list[str] = []
        last_dir: Path | None = None
        futures: dict[Future, Path] = {}
        cur_path = self.files[self.index] if 0 <= self.index < len(self.files) else None

        # 1. 提交所有任务（未编辑图直接丢线程池；已编辑图局部重建合成后立刻丢线程池并发压缩写盘）
        for path in targets:
            out_dir = self._out_dir(path)
            try:
                is_cur = (cur_path == path and self.canvas.base_img is not None)
                saved = self._edits.get(path)
                if not is_cur and saved is None:
                    fut = self._export_pool.submit(
                        self._encode_and_write_job, path, out_dir, None, None, False
                    )
                    futures[fut] = path
                    continue

                if is_cur:
                    canvas = self.canvas
                else:
                    img = _open_image_oriented(path)
                    off.set_image(img, path, offscreen=True)
                    off.restore_edit_state(saved, offscreen=True)
                    canvas = off

                mosaic_qimg = canvas.render_full(include_mosaic=True)
                if mosaic_qimg is None:
                    raise RuntimeError("渲染带马赛克版失败")
                clean_qimg = canvas.render_full(include_mosaic=False) if canvas.has_visible_texts() else None
                fut = self._export_pool.submit(
                    self._encode_and_write_job, path, out_dir, mosaic_qimg, clean_qimg, canvas.src_has_alpha
                )
                futures[fut] = path
                QApplication.processEvents()
            except Exception as e:
                errs.append(f"{path.name}：{e}")

        # 2. 按完成顺序收集结果并更新进度
        done_cnt = len(errs)
        for fut in as_completed(futures):
            path = futures[fut]
            done_cnt += 1
            if on_progress:
                on_progress(done_cnt, path.name)
            try:
                mosaic_path, _clean_path = fut.result()
                last_dir = mosaic_path.parent
                self._exported.add(path)
                if cur_path == path:
                    self.canvas._dirty = False
                ok += 1
            except Exception as e:
                errs.append(f"{path.name}：{e}")

        off.deleteLater()
        self._refresh_file_badges()
        self.lbl_count.setText(f"已导出 {len(self._exported)} / {len(self.files)} 张")
        self._status(f"批量导出完成：成功 {ok} / {len(targets)} 张")
        return ok, errs, last_dir

    # ---------------------------------------------------------------- 拖放

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        files: list[Path] = []
        dropped_dir: Path | None = None
        for url in e.mimeData().urls():
            p = Path(url.toLocalFile())
            if p.is_dir():
                if dropped_dir is None:
                    dropped_dir = p
                files += _scan_folder_images(p)
            elif p.suffix.lower() in IMAGE_EXTS:
                files.append(p)
        if files:
            target_dir = dropped_dir or files[0].parent
            if not self._confirm_switch_folder():
                return
            self._cur_dir = target_dir
            self._last_open_dir = str(target_dir)
            self._schedule_save()
            self.load_files(files)
            self._refresh_folders(target_dir)
        else:
            self._status("没有找到支持的图片")

    # ---------------------------------------------------------------- 参数记忆

    def _schedule_save(self):
        if not self._loading_settings:
            self._save_timer.start()

    def _collect_settings(self) -> dict:
        return {
            "effect": self.canvas.effect,
            "brush": int(self.canvas.brush),
            "block": int(self.canvas.block),
            "blur_r": int(round(self.canvas.blur_r)),
            "feather": int(self.canvas.feather),
            "text_style": dict(self.canvas.text_style),
            "auto_next": bool(self.ck_auto.isChecked()),
            "output_root": str(self.output_root) if self.output_root else "",
            "last_open_dir": self._last_open_dir,
            "window_size": [self.width(), self.height()],
            "window_maximized": bool(self.isMaximized()),
        }

    def _save_settings(self):
        if self._loading_settings:
            return
        try:
            data = self._collect_settings()
            tmp = SETTINGS_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(SETTINGS_PATH)
        except OSError:
            pass

    def _load_settings(self):
        if not SETTINGS_PATH.is_file():
            return
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
        except (OSError, ValueError):
            return

        self._loading_settings = True
        try:
            # 打码参数
            fx = data.get("effect")
            if fx in ("pixel", "blur"):
                self.canvas.effect = fx
                self.b_pixel.setChecked(fx == "pixel")
                self.b_blur.setChecked(fx == "blur")

            for key, sl, sp, attr, cast in (
                ("brush", self.sl_brush, self.sp_brush, "brush", int),
                ("block", self.sl_block, self.sp_block, "block", int),
                ("blur_r", self.sl_blur, self.sp_blur, "blur_r", float),
                ("feather", self.sl_feather, self.sp_feather, "feather", int),
            ):
                if key in data:
                    try:
                        val = max(sl.minimum(), min(sl.maximum(), int(round(float(data[key])))))
                    except (TypeError, ValueError):
                        continue
                    for w in (sl, sp):
                        w.blockSignals(True)
                        w.setValue(val)
                        w.blockSignals(False)
                    setattr(self.canvas, attr, cast(val))
            self.lbl_brush.setText(f"笔刷 {self.canvas.brush}px")

            # 文字默认样式
            ts = data.get("text_style")
            if isinstance(ts, dict):
                allowed = set(self.canvas.text_style.keys())
                clean = {k: v for k, v in ts.items() if k in allowed}
                self.canvas.set_default_text_style(**clean)
                cur = self.canvas.text_style
                widgets = (self.cb_font, self.sp_size, self.sp_chars, self.ck_bold,
                           self.sp_stroke, self.cb_bubble, self.cb_tail, self.b_h, self.b_v)
                for w in widgets:
                    w.blockSignals(True)
                self.cb_font.setCurrentFont(QFont(str(cur.get("family", "SimHei"))))
                self.sp_size.setValue(max(8, min(400, int(round(float(cur.get("size", 40)))))))
                self.sp_chars.setValue(max(1, min(80, int(cur.get("chars", 10)))))
                self.ck_bold.setChecked(bool(cur.get("bold", True)))
                self.sp_stroke.setValue(max(0, min(20, int(round(float(cur.get("stroke_w", 3)))))))
                self.cb_bubble.setCurrentIndex(max(0, self.cb_bubble.findData(cur.get("bubble", "none"))))
                self.cb_tail.setCurrentIndex(max(0, self.cb_tail.findData(cur.get("tail", "bl"))))
                vert = bool(cur.get("vertical", False))
                self.b_v.setChecked(vert)
                self.b_h.setChecked(not vert)
                self.lbl_chars.setText("每列字数" if vert else "每行字数")
                for w in widgets:
                    w.blockSignals(False)

            # 导出与目录
            if "auto_next" in data:
                self.ck_auto.blockSignals(True)
                self.ck_auto.setChecked(bool(data["auto_next"]))
                self.ck_auto.blockSignals(False)
            out_s = data.get("output_root") or ""
            if isinstance(out_s, str) and out_s and Path(out_s).is_dir():
                self.output_root = Path(out_s)
                self.lbl_out.setText(f"输出到：{self.output_root}")
                self.b_out_reset.setEnabled(True)
            last_d = data.get("last_open_dir") or ""
            if isinstance(last_d, str) and last_d and Path(last_d).is_dir():
                self._last_open_dir = last_d
                QTimer.singleShot(0, lambda d=Path(last_d): self._refresh_folders(d, prefill_only=True))

            # 窗口大小
            ws = data.get("window_size")
            if isinstance(ws, list) and len(ws) == 2:
                try:
                    w, h = max(1080, int(ws[0])), max(700, int(ws[1]))
                    self.resize(w, h)
                except (TypeError, ValueError):
                    pass
            if data.get("window_maximized"):
                self.setWindowState(self.windowState() | Qt.WindowMaximized)
        finally:
            self._loading_settings = False

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_QuoteLeft and not e.isAutoRepeat() and not self._typing():
            self.canvas._begin_peek()
            e.accept()
            return
        super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_QuoteLeft and not e.isAutoRepeat():
            self.canvas._end_peek()
            e.accept()
            return
        super().keyReleaseEvent(e)

    def closeEvent(self, e):
        if not self._confirm_switch_folder(action="关闭程序"):
            e.ignore()
            return
        self._flush_bg_exports()
        self._export_pool.shutdown(wait=False)
        self._thumb_timer.stop()
        self._save_timer.stop()
        self._save_settings()
        super().closeEvent(e)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.empty.isVisible():
            self.empty.setGeometry(self.canvas.rect())
        self._sync_zoom_label()

    def showEvent(self, e):
        super().showEvent(e)
        self.empty.setGeometry(self.canvas.rect())
        if not self.files:
            self.empty.show()


def _build_qss() -> str:
    """生成清晰抗锯齿三角箭头小图标并注入 QSS（Qt6 QSS 不支持 CSS border 三角）。"""
    d = Path(tempfile.gettempdir()) / "mosaic_studio_ui"
    d.mkdir(parents=True, exist_ok=True)
    up_p, dn_p = d / "arrow_up.png", d / "arrow_down.png"
    for path, pts in (
        (up_p, [QPointF(2, 11), QPointF(8, 4), QPointF(14, 11)]),
        (dn_p, [QPointF(2, 5), QPointF(8, 12), QPointF(14, 5)]),
    ):
        img = QImage(16, 16, QImage.Format_ARGB32_Premultiplied)
        img.fill(Qt.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(QColor("#c3cad3")))
        p.drawPolygon(QPolygonF(pts))
        p.end()
        img.save(str(path), "PNG")
    return QSS.replace("__UP__", up_p.as_posix()).replace("__DOWN__", dn_p.as_posix())


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    app.setStyleSheet(_build_qss())
    for icon_p in (APP_DIR / "app_icon.ico", RES_DIR / "app_icon.ico"):
        if icon_p.is_file():
            app.setWindowIcon(QIcon(str(icon_p)))
            break
    win = MainWindow()
    win.show()

    # 支持直接把图片或文件夹拖到「打码工坊.exe」图标上打开
    args = [Path(a) for a in sys.argv[1:] if a and not a.startswith("-")]
    if args:
        files: list[Path] = []
        target_dir: Path | None = None
        for p in args:
            if p.is_dir():
                if target_dir is None:
                    target_dir = p
                files += _scan_folder_images(p)
            elif p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                files.append(p)
        if files:
            td = target_dir or files[0].parent
            win._cur_dir = td
            win._last_open_dir = str(td)
            win.load_files(files)
            win._refresh_folders(td)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
