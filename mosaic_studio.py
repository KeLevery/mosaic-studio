"""mosaic_studio.py — 打码工坊（PySide6）

给漫画/图片打码并嵌字，一次导出两份到独立子文件夹：
    马赛克/xxx.png          带马赛克版（不含 ComfyUI 信息）
    无信息/xxx.png          不带马赛克且清除 ComfyUI / EXIF 信息的纯净版

快捷键：
    1 / R / E / 2  笔刷 / 框选 / 橡皮擦 / 嵌字
    B / F / H      块状马赛克 / 高斯模糊 / 羽化黑幕
    V              调整黑幕，方向键微移，Shift + 方向键移动 10px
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
import shutil
import sys
import tempfile
import weakref
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event

from PIL import Image, ImageOps
from PySide6.QtCore import (
    QBuffer, QEvent, QIODevice, QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QCursor, QFont, QFontDatabase, QFontMetricsF, QIcon, QImage, QImageReader,
    QKeySequence, QLinearGradient, QPainter, QPainterPath, QPainterPathStroker, QPen, QPixmap,
    QPolygonF, QShortcut, QTextCursor, QTransform,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox, QDialog,
    QFileDialog,
    QFrame, QFontComboBox, QGraphicsItem, QGraphicsPathItem, QGraphicsPixmapItem,
    QGraphicsRectItem, QGraphicsScene, QGraphicsView,
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QSlider, QSpinBox, QSplitter, QStatusBar, QTabWidget, QMenu,
    QStyleOptionGraphicsItem, QToolBar, QToolButton, QVBoxLayout, QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clean_comfyui
import mosaic_core as core
import mosaic_comic as comic
import mosaic_lettering as lettering
import mosaic_manga as manga
from mosaic_manga_gallery import Gallery as MangaGallery, InkControls
from mosaic_word_picker import choose_word
from mosaic_words import BY_JA, WRITINGS
import mosaic_accents as hearts
import mosaic_ink as ink
import mosaic_glyphs as glyphs
import mosaic_drafts as drafts
import mosaic_ui as ui
from mosaic_engine import MosaicEngine, pil_to_premul, qimage_to_pil
from mosaic_mask import BlackMaskEditor, MaskFrame

PAD = 100000  # 场景四周的留白，让画布可以自由平移
TEXT_Z0 = 100   # 文字图层从这个 z 开始，默认在马赛克层（z=10）之上

APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))

APP_NAME = "打码工坊"
WINDOW_TITLE = f"{APP_NAME} · 日漫手写优化版"
LEFT_PANEL_W = 236     # 左侧文件栏固定宽度
RIGHT_PANEL_W = 316    # 右侧属性面板固定宽度
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
MOSAIC_SUBDIR = "马赛克"
CLEAN_SUBDIR = "无信息"
IGNORED_DIRS = {"打码", MOSAIC_SUBDIR, CLEAN_SUBDIR}
SETTINGS_PATH = APP_DIR / "mosaic_studio_settings.json"


def _nat_key(name: str):
    """自然排序键：让「第2话」排在「第10话」前面。"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _walk_images(folder: Path, stopped=None):
    """扫描和计数共用同一套目录过滤规则，后台计数无需构造和排序路径列表。"""
    stack = [str(folder)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if stopped is not None and stopped.is_set():
                        return
                    name = entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if name not in IGNORED_DIRS and not name.startswith("."):
                                stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            dot = name.rfind(".")
                            if dot != -1 and name[dot:].lower() in IMAGE_EXTS:
                                yield entry.path
                    except OSError:
                        continue
        except OSError:
            continue


def _scan_folder_images(folder: Path) -> list[Path]:
    out = [Path(name) for name in _walk_images(folder)]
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


def _folder_counts(active: Path, stopped: Event):
    parent = active.parent if _folder_has_direct_images(active) else active
    rows = []
    try:
        with os.scandir(parent) as entries:
            folders = [Path(e.path) for e in entries if not e.name.startswith(".")
                       and e.name not in IGNORED_DIRS and e.is_dir(follow_symlinks=False)]
    except OSError:
        folders = []
    if parent != active and active not in folders:
        folders.append(active)
    for folder in sorted(folders, key=lambda p: _nat_key(p.name)):
        if stopped.is_set():
            return parent, []
        total = sum(1 for _ in _walk_images(folder, stopped))
        if total or folder == active:
            rows.append((folder, total, folder.name))
    if parent == active:
        rows.insert(0, (active, sum(count for _, count, _ in rows), f"全部（{active.name}）"))
    return parent, rows


def _image_has_transparency(img: Image.Image) -> bool:
    """快速判断图片是否存在真正的半透明像素（无透明则按 3 通道 RGB 存 PNG，速度更快）。"""
    if img.mode not in ("RGBA", "LA", "PA"):
        return "transparency" in img.info
    try:
        return img.getchannel("A").getextrema()[0] < 255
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
    with Image.open(path) as img:
        return ImageOps.exif_transpose(img)


@dataclass(frozen=True)
class PreparedImage:
    """后台只生成只读底图。创建画布图元和恢复编辑仍在主线程进行。"""
    base: Image.Image
    raster: QImage
    has_alpha: bool

    @classmethod
    def prepare(cls, img):
        rgba = img if img.mode == "RGBA" else img.convert("RGBA")
        return cls(rgba, pil_to_premul(rgba), _image_has_transparency(img))


PRELOAD_BYTES = 96 * 1024 * 1024


def _preload_image(path: Path):
    """仅预读一页。RGBA 原图和 Qt 底图共占每像素 8 字节，超大图按需打开。"""
    before = drafts.stamp(path)
    with Image.open(path) as img:
        if img.width * img.height * 8 > PRELOAD_BYTES:
            return None
        oriented = ImageOps.exif_transpose(img)
    ready = PreparedImage.prepare(oriented)
    if before == drafts.stamp(path):
        return before, ready
    return None


def _read_thumbnail(path: Path) -> QImage:
    """工作线程只做解码，QPixmap 与文件列表留给界面线程。"""
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid():
        size.scale(QSize(54, 54), Qt.KeepAspectRatio)
        reader.setScaledSize(size)
    return reader.read()


def _export_names(files: list[Path], output_root: Path | None) -> dict[Path, str]:
    """按整组文件确定名称，单张与分批导出时保持一致，避开原本带序号的文件。"""
    reserved = {(output_root or p.parent, p.stem.casefold()) for p in files}
    used = set()
    counters = {}
    names = {}
    for p in files:
        folder = output_root or p.parent
        stem = p.stem
        key = (folder, stem.casefold())
        if key in used:
            n = counters.get(key, 2)
            while (folder, f"{stem} ({n})".casefold()) in reserved:
                n += 1
            counters[key] = n + 1
            stem = f"{stem} ({n})"
        used.add(key)
        names[p] = stem
    return names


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
TEXT_SCALE_MIN = 0.1   # 拉宽/拉长最小比例（10%）
TEXT_SCALE_MAX = 10.0  # 拉宽/拉长最大比例（1000%）
FONT_CHOICES = [
    ("黑体（漫画常用）", "SimHei"),
    ("微软雅黑", "Microsoft YaHei"),
    ("雅黑 UI", "Microsoft YaHei UI"),
    ("宋体", "SimSun"),
    ("楷体", "KaiTi"),
    ("等线", "DengXian"),
]

# 内置开源手写 / 卡通中文字体（放在程序目录 fonts/ 下，SIL OFL 1.1 许可，许可文本见 fonts/OFL-*.txt）
# (快捷按钮简称, 字体家族名, 字体文件名)
BUNDLED_FONT_SPECS = [
    ("手写", "Xiaolai", "Xiaolai-Regular.ttf"),             # 小赖字体：日系漫画手写圆体
    ("悠哉", "Yozai", "Yozai-Regular.ttf"),                 # 悠哉字体：细笔手写
    ("快乐", "ZCOOL KuaiLe", "ZCOOLKuaiLe-Regular.ttf"),    # 站酷快乐体：粗圆卡通
]
BUNDLED_FONTS: list[tuple[str, str]] = []   # 实际加载成功的 [(简称, 家族名), ...]
_bundled_fonts_loaded = False


def load_bundled_fonts(force: bool = False) -> list[tuple[str, str]]:
    """把 fonts/ 目录里的内置字体注册进 Qt（需在 QApplication 创建之后调用，幂等）。
    除内置三款外，用户自己丢进 fonts/ 目录的 ttf/otf/ttc 也会一并注册，可直接在字体下拉里选。"""
    global BUNDLED_FONTS, _bundled_fonts_loaded
    if _bundled_fonts_loaded and not force:
        return BUNDLED_FONTS
    _bundled_fonts_loaded = True
    seen_paths: set[str] = set()
    available: set[str] = set()
    for d in (APP_DIR / "fonts", RES_DIR / "fonts"):
        try:
            files = sorted(d.iterdir()) if d.is_dir() else []
        except OSError:
            files = []
        for p in files:
            if p.suffix.lower() not in (".ttf", ".otf", ".ttc"):
                continue
            key = str(p.resolve()).lower()
            if key in seen_paths:
                continue
            seen_paths.add(key)
            try:
                fid = QFontDatabase.addApplicationFont(str(p))
            except Exception:
                fid = -1
            if fid >= 0:
                available.update(QFontDatabase.applicationFontFamilies(fid))
    BUNDLED_FONTS = [(short, fam) for short, fam, _fn in BUNDLED_FONT_SPECS if fam in available]
    return BUNDLED_FONTS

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
QLabel#paintHint { color: #aeb9c8; font-size: 12px; }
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
QCheckBox::indicator:checked { background: #2f6feb; border-color: #2f6feb; image: url("__CHECK__"); }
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

    def __init__(self, img: QImage, name: str = "", owner=None):
        super().__init__()
        self.img = img
        self.name = name
        # 图层拥有图元。反向关联使用弱引用，切图或撤销时立即释放旧图层和整幅位图。
        self._owner = weakref.ref(owner) if owner is not None else None
        self.preview_hidden = False
        self._rect = QRectF(0, 0, img.width(), img.height())
        # 没有这个标志 exposedRect 永远是整张图，每次局部刷新都会重画全图
        self.setFlag(QGraphicsItem.ItemUsesExtendedStyleOption, True)
        self.setAcceptedMouseButtons(Qt.NoButton)

    @property
    def owner(self):
        return self._owner() if self._owner is not None else None

    def boundingRect(self):
        return self._rect

    def paint(self, painter, option, widget=None):
        if self.preview_hidden:
            return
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
        self.item = RasterItem(self.engine.layer, name, self)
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
    ("柔影圆泡", "mist"),
    ("白底弧尾", "speech"),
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

# —— 彩色字 / 彩色爱心
FILL_MODES = [("纯色", "solid"), ("双色渐变", "grad"), ("彩虹渐变", "rainbow"), ("逐字多色", "multi")]
GRAD_COLORS = ["#FF7BC8", "#FFD400", "#4DA3FF", "#3DDC84", "#FF4D4D", "#B06BFF"]
MULTI_COLORS = ["#FF4D4D", "#FF9F0A", "#FFD400", "#3DDC84", "#28D7FF", "#4DA3FF", "#B06BFF", "#FF7BC8"]
RAINBOW_COLORS = ["#FF3B30", "#FF9500", "#FFD400", "#3DDC84", "#28D7FF", "#4DA3FF", "#B06BFF"]

HEART_STYLES = [("彩色立体", "emoji"), ("单色实心", "flat"), ("空心描边", "outline"),
                ("跟随字色", "follow"), ("手绘 ♥ ♡", "sketch")]
HEART_COLORS = ["#FF2D55", "#FF6B9D", "#FF8A00", "#FFD400", "#B06BFF", "#4DA3FF", "#3DDC84"]
# 这些符号不交给字体画（字体/emoji 只能出单色），统一改画矢量彩色爱心
HEART_CHARS = glyphs.HEART_CHARS


def heart_path(cx: float, cy: float, size: float) -> QPainterPath:
    """标准矢量心形：中心 (cx, cy)，宽高约 size（不依赖任何字体/emoji 字形）。"""
    t = max(1.0, float(size)) * 0.5
    p = QPainterPath()
    p.moveTo(cx, cy + 0.92 * t)
    p.cubicTo(cx - 0.28 * t, cy + 0.66 * t, cx - 0.98 * t, cy + 0.16 * t, cx - 0.98 * t, cy - 0.30 * t)
    p.cubicTo(cx - 0.98 * t, cy - 0.76 * t, cx - 0.60 * t, cy - 1.00 * t, cx - 0.31 * t, cy - 0.86 * t)
    p.cubicTo(cx - 0.14 * t, cy - 0.78 * t, cx - 0.04 * t, cy - 0.62 * t, cx, cy - 0.42 * t)
    p.cubicTo(cx + 0.04 * t, cy - 0.62 * t, cx + 0.14 * t, cy - 0.78 * t, cx + 0.31 * t, cy - 0.86 * t)
    p.cubicTo(cx + 0.60 * t, cy - 1.00 * t, cx + 0.98 * t, cy - 0.76 * t, cx + 0.98 * t, cy - 0.30 * t)
    p.cubicTo(cx + 0.98 * t, cy + 0.16 * t, cx + 0.28 * t, cy + 0.66 * t, cx, cy + 0.92 * t)
    p.closeSubpath()
    return p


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
                 tail="bl", fill_mode="solid", color2="#FF7BC8",
                 heart_end=False, heart_color="#FF2D55", heart_style="emoji",
                 heart_size=100, scale_x=1.0, scale_y=1.0,
                 fit_box=False, box_w=0.0, box_h=0.0, hand=False, accents=False,
                 tilt=13, spacing=100, brush_ink=False, accent_edits=hearts.DEFAULT,
                 manga_style="", manga_amount=100, manga_marks=True, manga_palette="original",
                 ink_kind="auto", ink_flow="auto", ink_seed=0, glyph_edits=()):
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
        self.fill_mode = fill_mode          # 文字填充：solid / grad / rainbow / multi
        self.color2 = color2                # 双色渐变的第二色
        self.heart_end = heart_end          # 文字末尾自动带一个彩色爱心
        self.heart_color = heart_color
        self.heart_style = heart_style      # emoji / flat / outline / follow
        self.heart_size = heart_size        # 爱心相对字号百分比（100 = 与字号同大）
        self.hand = bool(hand)
        self.accents = bool(accents)
        self.brush_ink = bool(brush_ink)
        self.ink_kind = ink_kind
        self.ink_flow = ink_flow
        self.ink_seed = ink_seed
        self.glyph_edits = glyphs.decode(glyph_edits, text)
        self.manga_style = manga_style
        self.manga_amount = manga_amount
        self.manga_marks = manga_marks
        self.manga_palette = manga_palette
        self._manga_marks = []
        self.accent_edits = hearts.decode(accent_edits)
        self.accent_index = None
        self._accent_paths = []
        self.tilt = tilt
        self.spacing = spacing
        # 拉宽 / 拉长：横向、纵向独立缩放倍率（1.0 = 原比例，不等比）
        try:
            self.scale_x = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, float(scale_x)))
        except (TypeError, ValueError):
            self.scale_x = 1.0
        try:
            self.scale_y = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, float(scale_y)))
        except (TypeError, ValueError):
            self.scale_y = 1.0
        # 拖框重排（自动换行）：勾选后方框是可拉伸的排版区域，拖手柄只重排换行/换列，
        # 字号始终等于 size（不自动缩放、不变形）；box_w/box_h 为方框场景尺寸
        self.fit_box = bool(fit_box)
        try:
            self.box_w = max(0.0, float(box_w or 0.0))
        except (TypeError, ValueError):
            self.box_w = 0.0
        try:
            self.box_h = max(0.0, float(box_h or 0.0))
        except (TypeError, ValueError):
            self.box_h = 0.0
        self._box_placeholder = False      # 空文字时方框只是占位，第一段文字进来后自动换成自然大小
        self._fit_per = 0                  # 「拖框重排」当前自动选出的每行/每列字数（关闭时写回 chars，画面不跳）
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self.setZValue(TEXT_Z0)
        # 拖动时直接贴缓存位图，不必每帧重新描边、填充路径
        self.setCacheMode(QGraphicsItem.DeviceCoordinateCache)
        self._text_path = QPainterPath()
        self._char_paths: list[QPainterPath] = []          # 每个字符独立路径（逐字多色用）
        self._heart_paths: list[tuple[QPainterPath, str]] = []  # (心形路径, 原符号)
        self._bubble = QPainterPath()
        self._rect = QRectF()
        self._init_geom = False

        # 拖拽控制柄（缩放 / 旋转）
        self._handle = None
        self._center0 = QPointF()
        self._d0 = 1.0
        self._size0 = 1.0
        self._sx0 = 1.0
        self._sy0 = 1.0
        self._ax0 = 0.0
        self._ay0 = 0.0
        self._box_w0 = 0.0
        self._box_h0 = 0.0
        self._anchor_scene = QPointF()
        self._rect0 = QRectF()
        self._body0 = QRectF()
        self._dx0 = 0.0
        self._dy0 = 0.0
        self._sw0 = 0.0
        self._bp0 = 0.0
        self._bw0 = 0.0
        self._rot0 = 0.0
        self._rot_a0 = 0.0
        self.on_change = None      # 松手后回调，交给画布刷新右侧面板
        self._recalc()

    # ------------------------------------------------------------ 布局

    def _layout_tokens(self) -> list[tuple[str, str]]:
        """把文字拆成排版单元 ('char'|'heart'|'nl', 字符)。
        爱心符号 ♥♡❤💕… 不交给字体绘制（只能出单色），改画矢量彩色爱心；
        勾了「末尾❤」时末尾自动补一个爱心（文字已以爱心结尾则不重复）。"""
        tokens: list[tuple[str, str]] = []
        for ch in self.text:
            if ch in ("\ufe0f", "\ufe0e"):
                continue
            if ch == "\n":
                tokens.append(("nl", ch))
            elif ch in HEART_CHARS:
                tokens.append(("heart", ch))
            else:
                tokens.append(("char", ch))
        if self.heart_end:
            last = None
            for tok in reversed(tokens):
                if tok[0] == "nl" or (tok[0] == "char" and not tok[1].strip()):
                    continue
                last = tok
                break
            if last is None or last[0] != "heart":
                tokens.append(("heart", "❤"))
        return tokens

    @staticmethod
    def _split_columns_tokens(tokens, per: int) -> list[list[tuple[str, str]]]:
        cols, buf = [], []
        for tok in tokens:
            if tok[0] == "nl":
                cols.append(buf)
                buf = []
                continue
            buf.append(tok)
            if len(buf) >= per:
                cols.append(buf)
                buf = []
        if buf:
            cols.append(buf)
        return cols or [[]]

    def _recalc(self):
        self.prepareGeometryChange()
        font = QFont(self.family)
        # 画作按原图像素排版。固定为 Windows 100% 下的度量方式，防止换到
        # 高 DPI 显示器后 Qt 自动改变字宽、行高和气泡里的文字位置。
        font.setHintingPreference(QFont.PreferFullHinting)
        font.setPixelSize(max(6, int(self.size)))
        font.setBold(self.bold)
        fm = QFontMetricsF(font)
        char_w = fm.horizontalAdvance("国") or float(self.size)
        tokens = self._layout_tokens()
        try:
            ratio = max(0.3, min(2.5, float(self.heart_size) / 100.0))
        except (TypeError, ValueError):
            ratio = 1.0
        heart_d = float(self.size) * ratio          # 爱心外接框边长
        pen_style = self.hand and self.brush_ink
        styled = self.manga_style in manga.LOOKS
        count = sum(1 for k, ch in tokens if k == "char" and ch.strip()) if styled else 0
        col_step = char_w * 1.20
        row_step = (self.size * .97 if self.hand else fm.height() * 1.04) * self.spacing / 100
        line_h = (self.size * 1.39 if self.bubble in comic.DIALOGS else fm.lineSpacing()) * self.spacing / 100
        head_punct = "，。、；：？！）】》」』’”"
        if styled:
            head_punct += manga.SMALL_KANA + "ー…"

        def advance(ch):
            return fm.horizontalAdvance(ch) * (.82 if styled and ch in manga.SMALL_KANA else 1.)

        def build_layout(per: int):
            """按「每行/每列最多 per 个字」（自然字号）排一次版。
            返回 (path, char_paths, heart_paths, heart_b, nb)。"""
            path = QPainterPath()
            char_paths: list[QPainterPath] = []
            heart_paths: list[tuple[QPainterPath, str]] = []
            heart_b = QRectF()
            centered = self.bubble in comic.DIALOGS and not self.vertical
            char_rows, heart_rows = [], []

            def make_heart(cx, cy):
                return (comic.sketch_heart(cx, cy, heart_d, heart_d)
                        if self.heart_style == "sketch" else heart_path(cx, cy, heart_d))

            def add_heart(cx: float, cy: float, ch: str):
                nonlocal heart_b
                hp = make_heart(cx, cy)
                heart_paths.append((hp, ch))
                r = hp.boundingRect()
                heart_b = r if heart_b.isNull() else heart_b.united(r)

            per = max(1, int(per))
            if ink.enabled(self):
                for row, kind, ch, cp in ink.compose(self, tokens, per, font, fm, char_w, heart_d, make_heart):
                    if kind == "heart":
                        heart_rows.append(row)
                        heart_paths.append((cp, ch))
                        heart_b = heart_b.united(cp.boundingRect())
                    else:
                        char_rows.append(row)
                        path.addPath(cp)
                        char_paths.append(cp)
            elif self.vertical:
                # 竖排：每列最多 per 个字（爱心也占一格），列从右往左
                cols = self._split_columns_tokens(tokens, per)
                for ci, col in enumerate(cols):
                    x = -ci * col_step
                    compact = 0.
                    for ri, (kind, ch) in enumerate(col):
                        top = ri * row_step - compact
                        if styled and ch in manga.SMALL_KANA:
                            compact += .18 * row_step
                        if kind == "heart":
                            add_heart(x + char_w * 0.5, top + fm.height() * 0.5, ch)
                            continue
                        if ch.strip() == "":
                            continue
                        if pen_style:
                            center = QPointF(x + char_w * .5, top + self.size * .5)
                            cp = lettering.glyph(font, ch, self.size, len(char_paths), self.tilt, True, center, styled)
                        else:
                            cp = QPainterPath()
                            cp.addText(x, fm.ascent() + top, font, ch)
                            if self.hand:
                                center = cp.boundingRect().center()
                                cp.translate(x + char_w * .5 - center.x(), top + self.size * .5 - center.y())
                                cp = comic.hand_glyph(cp, self.size, ri, self.tilt)
                        if styled:
                            cp = manga.shape(cp, ch, len(char_paths), count, self)
                        path.addPath(cp)
                        char_paths.append(cp)
            else:
                max_w = max(char_w, char_w * per)
                x, li, has_any = 0.0, 0, False
                for kind, ch in tokens:
                    if kind == "nl":
                        li += 1
                        x, has_any = 0.0, False
                        continue
                    if kind == "heart":
                        adv = heart_d * 1.04
                        if has_any and x + adv > max_w + char_w * 0.25:
                            li += 1
                            x, has_any = 0.0, False
                        add_heart(x + adv * 0.5, li * line_h + fm.height() * 0.52, ch)
                        heart_rows.append(li)
                        x += adv
                        has_any = True
                        continue
                    adv = advance(ch)
                    if ch.strip() and has_any and x + adv > max_w and ch not in head_punct:
                        li += 1
                        x, has_any = 0.0, False
                    if ch.strip():
                        if pen_style:
                            base = QPointF(x, fm.ascent() + li * line_h)
                            cp = lettering.glyph(font, ch, self.size, len(char_paths), self.tilt, False, base, styled)
                        else:
                            cp = QPainterPath()
                            cp.addText(x, fm.ascent() + li * line_h, font, ch)
                            if self.hand:
                                cp = comic.hand_glyph(cp, self.size, len(char_paths), self.tilt)
                        if styled:
                            cp = manga.shape(cp, ch, len(char_paths), count, self)
                        char_rows.append(li)
                        path.addPath(cp)
                        char_paths.append(cp)
                        has_any = True
                    x += adv
            if centered:
                # 按实际墨迹宽度逐行居中，显式换行与自动折行使用同一套布局。
                rows = {}
                for row, cp in zip(char_rows + heart_rows, char_paths + [hp for hp, _ in heart_paths]):
                    rows[row] = rows.get(row, QRectF()).united(cp.boundingRect())
                path = QPainterPath()
                for row, cp in zip(char_rows, char_paths):
                    cp.translate(-rows[row].center().x(), 0)
                    path.addPath(cp)
                heart_b = QRectF()
                for row, (hp, _) in zip(heart_rows, heart_paths):
                    hp.translate(-rows[row].center().x(), 0)
                    heart_b = heart_b.united(hp.boundingRect())
            if pen_style:
                path.setFillRule(Qt.WindingFill)
            nb = path.boundingRect()
            if self.accents and not nb.isEmpty():
                dot = None
                if pen_style and self.vertical and char_paths:
                    last = self.text.rstrip()[-1:]
                    dot = lettering.dot_center(last, char_paths[-1])
                clearance = manga.heart_clearance(self) if styled else 0.
                for hp in comic.accents(nb, heart_d, path if pen_style else None, dot, self.vertical, clearance):
                    heart_paths.append((hp, "accent"))
                    heart_b = heart_b.united(hp.boundingRect())
            if not heart_b.isNull():
                nb = heart_b if (nb.width() <= 0 or nb.height() <= 0) else nb.united(heart_b)
            if nb.width() <= 0 or nb.height() <= 0:
                nb = QRectF(0, 0, max(char_w, 8), fm.height())
            return path, char_paths, heart_paths, heart_b, nb

        def make_bubble(base: QRectF) -> QPainterPath:
            if self.bubble == "none":
                return QPainterPath()
            if self.bubble in comic.DIALOGS:
                return comic.dialog_shape(base, self.size, self.bubble, self.tail)
            factor = 1.0
            if self.bubble == "boom":
                factor = 1.55
            elif self.bubble == "cloud":
                factor = 1.34
            pad = max(self.size * 0.45, float(self.bubble_pad)) * factor
            return bubble_path(base.adjusted(-pad, -pad, pad, pad), self.bubble, self.tail)

        # 描边/气泡描边的视觉外延（笔画向外延伸的部分）
        sw = max(float(self.stroke_w), 0.0) + max(float(self.bubble_w), 0.0)
        sx = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, float(self.scale_x)))
        sy = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, float(self.scale_y)))
        bubble = QPainterPath()

        if self.fit_box:
            # —— 拖框重排（自动换行）：方框就是「排版区域」，字号永远保持面板设定的 self.size，
            #    绝不自动放大/缩小或拉伸字形。框的宽/高只决定每行/每列最多几个字：
            #    横排看框宽、竖排看框高。框拉宽（横排）/拉高（竖排）时，原本折到下一行/列的字
            #    自动流回上一行/列；文字在框内居中，方框恒以本地原点 (0,0) 为中心，位置不漂。
            tok_advs = []
            for kind, ch in tokens:
                if kind == "nl":
                    tok_advs.append((kind, ch, 0.0))
                elif kind == "heart":
                    tok_advs.append((kind, ch, heart_d * 1.04))
                else:
                    tok_advs.append((kind, ch, advance(ch)))

            def sim_extent(per_: int) -> tuple[float, float]:
                """粗估每行/每列最多 per_ 个字时的自然排版宽高（纯计算，用来快速估 per）。
                末尾多余的换行不算行/列（与真实排版以字形包围盒为准一致），中间空行/空列仍占位。"""
                per_ = max(1, int(per_))
                if self.vertical:
                    ncols, cur, maxrows, last = 0, 0, 0, -1
                    for kind, _ch, _adv in tok_advs:
                        if kind == "nl":
                            if cur:
                                maxrows = max(maxrows, cur)
                                last = max(last, ncols)
                            ncols += 1
                            cur = 0
                            continue
                        cur += 1
                        if cur >= per_:
                            last = max(last, ncols)
                            maxrows = max(maxrows, cur)
                            ncols += 1
                            cur = 0
                    if cur:
                        last = max(last, ncols)
                        maxrows = max(maxrows, cur)
                    cols_n, rows_n = max(1, last + 1), max(1, maxrows)
                    return (cols_n - 1) * col_step + char_w, rows_n * row_step
                max_w = max(char_w, char_w * per_)
                x, li, has_any, max_x, last_li = 0.0, 0, False, 0.0, -1
                for kind, ch, adv in tok_advs:
                    if kind == "nl":
                        li += 1
                        x, has_any = 0.0, False
                        continue
                    last_li = li
                    if kind == "heart":
                        if has_any and x + adv > max_w + char_w * 0.25:
                            li += 1
                            x, has_any = 0.0, False
                            last_li = li
                        x += adv
                        has_any = True
                    else:
                        if ch.strip() and has_any and x + adv > max_w and ch not in head_punct:
                            li += 1
                            x, has_any = 0.0, False
                            last_li = li
                        x += adv
                        if ch.strip():
                            has_any = True
                    if x > max_x:
                        max_x = x
                return max(max_x, char_w * 0.5), max(0, last_li) * line_h + fm.height()

            def layout_geom(per_: int):
                """按每行/每列最多 per_ 个字真实排版（用面板字号，不缩放），返回
                (path, char_paths, heart_paths, heart_b, nb, bubble, bub_b, body, vis)。"""
                p_, cps_, hps_, hb_, bn_ = build_layout(per_)
                bub_ = make_bubble(bn_)
                bub_b_ = bub_.boundingRect() if not bub_.isEmpty() else QRectF()
                body_ = bn_.united(bub_b_) if not bub_b_.isNull() else bn_
                sw_ = max(float(self.stroke_w), 0.0)
                bw_ = max(float(self.bubble_w), 0.0) if not bub_.isEmpty() else 0.0
                vis_ = bn_.adjusted(-sw_, -sw_, sw_, sw_)      # 含描边外延的视觉范围
                if not bub_b_.isNull():
                    vis_ = vis_.united(bub_b_.adjusted(-bw_, -bw_, bw_, bw_))
                return p_, cps_, hps_, hb_, bn_, bub_, bub_b_, body_, vis_

            def choose_per(bw: float, bh: float):
                """字号固定不变，按框的排版方向挑「能装进框里」的最大每行/每列字数：
                横排看框宽（一行能排几个字）、竖排看框高（一列能排几个字）。
                框拉宽 / 拉高后 per 变大 → 原本折到下一行/列的字自动流回上一行/列。"""
                n_vis = sum(1 for k, _c, _a in tok_advs if k != "nl")
                if n_vis <= 0:
                    return None, layout_geom(max(1, int(self.chars)))
                if self.bubble in comic.DIALOGS and not self.vertical:
                    per_ = comic.dialog_line_capacity(bw, self.size, char_w, self.bubble)
                    return per_, layout_geom(per_)
                stroke_px = max(float(self.stroke_w), 0.0)
                if self.bubble == "none":
                    pad_nat, outer = 0.0, 2.0 * stroke_px
                else:
                    factor = 1.55 if self.bubble == "boom" else 1.34 if self.bubble == "cloud" else 1.0
                    pad_nat = max(self.size * 0.45, float(self.bubble_pad)) * factor
                    outer = 2.0 * max(stroke_px, float(self.bubble_w))
                # 方框尺寸本身已按「视觉外框（含描边/气泡外延）」定义，直接拿视觉宽高与框比较
                size_limit = max(1.0, bh if self.vertical else bw)

                def sim_fit(p_: int) -> bool:
                    W_, H_ = sim_extent(p_)
                    return (H_ if self.vertical else W_) + 2.0 * pad_nat + outer <= size_limit + 0.01

                def real_fit(p_: int):
                    g_ = layout_geom(p_)
                    vis_ = g_[8]
                    if (vis_.height() if self.vertical else vis_.width()) <= size_limit + 0.01:
                        return g_
                    return None

                # 1) 粗估：二分找满足条件的最大 per（纯计算，不建 QPainterPath，很快）
                est_p = 1
                if sim_fit(1):
                    lo, hi = 1, n_vis
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        if sim_fit(mid):
                            est_p = mid
                            lo = mid + 1
                        else:
                            hi = mid - 1

                # 2) 用真实排版核对（粗估只是起点，最多上下探 4 步，偏差过大时真实二分兜底）
                def real_search(start: int):
                    g0 = real_fit(start)
                    if g0 is not None:
                        bp_, bg_ = start, g0
                        p_, up_ = start + 1, 0
                        while p_ <= n_vis and up_ < 4:
                            g2 = real_fit(p_)
                            if g2 is None:
                                return bp_, bg_
                            bp_, bg_ = p_, g2
                            p_ += 1
                            up_ += 1
                        if p_ > n_vis:
                            return bp_, bg_
                        lo_, hi_ = p_, n_vis
                        while lo_ <= hi_:
                            mid = (lo_ + hi_) // 2
                            g2 = real_fit(mid)
                            if g2 is not None:
                                bp_, bg_ = mid, g2
                                lo_ = mid + 1
                            else:
                                hi_ = mid - 1
                        return bp_, bg_
                    p_, dn_ = start - 1, 0
                    while p_ >= 1 and dn_ < 4:
                        g2 = real_fit(p_)
                        if g2 is not None:
                            return p_, g2
                        p_ -= 1
                        dn_ += 1
                    if p_ < 1:
                        return 1, layout_geom(1)
                    bp_, bg_ = 1, layout_geom(1)
                    lo_, hi_ = 1, p_
                    while lo_ <= hi_:
                        mid = (lo_ + hi_) // 2
                        g2 = real_fit(mid)
                        if g2 is not None:
                            bp_, bg_ = mid, g2
                            lo_ = mid + 1
                        else:
                            hi_ = mid - 1
                    return bp_, bg_

                return real_search(max(1, est_p))

            has_content = bool(str(self.text).strip()) or bool(self.heart_end)
            fresh = (self.box_w <= 0.01 or self.box_h <= 0.01) or (self._box_placeholder and has_content)
            if fresh:
                # 刚勾选 / 空文字首次输入 / 还原：按当前每行字数自然排版定框（字号不变，不重排）
                per = max(1, int(self.chars))
                geo = layout_geom(per)
            else:
                per, geo = choose_per(float(self.box_w), float(self.box_h))
                if per is None or geo is None:
                    per = max(1, int(self.chars))
                    geo = layout_geom(per)
            self._fit_per = max(1, int(per))
            path, char_paths, heart_paths, heart_b, b_nat, bubble, bub_b, body_nat, vr = geo
            if fresh:
                self.box_w = max(6.0, min(20000.0, vr.width()))
                self.box_h = max(6.0, min(20000.0, vr.height()))
                self._box_placeholder = not has_content
            box_w, box_h = float(self.box_w), float(self.box_h)
            # 只做平移：把视觉外框中心对齐到本地原点（方框中心）；绝不做缩放，字号 = 面板字号
            dx, dy = -vr.center().x(), -vr.center().y()
            tr = QTransform()
            tr.translate(dx, dy)
            path = tr.map(path)
            char_paths = [tr.map(cp) for cp in char_paths]
            heart_paths = [(tr.map(hp), ch) for hp, ch in heart_paths]
            bubble = tr.map(bubble)
            if not heart_b.isNull():
                heart_b = tr.mapRect(heart_b)
            b = tr.mapRect(b_nat)
            self.scale_x, self.scale_y = 1.0, 1.0     # 方框模式不缩放字形：字号 = 面板字号
            bb = bubble.boundingRect() if not bubble.isEmpty() else b
            body = bb.united(b)
            rect = QRectF(-box_w * 0.5, -box_h * 0.5, box_w, box_h)
        else:
            # —— 拉宽 / 拉长：围绕内容中心对字形、爱心做横向/纵向独立缩放
            #    描边宽度不跟着变粗变细，保持整圈粗细均匀；外框 _rect 自动按拉伸后的路径计算
            path, char_paths, heart_paths, heart_b, _nb = build_layout(max(1, int(self.chars)))

            def natural_bounds() -> QRectF:
                nb = path.boundingRect()
                if not heart_b.isNull():
                    nb = heart_b if (nb.width() <= 0 or nb.height() <= 0) else nb.united(heart_b)
                if nb.width() <= 0 or nb.height() <= 0:
                    nb = QRectF(0, 0, max(char_w, 8), fm.height())
                return nb

            if abs(sx - 1.0) > 1e-4 or abs(sy - 1.0) > 1e-4:
                base_b = natural_bounds()
                if base_b.width() > 0 and base_b.height() > 0:
                    c0 = base_b.center()
                    tr = QTransform()
                    tr.translate(c0.x(), c0.y())
                    tr.scale(sx, sy)
                    tr.translate(-c0.x(), -c0.y())
                    path = tr.map(path)
                    char_paths = [tr.map(cp) for cp in char_paths]
                    heart_paths = [(tr.map(hp), ch) for hp, ch in heart_paths]
                    if not heart_b.isNull():
                        heart_b = tr.mapRect(heart_b)
            b = natural_bounds()
            bubble = make_bubble(b)
            bb = bubble.boundingRect() if not bubble.isEmpty() else b
            body = bb.united(b)
            outer = sw + 3.0
            rect = body.adjusted(-outer, -outer, outer, outer)

        # 逐字微调发生在整体排版之后。只改一个字时复用排版结果，其他字和爱心不会重排。
        self._base_layout = path, char_paths, body, rect
        self._update_letters()
        # 固定文字的排版框和旋转中心。单独拖动爱心不参与重新断行和居中。
        self._inline_hearts = [(p, ch) for p, ch in heart_paths if ch != "accent"]
        self._accent_bases = [p for p, ch in heart_paths if ch == "accent"]
        self._update_accents()
        self._bubble = bubble

        # 旋转原点固定在框中心；改字号/改字时保持视觉中心不跑
        prev = (self.pos() + self.transformOriginPoint()) if self._init_geom else None
        self._init_geom = True
        self.setTransformOriginPoint(self._rect.center())
        if prev is not None and (self.rotation() != 0.0 or self.hand or styled or self.bubble in comic.DIALOGS):
            self.setPos(prev - self._rect.center())

    def _update_letters(self):
        path, char_paths, body, rect = self._base_layout
        self._text_path, self._char_paths = glyphs.transform(self, path, char_paths)
        styled = self.manga_style in manga.LOOKS
        self._manga_marks = manga.ornaments(self) if styled else []
        visual = manga.visual_bounds(self) if styled else QRectF()
        if self.glyph_edits:
            pad = self.stroke_w + .06*self.size + 2
            visual = visual.united(self._text_path.boundingRect().adjusted(-pad, -pad, pad, pad))
        if not visual.isEmpty():
            body = body.united(visual)
            if not self.fit_box:
                # 对称扩展选框，保持旋转轴心和未调整文字的位置。
                dx = max(0., rect.left()-visual.left()+2, visual.right()-rect.right()+2)
                dy = max(0., rect.top()-visual.top()+2, visual.bottom()-rect.bottom()+2)
                rect = rect.adjusted(-dx, -dy, dx, dy)
        self._body, self._rect = body, rect

    def set_glyph_edits(self, edits):
        if self.glyph_edits != edits:
            self.prepareGeometryChange()
            self.glyph_edits = edits
            self._update_letters()
            self.update()

    def _update_accents(self):
        self._accent_paths = [hearts.adjusted(self, i, p) for i, p in enumerate(self._accent_bases)]
        self._heart_paths = self._inline_hearts + [(p, "accent") for p in self._accent_paths]
        if not self._accent_paths:
            self.accent_index = None

    def set_accent(self, index, value):
        if self.accent_edits[index] == value:
            return
        self.prepareGeometryChange()
        values = list(self.accent_edits)
        values[index] = value
        self.accent_edits = tuple(values)
        self._update_accents()
        self.update()

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemSelectedHasChanged and not value:
            self.accent_index = None
        return super().itemChange(change, value)

    def content_bounds(self):
        """包含溢出的文字和移动过的爱心，不含随缩放变化的编辑手柄。"""
        r = self._rect
        body = getattr(self, "_body", None)
        if self.fit_box and body is not None and not body.isEmpty():
            r = r.united(body)
        for i in range(len(self._accent_paths)):
            r = r.united(hearts.box(self, i))
        return r

    def boundingRect(self):
        # 手柄画在框外，boundingRect 必须把它们包进去。
        pad = self._handle_radius() + self._rot_offset() + 2.0
        r = self.content_bounds()
        if self.bubble == "mist":
            pad += max(r.width(), r.height()) * .15
        return r.adjusted(-pad, -pad, pad, pad)

    def shape(self):
        """命中区域：未选中就是文字框，选中后连手柄一起算进去，
        否则点时会被 scene 判成空白（把手取消了选择）。"""
        path = QPainterPath()
        path.setFillRule(Qt.WindingFill)
        for i, hp in enumerate(self._accent_paths):
            if not hp.isEmpty():
                path.addRect(hearts.box(self, i))
                if i == self.accent_index:
                    pad = 2 / self._hscale()
                    path.addRect(hearts.grip(self, i).adjusted(-pad, -pad, pad, pad))
        body = getattr(self, "_body", None)
        overflow = body if (self.fit_box and body is not None and not body.isEmpty()) else None
        if not self.isSelected():
            path.addRect(self._rect)
            if overflow is not None:
                path.addRect(overflow)
            return path
        r = self._handle_radius() * 1.55
        path.addRect(self._rect.adjusted(-r, -r, r, r))
        if overflow is not None:
            path.addRect(overflow)
        cx = self._rect.center().x()
        ry = self._rect.top() - self._rot_offset()
        # 旋转柄是圆形，小视图下避免外接矩形的四角挡住旁边的爱心。
        rot_r = self._handle_radius() * 1.25
        path.addEllipse(QPointF(cx, ry), rot_r, rot_r)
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
        if not self.isSelected() or self.accent_index is not None:
            return None
        r = self._handle_radius() * 1.45
        # 小爱心在缩小的画布上可能比手柄还小，中心始终留作移动区域。
        d = p - self._rect.center()
        if (abs(d.x()) < min(r, self._rect.width() * .28)
                and abs(d.y()) < min(r, self._rect.height() * .28)):
            return None
        name, pt = min(self._handle_points(), key=lambda pair: (p - pair[1]).manhattanLength())
        if name == "rot":
            d = p - pt
            return name if math.hypot(d.x(), d.y()) <= self._handle_radius() * 1.25 else None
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
            if self.bubble == "mist":
                comic.paint_mist(painter, self._bubble, self.bubble_fill or "#FFFFFF")
            elif self.bubble_fill:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(QColor(self.bubble_fill)))
                painter.drawPath(self._bubble)
            if self.bubble_w > 0 and self.bubble not in comic.DIALOGS:
                pen = QPen(QColor(self.bubble_stroke), self.bubble_w * 2.0)
                pen.setJoinStyle(Qt.RoundJoin)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(self._bubble)

        if not self._text_path.isEmpty():
            weight = 0
            if self.hand:
                weight = float(self.size) * (.046 if self.family in ("KaiTi", "楷体") else .027)
                if self.brush_ink:
                    weight = self.size * .026
            fx = manga.strength(self)
            weight = ink.ink_weight(self, manga.weight(self, weight) if fx else weight)
            if fx:
                manga.underpaint(painter, self, weight)
            if self.stroke_w > 0:
                if self.hand and self.brush_ink and not fx:
                    rim = QColor(self.stroke_color)
                    rim.setAlpha(62)
                    painter.setPen(QPen(rim, self.stroke_w * 2 + weight + self.size*.036,
                                        Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                    painter.setBrush(Qt.NoBrush)
                    painter.drawPath(self._text_path)
                pen = QPen(QColor(self.stroke_color), self.stroke_w * 2.0 + weight)
                pen.setJoinStyle(Qt.RoundJoin)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(self._text_path)
            painter.setPen(Qt.NoPen)
            if self.manga_style == "hollow" and fx:
                painter.setBrush(Qt.NoBrush)
                multi = self.fill_mode == "multi"
                for i, cp in enumerate(self._char_paths if multi else [self._text_path]):
                    fill = QBrush(QColor(MULTI_COLORS[i % len(MULTI_COLORS)])) if multi else self._text_brush()
                    painter.setPen(QPen(fill, max(.85, self.size * .027 * fx), Qt.SolidLine,
                                        Qt.RoundCap, Qt.RoundJoin))
                    painter.drawPath(cp)
            elif self.fill_mode == "multi" and self._char_paths:
                # 逐字多色：每个字单独取色循环
                for i, cp in enumerate(self._char_paths):
                    fill = QColor(MULTI_COLORS[i % len(MULTI_COLORS)])
                    if weight:
                        painter.setPen(QPen(fill, weight, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                    painter.setBrush(fill)
                    painter.drawPath(cp)
            else:
                brush = self._text_brush()
                if weight:
                    painter.setPen(QPen(brush, weight, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                painter.setBrush(brush if brush is not None else QBrush(QColor(self.color)))
                painter.drawPath(self._text_path)
            if fx:
                manga.overpaint(painter, self)
                manga.paint_marks(painter, self)

        for hp, ch in self._inline_hearts:
            self._paint_heart(painter, hp, ch)
        for i, hp in enumerate(self._accent_paths):
            if not hp.isEmpty():
                comic.paint_sketch_heart(painter, hp, False, self.heart_color,
                                         self.stroke_color, hearts.border(self, i))

        if self.isSelected() and not getattr(self, "_no_handles", False):
            if self.accent_index is not None:
                hearts.paint_selection(self, painter)
                return
            sc = self._hscale()
            painter.setPen(QPen(QColor(76, 141, 255), 1.2 / sc, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(self._rect)
            self._paint_handles(painter, sc)

    def _text_brush(self):
        """按 fill_mode 返回文字填充画刷（逐字多色返回 None，由调用方逐字绘制）。"""
        mode = self.fill_mode if self.fill_mode in ("solid", "grad", "rainbow", "multi") else "solid"
        b = self._text_path.boundingRect()
        if mode in ("grad", "rainbow") and b.width() > 0 and b.height() > 0:
            if self.vertical:
                grad = QLinearGradient(b.center().x(), b.top(), b.center().x(), b.bottom())
            else:
                grad = QLinearGradient(b.left(), b.top(), b.right(), b.top())
            if mode == "grad":
                c1 = QColor(self.color)
                c2 = QColor(self.color2)
                if not c2.isValid():
                    c2 = QColor("#FF7BC8")
                grad.setColorAt(0.0, c1 if c1.isValid() else QColor("#FFFFFF"))
                grad.setColorAt(1.0, c2)
            else:
                n = len(RAINBOW_COLORS) - 1
                for i, c in enumerate(RAINBOW_COLORS):
                    grad.setColorAt(i / n, QColor(c))
            return QBrush(grad)
        return QBrush(QColor(self.color)) if mode == "solid" else None

    def _paint_heart(self, painter: QPainter, hp: QPainterPath, ch: str):
        """画一个矢量爱心：彩色立体（emoji 风）/ 单色实心 / 空心描边 / 跟随字色。"""
        if self.heart_style == "sketch":
            comic.paint_sketch_heart(painter, hp, ch == "♡", self.heart_color,
                                     self.stroke_color, self.stroke_w)
            return
        style = self.heart_style if self.heart_style in ("emoji", "flat", "outline", "follow") else "emoji"
        if style == "follow":
            if self.stroke_w > 0:
                pen = QPen(QColor(self.stroke_color), self.stroke_w * 2.0)
                pen.setJoinStyle(Qt.RoundJoin)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(hp)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(QColor(self.color)))
            painter.drawPath(hp)
            return

        col = QColor(self.heart_color)
        if not col.isValid():
            col = QColor("#FF2D55")
        r = hp.boundingRect()
        # 用宽高的几何平均：爱心被拉宽/拉长时描边与高光仍保持协调，不会一头过粗
        size = max(math.sqrt(max(r.width(), 1.0) * max(r.height(), 1.0)), 4.0)

        if style == "outline":
            pen = QPen(col, max(1.6, size * 0.085))
            pen.setJoinStyle(Qt.RoundJoin)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(hp)
            return

        if style == "flat":
            if self.stroke_w > 0:
                pen = QPen(QColor(self.stroke_color), self.stroke_w * 2.0)
                pen.setJoinStyle(Qt.RoundJoin)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(hp)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(col))
            painter.drawPath(hp)
            return

        # emoji 立体：白色外描边 + 高光→本色→暗部渐变 + 左上角高光斑
        wpen = QPen(QColor("#FFFFFF"), max(2.0, size * 0.08))
        wpen.setJoinStyle(Qt.RoundJoin)
        wpen.setCapStyle(Qt.RoundCap)
        painter.setPen(wpen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(hp)

        hi = QColor("#FFFFFF") if col.lightness() > 205 else col.lighter(152)
        lo = col.darker(128) if col.lightness() > 205 else col.darker(132)
        if lo == col:
            lo = col.darker(150)
        grad = QLinearGradient(r.center().x() - r.width() * 0.22, r.top(),
                               r.center().x() + r.width() * 0.22, r.bottom())
        grad.setColorAt(0.0, hi)
        grad.setColorAt(0.42, col)
        grad.setColorAt(1.0, lo)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(grad))
        painter.drawPath(hp)

        painter.save()
        painter.translate(r.center().x() - size * 0.21, r.center().y() - size * 0.16)
        painter.rotate(-32)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 255, 255, 155))
        painter.drawEllipse(QRectF(-size * 0.16, -size * 0.075, size * 0.32, size * 0.15))
        painter.restore()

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

    # ------------------------------------------------------------ 拖拽缩放(等比/拉伸/拖框重排) / 旋转

    def _scene_center(self) -> QPointF:
        return self.pos() + self.transformOriginPoint()

    def _local_axis(self, p: QPointF, c: QPointF) -> tuple[float, float]:
        """把向量 (p - c) 投影到文字自身的横轴/纵轴（旋转后拖手柄依然沿文字方向拉伸）。"""
        vx, vy = p.x() - c.x(), p.y() - c.y()
        th = math.radians(self.rotation())
        ux, uy = math.cos(th), math.sin(th)
        return vx * ux + vy * uy, -vx * uy + vy * ux

    @staticmethod
    def _anchor_point(handle: str, rect: QRectF) -> QPointF:
        """拖某手柄时保持不动的点：对边中点（边手柄）或对角顶点（角手柄）。"""
        cx, cy = rect.center().x(), rect.center().y()
        return {
            "mr": QPointF(rect.left(), cy), "ml": QPointF(rect.right(), cy),
            "tc": QPointF(cx, rect.bottom()), "bc": QPointF(cx, rect.top()),
            "br": rect.topLeft(), "bl": rect.topRight(),
            "tr": rect.bottomLeft(), "tl": rect.bottomRight(),
        }.get(handle, QPointF(cx, cy))

    def _box_ready(self) -> bool:
        return bool(self.fit_box) and float(self.box_w or 0.0) > 0.01 and float(self.box_h or 0.0) > 0.01

    def set_fit_box(self, enabled: bool):
        """开关「拖框重排（自动换行）」：开启时以当前可见大小作为方框，字号保持不变、不缩放；
        关闭时把自动选出的每行/每列字数写回 chars，变回普通排版（画面不跳）。"""
        enabled = bool(enabled)
        if enabled == bool(self.fit_box):
            return
        # 旧的中心（方框模式中心是本地原点，普通模式中心是内容框中心）
        old_center = self.mapToScene(QPointF(0.0, 0.0) if self.fit_box else self._rect.center())
        if enabled:
            sw = max(float(self.stroke_w), 0.0)
            if self.bubble != "none":
                sw = max(sw, float(self.bubble_w))
            body = getattr(self, "_body", QRectF())
            has_content = bool(str(self.text).strip()) or bool(self.heart_end)
            if has_content and body.width() > 0.01 and body.height() > 0.01:
                self.box_w = body.width() + 2.0 * sw
                self.box_h = body.height() + 2.0 * sw
                self._box_placeholder = False
            else:
                self.box_w = self.box_h = 0.0      # 空文字：先占位，等文字进来再按自然大小定框
                self._box_placeholder = True
            self.fit_box = True
        else:
            # 关闭方框：把自动选出的每行/每列字数写回 chars，普通排版 + 当前等比比例
            # 与方框里的版式完全一致，画面不跳
            per = int(getattr(self, "_fit_per", 0) or 0)
            if per > 0:
                self.chars = max(1, min(80, per))
            self.fit_box = False
        self._recalc()
        new_center = self.mapToScene(QPointF(0.0, 0.0) if self.fit_box else self._rect.center())
        self.setPos(self.pos() + (old_center - new_center))
        self.update()

    def apply_stretch(self, sx: float | None = None, sy: float | None = None):
        """设置拉宽/拉长比例。普通模式改 scale（拉伸字形）；方框模式按比例改变方框大小，字号不变、只重排换行。"""
        if self._box_ready():
            cur_x = max(1e-6, float(self.scale_x))
            cur_y = max(1e-6, float(self.scale_y))
            if sx is not None and abs(float(sx) - cur_x) > 1e-4:
                self.box_w = max(6.0, float(self.box_w) * float(sx) / cur_x)
            if sy is not None and abs(float(sy) - cur_y) > 1e-4:
                self.box_h = max(6.0, float(self.box_h) * float(sy) / cur_y)
            self._recalc()
            self.update()
            return
        kw = {}
        if sx is not None:
            kw["scale_x"] = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, float(sx)))
        if sy is not None:
            kw["scale_y"] = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, float(sy)))
        if kw:
            self.set_style(**kw)

    def reset_stretch(self):
        """还原为原比例：普通模式清空拉宽/拉长；方框模式把方框恢复为当前字号的文字自然大小（不改字号）。"""
        if self.fit_box:
            self.box_w = 0.0
            self.box_h = 0.0
            self.scale_x = 1.0
            self.scale_y = 1.0
            self._recalc()
            self.update()
        else:
            self.set_style(scale_x=1.0, scale_y=1.0)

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
                self._sx0 = float(self.scale_x)
                self._sy0 = float(self.scale_y)
                self._box_w0 = float(self.box_w)
                self._box_h0 = float(self.box_h)
                self._rect0 = QRectF(self._rect)
                self._body0 = QRectF(self._body)
                self._ax0, self._ay0 = self._local_axis(e.scenePos(), c)
                if h != "rot":
                    # 对边/对角锚点：拖哪条边就固定对边（或对角），手柄紧贴光标
                    self._anchor_scene = self.mapToScene(self._anchor_point(h, self._rect))
                    dx0, dy0 = self._local_axis(e.scenePos(), self._anchor_scene)
                    self._dx0 = abs(dx0)
                    self._dy0 = abs(dy0)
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
            elif e.modifiers() & Qt.ShiftModifier:
                # 按住 Shift：等比缩放（不改变拉伸比例）。方框模式缩的是方框，普通模式按字号等比缩放
                d = math.hypot(p.x() - c.x(), p.y() - c.y())
                f = d / self._d0
                if self._box_ready():
                    self.box_w = max(6.0, self._box_w0 * f)
                    self.box_h = max(6.0, self._box_h0 * f)
                    self._recalc()
                    self.update()
                else:
                    size = max(8.0, min(400.0, self._size0 * f))
                    k = size / self._size0
                    self.set_style(size=size,
                                   stroke_w=max(0.0, min(20.0, self._sw0 * k)),
                                   bubble_pad=max(0.0, min(200.0, self._bp0 * k)),
                                   bubble_w=max(0.0, min(40.0, self._bw0 * k)))
                # 等比缩放时保持中心不动
                self.setPos(c - self.transformOriginPoint())
            else:
                # 自由拉伸 / 拉方框：
                #   左右边 → 只拉宽/压窄；上下边 → 只拉长/压扁；四角 → 宽高同时独立变化；
                #   拖动的这一边紧贴光标，对边/对角固定不动。方框模式下改的是方框，文字只重排换行，字号不变。
                h = self._handle
                dx, dy = self._local_axis(p, self._anchor_scene)
                has_x = h in ("tl", "tr", "bl", "br", "ml", "mr")
                has_y = h in ("tl", "tr", "bl", "br", "tc", "bc")
                # 光标到锚点的距离 = 这一轴的新外框尺寸
                new_w = abs(dx) if has_x else float(self._rect0.width())
                new_h = abs(dy) if has_y else float(self._rect0.height())
                if self._box_ready():
                    if has_x:
                        self.box_w = max(6.0, min(20000.0, new_w))
                    if has_y:
                        self.box_h = max(6.0, min(20000.0, new_h))
                    self._recalc()
                    self.update()
                else:
                    # 非方框模式：把光标距离换算成文字内容的拉伸比例（扣掉外框留白 gap，外框边正好跟手）
                    rw0, rh0 = max(4.0, self._rect0.width()), max(4.0, self._rect0.height())
                    bw0, bh0 = max(1.0, self._body0.width()), max(1.0, self._body0.height())
                    gap_w, gap_h = max(0.0, rw0 - bw0), max(0.0, rh0 - bh0)
                    sx, sy = self._sx0, self._sy0
                    if has_x:
                        sx = self._sx0 * max(4.0, new_w - gap_w) / bw0
                    if has_y:
                        sy = self._sy0 * max(4.0, new_h - gap_h) / bh0
                    sx = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, sx))
                    sy = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, sy))
                    self.set_style(scale_x=round(sx, 4), scale_y=round(sy, 4))
                # 对边/对角固定：把新框的锚点平移回按下时的场景位置
                now = self.mapToScene(self._anchor_point(h, self._rect))
                self.setPos(self.pos() + (self._anchor_scene - now))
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
        pick = hearts.hit(self, e.pos())
        if pick:
            self.setCursor(Qt.SizeFDiagCursor if pick[1] == "scale" else Qt.SizeAllCursor)
            return super().hoverMoveEvent(e)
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
        self.set_style(text=text)

    def set_style(self, **kw):
        if "text" in kw and "glyph_edits" not in kw:
            self.glyph_edits = glyphs.remap(self.glyph_edits, self.text, kw["text"])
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
            "fill_mode": self.fill_mode, "color2": self.color2,
            "heart_end": self.heart_end, "heart_color": self.heart_color,
            "heart_style": self.heart_style, "heart_size": self.heart_size,
            "hand": self.hand, "accents": self.accents,
            "brush_ink": self.brush_ink,
            "ink_kind": self.ink_kind, "ink_flow": self.ink_flow, "ink_seed": self.ink_seed,
            "glyph_edits": self.glyph_edits,
            "accent_edits": self.accent_edits,
            "manga_style": self.manga_style, "manga_amount": self.manga_amount,
            "manga_marks": self.manga_marks, "manga_palette": self.manga_palette,
            "tilt": self.tilt, "spacing": self.spacing,
            "scale_x": self.scale_x, "scale_y": self.scale_y,
            "fit_box": self.fit_box, "box_w": self.box_w, "box_h": self.box_h,
            "box_placeholder": self._box_placeholder,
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
            fill_mode=d.get("fill_mode", "solid"), color2=d.get("color2", "#FF7BC8"),
            heart_end=bool(d.get("heart_end", False)),
            heart_color=d.get("heart_color", "#FF2D55"),
            heart_style=d.get("heart_style", "emoji"),
            hand=d.get("hand", False), accents=d.get("accents", False),
            brush_ink=d.get("brush_ink", False),
            ink_kind=d.get("ink_kind", "classic"), ink_flow=d.get("ink_flow", "auto"),
            ink_seed=d.get("ink_seed", 0), glyph_edits=d.get("glyph_edits", ()),
            accent_edits=d.get("accent_edits", hearts.DEFAULT),
            manga_style=d.get("manga_style", ""), manga_amount=d.get("manga_amount", 100),
            manga_marks=d.get("manga_marks", True),
            manga_palette=d.get("manga_palette", "original"),
            tilt=d.get("tilt", 13), spacing=d.get("spacing", 100),
            heart_size=d.get("heart_size", 100),
            scale_x=d.get("scale_x", 1.0), scale_y=d.get("scale_y", 1.0),
            fit_box=bool(d.get("fit_box", False)),
            box_w=d.get("box_w", 0.0), box_h=d.get("box_h", 0.0),
        )
        item.setPos(d.get("x", 0.0), d.get("y", 0.0))
        item.setRotation(float(d.get("rot", 0.0)))
        item.setZValue(float(d.get("z", TEXT_Z0)))
        item.setVisible(bool(d.get("visible", True)))
        if bool(d.get("box_placeholder", False)):
            item._box_placeholder = True
        return item


# --------------------------------------------------------------------- 画布

class Canvas(QGraphicsView):
    edited = Signal()
    mask_selected = Signal(object)
    accent_changed = Signal(object)
    message = Signal(str)
    text_selected = Signal(object)
    text_edit_requested = Signal(object)
    text_new_requested = Signal(QPointF)
    brush_changed = Signal(int)
    zoom_changed = Signal(float)
    history_restored = Signal()
    view_changed = Signal()
    layers_resetting = Signal()
    layers_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform |
                            QPainter.TextAntialiasing)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.NoAnchor)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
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
        self.brush = 28  # 屏幕逻辑像素半径，缩放画布不改变此设置
        self.block = 12
        self.blur_r = 16
        self.feather = 0
        self.text_style = dict(family="SimHei", size=40, color="#FFFFFF",
                               stroke_color="#000000", stroke_w=3, bold=True, chars=10,
                               vertical=False, bubble="none", bubble_fill="#FFFFFF",
                               bubble_stroke="#000000", bubble_w=4.0, bubble_pad=26.0,
                               tail="bl", fill_mode="solid", color2="#FF7BC8",
                               heart_end=False, heart_color="#FF2D55",
                               heart_style="emoji", heart_size=100, hand=False, accents=False,
                               tilt=13, spacing=100, brush_ink=False,
                               ink_kind="auto", ink_flow="auto",
                               scale_x=1.0, scale_y=1.0)

        self.img_item: RasterItem | None = None
        self.cursor_item = None
        self.cursor_ring = None
        self.rect_preview: QGraphicsRectItem | None = None

        self._base_fx_cache: dict = {}
        self._sample_cache = {}
        self._active: core.Stroke | None = None
        self._brush_button = Qt.NoButton
        self._brush_started = False
        self._brush_wheel = 0
        self._rect_start: QPointF | None = None
        self._peeking = False
        self._panning = False
        self._pan_from = QPointF()
        self._space = False
        self._drag_text = None
        self._accent_drag = None
        self._drag_start = None
        self._before_drag = None
        self._dirty = False
        self._had_marks = False
        self.mask_editor = BlackMaskEditor(self)
        self._auto_fit = True
        self._hint_text_new = False
        self._cursor_key = None
        # 快速切图时合并待执行的刷新，画布关闭后不再回调已经销毁的视图。
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self.fit)
        self._effect_timer = QTimer(self)
        self._effect_timer.setSingleShot(True)
        self._effect_timer.timeout.connect(self.warm_effect)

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

    def _brush_radius(self) -> float:
        """屏幕半径换算成原图半径。落笔时固定，回放时与当前视图无关。"""
        return core.stroke_radius(self.brush / self.zoom_factor())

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
        d = 2 * self.brush
        eraser = self.tool == "eraser" or (self._active is not None and self._active.effect == "erase")
        cursor_tool = "eraser" if eraser else self.tool
        if d <= 240:
            self.cursor_item.setVisible(False)
            if self.cursor_ring is not None:
                self.cursor_ring.setVisible(False)
            key = (cursor_tool, d, self.devicePixelRatioF())
            if self._cursor_key != key:
                self._cursor_key = key
                self.viewport().setCursor(self._brush_cursor(d, eraser=eraser))
            return
        # 超大笔刷超出系统光标尺寸，退回场景内画圈 + 十字光标
        big_key = (cursor_tool, "big")
        if self._cursor_key != big_key:
            self._cursor_key = big_key
            self.viewport().setCursor(Qt.CrossCursor)
            inner_col = QColor(255, 107, 107, 235) if eraser else QColor(255, 255, 255, 220)
            fill_col = QColor(255, 107, 107, 28) if eraser else QColor(255, 255, 255, 26)
            self.cursor_item.setPen(QPen(inner_col, 0))
            self.cursor_item.setBrush(QBrush(fill_col))
        if scene_pos is None:
            scene_pos = self.mapToScene(self.viewport().mapFromGlobal(QCursor.pos()))
        r = self._brush_radius()
        rect = QRectF(scene_pos.x() - r, scene_pos.y() - r, r * 2, r * 2)
        self.cursor_item.setRect(rect)
        self.cursor_item.setVisible(True)
        if self.cursor_ring is not None:
            edge = 0.6 / self.zoom_factor()
            self.cursor_ring.setRect(rect.adjusted(-edge, -edge, edge, edge))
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
        # 对比只影响视口绘制。图层可见性还会写入撤销记录、草稿及导出状态。
        for ml in self.mosaic_layers:
            ml.item.preview_hidden = True
        self.viewport().update()
        self.message.emit("预览原图（松开 ` 键恢复打码）")

    def _end_peek(self):
        if not self._peeking:
            return
        self._peeking = False
        for ml in self.mosaic_layers:
            ml.item.preview_hidden = False
        self.viewport().update()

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

    def set_image(self, img: Image.Image | PreparedImage, path: Path, offscreen: bool = False, *, saved=None):
        ready = img if isinstance(img, PreparedImage) else PreparedImage.prepare(img)
        self.finish_accent()
        self.mask_editor.clear()
        # 图层行的 UserRole 持有 QGraphicsItem 指针，必须在 scene.clear() 销毁图元前释放。
        self.layers_resetting.emit()
        self.src_has_alpha = ready.has_alpha
        self.base_img = ready.base
        self.src_path = path
        self.mosaic_layers.clear()
        self.active_mosaic = None
        self._mosaic_seq = 1
        self.texts.clear()
        self._undo.clear()
        self._redo.clear()
        self._base_fx_cache = {}
        self._sample_cache.clear()
        self._active = None
        self._brush_button = Qt.NoButton
        self._brush_started = False
        self._brush_wheel = 0
        self._auto_fit = True
        self._fit_timer.stop()
        self._effect_timer.stop()
        self._rect_start = None
        self._peeking = False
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
        self.img_item = RasterItem(ready.raster, "原图")
        self.img_item.setZValue(0)
        sc.addItem(self.img_item)

        sc.setSceneRect(-PAD, -PAD, w + 2 * PAD, h + 2 * PAD)
        if saved:
            # 直接恢复已有图层，避免先分配一整张空白图再立即丢弃。
            self.restore_edit_state(saved, offscreen=offscreen)
            self._dirty = False
        else:
            ml = MosaicLayer("打码层 1", self.base_img, z=10.0, visible=True,
                             shared_cache=self._base_fx_cache)
            self._mosaic_seq = 2
            self.mosaic_layers.append(ml)
            self.active_mosaic = ml
            sc.addItem(ml.item)
        if not offscreen:
            self._fit_timer.start(0)
            # 预热当前参数的效果图，第一笔不卡
            self._effect_timer.start(30)
            if not saved:
                self.layers_changed.emit()

    def warm_effect(self):
        if self.active_mosaic is not None and self.effect != "black" and self.tool in ("brush", "rect"):
            if self.active_mosaic._src_dirty:
                self._refresh_single_mosaic_source(self.active_mosaic)
            engine = self.active_mosaic.engine
            if not engine.use_regions():
                engine.effect_image(self.effect, self.block, self.blur_r)

    def _fit_scale(self):
        w, h = self.base_img.size
        vw = max(1, self.viewport().width() - 8)
        vh = max(1, self.viewport().height() - 8)
        return min(vw / w, vh / h, 1.0)

    def _place_view(self, zoom, spot, at=None, *, fit=False):
        """把原图 spot 固定在视口 at，省略 at 时使用视口中心。"""
        self._fit_timer.stop()
        self._auto_fit = fit
        center = QRectF(self.viewport().rect()).center()
        offset = spot * zoom - (center if at is None else at)
        # 滚动条只收整数，余下的亚像素交给视图变换，避免连续放大后漂移。
        x, y = round(offset.x()), round(offset.y())
        self.setTransform(QTransform(zoom, 0, 0, zoom, x - offset.x(), y - offset.y()))
        self.horizontalScrollBar().setValue(x)
        self.verticalScrollBar().setValue(y)
        self._sync_cursor(spot if at is not None else None)
        self._refresh_handles()
        self.zoom_changed.emit(zoom)
        self.view_changed.emit()

    def manual_view(self):
        if not self._auto_fit and self.base_img is not None:
            center = QRectF(self.viewport().rect()).center()
            return self.zoom_factor(), self.viewportTransform().inverted()[0].map(center)

    def fit(self):
        if self.base_img is not None:
            self._place_view(self._fit_scale(), self.img_item.boundingRect().center(), fit=True)

    def zoom_100(self):
        if self.base_img is not None:
            self._place_view(1., self.img_item.boundingRect().center())

    def zoom_factor(self) -> float:
        return self.transform().m11()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self._auto_fit and self.base_img is not None:
            self.fit()
            return
        self._sync_cursor()
        self._refresh_handles()
        self.view_changed.emit()

    # ---------------------------------------------------------------- 打码渲染

    def _visible_layers(self, above=math.inf, include_mosaic=True):
        return [it for it in reversed(self.layer_stack())
                if it.isVisible() and it.zValue() < above and
                (not isinstance(it, RasterItem) or (include_mosaic and it.owner.strokes))]

    def _composite(self, layers):
        """离屏只绘制可见内容，避免修改画布的选区、手柄和光标。"""
        return self._draw_layers(self.img_item.img, layers)

    @staticmethod
    def _draw_layers(base, layers):
        """采样和最终输出共用原画布坐标，避免平移裁剪引起抗锯齿、渐变和网点的舍入差异。"""
        comp = QImage(base)
        if not layers:
            return comp
        p = QPainter(comp)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        opt = QStyleOptionGraphicsItem()
        try:
            for it in layers:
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
        finally:
            p.end()
        return comp

    def _region_reader(self, below):
        # 每张画布只保留一幅取样底图。新读取器分配独立标记，下层变化后不可命中旧结果。
        base, cache, version = self.img_item.img, self._sample_cache, object()

        def read(area):
            bounds = QRectF(area)
            layers = tuple(it for it in below
                           if isinstance(it, RasterItem) or it.sceneBoundingRect().intersects(bounds))
            source = base
            if layers:
                key = version, layers
                if key not in cache:
                    cache.clear()
                    cache[key] = Canvas._draw_layers(base, layers)
                source = cache[key]
            # 只转换、滤波采样区，远离笔迹的文字无需栅格化。
            return qimage_to_pil(source if area == source.rect() else source.copy(area))

        return read

    def _refresh_single_mosaic_source(self, ml: MosaicLayer, force: bool = False, local_only: bool = False):
        if self.base_img is None or self.img_item is None:
            return
        below = self._visible_layers(above=ml.item.zValue())
        uses_base = not below
        if uses_base and ml._uses_base and not force and not ml._src_dirty:
            return
        if below:
            ml.engine.set_source(self.base_img, read_region=self._region_reader(below))
        else:
            ml.engine.set_source(self.base_img, shared_cache=self._base_fx_cache)
        # 改动下层时，黑幕、擦除和空层只需更新下次取样的来源，已有像素保持不变。
        redraw = force or ml._src_dirty or any(s.effect in ("pixel", "blur") for s in ml.strokes)
        ml._uses_base = uses_base
        ml._src_dirty = False
        if redraw and ml.strokes:
            ml.engine.rebuild(ml.strokes, local_only=local_only)
            ml.item.update()

    def sync_mosaic_sources(self, above_z: float | None = None, force: bool = False, local_only: bool = False):
        """按从底到顶顺序刷新受影响的打码层（只刷新位于变动层之上的打码层）。"""
        if self.base_img is None:
            return
        self._sample_cache.clear()
        for ml in sorted(self.mosaic_layers, key=lambda m: m.item.zValue()):
            if above_z is None or ml.item.zValue() > above_z or ml._src_dirty:
                self._refresh_single_mosaic_source(ml, force=force, local_only=local_only)

    def notify_text_changed(self, item: StrokeTextItem | None):
        """文字内容/样式/位置/旋转改动后，若上方有打码层则即时重算打码效果。"""
        if item is None:
            return
        self.mark_edited()
        z = item.zValue()
        if any(ml.item.zValue() > z for ml in self.mosaic_layers):
            self.sync_mosaic_sources(above_z=z)

    def _rebuild_layer(self):
        if self.active_mosaic is None:
            return
        self.active_mosaic.engine.rebuild(self.active_mosaic.strokes)
        self.active_mosaic.item.update()

    def _brush_area_changed(self, ml, rect):
        if rect.isEmpty():
            return
        if not self._brush_started:
            # 落笔位置可能在画布外，真正进入图片才占用撤销记录、显示图层。
            self.snapshot()
            self._brush_started = True
            if not ml.item.isVisible():
                ml.item.setVisible(True)
                self.layers_changed.emit()
                self.message.emit(f"已自动显示 {ml.name}")
            self.mark_edited()
        ml.item.update(QRectF(rect))

    def _paint_point(self, pt):
        ml = self.active_mosaic
        if ml is not None:
            self._brush_area_changed(ml, ml.engine.add_point(pt))

    def _finish_brush_part(self):
        ml = self.active_mosaic
        if ml is None:
            return
        self._brush_area_changed(ml, ml.engine.finish())
        if not ml.engine.stroke_preview_rect().isEmpty():
            # 收笔后点集不再改变，连续撤销快照可以安全复用。
            self._active.points = tuple(self._active.points)
            ml.strokes.append(self._active)

    def _clear_live(self):
        self._cancel_rect()

    def _refresh_handles(self):
        """缩放后手柄的屏幕尺寸要保持恒定，需重算各个文字的外框。"""
        for t in self.texts:
            t.refresh_handles()

    def _on_text_geometry_changed(self, item):
        """文字被拖着手柄缩放/旋转后：标脏 + 让右侧面板同步数值 + 刷新上方打码层。"""
        self.notify_text_changed(item)
        self.text_selected.emit(item)

    def _sync_item_callbacks(self):
        for t in self.texts:
            t.on_change = self._on_text_geometry_changed

    # ---------------------------------------------------------------- 撤销

    def mark_edited(self):
        # 只在首次变更或画布跨过“空白”状态时刷新列表，拖动文字时不反复筛选。
        marked = self._brush_started or self.has_marks()
        if not self._dirty or self._had_marks != marked:
            self._dirty = True
            self._had_marks = marked
            self.edited.emit()

    def _state(self):
        act_idx = self.mosaic_layers.index(self.active_mosaic) if self.active_mosaic in self.mosaic_layers else 0
        return (
            [ml.to_dict() for ml in self.mosaic_layers],
            act_idx,
            [t.to_dict() for t in self.texts],
        )

    def snapshot(self, before=None):
        self._end_peek()
        self._undo.append(self._state() if before is None else before)
        if len(self._undo) > 40:
            self._undo.pop(0)
        self._redo.clear()

    def _restore(self, state, local_only: bool = False):
        self.finish_accent(cancel=True)
        self._end_peek()
        mask_index = self.mask_editor.index
        self.mask_editor.clear()
        self.layers_resetting.emit()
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
            if (self.mask_editor.enabled and self.active_mosaic.item.isVisible()
                    and 0 <= mask_index < len(self.strokes) and self.strokes[mask_index].effect == "black"):
                self.mask_editor.select(self.active_mosaic, mask_index)

    def undo(self):
        if self._accent_drag:
            self.finish_accent(cancel=True)
            return
        if self._active is not None:
            self._commit_brush()
        if self.mask_editor.drag:
            self.mask_editor.finish(cancel=True)
            return
        if not self._undo:
            self.message.emit("没有可撤销的操作")
            return
        self._redo.append(self._state())
        self._restore(self._undo.pop())
        self.mark_edited()
        self.history_restored.emit()
        self.message.emit("已撤销")

    def redo(self):
        self.finish_accent(cancel=True)
        if self._active is not None:
            self._commit_brush()
        self.mask_editor.finish(cancel=True)
        if not self._redo:
            self.message.emit("没有可重做的操作")
            return
        self._undo.append(self._state())
        self._restore(self._redo.pop())
        self.mark_edited()
        self.history_restored.emit()
        self.message.emit("已重做")

    # ---------------------------------------------------------------- 工具

    def set_tool(self, tool: str):
        if tool != "text":
            self.finish_accent()
        if self._active is not None:
            self._commit_brush()
        if tool != "mask":
            self.mask_editor.clear()
        if tool != "text":
            self.scene().clearSelection()
        self.tool = tool
        self._active = None
        self._clear_live()
        if tool == "text":
            self.setDragMode(QGraphicsView.RubberBandDrag)
        else:
            self.setDragMode(QGraphicsView.NoDrag)
        self._cursor_key = None
        self._sync_cursor()
        if tool == "mask":
            self.scene().clearSelection()
            self.mask_editor.select_latest()

    def set_brush(self, value: int, scene_pos=None):
        if scene_pos is None:
            self._brush_wheel = 0
        value = max(4, min(300, int(value)))
        if value == self.brush:
            return
        self.brush = value
        self.brush_changed.emit(self.brush)
        self._sync_cursor(scene_pos)

    # ---------------------------------------------------------------- 事件

    def _scene_pt(self, e) -> QPointF:
        """保留亚像素精度的场景坐标（mapToScene(QPoint) 会取整，放大时笔迹发锯齿）。"""
        inv, _ = self.viewportTransform().inverted()
        return inv.map(e.position())

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if not self._peeking:
            self.mask_editor.draw(painter)

    def wheelEvent(self, e):
        if self.base_img is None:
            return
        e.accept()
        delta = e.angleDelta().y() or e.pixelDelta().y()
        # 忽略横向滚动、触控板开始和结束时的零位移事件。
        if not delta:
            return
        if self._fit_timer.isActive():
            self.fit()
        if e.modifiers() & Qt.ControlModifier:
            # 普通滚轮一格为 120，精密滚轮分多次上报，累计后再调笔刷。
            self._brush_wheel += delta
            step = math.trunc(self._brush_wheel / 40)
            self._brush_wheel -= step * 40
            if step:
                self.set_brush(self.brush + step, self._scene_pt(e))
            return
        self._brush_wheel = 0
        factor = 1.15 ** max(-50, min(50, delta / 120))
        zoom = self.zoom_factor()
        s = max(min(0.05, self._fit_scale(), zoom), min(20.0, zoom * factor))
        if s == zoom:
            return
        self._place_view(s, self._scene_pt(e), e.position())

    def mousePressEvent(self, e):
        if self.base_img is None:
            return super().mousePressEvent(e)
        if self._active is not None or self._panning:
            # 同时按下多个鼠标键时，保留发起拖动的那一个。
            e.accept()
            return
        if self._accent_drag:
            if e.button() == Qt.RightButton:
                self.finish_accent(cancel=True)
            e.accept()
            return

        if e.button() == Qt.MiddleButton or (e.button() == Qt.LeftButton and self._space):
            self._panning = True
            self._auto_fit = False
            self._pan_from = e.position().toPoint()
            if self.cursor_item is not None:
                self.cursor_item.hide()
                self.cursor_ring.hide()
            self.viewport().setCursor(Qt.ClosedHandCursor)
            self.view_changed.emit()
            e.accept()
            return
        if e.button() == Qt.RightButton and self.mask_editor.drag:
            self.mask_editor.finish(cancel=True)
            e.accept()
            return
        if e.button() == Qt.RightButton and self._rect_start is not None:
            self._cancel_rect()
            e.accept()
            return
        quick_erase = e.button() == Qt.RightButton and self.tool == "brush"
        if e.button() != Qt.LeftButton and not quick_erase:
            return super().mousePressEvent(e)

        sp = self._scene_pt(e)

        if self.mask_editor.press(sp, e.modifiers()):
            e.accept()
            return

        if self.tool in ("brush", "eraser"):
            ml = self.active_mosaic
            if ml is None:
                return
            fx = "erase" if quick_erase or self.tool == "eraser" else self.effect
            if fx == "erase" and not ml.strokes:
                self.message.emit("当前打码层没有可擦除的笔迹")
                e.accept()
                return
            self._end_peek()
            if ml._src_dirty:
                self._refresh_single_mosaic_source(ml)
            self._brush_button = e.button()
            self._active = core.Stroke(fx, [(sp.x(), sp.y())], self._brush_radius(),
                                       self.block, self.blur_r, float(self.feather))
            ml.engine.begin(self._active)
            self._paint_point((sp.x(), sp.y()))
            self._sync_cursor(sp)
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
            pick = hearts.hit(hit, hit.mapFromScene(sp))
            self.scene().clearSelection()
            hit.setSelected(True)
            hit.accent_index = pick[0] if pick else None
            hit.update()
            self.text_selected.emit(hit)
            if pick:
                self._accent_drag = hearts.Drag(hit, pick, sp)
                self.message.emit("拖动爱心移动，拖白色方点缩放。点文字返回整组。")
                e.accept()
                return
            self._before_drag = self._state()
            self._drag_text = hit
            self._drag_start = hit.to_dict()
            return super().mousePressEvent(e)

        self.scene().clearSelection()
        self.text_selected.emit(None)
        if not self._hint_text_new:
            self._hint_text_new = True
            self.message.emit("双击空白处可新建文字（也可点右侧「＋ 新建文字」）")
        super().mousePressEvent(e)
        e.accept()

    def _extend_brush(self, sp: QPointF, *, final=False):
        last = self._active.points[-1]
        # 平时按屏幕距离采样，松手时补上系统可能合并掉的最后一段移动。
        distance = math.hypot(sp.x() - last[0], sp.y() - last[1]) * self.zoom_factor()
        if distance < (0.25 if final else 2.0):
            return
        radius = self._brush_radius()
        if not math.isclose(self._active.radius, radius):
            # 中途缩放或改笔径只影响后半段，共用按下鼠标时的一次撤销快照。
            next_part = replace(self._active, points=[last], radius=radius)
            self._finish_brush_part()
            self._active = next_part
            self.engine.begin(next_part)
            self._paint_point(last)
        point = (sp.x(), sp.y())
        self._active.points.append(point)
        self._paint_point(point)

    def mouseMoveEvent(self, e):
        if self._accent_drag:
            self._accent_drag.move(self, self._scene_pt(e))
            e.accept()
            return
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
        if self.mask_editor.enabled and self._rect_start is None and not self._space:
            self.mask_editor.move(sp, e.modifiers())
            e.accept()
            return
        if self._active is not None:
            if e.buttons() & self._brush_button:
                self._extend_brush(sp)
            else:
                self._commit_brush()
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
        if self._accent_drag and e.button() == Qt.LeftButton:
            self._accent_drag.move(self, self._scene_pt(e))
            self.finish_accent()
            e.accept()
            return
        if self.mask_editor.drag and e.button() == Qt.LeftButton:
            self.mask_editor.move(self._scene_pt(e), e.modifiers())
            self.mask_editor.finish()
            e.accept()
            return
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
            rect = QRectF(p0, p1).normalized()
            rect.setWidth(max(1., rect.width()))
            rect.setHeight(max(1., rect.height()))
            if max(rect.width(), rect.height()) >= 2 and rect.intersects(self.img_item.boundingRect()):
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
                        if s.effect == "black":
                            self.mask_editor.select(ml, len(ml.strokes) - 1)
                            self.message.emit("拖动黑幕移动，方点缩放，圆点旋转。按 V 可重新选中。")
                        if any(m.item.zValue() > ml.item.zValue() for m in self.mosaic_layers):
                            self.sync_mosaic_sources(above_z=ml.item.zValue())
                        self.mark_edited()
            e.accept()
            return

        if self._active is not None:
            if e.button() == self._brush_button:
                sp = self._scene_pt(e)
                self._extend_brush(sp, final=True)
                self._commit_brush()
                self._sync_cursor(sp)
            e.accept()
            return

        super().mouseReleaseEvent(e)
        if self._drag_text is not None:
            if self._drag_text.to_dict() != self._drag_start:
                self.snapshot(self._before_drag)
                self.notify_text_changed(self._drag_text)
            self._before_drag = None
            self._drag_text = None
            self._drag_start = None

    def _commit_brush(self):
        self._finish_brush_part()
        ml = self.active_mosaic
        self._active = None
        self._brush_button = Qt.NoButton
        self._clear_live()
        if not self._brush_started:
            return
        self._brush_started = False
        if ml is not None and any(m.item.zValue() > ml.item.zValue() for m in self.mosaic_layers):
            self.sync_mosaic_sources(above_z=ml.item.zValue())
        self.mark_edited()

    def mouseDoubleClickEvent(self, e):
        if self.tool in ("brush", "eraser"):
            self.mousePressEvent(e)
            return
        if self.tool == "text" and e.button() == Qt.LeftButton:
            sp = self.mapToScene(e.position().toPoint())
            hit = self._text_at(sp)
            if hit is not None:
                pick = hearts.hit(hit, hit.mapFromScene(sp))
                if pick:
                    self.scene().clearSelection()
                    hit.setSelected(True)
                    hit.accent_index = pick[0]
                    hit.update()
                    self.text_selected.emit(hit)
                    e.accept()
                    return
                hit.setSelected(True)
                self.text_selected.emit(hit)
                self.text_edit_requested.emit(hit)
            else:
                # 双击空白才新建，并且立刻进入就地编辑
                self.text_new_requested.emit(sp)
            e.accept()
            return
        super().mouseDoubleClickEvent(e)

    def finish_accent(self, cancel=False):
        drag, self._accent_drag = self._accent_drag, None
        if drag:
            drag.finish(self, cancel)

    def modify_accent(self, *, dx=None, dy=None, percent=None, reset=False):
        self.finish_accent()
        item = self.selected_text()
        if not item or item.accent_index is None:
            return
        i = item.accent_index
        w, h = hearts.unit(item)
        x, y, scale = item.accent_edits[i]
        value = hearts.DEFAULT[i] if reset else (
            x if dx is None else hearts.offset(dx / w),
            y if dy is None else hearts.offset(dy / h),
            scale if percent is None else max(0, min(hearts.MAX_SIZE, round(percent))))
        if value != item.accent_edits[i]:
            self.snapshot()
            item.set_accent(i, value)
            self.notify_text_changed(item)
            self.accent_changed.emit(item)

    def move_texts(self, dx, dy):
        items = [t for t in self.texts if t.isSelected()]
        if not items or not (dx or dy):
            return
        if len(items) == 1 and items[0].accent_index is not None:
            t = items[0]
            x, y, _ = hearts.pixels(t, t.accent_index)
            delta = t.mapFromScene(QPointF(dx, dy)) - t.mapFromScene(QPointF())
            self.modify_accent(dx=x + delta.x(), dy=y + delta.y())
            return
        self.snapshot()
        for t in items:
            t.moveBy(dx, dy)
        self.notify_text_changed(min(items, key=lambda t: t.zValue()))

    def keyPressEvent(self, e):
        if self.tool == "text" and self.selected_text():
            if e.key() == Qt.Key_Escape:
                item = self.selected_text()
                if self._accent_drag:
                    self.finish_accent(cancel=True)
                    e.accept()
                    return
                if item.accent_index is not None:
                    item.accent_index = None
                    item.update()
                    self.accent_changed.emit(item)
                    e.accept()
                    return
                self.scene().clearSelection()
                self.text_selected.emit(None)
                e.accept()
                return
            axes = {Qt.Key_Up: (0, -1), Qt.Key_Down: (0, 1), Qt.Key_Left: (-1, 0), Qt.Key_Right: (1, 0)}
            if e.key() in axes:
                dx, dy = axes[e.key()]
                step = 10 if e.modifiers() & Qt.ShiftModifier else 1
                self.move_texts(dx * step, dy * step)
                e.accept()
                return
        if self.mask_editor.selected:
            if e.key() == Qt.Key_Escape:
                if self.mask_editor.drag:
                    self.mask_editor.finish(cancel=True)
                else:
                    self.mask_editor.clear()
                e.accept()
                return
            if e.key() in (Qt.Key_Delete, Qt.Key_Backspace):
                self.mask_editor.modify(remove=True)
                e.accept()
                return
            offset = {Qt.Key_Up: (0,-1), Qt.Key_Down: (0,1), Qt.Key_Left: (-1,0), Qt.Key_Right: (1,0)}
            if e.key() in offset:
                dx, dy = offset[e.key()]
                step = 10 if e.modifiers() & Qt.ShiftModifier else 1
                self.mask_editor.modify(dx=dx*step, dy=dy*step)
                e.accept()
                return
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
        if self._active is not None:
            self._commit_brush()
        self.finish_accent()
        self.mask_editor.finish()
        self._space = False
        self._panning = False
        self._brush_wheel = 0
        self._end_peek()
        self._cancel_rect()
        self._restore_brush_cursor()
        super().focusOutEvent(e)

    # ---------------------------------------------------------------- 文字

    def _default_text_style(self) -> dict:
        return dict(self.text_style)

    def _text_at(self, sp: QPointF):
        """返回 scene 点上最上层的文字图元，没有则 None。"""
        # 已选爱心的手柄可能伸到另一图层上，仍允许完成当前调整。
        selected = self.selected_text()
        if selected and selected.accent_index is not None:
            pick = hearts.hit(selected, selected.mapFromScene(sp))
            if pick and pick[0] == selected.accent_index:
                return selected
        best = None
        for item in sorted(self.texts, key=lambda t: t.zValue(), reverse=True):
            if item.isVisible() and item.shape().contains(item.mapFromScene(sp)):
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
        self.mark_edited()
        self.layers_changed.emit()
        self.message.emit(f"已新建「{name}」（置于顶层，可直接打码覆盖下方文字）")
        return ml

    def set_active_mosaic(self, ml: MosaicLayer):
        if ml not in self.mosaic_layers:
            return
        if self.mask_editor.layer is not ml:
            self.mask_editor.clear()
        self.active_mosaic = ml
        if ml._src_dirty:
            self._refresh_single_mosaic_source(ml)
        self._effect_timer.start(0)

    def apply_layer_order(self, top_to_bottom: list, record_undo: bool = False):
        if record_undo:
            self.snapshot()
        n = len(top_to_bottom)
        for i, it in enumerate(top_to_bottom):
            it.setZValue(10 + (n - i))
        self.sync_mosaic_sources()
        self.mark_edited()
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
        if not visible and getattr(item, "owner", None) is self.mask_editor.layer:
            self.mask_editor.clear()
        self.snapshot()
        item.setVisible(visible)
        if not visible and isinstance(item, StrokeTextItem):
            item.setSelected(False)
        self.sync_mosaic_sources(above_z=item.zValue())
        self.mark_edited()

    def delete_layer(self, item):
        self.mask_editor.clear()
        if isinstance(item, StrokeTextItem):
            if item not in self.texts:
                return
            self.snapshot()
            z = item.zValue()
            self.scene().removeItem(item)
            self.texts.remove(item)
            self.sync_mosaic_sources(above_z=z)
            self.text_selected.emit(None)
            self.mark_edited()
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
                self.sync_mosaic_sources(above_z=z)
                self.mark_edited()
                self.layers_changed.emit()
                self.message.emit(f"已删除 {ml.name}")
            else:
                ml.strokes.clear()
                ml.engine.rebuild([])
                ml.item.update()
                self.mark_edited()
                self.message.emit(f"已清空 {ml.name}")

    def set_default_text_style(self, **kw):
        self.text_style.update(kw)

    def selected_text(self):
        sel = [t for t in self.texts if t.isSelected()]
        return sel[0] if sel else None

    def delete_selected_text(self):
        items = [t for t in self.texts if t.isSelected()]
        if len(items) == 1 and items[0].accent_index is not None:
            self.modify_accent(percent=0)
            self.message.emit("已隐藏这颗心。可在爱心面板点「复位」恢复。")
            return
        if items:
            self.snapshot()
            for item in items:
                self.scene().removeItem(item)
                self.texts.remove(item)
            self.sync_mosaic_sources(above_z=min(t.zValue() for t in items))
            self.text_selected.emit(None)
            self.mark_edited()

    # ---------------------------------------------------------------- 导出

    def render_full(self, include_mosaic: bool = True) -> QImage | None:
        if self.base_img is None:
            return None
        self._end_peek()
        return self._composite(self._visible_layers(include_mosaic=include_mosaic))

    def export_pair(self, masked_only=False):
        if self.base_img is None:
            raise RuntimeError("没有可导出的图片")
        self._end_peek()
        layers = self._visible_layers()
        clean = None
        if masked_only or not self.has_visible_texts():
            full = self._composite(layers)
        else:
            texts = [it for it in layers if isinstance(it, StrokeTextItem)]
            clean = self._composite(texts)
            if len(texts) == len(layers):
                full = clean
            elif layers[:len(texts)] == texts:
                # 全部打码层在上方时，两份导出共用一次文字绘制。混排时按原层序重新合成。
                full = self._draw_layers(clean, layers[len(texts):])
            else:
                full = self._composite(layers)
        if full.isNull() or (clean is not None and clean.isNull()):
            raise RuntimeError("无法合成图片，请检查可用内存")
        return full, clean

    def render_png_bytes(self, include_mosaic: bool = True) -> bytes | None:
        img = self.render_full(include_mosaic=include_mosaic)
        if img is None:
            return None
        return _qimage_to_png_bytes(img, has_alpha=self.src_has_alpha)

    def has_visible_texts(self) -> bool:
        return any(t.isVisible() and (t.text.strip() or getattr(t, "heart_end", False)) for t in self.texts)

    def export_edit_state(self):
        """打包当前图片的完整编辑状态（用于切图暂存与批量导出）。"""
        if self.base_img is None or not (self.has_marks() or self._undo or self._redo):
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
    """按当前输出模式批量导出，可停止排入新任务。"""

    def __init__(self, win: "MainWindow"):
        super().__init__(win)
        self.win = win
        self.setWindowTitle("批量导出本组图片")
        self.resize(520, 560)
        self._done_dir: Path | None = None

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(10)

        self._running = self._stop = False
        self.completed = frozenset()
        tip = QLabel("仅输出「马赛克」成图。未打码的图片将按原样输出。"
                     if win.masked_only else "双份导出。「无信息」版本不含黑幕、模糊和马赛克。")
        tip.setObjectName("hint")
        v.addWidget(tip)

        # 快捷选择按钮
        row_sel = QHBoxLayout()
        row_sel.setSpacing(6)
        b_all = QPushButton("全选")
        b_ed = QPushButton(f"仅已编辑 ({len(win._edits)})")
        b_un = QPushButton("仅未导出")
        b_shown = QPushButton("当前筛选")
        b_inv = QPushButton("反选")
        self.select_buttons = (b_all, b_ed, b_un, b_shown, b_inv)
        for b in self.select_buttons:
            b.setObjectName("mini")
            b.setFixedHeight(26)
            row_sel.addWidget(b)
        row_sel.addStretch(1)
        b_all.clicked.connect(self._sel_all)
        b_ed.clicked.connect(self._sel_edited)
        b_un.clicked.connect(self._sel_unexported)
        b_shown.clicked.connect(lambda: self._set_checks(lambda p, _: win._file_rows[p] in win._visible_rows))
        b_inv.clicked.connect(self._sel_invert)
        v.addLayout(row_sel)

        # 图片勾选列表
        self.lw = QListWidget()
        self.lw.setIconSize(QSize(40, 40))
        self.lw.setStyleSheet("QListWidget{border:1px solid #333a43; border-radius:6px;}")
        has_edited = bool(win._edits)
        for row, p in enumerate(win.files):
            tags = []
            if p in win._edits:
                tags.append("已编辑")
            if p in win._exported:
                tags.append("已导出")
            if not tags:
                tags.append("未修改")
            li = QListWidgetItem(win.file_list.item(row).icon(), f"{p.name}   [{' · '.join(tags)}]")
            li.setToolTip(str(p))
            li.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            checked = (p in win._edits) if has_edited else True
            if win.search.text().strip() or win.file_filter.currentIndex():
                checked = row in win._visible_rows
            li.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            li.setData(Qt.UserRole, p)
            li.setSizeHint(QSize(0, 48))
            self.lw.addItem(li)
        self.lw.itemChanged.connect(self._update_summary)
        win.thumbnail_ready.connect(self._update_thumbnail)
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

    def _update_thumbnail(self, row: int, icon: QIcon):
        item = self.lw.item(row)
        if item is not None:
            self.lw.blockSignals(True)
            item.setIcon(icon)
            self.lw.blockSignals(False)

    def _sync_dir_label(self):
        self.lbl_dir.setText(self.win.lbl_out.text())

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

    def reject(self):
        if self._running:
            self._stop = True
            self.b_cancel.setText("正在收尾…")
            self.b_cancel.setEnabled(False)
        else:
            super().reject()

    def _run_export(self):
        targets = self._selected_paths()
        if not targets or self._running:
            return
        self._running = True
        for b in self.select_buttons:
            b.setEnabled(False)
        self.b_go.setEnabled(False)
        self.b_cancel.setText("停止导出")
        self.b_dir.setEnabled(False)
        self.lw.setEnabled(False)
        self.prog.setRange(0, len(targets))
        self.prog.setValue(0)
        self.prog.show()

        def progress(i, name):
            self.prog.setValue(i)
            self.lbl_sum.setText(f"已处理 {i}/{len(targets)}  {name}")

        try:
            ok, errs, last_dir = self.win.export_batch_paths(targets, progress, lambda: self._stop)
        finally:
            self._running = False
            self.b_cancel.setEnabled(True)
        self._done_dir = last_dir
        self.b_cancel.setEnabled(True)
        self.b_cancel.setText("完成")
        self.b_go.hide()
        if last_dir:
            self.b_open.show()
        skipped = len(targets) - ok - len(errs)
        if skipped or errs:
            self.lbl_sum.setText(f"已导出 {ok} 张，失败 {len(errs)} 张，未开始 {skipped} 张")
        else:
            if not self._stop:
                self.completed = frozenset(targets)
            self.lbl_sum.setText(f"全部完成，已导出 {ok} 张（共 {ok if self.win.masked_only else ok*2} 个文件）")
        if errs:
            QMessageBox.warning(self, APP_NAME, "部分图片导出失败：\n" + "\n".join(errs[:10]))


# --------------------------------------------------------------------- 主窗口

class MainWindow(QMainWindow):
    _bg_export_done = Signal(object)
    thumbnail_ready = Signal(int, QIcon)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(WINDOW_TITLE)
        self.resize(1360, 880)
        self.setMinimumSize(860, 540)
        self.setAcceptDrops(True)

        self._export_workers = min(4, max(2, os.cpu_count() or 2))
        self._export_pool = ThreadPoolExecutor(
            max_workers=self._export_workers,
            thread_name_prefix="mosaic_exp",
        )
        self._bg_futures: dict[Future, tuple[Path, tuple | None]] = {}
        self._bg_export_done.connect(self._on_bg_export_done, Qt.QueuedConnection)

        self.files: list[Path] = []
        self._file_rows: dict[Path, int] = {}
        self._visible_rows = set()
        self.index = -1
        self._cur_dir: Path | None = None
        self._sibling_dirs: list[Path] = []
        self.output_root: Path | None = None
        self._last_open_dir: str = ""
        self.word_favorites: set[str] = set()
        self._loading_settings = False
        self._edits: dict[Path, tuple] = {}
        self._empty_history: dict[Path, tuple] = {}
        self._exported: set[Path] = set()
        self._export_states: dict[Path, tuple | None] = {}
        self._output_names: dict[Path, str] = {}
        self._source_stamps = {}
        self._views: dict[Path, tuple[float, QPointF]] = {}
        self._draft_path = None
        self._draft_keys = {}
        self._copied = None
        self._last_paint_tool = "brush"
        self._focus_view = False
        self._thumb_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mosaic_thumb")
        self._preload: tuple[Path, Future] | None = None
        self._preload_target = None
        self._step_direction = 1
        self._thumb_pending: dict[Future, tuple[int, int]] = {}
        self._thumb_gen = 0
        self._folder_request = None
        self._thumb_queue: deque[tuple[int, Path]] = deque()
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
        self.canvas.edited.connect(self._on_canvas_edited)
        self.canvas.history_restored.connect(self._save_current_edit)
        self.canvas.message.connect(self._status)
        self.canvas.text_selected.connect(self._on_text_selected)
        self.canvas.accent_changed.connect(self._sync_accent_panel)
        self.canvas.text_edit_requested.connect(self._open_inline_editor)
        self.canvas.text_new_requested.connect(self._new_text_at)
        self.canvas.brush_changed.connect(self._on_brush_changed)
        self.canvas.view_changed.connect(self._close_editor_on_view_change)

        self._build_ui()
        self._build_shortcuts()
        self._set_controls_enabled(False)
        self._build_inline_editor()
        self._load_settings()
        # 切换外接屏、远程桌面或系统缩放后，旧窗口可能大于当前可用桌面。
        if not self.isMaximized():
            self.resize(self.size().boundedTo(self.screen().availableSize() - QSize(24, 48)))
        self._sync_output_labels()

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
        self._close_editor_on_view_change()
        before = self.canvas._state()
        item = self.canvas.add_text_at(sp)
        if item is None:
            return
        self.b_text.setChecked(True)
        self._open_inline_editor(item, before)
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

    def _open_inline_editor(self, item, before=None):
        """双击文字后就地弹出编辑框，边打边看效果。"""
        if item is None:
            return
        if self._editing is not None and self._editing is not item:
            self._close_inline_editor()
        self.b_text.setChecked(True)
        self.canvas.set_tool("text")
        item.setSelected(True)
        self._inline_before = self.canvas._state() if before is None else before
        self._editing = item
        self._edit_before = item.text
        self._edit_glyphs = item.glyph_edits
        self._edit_position = item.pos()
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
            # 输入法替换选区时可能先清空原文。始终从进入编辑时的字序映射，
            # 否则暂时消失的字会连同手动位置一起被永久丢掉。
            text = self.inline_edit.toPlainText()
            edits = glyphs.remap(self._edit_glyphs, self._edit_before, text)
            self._editing.set_style(text=text, glyph_edits=edits)
            if text == self._edit_before:
                self._editing.setPos(self._edit_position)
            self.canvas.notify_text_changed(self._editing)
            self._sync_scale_spins(self._editing)
            self._sync_chars_spin(self._editing)
            self._sync_accent_panel(self._editing)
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
        self.canvas.sync_mosaic_sources(above_z=z)
        self.canvas.text_selected.emit(None)
        self._refresh_layers()

    def _close_inline_editor(self, cancel: bool = False):
        item = self._editing
        if item is None:
            self.inline_edit.hide()
            return
        text = self.inline_edit.toPlainText()
        self._editing = None
        if not cancel and text != self._edit_before and (text.strip() or self._edit_before):
            self.canvas.snapshot(self._inline_before)
        self._inline_before = None
        if cancel:
            item.set_style(text=self._edit_before, glyph_edits=self._edit_glyphs)
            item.setPos(self._edit_position)
            if self._edit_before.strip() == "":
                self._drop_text(item)          # 取消新建 → 不留空图元
            else:
                self.canvas.notify_text_changed(item)
        else:
            was_new = (self._edit_before == "")
            item.set_text(text)
            if text.strip() == "":
                self._drop_text(item)
                if self._edit_before:
                    self.canvas.mark_edited()
            else:
                if was_new and not item.fit_box:
                    # 新建的文字默认进入「拖框重排」模式：拖手柄 = 拉方框，文字自动换行/换列，字号保持不变
                    item.set_fit_box(True)
                self.canvas.notify_text_changed(item)
        if item in self.canvas.texts:
            self._sync_style_panel(item)
        if cancel or text == self._edit_before:
            self._save_current_edit()
        self.inline_edit.hide()
        self.canvas.setFocus()

    def eventFilter(self, obj, ev):
        if (obj is getattr(self, "search", None) and ev.type() == QEvent.KeyPress
                and ev.key() == Qt.Key_Escape):
            self.search.clear()
            self.canvas.setFocus()
            return True
        if obj is getattr(self, "txt_content", None):
            if ev.type() == QEvent.FocusIn:
                item = self.canvas.selected_text()
                self._panel_before = (item, item.text, item.glyph_edits) if item else None
            elif ev.type() == QEvent.FocusOut:
                self._panel_before = None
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
        self._toolbar_labels = []

        def act(text, slot, tip="", checkable=False, icon=None):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip or text)
            if icon:
                b.setIcon(ui.icon(icon))
                b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon if text else Qt.ToolButtonIconOnly)
                if text:
                    self._toolbar_labels.append(b)
            if slot:
                b.clicked.connect(slot)
            if checkable:
                b.setCheckable(True)
            bar.addWidget(b)
            return b

        act("图片", self.open_files, "打开图片  Ctrl+O", icon="image")
        act("文件夹", self.open_folder, "打开整个文件夹", icon="folder")
        self.draft_menu = QMenu(self)
        self.draft_open = self.draft_menu.addAction("打开草稿     Ctrl+Alt+O", self.open_draft)
        self.draft_save = self.draft_menu.addAction("保存草稿     Ctrl+Alt+S", self.save_draft)
        self.draft_as = self.draft_menu.addAction("草稿另存为…", lambda: self.save_draft(True))
        b_draft = act("草稿 ▾", None, "保存与恢复可编辑的整组图片", icon="draft")
        b_draft.setPopupMode(QToolButton.InstantPopup)
        b_draft.setMenu(self.draft_menu)
        bar.addSeparator()
        self.btn_prev = act("‹ 上张", self.prev_image, "上一张  ← 或 Page Up")
        self.btn_next = act("下张 ›", self.next_image, "下一张  → 或 Page Down")
        bar.addSeparator()
        act("适应", self.canvas.fit, "适应窗口  0", icon="fit")
        act("100%", self.canvas.zoom_100, "实际像素  Ctrl+0")
        self.b_focus = act("", self._toggle_focus_view, "专注画布，F11 显示或隐藏侧栏", True, "focus")
        bar.addSeparator()
        act("撤销", self.canvas.undo, "撤销  Ctrl+Z", icon="undo")
        act("重做", self.canvas.redo, "重做  Ctrl+Shift+Z", icon="redo")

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
        self.file_list.setObjectName("files")
        self.file_list.setUniformItemSizes(True)
        self.file_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.file_list.setIconSize(QSize(54, 54))
        self.file_list.setMinimumWidth(190)
        self.file_list.setMaximumWidth(260)
        self.file_list.currentRowChanged.connect(self._on_row_changed)

        left = QWidget()
        left.setObjectName("library")
        left.setStyleSheet("QWidget#library{background:#1e2228;}")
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
        filters = QHBoxLayout()
        filters.setContentsMargins(9, 2, 9, 6)
        filters.setSpacing(5)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索文件名")
        self.search.setClearButtonEnabled(True)
        self.search.setToolTip("Ctrl+F 搜索文件名，Enter 打开匹配的图片，Esc 清空搜索")
        self.search.returnPressed.connect(self._open_search_result)
        self.search.installEventFilter(self)
        self.search.setMinimumWidth(0)
        self.file_filter = QComboBox()
        self.file_filter.addItems(["全部", "待导出", "已导出", "未编辑"])
        self.file_filter.setFixedWidth(87)
        self.file_filter.setToolTip("待导出只显示有改动且尚未导出的图片")
        filters.addWidget(self.search, 1)
        filters.addWidget(self.file_filter)
        self.search.textChanged.connect(self._filter_files)
        self.file_filter.currentIndexChanged.connect(self._filter_files)
        ll.addLayout(filters)
        ll.addWidget(self.file_list, 1)
        left.setFixedWidth(LEFT_PANEL_W)

        # 右侧属性面板
        right = self._build_panel()
        right.setFixedWidth(RIGHT_PANEL_W)

        # 面板宽度已固定：横向策略也设为 Fixed，避免 QSplitter 按 sizeHint 多分槽位
        left.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        right.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(left)
        split.addWidget(self.canvas)
        split.addWidget(right)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setStretchFactor(2, 0)
        split.setHandleWidth(1)
        split.setChildrenCollapsible(False)
        for i in range(1, split.count()):
            split.handle(i).setEnabled(False)   # 两侧面板宽度固定，禁用拖动分隔条防止拖出空槽
        self.split = split
        self.left_panel, self.right_panel = left, right
        self.setCentralWidget(split)
        self._fit_split()

        # 空状态提示
        self.empty = QFrame(self.canvas)
        self.empty.setObjectName("start")
        welcome = QVBoxLayout(self.empty)
        welcome.setSpacing(14)
        welcome.addStretch()
        brand = QLabel()
        brand.setPixmap(ui.icon("logo").pixmap(QSize(56, 56)))
        welcome.addWidget(brand, 0, Qt.AlignCenter)
        title = QLabel("打码工坊")
        title.setObjectName("startTitle")
        welcome.addWidget(title, 0, Qt.AlignCenter)
        info = QLabel("拖入图片或文件夹，开始打码和漫画嵌字")
        info.setObjectName("startInfo")
        welcome.addWidget(info, 0, Qt.AlignCenter)
        start = QHBoxLayout()
        start.setSpacing(10)
        start.addStretch()
        for name, action, role in (("打开图片", self.open_files, "primary"), ("打开文件夹", self.open_folder, "")):
            b = QPushButton(name)
            b.setObjectName(role)
            b.setMinimumSize(112, 36)
            b.clicked.connect(action)
            start.addWidget(b)
        start.addStretch()
        welcome.addLayout(start)
        resume = QPushButton("从草稿继续编辑")
        resume.setObjectName("link")
        resume.clicked.connect(self.open_draft)
        welcome.addWidget(resume, 0, Qt.AlignCenter)
        welcome.addStretch()
        self.empty.hide()

        sb = QStatusBar()
        self.setStatusBar(sb)
        self.lbl_file = QLabel("未打开图片")
        self.lbl_info = QLabel("")
        self.lbl_zoom = QLabel("")
        self.lbl_brush = QLabel(f"笔刷 {self.canvas.brush}px")
        self.lbl_brush.setToolTip(self.sl_brush.toolTip())
        self.lbl_progress = QLabel("")
        self.lbl_progress.setObjectName("progress")
        for w in (self.lbl_file, self.lbl_info):
            sb.addWidget(w)
        for w in (self.lbl_progress, self.lbl_brush, self.lbl_zoom):
            sb.addPermanentWidget(w)

        self.canvas.zoom_changed.connect(self._on_zoom_changed)
        self._on_zoom_changed(1.0)

    def _build_panel(self) -> QWidget:
        self._wheel_guard = _PanelWheelGuard(self)
        self._in_layer_click = False
        panel = QFrame()
        panel.setObjectName("panel")
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(8, 4, 8, 8)
        outer.setSpacing(6)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(False)
        self.tabs.tabBar().setExpanding(True)
        outer.addWidget(self.tabs, 1)

        def page(title):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            inner = QWidget()
            layout = QVBoxLayout(inner)
            layout.setContentsMargins(1, 7, 4, 8)
            layout.setSpacing(10)
            scroll.setWidget(inner)
            self.tabs.addTab(scroll, title)
            return layout

        paint, lettering, layers, output = (page(label) for label in ("打码", "漫画", "图层", "导出"))

        # —— 工具
        g_tool = QGroupBox("工具")
        gl = QGridLayout(g_tool)
        gl.setContentsMargins(10, 8, 10, 10)
        gl.setSpacing(6)
        self.b_brush = QPushButton("笔刷打码")
        self.b_rect = QPushButton("框选打码")
        self.b_eraser = QPushButton("橡皮擦")
        self.b_text = QPushButton("嵌字")
        self.b_mask = QPushButton("调整黑幕   V")
        self.b_mask.setToolTip("拖内部移动，拖方点缩放，拖圆点旋转。选中后可精调角度和羽化。")
        self.b_brush.setToolTip("左键涂抹，按住右键临时擦除，按住 ` 对比原图。快捷键 1")
        self.b_rect.setToolTip("拖出矩形打码，按 Alt 可在已有黑幕上再画一块。右键或 Esc 取消。快捷键 R")
        self.b_eraser.setToolTip("局部擦除当前打码层的马赛克（支持羽化）  快捷键 E")
        self.b_text.setToolTip("双击空白新建文字，双击已有文字编辑  快捷键 2")
        self.g_tool = QButtonGroup(self)
        self.g_tool.setExclusive(True)
        for b in (self.b_brush, self.b_rect, self.b_eraser, self.b_text, self.b_mask):
            b.setObjectName("compact")
            b.setCheckable(True)
            b.setMinimumHeight(30)
            self.g_tool.addButton(b)
        self.b_brush.setChecked(True)
        gl.addWidget(self.b_brush, 0, 0)
        gl.addWidget(self.b_rect, 0, 1)
        gl.addWidget(self.b_eraser, 1, 0)
        gl.addWidget(self.b_mask, 1, 1)
        self.b_mask.clicked.connect(lambda: self._set_tool("mask"))
        self.mask_panel = QWidget()
        mask_controls = QGridLayout(self.mask_panel)
        mask_controls.setContentsMargins(0, 2, 0, 0)
        mask_controls.setSpacing(5)
        mask_controls.setColumnStretch(1, 1)
        mask_controls.setColumnStretch(3, 1)
        self.mask_angle = QSpinBox()
        self.mask_soft = QSpinBox()
        self.mask_angle.setRange(-180, 180)
        self.mask_angle.setSuffix("°")
        self.mask_soft.setRange(0, 100)
        self.mask_soft.setSuffix("%")
        self.mask_soft.setToolTip("单独调整选中黑幕的羽化，不改变下一笔的默认值")
        for i, (label, spin) in enumerate((("旋转", self.mask_angle), ("羽化", self.mask_soft))):
            spin.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            spin.setKeyboardTracking(False)
            mask_controls.addWidget(QLabel(label), 0, 2*i)
            mask_controls.addWidget(spin, 0, 2*i+1)
        self.mask_angle.valueChanged.connect(lambda x: self.canvas.mask_editor.modify(angle=x))
        self.mask_soft.valueChanged.connect(lambda x: self.canvas.mask_editor.modify(feather=x))
        reset_mask = QPushButton("还原位置和大小")
        reset_mask.setObjectName("mini")
        reset_mask.setToolTip("还原为最初笔迹的位置、尺寸和角度")
        reset_mask.clicked.connect(lambda: self.canvas.mask_editor.modify(reset=True))
        remove_mask = QPushButton("删除黑幕")
        remove_mask.setObjectName("mini")
        remove_mask.clicked.connect(lambda: self.canvas.mask_editor.modify(remove=True))
        self.mask_dims = {}
        for i, (label, field) in enumerate((("宽", "width"), ("高", "height"), ("中心 X", "x"), ("中心 Y", "y"))):
            box = QSpinBox()
            box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            box.setRange(1 if i < 2 else -1000000, 1000000)
            box.setKeyboardTracking(False)
            box.setToolTip("原图像素，可直接输入数值")
            box.valueChanged.connect(lambda value, name=field: self.canvas.mask_editor.modify(**{name: value}))
            row, col = 1 + i // 2, 2 * (i % 2)
            mask_controls.addWidget(QLabel(label), row, col)
            mask_controls.addWidget(box, row, col + 1)
            self.mask_dims[field] = box
        mask_controls.addWidget(reset_mask, 3, 0, 1, 2)
        mask_controls.addWidget(remove_mask, 3, 2, 1, 2)
        gl.addWidget(self.mask_panel, 3, 0, 1, 2)
        self.mask_panel.hide()
        self.canvas.mask_selected.connect(self._sync_mask_panel)
        self.b_brush.clicked.connect(lambda: self._set_tool("brush"))
        self.b_rect.clicked.connect(lambda: self._set_tool("rect"))
        self.b_eraser.clicked.connect(lambda: self._set_tool("eraser"))
        self.b_text.clicked.connect(lambda: self._set_tool("text"))
        paint.addWidget(g_tool)

        self.g_comic = QGroupBox("漫画气泡与装饰")
        presets = QGridLayout(self.g_comic)
        presets.setContentsMargins(8, 8, 8, 8)
        presets.setSpacing(6)
        presets.addLayout(self._build_manga_controls(), 0, 0, 1, 2)
        for i, (title, key, tip) in enumerate((
            ("柔影圆泡", "mist", "半透明圆泡、柔和投影、白边黑字，逐行居中"),
            ("白底弧尾", "speech", "纯白椭圆对话框，黑字居中。尾巴方向可在文字区切换"),
            ("粉字爱心", "pink", "带提按变化的竖排粉字和白边。拖小爱心移动，拖白色方点单独缩放。"),
            ("散落爱心", "trail", "生成一串可分别移动的手绘空心与实心爱心"),
            ("空心爱心", "outline", "单独添加一颗手绘空心爱心"),
            ("实心爱心", "solid", "单独添加一颗手绘实心爱心"),
        )):
            button = QPushButton(title)
            button.setObjectName("preset")
            button.setIcon(ui.icon(key))
            button.setIconSize(QSize(25, 25))
            button.setMinimumHeight(38)
            button.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            button.setToolTip(tip)
            if i >= 2:
                button.setStyleSheet("QPushButton:enabled {color:#ff9ac6;}")
            button.clicked.connect(lambda _=False, k=key: self._comic_preset(k))
            presets.addWidget(button, 1 + i // 2, i % 2)
        hint = QLabel("选中文字套用样式 · 点空白后可新建")
        hint.setObjectName("hint")
        presets.addWidget(hint, 4, 0, 1, 2)
        lettering.addWidget(self.g_comic)

        # —— 打码
        g_mosaic = QGroupBox("打码")
        ml = QVBoxLayout(g_mosaic)
        ml.setContentsMargins(10, 8, 10, 10)
        ml.setSpacing(8)

        row_fx = QHBoxLayout()
        row_fx.setSpacing(6)
        self.b_pixel = QPushButton("块状马赛克")
        self.b_blur = QPushButton("高斯模糊")
        self.b_black = QPushButton("羽化黑幕")
        self.b_pixel.setToolTip("块状马赛克：整图对齐的像素块  快捷键 B")
        self.b_blur.setToolTip("高斯模糊：整图柔化模糊  快捷键 F")
        self.b_black.setToolTip("羽化黑幕：纯黑遮罩打码，边缘按「羽化」% 柔和渐隐（推荐框选 R + 羽化 60~100%）  快捷键 H")
        for b in (self.b_pixel, self.b_blur, self.b_black):
            b.setObjectName("compact")
            b.setCheckable(True)
            b.setMinimumHeight(30)
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)   # 三个按钮平分宽度，不撑宽面板
        self.g_fx = QButtonGroup(self)
        self.g_fx.setExclusive(True)
        self.g_fx.addButton(self.b_pixel)
        self.g_fx.addButton(self.b_blur)
        self.g_fx.addButton(self.b_black)
        self.b_pixel.setChecked(True)
        self.b_pixel.clicked.connect(lambda: self._set_effect("pixel"))
        self.b_blur.clicked.connect(lambda: self._set_effect("blur"))
        self.b_black.clicked.connect(lambda: self._set_effect("black"))
        row_fx.addWidget(self.b_pixel, 1)
        row_fx.addWidget(self.b_blur, 1)
        row_fx.addWidget(self.b_black, 1)
        ml.addLayout(row_fx)

        self.sl_brush, self.sp_brush = self._slider_row(ml, "笔刷半径", 4, 300, 28, " px")
        for control in (self.sl_brush, self.sp_brush):
            control.setToolTip("笔刷和橡皮擦的屏幕半径。滚轮缩放画布，Ctrl + 滚轮或 [ ] 调整半径。")
        self.sl_block, self.sp_block = self._slider_row(ml, "马赛克块", 3, 64, 12, " px")
        self.sl_blur, self.sp_blur = self._slider_row(ml, "模糊强度", 1, 60, 16, " px")
        self.sl_feather, self.sp_feather = self._slider_row(ml, "新笔迹羽化", 0, 100, 0, " %")
        self.sl_feather.setToolTip("笔刷 / 框选边缘柔和程度：0% = 硬边，100% = 从中心柔和渐隐（羽化黑幕建议 60~100%）")
        self.sl_feather.valueChanged.connect(lambda x: (setattr(self.canvas, "feather", x),
                                                        self._schedule_save()))

        # 改块大小 / 模糊半径后稍等一下预热整图缓存，下笔不卡
        self._warm_timer = QTimer(self)
        self._warm_timer.setSingleShot(True)
        self._warm_timer.setInterval(200)
        self._warm_timer.timeout.connect(self.canvas.warm_effect)
        self.sl_block.valueChanged.connect(lambda _x: (self._warm_timer.start(), self._schedule_save()))
        self.sl_blur.valueChanged.connect(lambda _x: (self._warm_timer.start(), self._schedule_save()))

        self.sl_brush.valueChanged.connect(self.canvas.set_brush)
        self.sl_block.valueChanged.connect(lambda x: (setattr(self.canvas, "block", x),
                                                       self.sp_block.setValue(x)))
        self.sp_block.valueChanged.connect(lambda x: (setattr(self.canvas, "block", x),
                                                      self.sl_block.setValue(x)))
        self.sl_blur.valueChanged.connect(lambda x: (setattr(self.canvas, "blur_r", float(x)),
                                                     self.sp_blur.setValue(x)))
        self.sp_blur.valueChanged.connect(lambda x: (setattr(self.canvas, "blur_r", float(x)),
                                                     self.sl_blur.setValue(x)))
        paint.addWidget(g_mosaic)
        self.paint_hint = QLabel()
        self.paint_hint.setObjectName("paintHint")
        self.paint_hint.setContentsMargins(7, 3, 4, 6)
        self.paint_hint.setWordWrap(True)
        self._update_paint_hint()
        paint.addWidget(self.paint_hint)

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
        self.layer_list.setMinimumHeight(240)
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
            # 允许压缩到面板宽度内（否则 4 个按钮会把整个右侧面板撑出横向滚动条）
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            row_ly.addWidget(b, 1)
        self.b_layer_add.clicked.connect(self._add_mosaic_layer)
        self.b_layer_up.clicked.connect(lambda: self._move_layer(-1))
        self.b_layer_down.clicked.connect(lambda: self._move_layer(1))
        self.b_layer_del.clicked.connect(self._delete_current_layer)
        ly.addLayout(row_ly)
        layers.addWidget(g_layer, 1)
        self.canvas.layers_resetting.connect(self.layer_list.clear)
        self.canvas.layers_changed.connect(self._refresh_layers)

        # —— 文字
        self.g_text = QGroupBox("文字")
        tl = QVBoxLayout(self.g_text)
        tl.setContentsMargins(8, 8, 8, 10)
        tl.setSpacing(7)

        row_new = QHBoxLayout()
        row_new.setSpacing(6)
        self.b_text.setText("选取文字")
        self.b_text.setToolTip("选取、移动、旋转文字或爱心。双击已有文字可修改台词。")
        row_new.addWidget(self.b_text)
        self.b_new_text = QPushButton("＋ 新建文字")
        self.b_new_text.setMinimumHeight(30)
        self.b_new_text.setToolTip("新建一个文字（也可以直接在画布空白处双击）")
        self.b_new_text.clicked.connect(self._new_text_center)
        row_new.addWidget(self.b_new_text)
        tl.addLayout(row_new)

        self.txt_content = QPlainTextEdit()
        self.txt_content.setPlaceholderText("在这里输入要嵌的文字…（也可双击画布上的文字直接改）")
        self.txt_content.setFixedHeight(52)
        self._panel_before = None
        self.txt_content.installEventFilter(self)
        self.txt_content.textChanged.connect(self._apply_text)
        tl.addWidget(self.txt_content)
        row_hand = QHBoxLayout()
        row_hand.setSpacing(5)
        self.ck_hand = QCheckBox("错落手写")
        self.ck_ink = QCheckBox("手绘笔触")
        self.ck_ink.setToolTip("开启后可以选择笔型与排版。词库中的字采用手绘笔画，其他文字沿用所选字体并加入提按。")
        self.ck_ink.setEnabled(False)
        self.ck_accents = QCheckBox("点缀爱心")
        self.ck_accents.setToolTip("文字旁添加三颗小爱心。点选任一颗即可单独移动、缩放或隐藏。")
        for check in (self.ck_hand, self.ck_ink, self.ck_accents):
            check.toggled.connect(self._apply_text)
            row_hand.addWidget(check)
        tl.addLayout(row_hand)
        self.ink_controls = InkControls(compact=True)
        self.ink_controls.changed.connect(self._change_ink)
        self.ink_controls.hide()
        tl.addWidget(self.ink_controls)
        row_art = QHBoxLayout()
        row_art.setSpacing(5)
        self.sp_tilt, self.sp_spacing = QSpinBox(), QSpinBox()
        self.sp_tilt.setToolTip("错落手写时，每个字向左右倾斜的最大角度")
        self.sp_spacing.setToolTip("新笔型横竖排都能调整字距。普通字和旧版笔触在横排时调行距，竖排时调字距。")
        for name, spin, lo, hi, val, suffix in (
                ("倾斜", self.sp_tilt, 0, 35, 13, "°"), ("间距", self.sp_spacing, 65, 200, 100, "%")):
            spin.setRange(lo, hi)
            spin.setValue(val)
            spin.setSuffix(suffix)
            spin.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            spin.valueChanged.connect(self._apply_text)
            row_art.addWidget(QLabel(name))
            row_art.addWidget(spin, 1)
        self.sp_tilt.setEnabled(False)
        self.ck_hand.toggled.connect(self.sp_tilt.setEnabled)
        self.ck_hand.toggled.connect(self.ck_ink.setEnabled)
        self.b_letters = QPushButton("逐字调整")
        self.b_letters.setObjectName("mini")
        self.b_letters.setFixedHeight(27)
        self.b_letters.setToolTip("单独拖动、缩放和旋转一个字，整句仍可编辑。")
        self.b_letters.setEnabled(False)
        self.b_letters.clicked.connect(self._edit_letters)
        row_art.addWidget(self.b_letters)
        tl.addLayout(row_art)
        tl.addWidget(self._build_accent_panel())

        # 排版方向 + 加粗
        row_dir = QHBoxLayout()
        row_dir.setSpacing(4)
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
        self.cb_font.setToolTip("点击展开全部字体（带实时字形预览）；下方可一键切常用字体 / 内置手写字体")
        grid.addWidget(self.cb_font, 0, 1)

        quick_box = QVBoxLayout()
        quick_box.setSpacing(4)
        quick = QHBoxLayout()
        quick.setSpacing(4)
        for short, fam in (("黑体", "SimHei"), ("雅黑", "Microsoft YaHei"),
                           ("宋体", "SimSun"), ("楷体", "KaiTi"), ("等线", "DengXian")):
            quick.addWidget(self._font_quick_btn(short, fam))
        quick.addStretch(1)
        quick_box.addLayout(quick)

        # 内置手写 / 卡通字体（fonts/ 目录，SIL OFL 许可）+ 一键「粉字白边」可爱风
        bundled = load_bundled_fonts()
        if bundled:
            quick2 = QHBoxLayout()
            quick2.setSpacing(4)
            for short, fam in bundled:
                quick2.addWidget(self._font_quick_btn(short, fam, tip_prefix="内置字体："))
            b_cute = QPushButton("粉字白边")
            b_cute.setObjectName("mini")
            b_cute.setFixedHeight(23)
            b_cute.setToolTip("一键可爱手写风：手写字体 + 桃粉字 + 白色粗描边 + 不加粗（竖排更出效果）")
            b_cute.clicked.connect(self._apply_cute_style)
            quick2.addWidget(b_cute)
            quick2.addStretch(1)
            quick_box.addLayout(quick2)
        grid.addLayout(quick_box, 1, 0, 1, 2)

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

        # —— 拉宽 / 拉长（横纵独立缩放，不再只能等比例）
        grid.addWidget(QLabel("拉宽"), 6, 0)
        row_sx = QHBoxLayout()
        row_sx.setSpacing(4)
        self.sp_scale_x = QSpinBox()
        self.sp_scale_x.setRange(int(round(TEXT_SCALE_MIN * 100)), int(round(TEXT_SCALE_MAX * 100)))
        self.sp_scale_x.setValue(100)
        self.sp_scale_x.setSingleStep(5)
        self.sp_scale_x.setSuffix(" %")
        self.sp_scale_x.setToolTip("横向拉伸（拉宽/压窄）：100% = 原比例；也可直接拖文字框左右边手柄")
        self.sp_scale_x.valueChanged.connect(self._on_scale_spin_changed)
        row_sx.addWidget(self.sp_scale_x, 1)
        self.b_scale0 = QPushButton("还原")
        self.b_scale0.setObjectName("mini")
        self.b_scale0.setFixedWidth(46)
        self.b_scale0.setFixedHeight(26)
        self.b_scale0.setToolTip("把拉宽、拉长都恢复为 100%（原比例；方框模式下把方框恢复为文字自然大小）")
        self.b_scale0.clicked.connect(self._reset_scale)
        row_sx.addWidget(self.b_scale0)
        grid.addLayout(row_sx, 6, 1)

        grid.addWidget(QLabel("拉长"), 7, 0)
        self.sp_scale_y = QSpinBox()
        self.sp_scale_y.setRange(int(round(TEXT_SCALE_MIN * 100)), int(round(TEXT_SCALE_MAX * 100)))
        self.sp_scale_y.setValue(100)
        self.sp_scale_y.setSingleStep(5)
        self.sp_scale_y.setSuffix(" %")
        self.sp_scale_y.setToolTip("纵向拉伸（拉长/压扁）：100% = 原比例；也可直接拖文字框上下边手柄")
        self.sp_scale_y.valueChanged.connect(self._on_scale_spin_changed)
        grid.addWidget(self.sp_scale_y, 7, 1)

        # —— 拖框重排（自动换行）：拖边/角手柄拉方框，只重排换行，字号保持不变
        row_fit = QHBoxLayout()
        row_fit.setSpacing(6)
        self.b_fit_box = QCheckBox("拖框重排（自动换行）")
        self.b_fit_box.setToolTip("勾选后拖边/角手柄是在拉方框（自动换行），不是拉伸字形，也不改字号：\n"
                                  "· 横排看框宽、竖排看框高：框拉宽/拉高后，原本折到下一行/列的字自动流回上一行/列\n"
                                  "· 字号始终等于上面「字号」的数值，不自动放大或缩小（放不下就继续折行）\n"
                                  "· 新建文字默认开启；改字 / 改字号 / 换行 / 换气泡后文字自动重排，字号不变\n"
                                  "· 想拉伸字形（拉宽/拉长）请取消勾选后用「拉宽」「拉长」或拖手柄")
        self.b_fit_box.setEnabled(False)
        self.b_fit_box.toggled.connect(self._toggle_fit_box)
        row_fit.addWidget(self.b_fit_box)
        row_fit.addStretch(1)
        grid.addLayout(row_fit, 8, 0, 1, 2)
        tl.addLayout(grid)

        tl.addWidget(self._mini_label("字色"))
        self._color_swatches(tl, "color", TEXT_COLORS, stroke=True)

        # —— 彩色字（渐变 / 彩虹 / 逐字多色）
        row_fill = QHBoxLayout()
        row_fill.setSpacing(6)
        lbl_fill = QLabel("彩色字")
        lbl_fill.setObjectName("hint")
        row_fill.addWidget(lbl_fill)
        self.cb_fill = QComboBox()
        self.cb_fill.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.cb_fill.setMinimumWidth(0)
        for label, key in FILL_MODES:
            self.cb_fill.addItem(label, key)
        self.cb_fill.setToolTip("纯色 = 用上面的字色；双色渐变 = 字色→渐变色；彩虹渐变；逐字多色循环")
        self.cb_fill.currentIndexChanged.connect(self._apply_text)
        row_fill.addWidget(self.cb_fill, 1)
        tl.addLayout(row_fill)

        row_g2 = QHBoxLayout()
        row_g2.setSpacing(5)
        lbl_g2 = QLabel("渐变色")
        lbl_g2.setObjectName("hint")
        row_g2.addWidget(lbl_g2)
        self._color_swatches(row_g2, "color2", GRAD_COLORS)
        tl.addLayout(row_g2)

        # —— 彩色爱心（矢量心形，任意字体/emoji 都能上色）
        tl.addWidget(self._mini_label("彩色爱心"))
        row_h = QHBoxLayout()
        row_h.setSpacing(6)
        self.cb_heart_style = QComboBox()
        self.cb_heart_style.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.cb_heart_style.setMinimumWidth(0)
        for label, key in HEART_STYLES:
            self.cb_heart_style.addItem(label, key)
        self.cb_heart_style.setToolTip("选择「手绘」后，♡ 画空心，♥ 画实心。大小、心色和白边均可调整。")
        self.cb_heart_style.currentIndexChanged.connect(self._apply_text)
        row_h.addWidget(self.cb_heart_style, 1)
        self.sp_heart_size = QSpinBox()
        self.sp_heart_size.setRange(40, 250)
        self.sp_heart_size.setValue(100)
        self.sp_heart_size.setSingleStep(10)
        self.sp_heart_size.setSuffix(" %")
        self.sp_heart_size.setFixedWidth(64)
        self.sp_heart_size.setToolTip("整段文字中所有爱心的基础大小。只改一颗时，请在画布上选中小爱心。")
        self.sp_heart_size.valueChanged.connect(self._apply_text)
        row_h.addWidget(self.sp_heart_size)
        self.b_heart_end = QPushButton("末尾❤")
        self.b_heart_end.setObjectName("mini")
        self.b_heart_end.setCheckable(True)
        self.b_heart_end.setFixedHeight(26)
        self.b_heart_end.setToolTip("在文字末尾自动追加一个彩色爱心（横排/竖排都会跟着走，不修改文字内容）")
        self.b_heart_end.toggled.connect(lambda _=False: self._apply_text())
        row_h.addWidget(self.b_heart_end)
        tl.addLayout(row_h)

        self.b_heart_ins = QPushButton("♥")
        self.b_heart_ins.setFixedSize(26, 20)
        self.b_heart_ins.setStyleSheet("QPushButton{padding:0px; font-size:12px;}")
        self.b_heart_ins.setToolTip("在文字里插入爱心符号（粘贴/输入 ♥ ❤ ♡ 💕 等也会渲染成彩色爱心）")
        self.b_heart_ins.clicked.connect(self._insert_heart)
        self._color_swatches(tl, "heart_color", HEART_COLORS, tail=self.b_heart_ins)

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

        self.lbl_text_tip = QLabel("嵌套文字：双击空白处新建并就地打字；单击空白只取消选中；双击已有文字直接改\n"
                                   "手写字体：字体下方第二行「手写 / 悠哉 / 快乐」快捷切换；「粉字白边」一键套用桃粉字+白描边\n"
                                   "彩色字：字色色块 / 自定义取色 / 彩色字渐变；彩色爱心：输入 ♥♡❤💕 或勾「末尾❤」\n"
                                   "拖框重排：新建文字默认开启——拖边/角手柄拉方框，只改换行/换列，字号始终不变\n"
                                   "拉宽/拉长（拉伸字形）：取消勾选「拖框重排」后，用数字框或拖手柄自由拉伸（Shift 等比）")
        self.lbl_text_tip.setObjectName("hint")
        self.lbl_text_tip.setWordWrap(True)
        tl.addWidget(self.lbl_text_tip)

        lettering.addWidget(self.g_text)

        # —— 导出
        g_out = QGroupBox("导出")
        ol = QVBoxLayout(g_out)
        ol.setContentsMargins(10, 8, 10, 10)
        ol.setSpacing(8)
        self.export_mode = QComboBox()
        self.export_mode.addItems(["双份 · 马赛克和无信息", "仅马赛克成图"])
        self.export_mode.currentIndexChanged.connect(self._change_export_mode)
        ol.addWidget(self.export_mode)
        self.export_note = QLabel("「无信息」保留文字和气泡，但不含黑幕、模糊和马赛克。")
        self.export_note.setObjectName("exportNote")
        self.export_note.setWordWrap(True)
        ol.addWidget(self.export_note)
        self.lbl_out = QLabel(f"输出到：原图同级「打码」（{MOSAIC_SUBDIR}/ · {CLEAN_SUBDIR}/）")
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
        output.addWidget(g_out)
        g_drafts = QGroupBox("可编辑草稿")
        dl = QVBoxLayout(g_drafts)
        self.draft_note = QLabel("保留本组每张图片的图层和编辑参数。草稿需要配合原图使用。")
        self.draft_note.setObjectName("hint")
        self.draft_note.setWordWrap(True)
        dl.addWidget(self.draft_note)
        for name, action in (("保存整组草稿", self.save_draft), ("打开草稿", self.open_draft)):
            b = QPushButton(name)
            b.clicked.connect(action)
            dl.addWidget(b)
        output.addWidget(g_drafts)
        for layout in (paint, lettering, output):
            layout.addStretch(1)
        quick = QHBoxLayout()
        quick.setSpacing(4)
        self.quick_buttons = []
        for title, tooltip, fn in (
                ("复制", "复制整段文字及其点缀、独立爱心或黑幕  Ctrl+C", self.copy_object),
                ("粘贴", "添加到当前图片，可跨图粘贴  Ctrl+V", self.paste_object),
                ("居中", "把选中的对象移至图像中心", self.center_object),
                ("删除", "只删除选中的对象  Delete", self.delete_object)):
            b = QPushButton(title)
            b.setToolTip(tooltip)
            b.setObjectName("quick")
            b.clicked.connect(fn)
            quick.addWidget(b, 1)
            self.quick_buttons.append(b)
        outer.addLayout(quick)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.canvas.scene().selectionChanged.connect(self._sync_quick)
        self.canvas.mask_selected.connect(self._sync_quick)
        # 防止滚动右侧面板时误触未聚焦的下拉框/数字框/滑块
        for cls in (QComboBox, QSpinBox, QSlider):
            for w in panel.findChildren(cls):
                w.setFocusPolicy(Qt.StrongFocus)
                w.installEventFilter(self._wheel_guard)
        for w in panel.findChildren(QSpinBox):
            w.setKeyboardTracking(False)
        # 注册内置字体时 QFontComboBox 可能主动发信号，等所有文字控件建好再连接。
        self.cb_font.currentFontChanged.connect(lambda _f: self._apply_text())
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
        sc("Ctrl+Alt+O", self.open_draft, typing_ok=True)
        sc("Ctrl+Alt+S", self.save_draft, typing_ok=True)
        sc("Ctrl+F", self._focus_search, typing_ok=True)
        sc("F11", self._toggle_focus_view, typing_ok=True)
        sc("Ctrl+C", self.copy_object)
        sc("Ctrl+V", self.paste_object)
        sc("Ctrl+D", self.duplicate_object)
        sc("PgUp", self.prev_image)
        sc("PgDown", self.next_image)
        sc("Ctrl+S", self.export_current, typing_ok=True)
        sc("Ctrl+Shift+S", self.open_batch_export, typing_ok=True)
        sc("Ctrl+Z", self.canvas.undo)
        sc("Ctrl+Shift+Z", self.canvas.redo)
        sc("Ctrl+Y", self.canvas.redo)
        sc("0", self.canvas.fit)
        sc("Ctrl+0", self.canvas.zoom_100, typing_ok=True)
        sc("1", lambda: self._set_tool("brush", True))
        sc("R", lambda: self._set_tool("rect", True))
        sc("V", lambda: self._set_tool("mask", True))
        sc("E", lambda: self._set_tool("eraser", True))
        sc("2", lambda: self._set_tool("text", True))
        sc("B", lambda: self._set_effect("pixel"))
        sc("F", lambda: self._set_effect("blur"))
        sc("H", lambda: self._set_effect("black"))
        sc("[", lambda: self._nudge_brush(-3))
        sc("]", lambda: self._nudge_brush(3))
        sc("Left", lambda: self._nudge_or_switch(-1))
        sc("Right", lambda: self._nudge_or_switch(1))
        sc("Ctrl+Up", self.prev_folder)
        sc("Ctrl+Down", self.next_folder)

    def _typing(self) -> bool:
        """焦点在文字输入控件里时，单键快捷键不应抢键。"""
        w = QApplication.focusWidget()
        return isinstance(w, (QPlainTextEdit, QLineEdit, QSpinBox, QComboBox))

    # ---------------------------------------------------------------- 交互

    def _set_controls_enabled(self, on: bool):
        for w in (self.b_brush, self.b_rect, self.b_eraser, self.b_text, self.b_mask,
                  self.b_pixel, self.b_blur, self.b_black,
                  self.sl_brush, self.sp_brush, self.sl_block, self.sp_block,
                  self.sl_blur, self.sp_blur, self.sl_feather, self.sp_feather,
                  self.b_layer_add, self.b_layer_up, self.b_layer_down, self.b_layer_del,
                  self.btn_batch, self.btn_export, self.g_comic):
            w.setEnabled(on)
        self.draft_save.setEnabled(on)
        self.draft_as.setEnabled(on)
        self.g_text.setEnabled(on)
        self.btn_prev.setEnabled(on)
        self.btn_next.setEnabled(on)
        self._sync_quick()

    def _toggle_focus_view(self):
        self._focus_view = not self._focus_view
        self.b_focus.setChecked(self._focus_view)
        self.left_panel.setVisible(not self._focus_view)
        self.right_panel.setVisible(not self._focus_view)
        self._fit_split()
        self.empty.setGeometry(self.canvas.rect())
        self.canvas.setFocus()
        if self._focus_view:
            self._status("按 F11 恢复两侧面板")

    def _focus_search(self):
        if self._focus_view:
            self._toggle_focus_view()
        self.search.setFocus()
        self.search.selectAll()

    def _open_search_result(self):
        if not self._visible_rows:
            self._status("没有匹配的图片，按 Esc 清空搜索")
            return
        if self.index not in self._visible_rows:
            self._load_index(min(self._visible_rows))
        if self.index in self._visible_rows:
            self.canvas.setFocus()

    def _tab_changed(self, page):
        if page == 0 and self.canvas.tool == "text":
            self._set_tool(self._last_paint_tool)
        elif page == 1 and self.canvas.tool != "text":
            self._set_tool("text")

    def _sync_quick(self, *_):
        c = self.canvas
        lettering = bool(c.scene().selectedItems())
        if not lettering:
            self._sync_manga_panel(None)
            self.ink_controls.hide()
            self.b_letters.setEnabled(False)
            self.accent_panel.hide()
            self._show_accent_actions(False)
        selected = bool(c.mask_editor.selected or lettering)
        self.txt_content.setReadOnly(not lettering)
        self.txt_content.setPlaceholderText("输入要嵌的文字…" if lettering else "先新建文字或选择画布上的文字")
        if not lettering and self.txt_content.toPlainText():
            self.txt_content.blockSignals(True)
            self.txt_content.clear()
            self.txt_content.blockSignals(False)
        for i, b in enumerate(self.quick_buttons):
            b.setEnabled(bool(self._copied and c.base_img is not None) if i == 1 else selected)

    def _capture_object(self):
        c = self.canvas
        c.mask_editor.finish()
        if c.mask_editor.selected:
            return c.src_path, c.base_img.size, "mask", c.mask_editor.selected.copy()
        items = [t for t in reversed(c.layer_stack()) if isinstance(t, StrokeTextItem) and t.isSelected()]
        if items:
            return c.src_path, c.base_img.size, "text", [(t.to_dict(), t._scene_center()) for t in items]
        self._status("先选择文字、爱心或黑幕")

    def copy_object(self):
        captured = self._capture_object()
        if captured:
            self._copied = captured
            self._sync_quick()
            self._status("已复制，可切换图片后按 Ctrl+V 粘贴")

    def duplicate_object(self):
        captured = self._capture_object()
        if captured:
            self._paste(captured)

    def paste_object(self):
        if self._copied and self.canvas.base_img is not None:
            self._paste(self._copied)
        else:
            self._status("先在画布上选中对象并按 Ctrl+C")

    def _paste(self, captured):
        self._close_editor_on_view_change()
        c = self.canvas
        c._end_peek()
        c.mask_editor.finish()
        origin, (ow, oh), kind, data = captured
        w, h = c.base_img.size
        sx, sy = w / ow, h / oh
        k = min(sx, sy)
        offset = min(18 / c.zoom_factor(), min(w, h) * .06) if origin == c.src_path else 0

        def position(x, y):
            x, y = x * sx, y * sy
            return QPointF(x + (offset if x + offset < w else -offset),
                           y + (offset if y + offset < h else -offset))

        if kind == "mask":
            self._set_tool("mask")
            ml = c.active_mosaic
            if not ml.item.isVisible():
                ml = c.add_mosaic_layer()
            else:
                c.snapshot()
            stroke = data.copy()
            frame = MaskFrame.from_stroke(stroke)
            at = position(frame.x, frame.y)
            if k != 1 or sx != sy:
                # 先把原笔迹移入新图的坐标系，避免小图采样时把旧图右下角的笔迹裁掉。
                stroke.points = [(x * sx, y * sy) for x, y in stroke.points]
                stroke.radius = core.stroke_radius(k * stroke.radius)
            stroke.placement = (at.x(), at.y(), max(1., frame.width * sx),
                                max(1., frame.height * sy), frame.angle)
            ml.strokes.append(stroke)
            c.mask_editor.select(ml, len(ml.strokes) - 1)
            c.mask_editor.changed()
        else:
            self._set_tool("text")
            c.snapshot()
            c.scene().clearSelection()
            for props, center in data:
                style = dict(props)
                if k != 1:
                    style["size"] = max(8, min(400, round(style["size"] * k)))
                    style["stroke_w"] = min(20, style["stroke_w"] * k)
                    for key in ("box_w", "box_h", "bubble_w", "bubble_pad"):
                        style[key] *= k
                item = StrokeTextItem.from_dict(style)
                item.setPos(position(center.x(), center.y()) - item.transformOriginPoint())
                item.setZValue(c._next_text_z())
                item.on_change = c._on_text_geometry_changed
                c.scene().addItem(item)
                c.texts.append(item)
                item.setSelected(True)
            c.notify_text_changed(item)
            c.text_selected.emit(c.selected_text())
        c.setFocus()
        self._status("已添加副本，拖动可调整位置。Ctrl+Z 撤销。")

    def center_object(self):
        c = self.canvas
        if not c.base_img:
            return
        w, h = c.base_img.size
        if c.mask_editor.selected:
            c.mask_editor.modify(x=w/2, y=h/2)
        elif c.selected_text():
            item = c.selected_text()
            if item.accent_index is not None:
                center = item._accent_bases[item.accent_index].boundingRect().center()
                move = item.mapFromScene(QPointF(w/2, h/2)) - center
                c.modify_accent(dx=move.x(), dy=move.y())
                c.setFocus()
                return
            bounds = QRectF()
            for t in c.texts:
                if t.isSelected():
                    bounds = bounds.united(t.mapRectToScene(t._body))
            c.move_texts(w/2 - bounds.center().x(), h/2 - bounds.center().y())
        c.setFocus()

    def delete_object(self):
        if self.canvas.mask_editor.selected:
            self.canvas.mask_editor.modify(remove=True)
        else:
            self.canvas.delete_selected_text()
        self.canvas.setFocus()

    def _nudge_or_switch(self, direction):
        if self.canvas.mask_editor.selected:
            self.canvas.mask_editor.modify(dx=direction)
        elif self.canvas.tool == "text" and self.canvas.selected_text():
            self.canvas.move_texts(direction, 0)
        elif direction < 0:
            self.prev_image()
        else:
            self.next_image()

    def _sync_mask_panel(self, stroke):
        self.mask_panel.setVisible(stroke is not None)
        if stroke:
            frame = MaskFrame.from_stroke(stroke)
            values = [(self.mask_angle, frame.angle), (self.mask_soft, stroke.feather)]
            values.extend((spin, getattr(frame, name)) for name, spin in self.mask_dims.items())
            for spin, value in values:
                spin.blockSignals(True)
                spin.setValue(round(value))
                spin.blockSignals(False)

    def _update_paint_hint(self):
        hints = {
            "brush": "左键涂抹  ·  按住右键临时擦除\n滚轮缩放  ·  Ctrl + 滚轮调半径\n按住反引号对比原图  ·  0 适应窗口",
            "eraser": "左键擦除当前打码层  ·  1 返回笔刷\nCtrl + 滚轮或 [ ] 调半径\n中键拖动画布  ·  0 适应窗口",
            "rect": "拖出矩形  ·  右键或 Esc 取消\n按住 Alt 可在黑幕上再画一块\nH 切换黑幕  ·  V 调整黑幕",
            "mask": "拖动内部移动，方点缩放，圆点旋转\n按住 Shift 等比缩放或吸附角度\n方向键微调  ·  Delete 删除黑幕",
        }
        self.paint_hint.setText(hints[self._last_paint_tool])

    def _set_tool(self, tool: str, from_hotkey: bool = False):
        if from_hotkey and self._typing():
            return
        self.b_brush.setChecked(tool == "brush")
        self.b_rect.setChecked(tool == "rect")
        self.b_eraser.setChecked(tool == "eraser")
        self.b_text.setChecked(tool == "text")
        self.b_mask.setChecked(tool == "mask")
        self.canvas.set_tool(tool)
        if tool != "text":
            self._last_paint_tool = tool
            self._update_paint_hint()
        if not self._in_layer_click:
            self.tabs.setCurrentIndex(1 if tool == "text" else 0)
        tips = {
            "mask": "点选黑幕，拖动内部移动，方点缩放，圆点旋转。Shift 等比或吸附 15°，Delete 删除",
            "brush": "左键涂抹，右键临时擦除。Ctrl + 滚轮调半径。",
            "rect": "框选打码：按住左键拖拽矩形，松手打码（右键/Esc 取消）",
            "eraser": "橡皮擦：局部擦除当前打码层的马赛克（[ / ] 调大小）",
            "text": "嵌字：双击空白处新建文字，双击文字就地修改",
        }
        self._status(tips.get(tool, ""))
        # 切换工具后，空格和方向键直接操作画布。
        self.canvas.setFocus()

    def _set_effect(self, effect: str):
        if self.canvas.tool in ("mask", "text", "eraser"):
            self._set_tool("rect")
        self.tabs.setCurrentIndex(0)
        if effect != "black":
            self.canvas.mask_editor.clear()
        self.canvas.effect = effect
        self.b_pixel.setChecked(effect == "pixel")
        self.b_blur.setChecked(effect == "blur")
        self.b_black.setChecked(effect == "black")
        self.canvas.setFocus()
        soft_note = ""
        if effect == "black" and int(self.canvas.feather) == 0:
            # 选「羽化黑幕」时如果羽化还是 0（硬边），默认给 60% 的柔和边缘；想要硬黑块把羽化拉回 0 即可
            self.sl_feather.setValue(60)
            soft_note = "（已把羽化调到 60%，拉回 0 就是硬边黑块）"
        if effect != "black":
            self._warm_timer.start()
        self._schedule_save()
        self._status({"pixel": "当前：块状马赛克",
                      "blur": "当前：高斯模糊",
                      "black": "调「新笔迹羽化」控制黑幕边缘，按 V 调整画好的黑幕" + soft_note}.get(effect, "当前：" + effect))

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
        self._status(f"笔刷屏幕半径 {v} px")

    def _status(self, text: str):
        self.statusBar().showMessage(text, 4000)

    # ---------------------------------------------------------------- 图层面板

    def _layer_label(self, it) -> str:
        if isinstance(it, StrokeTextItem):
            t = it.text.replace("\n", " ").strip()
            if not t:
                return "T   ❤ 末尾爱心" if getattr(it, "heart_end", False) else "T   （空文字）"
            return "T   " + ((t[:12] + "…") if len(t) > 12 else t)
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
        stack = self.canvas.layer_stack()
        if target not in stack:
            target = None
        if self.canvas.mask_editor.selected:
            target = self.canvas.mask_editor.layer.item
        if target is None and self.canvas.active_mosaic is not None:
            target = self.canvas.active_mosaic.item
        cur = -1
        for i, it in enumerate(stack):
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
            self._sync_manga_panel(None)
            self.accent_panel.hide()
            self.b_fit_box.blockSignals(True)
            self.b_fit_box.setChecked(False)
            self.b_fit_box.blockSignals(False)
            self.b_fit_box.setEnabled(False)
            self.sp_chars.setEnabled(True)
            self.sp_chars.setToolTip("")
            self._set_scale_enabled(True)
            return
        self._set_tool("text")
        self._sync_style_panel(item)

    def _build_accent_panel(self):
        self.accent_panel = QWidget()
        rows = QVBoxLayout(self.accent_panel)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(5)
        top = QHBoxLayout()
        top.setSpacing(5)
        self.cb_accent = QComboBox()
        self.cb_accent.addItems(("整组", "左心", "右心", "下心"))
        self.cb_accent.setToolTip("按初始位置选择爱心，移出文字框或隐藏后仍可选取。")
        self.cb_accent.currentIndexChanged.connect(self._choose_accent)
        top.addWidget(self.cb_accent)
        self.accent_tip = QLabel("拖小爱心移动，拖白点缩放")
        self.accent_tip.setObjectName("hint")
        self.accent_tip.setWordWrap(True)
        top.addWidget(self.accent_tip, 1)
        self.lbl_accent_size = QLabel("大小")
        top.addWidget(self.lbl_accent_size)
        self.sp_accent_size = QSpinBox()
        self.sp_accent_size.setRange(0, hearts.MAX_SIZE)
        self.sp_accent_size.setSuffix("%")
        self.sp_accent_size.setSpecialValueText("隐藏")
        self.sp_accent_size.setToolTip("相对这颗心的原始大小，设为 0 隐藏")
        self.sp_accent_size.valueChanged.connect(lambda v: self.canvas.modify_accent(percent=v))
        top.addWidget(self.sp_accent_size, 1)
        self.b_accent_reset = QPushButton("复位")
        self.b_accent_reset.setObjectName("mini")
        self.b_accent_reset.setFixedHeight(26)
        self.b_accent_reset.setToolTip("仅恢复这颗心的默认大小和位置")
        self.b_accent_reset.clicked.connect(lambda: self.canvas.modify_accent(reset=True))
        top.addWidget(self.b_accent_reset)
        rows.addLayout(top)
        self.accent_offsets = QWidget()
        offsets = QHBoxLayout(self.accent_offsets)
        offsets.setContentsMargins(0, 0, 0, 0)
        offsets.setSpacing(5)
        self.sp_accent_x, self.sp_accent_y = QSpinBox(), QSpinBox()
        for axis, spin in (("X", self.sp_accent_x), ("Y", self.sp_accent_y)):
            spin.setToolTip("相对默认位置的偏移，单位为图片像素。坐标轴随文字旋转。")
            offsets.addWidget(QLabel(axis))
            offsets.addWidget(spin, 1)
        for spin in (self.sp_accent_size, self.sp_accent_x, self.sp_accent_y):
            spin.setKeyboardTracking(False)
            spin.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.sp_accent_x.valueChanged.connect(lambda v: self.canvas.modify_accent(dx=v))
        self.sp_accent_y.valueChanged.connect(lambda v: self.canvas.modify_accent(dy=v))
        rows.addWidget(self.accent_offsets)
        self.accent_panel.hide()
        return self.accent_panel

    def _choose_accent(self, index):
        self.canvas.finish_accent()
        item = self.canvas.selected_text()
        if not item or not item._accent_paths:
            return
        item.accent_index = index - 1 if index > 0 else None
        item.update()
        self._sync_accent_panel(item)
        self.canvas.setFocus()

    def _show_accent_actions(self, active):
        delete = self.quick_buttons[3]
        delete.setText("隐藏" if active else "删除")
        delete.setToolTip("隐藏这颗心，调整大小或点「复位」即可恢复  Delete"
                          if active else "只删除选中的对象  Delete")

    def _sync_accent_panel(self, item):
        self._show_accent_actions(bool(item and item.isSelected() and item.accent_index is not None))
        if not item or not item._accent_paths or not item.isSelected():
            self.accent_panel.hide()
            return
        i = item.accent_index
        self.accent_tip.setVisible(i is None)
        for w in (self.lbl_accent_size, self.sp_accent_size, self.b_accent_reset, self.accent_offsets):
            w.setVisible(i is not None)
        previous = self.cb_accent.blockSignals(True)
        self.cb_accent.setCurrentIndex(0 if i is None else i + 1)
        self.cb_accent.blockSignals(previous)
        if i is not None:
            sx, sy = hearts.unit(item)
            for spin, v, unit in zip((self.sp_accent_x, self.sp_accent_y, self.sp_accent_size),
                                     hearts.pixels(item, i), (sx, sy, None)):
                previous = spin.blockSignals(True)
                if unit is not None:
                    limit = int(hearts.MAX_OFFSET * unit)
                    spin.setRange(-limit, limit)
                spin.setValue(round(v))
                spin.blockSignals(previous)
        self.accent_panel.show()

    def _sync_style_panel(self, item):
        """把选中文字的属性同步到右侧控件（不触发回写）。"""
        self._panel_before = (item, item.text, item.glyph_edits) if self.txt_content.hasFocus() else None
        widgets = (self.txt_content, self.cb_font, self.sp_size, self.sp_chars,
                   self.ck_bold, self.sp_stroke, self.sp_rot, self.cb_bubble,
                   self.cb_tail, self.b_h, self.b_v, self.cb_fill,
                   self.cb_heart_style, self.sp_heart_size, self.b_heart_end,
                   self.b_fit_box, self.sp_scale_x, self.sp_scale_y, self.ck_hand, self.ck_accents,
                   self.ck_ink, self.sp_tilt, self.sp_spacing)
        for w in widgets:
            w.blockSignals(True)
        self.b_fit_box.setEnabled(True)
        self.b_fit_box.setChecked(bool(getattr(item, "fit_box", False)))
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
        self.cb_fill.setCurrentIndex(max(0, self.cb_fill.findData(getattr(item, "fill_mode", "solid"))))
        self.cb_heart_style.setCurrentIndex(
            max(0, self.cb_heart_style.findData(getattr(item, "heart_style", "emoji"))))
        try:
            self.sp_heart_size.setValue(int(round(float(getattr(item, "heart_size", 100)))))
        except (TypeError, ValueError):
            self.sp_heart_size.setValue(100)
        self.b_heart_end.setChecked(bool(getattr(item, "heart_end", False)))
        self.ck_hand.setChecked(item.hand)
        self.ck_ink.setChecked(item.brush_ink)
        self.ck_ink.setEnabled(item.hand)
        self.ink_controls.load(item.ink_kind, item.ink_flow, item.ink_seed)
        self.ink_controls.setVisible(item.hand and item.brush_ink)
        self.b_letters.setEnabled(bool(item._char_paths))
        self.ck_accents.setChecked(item.accents)
        self.sp_tilt.setEnabled(item.hand)
        self.sp_tilt.setValue(item.tilt)
        self.sp_spacing.setValue(item.spacing)
        for sp, attr in ((self.sp_scale_x, "scale_x"), (self.sp_scale_y, "scale_y")):
            try:
                pct = int(round(float(getattr(item, attr, 1.0)) * 100))
            except (TypeError, ValueError):
                pct = 100
            sp.setValue(max(sp.minimum(), min(sp.maximum(), pct)))
        for w in widgets:
            w.blockSignals(False)
        fit_on = bool(getattr(item, "fit_box", False))
        self.sp_chars.setEnabled(not fit_on)
        self.sp_chars.setToolTip("「拖框重排」时按框宽（横排）/框高（竖排）自动决定每行/每列字数，无需手填" if fit_on else "")
        self._set_scale_enabled(not fit_on)
        self.lbl_chars.setText("每列字数" if item.vertical else "每行字数")
        self._sync_chars_spin(item)
        self._sync_accent_panel(item)
        self._sync_manga_panel(item)

    def _mini_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("sectionTitle")
        return lbl

    def _font_quick_btn(self, short: str, fam: str, tip_prefix: str = "") -> QPushButton:
        """字体快捷按钮：按钮文字直接用该字体渲染，点一下切换字体。"""
        b = QPushButton(short)
        b.setObjectName("mini")
        b.setFixedHeight(23)
        b.setStyleSheet(f"QPushButton{{padding:1px 6px; font-family:'{fam}';}}")
        b.setToolTip(f"{tip_prefix}切换为 {fam}")
        b.clicked.connect(lambda _=False, f=fam: self.cb_font.setCurrentFont(QFont(f)))
        return b

    def _build_manga_controls(self):
        rows = QVBoxLayout()
        rows.setSpacing(5)
        picker = QHBoxLayout()
        picker.setSpacing(4)
        self.b_manga = QPushButton()
        self.b_manga.setObjectName("mangaPicker")
        self.b_manga.setIcon(ui.icon("manga"))
        self.b_manga.setIconSize(QSize(22, 22))
        self.b_manga.setFixedHeight(36)
        self.b_manga.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.b_manga.setToolTip("预览所有日漫字效。选中文字后可以就地试换，未选中时可输入台词新建。")
        self.b_manga.clicked.connect(self._open_manga_gallery)
        picker.addWidget(self.b_manga, 1)
        self.b_manga_prev, self.b_manga_next = QPushButton("‹"), QPushButton("›")
        for button, step, tip in ((self.b_manga_prev, -1, "上一款字效"), (self.b_manga_next, 1, "下一款字效")):
            button.setObjectName("mangaSwitch")
            button.setToolTip(tip)
            button.setFixedSize(29, 36)
            button.clicked.connect(lambda checked=False, d=step: self._cycle_manga(d))
            picker.addWidget(button)
        self.b_words = QPushButton("＋ 拟声词库")
        self.b_words.setObjectName("soundPicker")
        self.b_words.setFixedHeight(36)
        self.b_words.setToolTip(f"搜索 {len(WRITINGS)} 种中日文写法，选字效后新建独立文字层。保留已选台词。")
        self.b_words.clicked.connect(lambda: self._open_manga_gallery(from_library=True))
        picker.addWidget(self.b_words)
        rows.addLayout(picker)
        self.manga_options = QWidget()
        row = QHBoxLayout(self.manga_options)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(QLabel("强度"))
        self.sp_manga_amount = QSpinBox()
        self.sp_manga_amount.setRange(0, manga.MAX_AMOUNT)
        self.sp_manga_amount.setSingleStep(10)
        self.sp_manga_amount.setSuffix("%")
        self.sp_manga_amount.setToolTip("调节字形变化、阴影和装饰。设为 0 会保留基本字色、描边与排版。")
        self.sp_manga_amount.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.sp_manga_amount.valueChanged.connect(lambda value: self._modify_manga(manga_amount=value))
        row.addWidget(self.sp_manga_amount, 1)
        self.ck_manga_marks = QCheckBox("装饰")
        self.ck_manga_marks.setToolTip("单独开关颤线、速度线、星光、傍点等。小爱心由「点缀爱心」控制。")
        self.ck_manga_marks.toggled.connect(lambda value: self._modify_manga(manga_marks=value))
        row.addWidget(self.ck_manga_marks)
        self.b_clear_manga = QPushButton("去特效")
        self.b_clear_manga.setObjectName("mini")
        self.b_clear_manga.setFixedHeight(26)
        self.b_clear_manga.setToolTip("去掉日漫特效，保留文字、字体、颜色、排版和爱心")
        self.b_clear_manga.clicked.connect(lambda: self._modify_manga(manga_style=""))
        row.addWidget(self.b_clear_manga)
        rows.addWidget(self.manga_options)
        self._sync_manga_panel(None)
        return rows

    def _sync_manga_panel(self, item):
        style = manga.LOOKS.get(item.manga_style) if item else None
        self.b_manga.setText(style.name if style else f"日漫字效 · {len(manga.STYLES)} 款")
        for widget in (self.b_manga_prev, self.b_manga_next, self.manga_options):
            widget.setVisible(style is not None)
        if style:
            self.sp_manga_amount.blockSignals(True)
            self.ck_manga_marks.blockSignals(True)
            self.sp_manga_amount.setValue(item.manga_amount)
            self.ck_manga_marks.setChecked(item.manga_marks)
            self.ck_manga_marks.blockSignals(False)
            self.sp_manga_amount.blockSignals(False)

    def _edit_letters(self):
        c = self.canvas
        self._close_editor_on_view_change()
        c.finish_accent()
        item = c.selected_text()
        if not item or not item._char_paths:
            return
        dialog = glyphs.LetterDialog(self, item)
        try:
            if dialog.exec() != QDialog.Accepted or dialog.item.glyph_edits == item.glyph_edits:
                return
            c.snapshot()
            item.set_glyph_edits(dialog.item.glyph_edits)
            c.notify_text_changed(item)
            self._dirty()
            self._status("已应用逐字排版。Ctrl+Z 可撤销本次调整。")
        finally:
            dialog.deleteLater()
            c.setFocus()

    def _change_ink(self):
        item = self.canvas.selected_text()
        if not item or not item.hand or not item.brush_ink:
            return
        self._modify_manga(**self.ink_controls.options())
        self.canvas.set_default_text_style(ink_kind=item.ink_kind, ink_flow=item.ink_flow)
        self._schedule_save()
        if ink.enabled(item):
            pen, flow = ink.profile(item)
            self._status(f"{ink.PENS[pen]}  ·  {ink.FLOWS[flow]}  ·  笔迹 {item.ink_seed+1:02d}    Ctrl+Z 可撤销")
        else:
            self._status("已切换为旧版笔触与排版")

    def _modify_manga(self, **changes):
        c = self.canvas
        item = c.selected_text()
        if not item or not any(getattr(item, k) != v for k, v in changes.items()):
            return
        c.finish_accent()
        c.snapshot()
        center = item._scene_center()
        item.set_style(**changes)
        item.setPos(center - item.transformOriginPoint())
        self._sync_manga_panel(item)
        self._sync_accent_panel(item)
        self._sync_chars_spin(item)
        c.notify_text_changed(item)
        self._dirty()

    def _cycle_manga(self, delta):
        item = self.canvas.selected_text()
        if item and item.manga_style in manga.LOOKS:
            keys = tuple(manga.LOOKS)
            self._comic_preset(keys[(keys.index(item.manga_style)+delta) % len(keys)])

    def _open_manga_gallery(self, *, from_library=False):
        if self.canvas.base_img is None:
            self._status("先打开一张图片")
            return
        self._close_editor_on_view_change()
        current = None if from_library else self.canvas.selected_text()
        if current and current._heart_paths and not current._char_paths:
            current = None
        favorites_before = self.word_favorites.copy()
        gallery = None
        try:
            if from_library:
                word = choose_word(self, self.word_favorites)
                if not word:
                    return
            gallery = MangaGallery(self, StrokeTextItem, current, self.word_favorites)
            if from_library:
                gallery._use_word(word)
            if gallery.exec() == QDialog.Accepted and gallery.choice:
                self._comic_preset(gallery.choice, phrase=gallery.phrase(), vertical=gallery.vertical,
                                   palette=gallery.palette_key, new_layer=from_library,
                                   ink_options=gallery.ink_controls.options())
        finally:
            if gallery is not None:
                gallery.deleteLater()
            if self.word_favorites != favorites_before:
                self._schedule_save()
            self.canvas.setFocus()

    def _sound_anchor(self, item, visible):
        """以可见画布为界，先避开已有文字，再选离中心最近的位置。"""
        gap = min(visible.width(), visible.height()) * .025
        used = [t.mapRectToScene(t.content_bounds()).adjusted(-gap, -gap, gap, gap)
                for t in self.canvas.texts if t.isVisible()]
        box = item.content_bounds()
        center = visible.center()
        if not used:
            return center + item.transformOriginPoint() - box.center()
        dx = max(0., (visible.width() - box.width()) / 2 - gap)
        dy = max(0., (visible.height() - box.height()) / 2 - gap)

        def score(point):
            rect = box.translated(point - box.center())
            overlap = sum(part.width() * part.height() for obstacle in used
                          if not (part := rect.intersected(obstacle)).isEmpty())
            return overlap, (point - center).manhattanLength()

        offsets = (0, 1, -1, 2, -2, 3, -3, 4, -4)
        points = (center + QPointF(dx * x / 4, dy * y / 4) for y in offsets for x in offsets)
        return min(points, key=score) + item.transformOriginPoint() - box.center()

    def _comic_preset(self, kind, *, phrase=None, vertical=None, palette=None, new_layer=False,
                      ink_options=None):
        """有选区时就地换样式；空白处插入示例。散落的心每颗都是独立图层。"""
        c = self.canvas
        if c.base_img is None:
            self._status("先打开一张图片")
            return
        self._close_editor_on_view_change()
        c.finish_accent()
        c._end_peek()
        c.mask_editor.clear()
        self._set_tool("text")
        visible = c.mapToScene(c.viewport().rect()).boundingRect().intersected(
            QRectF(0, 0, *c.base_img.size))
        if visible.isEmpty():
            visible = QRectF(0, 0, *c.base_img.size)
        center = visible.center()
        unit = min(visible.width(), visible.height())
        current = None if new_layer else c.selected_text()
        # 刚插入的独立爱心会自动选中，随后添加台词时保留这颗装饰。
        if current and current._heart_paths and not current._char_paths:
            current = None
        c.snapshot()

        def insert(item, at, angle=0):
            item.setZValue(c._next_text_z())
            item.setRotation(angle)
            item.setPos(at - item.transformOriginPoint())
            item.on_change = c._on_text_geometry_changed
            c.scene().addItem(item)
            c.texts.append(item)

        if kind in ("trail", "solid", "outline"):
            # 相对当前视口布局，离开选中状态后可逐个挪动、调色和旋转。
            decorations = [
                ("♥", .052, -.192, .035, -19), ("♡", -.024, -.116, .079, -29),
                ("♥", .012, -.026, .033, -17), ("♡", .091, .042, .065, -11),
                ("♥", -.02, .096, .027, -28), ("♡", .055, .194, .066, -22),
            ] if kind == "trail" else [("♡" if kind == "outline" else "♥", 0, 0, .088, -18)]
            for ch, dx, dy, size, angle in decorations:
                item = StrokeTextItem(text=ch, size=max(12, min(400, round(size*unit))),
                                      heart_style="sketch", heart_color="#F873B1", stroke_w=0,
                                      bubble_w=0, bold=False)
                insert(item, center + QPointF(dx*unit, dy*unit), angle)
            tip = "爱心已添加，可单独拖动、缩放、旋转。按 Ctrl+Z 可撤销本次添加。"
        elif kind in manga.LOOKS:
            selected = manga.LOOKS[kind]
            text = current.text if current and current.text.strip() else (phrase or selected.sample)
            if vertical is None:
                vertical = current.vertical if current else True
            per = max(7, min(80, math.ceil(math.sqrt(len(text)))))
            size = current.size if current else max(8, min(400, round(unit * min(.12, .81/per))))
            if palette is None:
                palette = current.manga_palette if current and current.manga_style else "original"
            if ink_options is None and current and (current.brush_ink or current.manga_style):
                ink_options = dict(ink_kind=current.ink_kind, ink_flow=current.ink_flow,
                                   ink_seed=current.ink_seed)
            style = manga.preset(kind, size, vertical, palette, **(ink_options or {}))
            if current:
                item = current
                anchor = item._scene_center()
                # 保留已微调的爱心、原有气泡、文字框、旋转和拉伸比例。
                if item.accent_edits != hearts.DEFAULT:
                    style["accents"] = item.accents
                item.set_style(text=text, **style)
                item.setPos(anchor - item.transformOriginPoint())
            else:
                item = StrokeTextItem(text=text, size=size, chars=per, bubble_w=0, **style)
                at = self._sound_anchor(item, visible) if new_layer or phrase in WRITINGS else center
                insert(item, at)
            tip = f"已套用「{selected.name}」。双击改字，点 ‹ › 换款，可在「文字」里换笔型、排版和笔迹。"
        else:
            sample = {"mist": "抱歉，\n花了这么久，\n我回来的时候\n有点迷路了，\n哈哈",
                      "speech": "正好，\n我也想让内务部\n看看这个呢~", "pink": "哦？"}[kind]
            pink = kind == "pink"
            size = current.size if current else max(8, min(400, round(unit * (.115 if pink else .059))))
            family = "Microsoft YaHei"
            if pink:
                fonts = load_bundled_fonts()
                if QFontDatabase.hasFamily("Yozai"):
                    family = "Yozai"
                else:
                    family = "KaiTi" if QFontDatabase.hasFamily("KaiTi") or not fonts else fonts[0][1]
            style = dict(family=family, size=size, color=comic.PINK if pink else "#101012",
                         stroke_color="#FFFFFF", bold=False, fill_mode="solid",
                         stroke_w=min(20, max(1, round(size * .065))) if kind != "speech" else 0,
                         vertical=pink, chars=7, bubble="none" if pink else kind,
                         bubble_fill="#FFFFFF", bubble_w=0, tail="bl" if kind == "speech" else "none",
                         hand=pink, accents=pink, heart_color=comic.PINK, heart_style="sketch",
                         tilt=13, spacing=100, brush_ink=pink,
                         manga_style="", manga_amount=100, manga_marks=True, manga_palette="original",
                         heart_end=False, heart_size=100, scale_x=1., scale_y=1.,
                         fit_box=False, box_w=0., box_h=0.)
            if current:
                item = current
                anchor = item._scene_center()
                item.set_style(**style)
                item.setPos(anchor - item.transformOriginPoint())
            else:
                item = StrokeTextItem(text=sample, **style)
                insert(item, center)
            tip = ("双击改字。拖小爱心移动，拖白色方点缩放，按 Esc 返回整组。"
                   if pink else "双击文字改内容，Shift+Enter 换行。选中文字后可继续调整样式。")
        c.scene().clearSelection()
        item.setSelected(True)
        c.notify_text_changed(item)
        c.text_selected.emit(item)
        c.setFocus()
        self._status(tip)

    def _apply_cute_style(self):
        """一键可爱手写风：内置手写字体 + 桃粉字 + 白色粗描边 + 不加粗（不改文字 / 字号 / 排版）。"""
        item = self.canvas.selected_text()
        if item is not None:
            self.canvas.snapshot()
        bundled = load_bundled_fonts()
        widgets = (self.cb_font, self.ck_bold, self.sp_stroke, self.cb_fill)
        for w in widgets:
            w.blockSignals(True)
        if bundled:
            self.cb_font.setCurrentFont(QFont(bundled[0][1]))
        self.ck_bold.setChecked(False)
        self.sp_stroke.setValue(4)
        idx = self.cb_fill.findData("solid")
        if idx >= 0:
            self.cb_fill.setCurrentIndex(idx)
        for w in widgets:
            w.blockSignals(False)
        style = dict(family=self.cb_font.currentFont().family(), bold=False,
                     stroke_w=4, fill_mode="solid", color="#FF5FA2", stroke_color="#FFFFFF")
        self.canvas.set_default_text_style(**style)
        if item is not None:
            item.set_style(manga_style="", **style)
            self._sync_manga_panel(item)
            self.canvas.notify_text_changed(item)
            self._sync_chars_spin(item)
        self._schedule_save()
        self._status("已套用可爱手写风：手写字体 + 桃粉字 + 白色粗描边 + 不加粗（可再自行微调）")

    def _color_swatches(self, layout, field: str, colors: list[str], stroke: bool = False, tail=None):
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
        if tail is not None:
            row.addWidget(tail)
        layout.addLayout(row)

    def _apply_color(self, field: str, color: str):
        item = self.canvas.selected_text()
        style = {field: color}
        cur_fill = getattr(item, "fill_mode", "") if item else self.canvas.text_style.get("fill_mode", "solid")
        # 点「渐变色」时如果当前还是纯色字，自动切到双色渐变，点了就能看到效果
        if field == "color2" and str(cur_fill) == "solid":
            style["fill_mode"] = "grad"
            self.cb_fill.blockSignals(True)
            idx = self.cb_fill.findData("grad")
            self.cb_fill.setCurrentIndex(idx if idx >= 0 else 0)
            self.cb_fill.blockSignals(False)
        self.canvas.set_default_text_style(**style)
        if item:
            self.canvas.snapshot()
            item.set_style(**style)
            self.canvas.notify_text_changed(item)
        self._schedule_save()
        names = {"color": "字色", "stroke_color": "描边色", "bubble_fill": "气泡色",
                 "bubble_stroke": "气泡边框", "color2": "渐变色", "heart_color": "爱心色"}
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

    def _insert_heart(self):
        """在右侧文字输入框的光标处插入一个爱心符号（会渲染成彩色爱心）。"""
        cur = self.txt_content.textCursor()
        if cur.position() == 0 and cur.selectionStart() == 0 and self.txt_content.toPlainText():
            cur.movePosition(QTextCursor.End)      # 没编辑过时光标默认在开头，追加到末尾更符合习惯
        cur.insertText("♥")
        self.txt_content.setTextCursor(cur)
        self.txt_content.setFocus()
        self._status("已插入爱心 ♥（样式/颜色在「彩色爱心」区调整）")

    def _set_vertical(self, vertical: bool):
        self.b_v.setChecked(vertical)
        self.b_h.setChecked(not vertical)
        self.lbl_chars.setText("每列字数" if vertical else "每行字数")
        self._apply_text()

    def _set_scale_enabled(self, on: bool):
        """「拖框重排」下字号固定不缩放：拉宽/拉长数字框禁用（取消勾选后恢复可编辑）。"""
        for sp, tip in ((self.sp_scale_x, "横向拉伸（拉宽/压窄）：100% = 原比例；也可直接拖文字框左右边手柄"),
                        (self.sp_scale_y, "纵向拉伸（拉长/压扁）：100% = 原比例；也可直接拖文字框上下边手柄")):
            sp.setEnabled(on)
            sp.setToolTip(tip if on else "「拖框重排」下字号固定不变；取消勾选后可在此拉伸字形")

    def _sync_chars_spin(self, item):
        """「拖框重排」时把自动选出的每行/每列字数显示到数字框（此时数字框禁用，仅作显示）。"""
        if item is None:
            return
        if bool(getattr(item, "fit_box", False)):
            per = int(getattr(item, "_fit_per", 0) or 0)
            if per > 0:
                self.sp_chars.blockSignals(True)
                self.sp_chars.setValue(max(self.sp_chars.minimum(), min(self.sp_chars.maximum(), per)))
                self.sp_chars.blockSignals(False)

    def _sync_scale_spins(self, item):
        """把文字当前的拉宽/拉长比例（方框模式下是自动算出的比例）同步到数字框。"""
        if item is None:
            return
        for sp, attr in ((self.sp_scale_x, "scale_x"), (self.sp_scale_y, "scale_y")):
            try:
                pct = int(round(float(getattr(item, attr, 1.0)) * 100))
            except (TypeError, ValueError):
                pct = 100
            pct = max(sp.minimum(), min(sp.maximum(), pct))
            if sp.value() != pct:
                sp.blockSignals(True)
                sp.setValue(pct)
                sp.blockSignals(False)

    def _on_scale_spin_changed(self):
        """拉宽/拉长数字框：普通模式改拉伸比例（拉伸字形）；拖框重排下已禁用。"""
        item = self.canvas.selected_text()
        sx = self.sp_scale_x.value() / 100.0
        sy = self.sp_scale_y.value() / 100.0
        self.canvas.set_default_text_style(scale_x=sx, scale_y=sy)
        if item:
            self.canvas.snapshot()
            item.apply_stretch(sx, sy)
            self._sync_accent_panel(item)
            self.canvas.notify_text_changed(item)
            self._dirty()
            self._update_layer_names()
        self._schedule_save()

    def _toggle_fit_box(self, checked: bool):
        """勾选/取消「拖框重排」：方框模式下拖手柄 = 拉方框，只重排换行，字号保持不变。"""
        item = self.canvas.selected_text()
        if item is None or bool(getattr(item, "fit_box", False)) == bool(checked):
            if item is None:
                self.b_fit_box.blockSignals(True)
                self.b_fit_box.setChecked(False)
                self.b_fit_box.blockSignals(False)
            return
        self.canvas.snapshot()
        item.set_fit_box(bool(checked))
        self._sync_accent_panel(item)
        self.canvas.notify_text_changed(item)
        self._sync_scale_spins(item)
        self._sync_chars_spin(item)
        self.sp_chars.setEnabled(not bool(checked))
        self._set_scale_enabled(not bool(checked))
        if not checked:
            # 关闭时每行/每列字数已写回自动选出的值，同步到面板
            self.sp_chars.blockSignals(True)
            self.sp_chars.setValue(
                max(self.sp_chars.minimum(), min(self.sp_chars.maximum(), int(getattr(item, "chars", 10)))))
            self.sp_chars.blockSignals(False)
        self.sp_chars.setToolTip("「拖框重排」时按框宽（横排）/框高（竖排）自动决定每行/每列字数，无需手填" if checked else "")
        self._dirty()
        self._schedule_save()
        self._status("已开启「拖框重排」：拖边/角手柄拉方框，只改换行/换列，字号保持不变" if checked
                     else "已关闭「拖框重排」：拖手柄变回拉伸字形（拉宽/拉长）")

    def _apply_text(self):
        item = self.canvas.selected_text()
        self.ink_controls.setVisible(bool(item and self.ck_hand.isChecked() and self.ck_ink.isChecked()))
        text = self.txt_content.toPlainText()
        vertical = self.b_v.isChecked()
        bubble = self.cb_bubble.currentData() or "none"
        style = dict(family=self.cb_font.currentFont().family() or "SimHei",
                     size=self.sp_size.value(), chars=self.sp_chars.value(),
                     bold=self.ck_bold.isChecked(), stroke_w=self.sp_stroke.value(),
                     vertical=vertical, bubble=bubble,
                     hand=self.ck_hand.isChecked(), accents=self.ck_accents.isChecked(),
                     brush_ink=self.ck_ink.isChecked(),
                     tilt=self.sp_tilt.value(), spacing=self.sp_spacing.value(),
                     tail=self.cb_tail.currentData() or "bl",
                     fill_mode=self.cb_fill.currentData() or "solid",
                     heart_style=self.cb_heart_style.currentData() or "emoji",
                     heart_end=self.b_heart_end.isChecked(),
                     heart_size=self.sp_heart_size.value())
        self.canvas.set_default_text_style(**style)
        if item:
            if item.text != text or any(getattr(item, k) != v for k, v in style.items()):
                self.canvas.snapshot()
            else:
                self._schedule_save()
                return
            # 拖框重排下用户主动改字号：方框按比例跟着放大/缩小，框内每行字数不变，
            # 视觉字号严格等于新设定的字号（只有用户改「字号」才会变，其他操作绝不自动改字号）
            if (bool(getattr(item, "fit_box", False))
                    and float(getattr(item, "box_w", 0.0) or 0.0) > 0.01
                    and float(getattr(item, "box_h", 0.0) or 0.0) > 0.01):
                old_sz = float(item.size)
                new_sz = float(style["size"])
                if old_sz > 0.01 and abs(new_sz - old_sz) > 0.01:
                    k = new_sz / old_sz
                    item.box_w = max(6.0, min(20000.0, float(item.box_w) * k))
                    item.box_h = max(6.0, min(20000.0, float(item.box_h) * k))
            if self._panel_before and self._panel_before[0] is item and item.text != text:
                _, original, edits = self._panel_before
                style["glyph_edits"] = glyphs.remap(edits, original, text)
            item.set_style(text=text, **style)
            self.b_letters.setEnabled(bool(item._char_paths))
            self._sync_accent_panel(item)
            self.canvas.notify_text_changed(item)
            self._sync_scale_spins(item)      # 方框模式下改字/改字号会改变自动拉伸比例，刷新数字
            self._sync_chars_spin(item)       # 自动换行选出的每行/每列字数也同步显示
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

    def _reset_scale(self):
        """普通模式：把拉宽/拉长恢复为 100%；拖框重排：把方框恢复为当前字号的文字自然大小（不改字号）。"""
        item = self.canvas.selected_text()
        if item is None:
            self.sp_scale_x.blockSignals(True)
            self.sp_scale_y.blockSignals(True)
            self.sp_scale_x.setValue(100)
            self.sp_scale_y.setValue(100)
            self.sp_scale_x.blockSignals(False)
            self.sp_scale_y.blockSignals(False)
            self.canvas.set_default_text_style(scale_x=1.0, scale_y=1.0)
            self._status("新文字拉伸比例已恢复 100%")
            self._schedule_save()
            return
        if (not bool(getattr(item, "fit_box", False))
                and abs(float(item.scale_x) - 1.0) < 1e-4
                and abs(float(item.scale_y) - 1.0) < 1e-4):
            return
        self.canvas.snapshot()
        for sp in (self.sp_scale_x, self.sp_scale_y):
            sp.blockSignals(True)
            sp.setValue(100)
            sp.blockSignals(False)
        item.reset_stretch()
        self._sync_accent_panel(item)
        self.canvas.set_default_text_style(scale_x=1.0, scale_y=1.0)
        self.canvas.notify_text_changed(item)
        self._sync_scale_spins(item)
        self._sync_chars_spin(item)
        self._dirty()
        self._schedule_save()
        self._status("方框已恢复为文字自然大小（字号不变）" if getattr(item, "fit_box", False)
                     else "已恢复原比例（拉宽 100% · 拉长 100%）")

    def _dirty(self):
        self.lbl_count.setText("")

    # ---------------------------------------------------------------- 可编辑草稿

    def _show_draft(self, path=None):
        self._draft_path = path
        self._draft_keys = {p: self._content_key(state[0]) for p, state in self._edits.items()} if path else {}
        self.setWindowTitle(f"{path.name}   |   {WINDOW_TITLE}" if path else WINDOW_TITLE)
        self.draft_note.setText(f"当前草稿\n{path.name}\n草稿仅记录编辑参数，请保留原图。"
                                if path else "保留本组每张图片的图层和编辑参数。草稿需要配合原图使用。")

    def save_draft(self, save_as=False):
        if not self.files:
            self._status("先打开一组图片")
            return False
        if self.canvas._active or self.canvas._rect_start is not None:
            self._status("请先完成当前笔画")
            return False
        self._save_current_edit()
        path = self._draft_path
        if not path or save_as:
            default = self.files[0].parent / ("漫画草稿" + drafts.SUFFIX)
            chosen, _ = QFileDialog.getSaveFileName(
                self, "保存整组编辑参数，请同时保留原图", str(path or default),
                "打码工坊草稿 (*.mosaic.json)")
            if not chosen:
                return False
            path = Path(chosen)
            if not path.name.lower().endswith(drafts.SUFFIX):
                path = path.with_name(path.name.removesuffix(".json") + drafts.SUFFIX)
                if path.exists() and QMessageBox.question(
                        self, APP_NAME, f"{path.name} 已存在，要替换这份草稿吗？") != QMessageBox.Yes:
                    return False
        try:
            drafts.save(path, self.files, self.index, self._edits, self._source_stamps)
        except (OSError, ValueError, TypeError) as exc:
            QMessageBox.warning(self, APP_NAME, f"未保存草稿\n{exc}")
            return False
        self._show_draft(path)
        self._status(f"已保存 {len(self.files)} 张图片的编辑参数，重新打开时需要原图。")
        return True

    def open_draft(self):
        chosen, _ = QFileDialog.getOpenFileName(
            self, "打开打码工坊草稿", self._last_open_dir, "打码工坊草稿 (*.mosaic.json)")
        if chosen:
            self._read_draft(Path(chosen))

    def _read_draft(self, path):
        if not self._confirm_switch_folder("打开草稿"):
            return False
        try:
            files, index, edits, stamps = drafts.load(path, IMAGE_EXTS, StrokeTextItem().to_dict())
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
            QMessageBox.warning(self, APP_NAME, f"无法打开草稿，保留当前画布。\n{exc}")
            return False
        if not self.load_files(files, index, draft=(edits, stamps)):
            return False
        self._show_draft(path)
        self._cur_dir = files[index].parent
        self._last_open_dir = str(self._cur_dir)
        self._refresh_folders(self._cur_dir)
        self._status(f"已恢复 {len(files)} 张图片，其中 {len(edits)} 张有编辑。")
        return True

    # ---------------------------------------------------------------- 文件

    def open_files(self):
        start_dir = self._last_open_dir if self._last_open_dir and Path(self._last_open_dir).is_dir() else ""
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择图片", start_dir, "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
        if paths and self._confirm_switch_folder("打开其他图片"):
            chosen = [Path(p) for p in paths]
            if not self.load_files(chosen):
                return
            self._cur_dir = chosen[0].parent
            self._last_open_dir = str(self._cur_dir)
            self._schedule_save()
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
            self._status("正在后台统计文件夹图片数…")

    def _cancel_folder_request(self):
        if self._folder_request:
            future, stop, _, _ = self._folder_request
            self._folder_request = None
            stop.set()
            future.cancel()

    def _refresh_folders(self, active_dir: Path, prefill_only: bool = False):
        self._cancel_folder_request()
        if not active_dir or not active_dir.is_dir():
            return
        self._sibling_dirs = []
        self.b_folder_prev.setEnabled(False)
        self.b_folder_next.setEnabled(False)
        self.cb_folder.clear()
        self.cb_folder.addItem(active_dir.name + "   …", active_dir)
        self.cb_folder.setCurrentIndex(0)
        stop = Event()
        future = self._thumb_pool.submit(_folder_counts, active_dir, stop)
        self._folder_request = (future, stop, active_dir, prefill_only)
        self._thumb_timer.start()

    def _finish_folder_request(self):
        future, _, active_dir, prefill_only = self._folder_request
        self._folder_request = None
        if future.cancelled() or future.exception():
            self._status("文件夹统计未完成，可点击刷新重试")
            self.b_folder_refresh.setEnabled(True)
            return
        parent, candidates = future.result()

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
        self._flush_bg_exports()
        self._save_current_edit()
        pending = []
        for p in self._edits.keys() | self._draft_keys.keys():
            current = self._content_key(self._edits[p][0]) if p in self._edits else None
            if self._draft_path and current == self._draft_keys.get(p):
                continue
            if self._draft_path or p not in self._exported:
                pending.append(p)
        if not pending:
            return True
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setIcon(QMessageBox.Question)
        box.setText(f"还有 {len(pending)} 张图片的修改未保存。")
        box.setInformativeText(f"{action}前，可以保存可编辑的草稿。导出的成图会合并图层，不会更新草稿。")
        b_draft = box.addButton("保存草稿", QMessageBox.AcceptRole)
        b_exp = box.addButton("先批量导出", QMessageBox.AcceptRole)
        b_go = box.addButton("直接退出" if action == "关闭程序" else "直接继续", QMessageBox.DestructiveRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is b_draft:
            return self.save_draft()
        if clicked is b_go:
            return True
        if clicked is b_exp:
            # 只认本次批量导出的结果。已有旧导出记录时，取消也必须留在原画布。
            completed = self.open_batch_export()
            return bool(completed) and all(p in completed and p in self._exported for p in pending)
        return False

    def switch_folder(self, folder: Path, warn_empty: bool = False) -> bool:
        if not folder or not folder.is_dir():
            self._status("文件夹不存在")
            return False
        if self._cur_dir == folder and self.files and not warn_empty:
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
        if not self.load_files(files):
            return False
        self._cur_dir = folder
        self._last_open_dir = str(folder)
        self._schedule_save()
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

    def load_files(self, files: list[Path], start: int = 0, draft=None) -> bool:
        files = list(dict.fromkeys(files))
        if not files:
            return False
        # 先确认新组有可显示的图片，避免旧画布被误存到打开失败的路径。
        for offset in range(len(files)):
            row = (start + offset) % len(files)
            try:
                first = _open_image_oriented(files[row])
                break
            except Exception:
                if draft:
                    QMessageBox.warning(self, APP_NAME, f"无法读取草稿的当前图片\n{files[row]}")
                    return False
                continue
        else:
            QMessageBox.warning(self, APP_NAME, "这组文件中没有可读取的图片。")
            return False
        self._flush_bg_exports()
        self._drop_preload()
        self._step_direction = 1
        self.files = files
        self._file_rows = {path: i for i, path in enumerate(files)}
        self.index = -1
        self._edits.clear()
        self._empty_history.clear()
        self._views.clear()
        self._source_stamps = {}
        self._show_draft()
        if draft:
            self._edits.update(draft[0])
            self._source_stamps.update(draft[1])
        self._exported.clear()
        self._export_states.clear()
        self.lbl_count.clear()
        self._output_names = _export_names(files, self.output_root)
        self._thumb_timer.stop()
        self._cancel_folder_request()
        self._thumb_gen += 1
        for fut in self._thumb_pending:
            fut.cancel()
        self._thumb_queue = deque((i, files[i]) for i in range(row, len(files)))
        self._thumb_queue.extend((i, files[i]) for i in range(row))

        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.file_filter.blockSignals(True)
        self.file_filter.setCurrentIndex(0)
        self.file_filter.blockSignals(False)
        self._visible_rows = set(range(len(files)))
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
        self._load_index(row, first)
        if draft:
            self._refresh_file_badges()
        self._sync_quick()
        if self._thumb_queue:
            self._thumb_timer.start()
        return True

    def _drop_preload(self):
        self._preload_target = None
        if self._preload:
            self._preload[1].cancel()
            self._preload = None

    def _schedule_preload(self):
        row = self._next_row(self._step_direction) if self.index >= 0 else None
        self._preload_target = self.files[row] if row is not None else None
        if self._pump_preload():
            self._thumb_timer.start()

    def _pump_preload(self):
        """快速跳图时不堆积解码任务。旧任务已经开始时只记住最后一个目标。"""
        if self._preload:
            path, future = self._preload
            if path == self._preload_target:
                return False
            if not future.done() and not future.cancel():
                return True
            self._preload = None
        if self._preload_target:
            path = self._preload_target
            self._preload = (path, self._thumb_pool.submit(_preload_image, path))
        return False

    def _take_preload(self, path):
        if not self._preload or self._preload[0] != path or not self._preload[1].done():
            return None
        _, future = self._preload
        self._preload = None
        self._preload_target = None
        # 后台失败、图片被替换或超出预算时，沿用普通打开流程和错误提示。
        if future.cancelled() or future.exception():
            return None
        result = future.result()
        if result and drafts.stamp(path) == result[0]:
            return result[1]
        return None

    def _pump_thumbs(self):
        """限制在途请求，切文件夹后忽略旧任务的结果。"""
        if self._folder_request and self._folder_request[0].done():
            self._finish_folder_request()
        for fut, (generation, row) in list(self._thumb_pending.items()):
            if not fut.done():
                continue
            del self._thumb_pending[fut]
            if generation != self._thumb_gen or fut.cancelled() or fut.exception():
                continue
            img = fut.result()
            if not img.isNull():
                icon = QIcon(QPixmap.fromImage(img))
                self.file_list.item(row).setIcon(icon)
                self.thumbnail_ready.emit(row, icon)
        preload_waiting = self._pump_preload()
        while self._thumb_queue and len(self._thumb_pending) < 6:
            row, path = self._thumb_queue.popleft()
            fut = self._thumb_pool.submit(_read_thumbnail, path)
            self._thumb_pending[fut] = (self._thumb_gen, row)
        if not self._thumb_queue and not self._thumb_pending and not self._folder_request and not preload_waiting:
            self._thumb_timer.stop()

    @staticmethod
    def _content_key(state):
        """仅比较影响图像的图层数据，忽略当前选中层及撤销栈。"""
        if not state:
            return None
        layers, _, texts = state
        if not texts and not any(layer["strokes"] for layer in layers):
            return None
        return layers, texts

    def _on_canvas_edited(self):
        if 0 <= self.index < len(self.files):
            self._exported.discard(self.files[self.index])
            self._refresh_file_badge(self.index)
            self.lbl_count.clear()


    def _save_current_edit(self):
        """把当前画布上的打码与文字状态暂存起来，切换图片不会丢失。"""
        if not (0 <= self.index < len(self.files)):
            return
        if self._editing is not None:
            self._close_inline_editor()
        if self.canvas._active is not None:
            self.canvas._commit_brush()
        self.canvas.finish_accent()
        self.canvas.mask_editor.finish()
        cur = self.files[self.index]
        self.canvas._end_peek()
        saved = self.canvas.export_edit_state()
        key = self._content_key(saved[0] if saved else None)
        if saved and (key is not None or self._export_states.get(cur) is not None):
            self._edits[cur] = saved
            self._empty_history.pop(cur, None)
        else:
            self._edits.pop(cur, None)
            if saved:
                self._empty_history[cur] = saved
            else:
                self._empty_history.pop(cur, None)
        if cur in self._export_states and self._export_states[cur] == key:
            self._exported.add(cur)
            self.canvas._dirty = False
        else:
            self._exported.discard(cur)
        self._refresh_file_badge(self.index)

    def _row_edited(self, row):
        path = self.files[row]
        if row == self.index and self.canvas.src_path == path:
            # 当前页的暂存可能还是切图前的内容。擦空已导出的图也需重新导出。
            return (self.canvas._brush_started or self.canvas.has_marks()
                    or self._export_states.get(path) is not None)
        return path in self._edits

    def _refresh_file_badge(self, row: int, update_counts=True):
        path = self.files[row]
        item = self.file_list.item(row)
        if item is None:
            return
        if any(src == path for src, _ in self._bg_futures.values()):
            mark = "… "
        elif path in self._exported:
            mark = "✓ "
        elif self._row_edited(row):
            mark = "● "
        else:
            mark = ""
        item.setText(mark + path.name)
        self._filter_row(row)
        if update_counts:
            self._update_counts()

    def _filter_row(self, row):
        path = self.files[row]
        mode = self.file_filter.currentIndex()
        edited = self._row_edited(row)
        done = path in self._exported
        match = (mode == 0 or mode == 1 and edited and not done or
                 mode == 2 and done or mode == 3 and not edited)
        visible = match and self.search.text().strip().casefold() in path.name.casefold()
        if visible != (row in self._visible_rows):
            self.file_list.item(row).setHidden(not visible)
            if visible:
                self._visible_rows.add(row)
            else:
                self._visible_rows.discard(row)

    def _filter_files(self, *_):
        for row in range(len(self.files)):
            self._filter_row(row)
        self._schedule_preload()
        self._update_counts()
        if self.index in self._visible_rows:
            self.file_list.scrollToItem(self.file_list.item(self.index))

    def _update_counts(self):
        n, shown = len(self.files), len(self._visible_rows)
        self.lbl_files_head.setText(f"文件  {shown} / {n}" if shown != n else f"文件  {n}")
        self.lbl_progress.setText(f"第 {self.index + 1} / {n} 张    已导出 {len(self._exported)} 张" if n else "")

    def _refresh_file_badges(self):
        self.file_list.blockSignals(True)
        for row in range(len(self.files)):
            self._refresh_file_badge(row, update_counts=False)
        self.file_list.blockSignals(False)
        self._update_counts()

    def _load_index(self, i: int, img: Image.Image | None = None):
        if not (0 <= i < len(self.files)):
            return
        path = self.files[i]
        if path in self._edits and path in self._source_stamps:
            try:
                if drafts.stamp(path) != self._source_stamps[path]:
                    raise ValueError("原图已变化，请先恢复原图，避免遮挡位置错位。")
            except (OSError, ValueError) as exc:
                self.file_list.blockSignals(True)
                self.file_list.setCurrentRow(self.index)
                self.file_list.blockSignals(False)
                QMessageBox.warning(self, APP_NAME, f"无法恢复 {path.name}\n{exc}")
                return
        if img is None:
            try:
                img = self._take_preload(path) or _open_image_oriented(path)
            except Exception as e:
                self.file_list.blockSignals(True)
                self.file_list.setCurrentRow(self.index)
                self.file_list.blockSignals(False)
                QMessageBox.warning(self, APP_NAME, f"打不开这张图片：\n{path}\n\n{e}")
                return
        if self.index >= 0 and self.index != i:
            self._step_direction = 1 if i > self.index else -1
            self._save_current_edit()
            previous = self.files[self.index]
            view = self.canvas.manual_view()
            if view is None:
                self._views.pop(previous, None)
            else:
                self._views[previous] = view
        self.index = i
        try:
            stamp = drafts.stamp(path)
            if self._source_stamps.get(path) != stamp:
                self._views.pop(path, None)
                self._empty_history.pop(path, None)
            self._source_stamps[path] = stamp
        except OSError:
            self._views.pop(path, None)
        saved = self._edits.get(path) or self._empty_history.get(path)
        self.canvas.set_image(img, path, saved=saved)
        if path in self._views:
            self.canvas._place_view(*self._views[path])

        self.file_list.blockSignals(True)
        self.file_list.setCurrentRow(i)
        self.file_list.blockSignals(False)
        self._refresh_file_badge(i)
        self.file_list.scrollToItem(self.file_list.item(i))

        self._schedule_preload()
        w, h = self.canvas.base_img.size
        self.lbl_file.setText(f"{path.name if len(path.name) <= 42 else path.name[:24] + '…' + path.name[-15:]}   ·   {w} × {h}")
        self.lbl_file.setToolTip(str(path))
        self.lbl_info.setText("")
        self.lbl_zoom.setText("")
        self._sync_zoom_label()

    def _on_row_changed(self, row: int):
        if row >= 0 and row != self.index:
            self._load_index(row)

    def prev_image(self):
        self._step_image(-1)

    def next_image(self):
        self._step_image(1)

    def _next_row(self, direction):
        for row in range(self.index + direction, len(self.files) if direction > 0 else -1, direction):
            if row in self._visible_rows:
                return row
        return None

    def _step_image(self, direction):
        row = self._next_row(direction)
        if row is not None:
            self._load_index(row)
            return
        self._status("已到当前列表末尾" if direction > 0 else "已到当前列表开头")

    def _sync_zoom_label(self):
        self._on_zoom_changed(self.canvas.zoom_factor())

    def _on_zoom_changed(self, z: float):
        self.lbl_zoom.setText(f"缩放 {z * 100:.0f}%")

    # ---------------------------------------------------------------- 导出

    def _out_dir(self, src: Path) -> Path:
        if self.output_root:
            return self.output_root
        return src.parent / "打码"

    @property
    def masked_only(self):
        return self.export_mode.currentIndex() == 1

    def _sync_output_labels(self):
        dest = self.output_root or "各原图同级的「打码」文件夹"
        subdirs = MOSAIC_SUBDIR if self.masked_only else f"{MOSAIC_SUBDIR} / {CLEAN_SUBDIR}"
        self.lbl_out.setText(f"输出到 {dest}\n子目录  {subdirs}")
        self.b_out_reset.setEnabled(bool(self.output_root))
        self.btn_export.setText("导出成图" if self.masked_only else "导出两份")
        self.btn_export.setToolTip(f"导出到 {subdirs}  Ctrl+S")
        self.export_note.setText("只输出带可见打码层的成图。请先检查遮挡范围，原有的「无信息」文件不会被删除。"
                                 if self.masked_only else "「无信息」保留文字和气泡，但不含黑幕、模糊和马赛克。")

    def _change_export_mode(self, *_):
        # 导出标记只对当前模式和输出目录有效。
        self._flush_bg_exports()
        self._exported.clear()
        self._export_states.clear()
        self._output_names = _export_names(self.files, self.output_root)
        self._sync_output_labels()
        self._refresh_file_badges()
        self.lbl_count.clear()
        self._schedule_save()

    def choose_output(self):
        start_dir = str(self.output_root) if self.output_root and self.output_root.is_dir() else self._last_open_dir
        d = QFileDialog.getExistingDirectory(self, "选择输出目录", start_dir or "")
        if d and Path(d) != self.output_root:
            self.output_root = Path(d)
            self._change_export_mode()

    def _reset_output(self):
        self.output_root = None
        self._change_export_mode()
        self._status("已恢复默认输出目录")

    def open_output(self):
        if self.index < 0:
            return
        self._flush_bg_exports()
        d = self._out_dir(self.files[self.index])
        d.mkdir(parents=True, exist_ok=True)
        os.startfile(str(d))

    @classmethod
    def _clean_original_bytes(cls, src: Path) -> tuple[bytes, str]:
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
            return cls._strip_metadata(buf.getvalue(), suf), suf
        has_alpha = _image_has_transparency(img)
        img.convert("RGBA" if has_alpha else "RGB").save(buf, format="PNG", compress_level=1)
        return cls._strip_metadata(buf.getvalue(), ".png"), ".png"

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
        output_stem: str | None = None,
        masked_only: bool = False,
        protected=(),
    ) -> tuple[Path, Path | None]:
        """线程安全的后台编码与写盘任务（释放 GIL，可多核并行）。"""
        mosaic_dir = out_dir / MOSAIC_SUBDIR
        clean_dir = out_dir / CLEAN_SUBDIR
        mosaic_dir.mkdir(parents=True, exist_ok=True)
        stem = output_stem or src.stem
        mosaic_path = mosaic_dir / f"{stem}.png"
        if masked_only and mosaic_qimg is not None:
            clean_bytes, clean_ext = None, None
        elif clean_qimg is not None:
            clean_bytes = _qimage_to_png_bytes(clean_qimg, has_alpha=has_alpha)
            clean_ext = ".png"
        else:
            clean_bytes, clean_ext = cls._clean_original_bytes(src)
        clean_path = None if masked_only else clean_dir / f"{stem}{clean_ext}"
        if clean_path:
            clean_dir.mkdir(parents=True, exist_ok=True)
        if mosaic_qimg is not None and mosaic_qimg is clean_qimg and clean_bytes is not None:
            mosaic_png = clean_bytes
        elif mosaic_qimg is not None:
            mosaic_png = _qimage_to_png_bytes(mosaic_qimg, has_alpha=has_alpha)
        elif clean_ext == ".png":
            mosaic_png = clean_bytes
        else:
            img = _open_image_oriented(src)
            mode = "RGBA" if _image_has_transparency(img) else "RGB"
            buf = io.BytesIO()
            img.convert(mode).save(buf, format="PNG", compress_level=1)
            mosaic_png = cls._strip_metadata(buf.getvalue(), ".png")

        # 两份先写到各自目标目录的临时文件。编码失败、空间不足时不截断已有成图。
        staged, backup = [], None
        try:
            for target, data in ((mosaic_path, mosaic_png), (clean_path, clean_bytes)):
                if target is None:
                    continue
                if target in protected or target.resolve() in protected or target.resolve() == src.resolve():
                    raise ValueError("输出路径与本组原图冲突，请更换输出目录")
                with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as tmp:
                    staged.append((Path(tmp.name), target))
                    tmp.write(data)
            # 两个目录间无法原子提交。保留第一份旧成图，第二份被占用时回滚第一份。
            if len(staged) == 2 and mosaic_path.exists():
                with tempfile.NamedTemporaryFile(dir=mosaic_dir, suffix=".tmp", delete=False) as tmp:
                    backup = Path(tmp.name)
                shutil.copyfile(mosaic_path, backup)
            staged[0][0].replace(mosaic_path)
            if clean_path:
                try:
                    staged[1][0].replace(clean_path)
                except OSError:
                    if backup:
                        saved, backup = backup, None
                        try:
                            saved.replace(mosaic_path)
                        except OSError as exc:
                            raise OSError(f"旧成图无法还原，已保留在 {saved}") from exc
                    else:
                        mosaic_path.unlink(missing_ok=True)
                    raise
        finally:
            for temp, _ in staged:
                temp.unlink(missing_ok=True)
            if backup:
                backup.unlink(missing_ok=True)
        return mosaic_path, clean_path

    def _record_export(self, src: Path, key):
        self._export_states[src] = key
        current = self.canvas.src_path == src
        if current:
            now = self._content_key(self.canvas._state())
        else:
            saved = self._edits.get(src)
            now = self._content_key(saved[0] if saved else None)
        if key == now and not (current and self.canvas._active):
            self._exported.add(src)
            if current:
                self.canvas._dirty = False
        else:
            self._exported.discard(src)
            if src in self._empty_history:
                self._edits[src] = self._empty_history.pop(src)

    def _on_bg_export_done(self, future: Future):
        job = self._bg_futures.pop(future, None)
        if job is None:  # 切图组或退出前已主动等待并结算
            return
        src, key = job
        try:
            mp, cp = future.result()
        except Exception as exc:
            self._status(f"导出失败：{src.name}")
            QMessageBox.critical(self, APP_NAME, f"后台导出失败：\n{src.name}：{exc}")
        else:
            self._record_export(src, key)
            tail = "（后续修改尚未导出）" if src not in self._exported else ""
            second = f" 与 {cp.parent.name}/{cp.name}" if cp else ""
            self._status(f"已导出 {mp.parent.name}/{mp.name}{second}{tail}")
        self._refresh_file_badge(self._file_rows[src])
        self.lbl_count.setText(f"已导出 {len(self._exported)} / {len(self.files)} 张")

    def _flush_bg_exports(self):
        for future in list(self._bg_futures):
            self._on_bg_export_done(future)

    def export_current(self):
        if self.index < 0 or self.canvas.base_img is None:
            self._status("先打开一张图片")
            return
        if self.canvas._active is not None or self.canvas._rect_start is not None:
            self._status("请先完成当前笔画或框选")
            return
        self._save_current_edit()
        src = self.files[self.index]
        try:
            if src in self._source_stamps and drafts.stamp(src) != self._source_stamps[src]:
                raise ValueError("原图已变化，请先恢复原图或重新打开。")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, APP_NAME, f"无法导出 {src.name}\n{exc}")
            return
        # 同一文件串行保存，旧任务不能覆盖新版本。连续快速保存时限制待编码大图数量。
        for pending, (other, _) in list(self._bg_futures.items()):
            if other == src or pending.done():
                self._on_bg_export_done(pending)
        if len(self._bg_futures) >= self._export_workers:
            self._on_bg_export_done(next(iter(self._bg_futures)))
        out_dir = self._out_dir(src)
        has_alpha = self.canvas.src_has_alpha
        try:
            mosaic_qimg, clean_qimg = self.canvas.export_pair(self.masked_only)
        except (RuntimeError, MemoryError) as exc:
            QMessageBox.warning(self, APP_NAME, f"无法导出图片\n{exc}")
            return

        saved = self._edits.get(src)
        key = self._content_key(saved[0] if saved else None)
        fut = self._export_pool.submit(
            self._encode_and_write_job, src, out_dir, mosaic_qimg, clean_qimg, has_alpha,
            self._output_names[src], self.masked_only, self._file_rows,
        )
        self._bg_futures[fut] = (src, key)
        fut.add_done_callback(self._bg_export_done.emit)
        self._refresh_file_badge(self.index)
        self._status(f"正在后台保存 {src.name}…")

        if self.ck_auto.isChecked() and self.index + 1 < len(self.files):
            self.next_image()

    def open_batch_export(self):
        if not self.files:
            self._status("先打开一组图片")
            return
        if self.canvas._active is not None or self.canvas._rect_start is not None:
            self._status("请先完成当前笔画或框选")
            return
        self._flush_bg_exports()
        self._save_current_edit()
        self._refresh_file_badges()
        dlg = BatchExportDialog(self)
        dlg.exec()
        dlg.deleteLater()
        return dlg.completed

    def export_batch_paths(self, targets: list[Path], on_progress=None, stop_requested=None) -> tuple[int, list[str], Path | None]:
        """流水线 + 多核并行批量导出：主线程只做局部快速合成，PNG 压缩与写盘多核并发。"""
        self._flush_bg_exports()
        self._save_current_edit()
        off = Canvas()
        ok = 0
        errs: list[str] = []
        last_dir: Path | None = None
        pending: dict[Future, tuple[Path, tuple | None]] = {}
        processed = 0

        def progress(path):
            nonlocal processed
            processed += 1
            if on_progress:
                on_progress(processed, path.name)

        def collect_ready():
            nonlocal ok, last_dir
            done, _ = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
            for future in done:
                path, key = pending.pop(future)
                try:
                    mosaic_path, _ = future.result()
                    last_dir = mosaic_path.parent.parent
                    self._record_export(path, key)
                    ok += 1
                except Exception as exc:
                    errs.append(f"{path.name}：{exc}")
                progress(path)
            QApplication.processEvents()

        # 限制在途图片数量，让合成和编码重叠执行，避免整组原尺寸图像同时驻留内存。
        try:
            for path in dict.fromkeys(targets):
                while len(pending) >= self._export_workers:
                    collect_ready()
                if stop_requested:
                    QApplication.processEvents()
                    if stop_requested():
                        break
                try:
                    if path in self._source_stamps and drafts.stamp(path) != self._source_stamps[path]:
                        raise ValueError("原图已变化，为避免遮挡错位已跳过")
                    saved = self._edits.get(path)
                    key = self._content_key(saved[0] if saved else None)
                    mosaic_qimg = clean_qimg = None
                    has_alpha = False
                    if key is not None:
                        if path == self.canvas.src_path:
                            canvas = self.canvas
                        else:
                            off.set_image(_open_image_oriented(path), path, offscreen=True, saved=saved)
                            canvas = off
                        mosaic_qimg, clean_qimg = canvas.export_pair(self.masked_only)
                        has_alpha = canvas.src_has_alpha
                    fut = self._export_pool.submit(
                        self._encode_and_write_job, path, self._out_dir(path), mosaic_qimg, clean_qimg,
                        has_alpha, self._output_names[path], self.masked_only, self._file_rows,
                    )
                    pending[fut] = (path, key)
                except Exception as exc:
                    errs.append(f"{path.name}：{exc}")
                    progress(path)
            while pending:
                collect_ready()
        finally:
            off.deleteLater()
        self._refresh_file_badges()
        self.lbl_count.setText(f"已导出 {len(self._exported)} / {len(self.files)} 张")
        self._status(f"批量导出已结束，成功 {ok} / {len(targets)} 张")
        return ok, errs, last_dir

    # ---------------------------------------------------------------- 拖放

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        urls = e.mimeData().urls()
        if len(urls) == 1 and urls[0].toLocalFile().lower().endswith(drafts.SUFFIX):
            self._read_draft(Path(urls[0].toLocalFile()))
            e.acceptProposedAction()
            return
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
            if not self.load_files(files):
                return
            self._cur_dir = target_dir
            self._last_open_dir = str(target_dir)
            self._schedule_save()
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
            "word_favorites": sorted(self.word_favorites),
            "auto_next": bool(self.ck_auto.isChecked()),
            "masked_only": self.masked_only,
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
            saved = data.get("word_favorites")
            if isinstance(saved, list):
                self.word_favorites = {key for key in saved if isinstance(key, str) and key in BY_JA}
            # 打码参数
            fx = data.get("effect")
            if fx in ("pixel", "blur", "black"):
                self.canvas.effect = fx
                self.b_pixel.setChecked(fx == "pixel")
                self.b_blur.setChecked(fx == "blur")
                self.b_black.setChecked(fx == "black")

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
                clean = {}
                limits = {"size": (8, 400), "chars": (1, 80), "spacing": (65, 200), "tilt": (0, 35),
                          "scale_x": (.1, 10), "scale_y": (.1, 10), "heart_size": (40, 250),
                          "stroke_w": (0, 20), "bubble_w": (0, 40), "bubble_pad": (0, 200)}
                for key, default in self.canvas.text_style.items():
                    val = ts.get(key)
                    if (key == "ink_kind" and val not in tuple(ink.PENS)) or (
                            key == "ink_flow" and val not in tuple(ink.FLOWS)):
                        continue
                    if key in limits:
                        lo, hi = limits[key]
                        if type(val) not in (int, float) or not lo <= val <= hi:
                            continue
                        clean[key] = int(val) if type(default) is int else float(val)
                    elif isinstance(val, type(default)):
                        clean[key] = val
                self.canvas.set_default_text_style(**clean)
                cur = self.canvas.text_style
                widgets = (self.cb_font, self.sp_size, self.sp_chars, self.ck_bold,
                           self.sp_stroke, self.cb_bubble, self.cb_tail, self.b_h, self.b_v,
                           self.cb_fill, self.cb_heart_style, self.sp_heart_size, self.b_heart_end,
                           self.sp_scale_x, self.sp_scale_y, self.ck_hand, self.ck_accents,
                           self.ck_ink, self.sp_tilt, self.sp_spacing)
                for w in widgets:
                    w.blockSignals(True)
                self.cb_font.setCurrentFont(QFont(str(cur.get("family", "SimHei"))))
                self.sp_size.setValue(max(8, min(400, int(round(float(cur.get("size", 40)))))))
                self.sp_chars.setValue(max(1, min(80, int(cur.get("chars", 10)))))
                self.ck_bold.setChecked(bool(cur.get("bold", True)))
                self.ck_hand.setChecked(bool(cur.get("hand", False)))
                self.ck_ink.setChecked(bool(cur.get("brush_ink", False)))
                self.ck_ink.setEnabled(self.ck_hand.isChecked())
                self.ck_accents.setChecked(bool(cur.get("accents", False)))
                self.sp_tilt.setEnabled(self.ck_hand.isChecked())
                self.sp_tilt.setValue(cur["tilt"])
                self.sp_spacing.setValue(cur["spacing"])
                self.sp_stroke.setValue(max(0, min(20, int(round(float(cur.get("stroke_w", 3)))))))
                self.cb_bubble.setCurrentIndex(max(0, self.cb_bubble.findData(cur.get("bubble", "none"))))
                self.cb_tail.setCurrentIndex(max(0, self.cb_tail.findData(cur.get("tail", "bl"))))
                vert = bool(cur.get("vertical", False))
                self.b_v.setChecked(vert)
                self.b_h.setChecked(not vert)
                self.cb_fill.setCurrentIndex(max(0, self.cb_fill.findData(cur.get("fill_mode", "solid"))))
                self.cb_heart_style.setCurrentIndex(
                    max(0, self.cb_heart_style.findData(cur.get("heart_style", "emoji"))))
                try:
                    hs = int(round(float(cur.get("heart_size", 100))))
                except (TypeError, ValueError):
                    hs = 100
                self.sp_heart_size.setValue(max(40, min(250, hs)))
                self.b_heart_end.setChecked(bool(cur.get("heart_end", False)))
                for sp, key in ((self.sp_scale_x, "scale_x"), (self.sp_scale_y, "scale_y")):
                    try:
                        pct = int(round(float(cur.get(key, 1.0)) * 100))
                    except (TypeError, ValueError):
                        pct = 100
                    sp.setValue(max(sp.minimum(), min(sp.maximum(), pct)))
                self.lbl_chars.setText("每列字数" if vert else "每行字数")
                for w in widgets:
                    w.blockSignals(False)

            # 导出与目录
            self.export_mode.blockSignals(True)
            self.export_mode.setCurrentIndex(1 if data.get("masked_only") is True else 0)
            self.export_mode.blockSignals(False)
            if "auto_next" in data:
                self.ck_auto.blockSignals(True)
                self.ck_auto.setChecked(bool(data["auto_next"]))
                self.ck_auto.blockSignals(False)
            out_s = data.get("output_root") or ""
            if isinstance(out_s, str) and out_s and Path(out_s).is_dir():
                self.output_root = Path(out_s)
                self.lbl_out.setText(f"输出到：{self.output_root}（{MOSAIC_SUBDIR}/ · {CLEAN_SUBDIR}/）")
                self.b_out_reset.setEnabled(True)
            last_d = data.get("last_open_dir") or ""
            if isinstance(last_d, str) and last_d and Path(last_d).is_dir():
                self._last_open_dir = last_d
                self._prefill_timer = QTimer(self)
                self._prefill_timer.setSingleShot(True)
                self._prefill_timer.timeout.connect(
                    lambda: self._refresh_folders(Path(last_d), prefill_only=True) if not self.files else None)
                self._prefill_timer.start(0)

            # 窗口大小
            ws = data.get("window_size")
            if isinstance(ws, list) and len(ws) == 2:
                try:
                    w = max(self.minimumWidth(), int(ws[0]))
                    h = max(self.minimumHeight(), int(ws[1]))
                    self.resize(w, h)
                except (TypeError, ValueError, OverflowError):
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
        self._drop_preload()
        self._cancel_folder_request()
        self._thumb_pool.shutdown(wait=False, cancel_futures=True)
        self._thumb_timer.stop()
        self._save_timer.stop()
        self._save_settings()
        super().closeEvent(e)

    def _fit_split(self):
        """左右面板精确占固定宽度，剩余宽度全部给画布，避免 QSplitter 按 sizeHint 留出空白槽位。"""
        split = getattr(self, "split", None)
        if split is None or self._focus_view:
            return
        total = split.width()
        if total <= 0:
            total = self.width()
        if total <= LEFT_PANEL_W + RIGHT_PANEL_W + 2:
            return
        want = [LEFT_PANEL_W, total - LEFT_PANEL_W - RIGHT_PANEL_W - 2, RIGHT_PANEL_W]
        if list(split.sizes()) != want:
            split.setSizes(want)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        style = Qt.ToolButtonIconOnly if self.width() < 1080 else Qt.ToolButtonTextBesideIcon
        for button in self._toolbar_labels:
            if button.toolButtonStyle() != style:
                button.setToolButtonStyle(style)
        self._fit_split()
        if self.empty.isVisible():
            self.empty.setGeometry(self.canvas.rect())
        self._sync_zoom_label()

    def showEvent(self, e):
        super().showEvent(e)
        self._fit_split()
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
    check_p = d / "check.png"
    check = QImage(16, 16, QImage.Format_ARGB32_Premultiplied)
    check.fill(Qt.transparent)
    p = QPainter(check)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(Qt.white, 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.drawPolyline(QPolygonF([QPointF(3, 8), QPointF(6.5, 11.5), QPointF(13, 4.5)]))
    p.end()
    check.save(str(check_p), "PNG")
    return (QSS.replace("__UP__", up_p.as_posix()).replace("__DOWN__", dn_p.as_posix())
               .replace("__CHECK__", check_p.as_posix())) + ui.STYLE


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    load_bundled_fonts()          # 注册 fonts/ 目录里的内置手写 / 卡通字体（SIL OFL）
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
    if len(args) == 1 and args[0].name.lower().endswith(drafts.SUFFIX):
        win._read_draft(args[0])
    elif args:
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
