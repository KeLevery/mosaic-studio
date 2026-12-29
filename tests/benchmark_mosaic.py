"""本地 4K 性能对照。运行 python -B tests/benchmark_mosaic.py，输出各项中位毫秒数。"""
import gc
import json
import math
import os
from pathlib import Path
import shutil
from statistics import median
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QPointF, Qt
from PySide6.QtTest import QTest

import mosaic_studio as studio
from mosaic_core import Stroke


def benchmark(window, folder):
    results = {}

    def measure(name, action, count=7):
        gc.collect()
        samples = []
        for index in range(count):
            start = time.perf_counter_ns()
            action(index)
            samples.append((time.perf_counter_ns()-start) / 1_000_000)
        results[name] = round(median(samples), 3)

    image = Image.linear_gradient("L").resize((3840, 2160)).convert("RGBA")
    paths = [folder / f"page-{i}.png" for i in range(4)]
    image.convert("RGB").save(paths[0], compress_level=2)
    for path in paths[1:]:
        shutil.copyfile(paths[0], path)

    canvas = window.canvas

    def start():
        canvas.set_image(image, paths[0], offscreen=True)
        text = studio.StrokeTextItem(text="ドキドキ", size=115, chars=7, bubble_w=0,
                                     **studio.manga.preset("pulse", 115, False))
        text.setPos(QPointF(1900, 1080) - text.transformOriginPoint())
        canvas.texts.append(text)
        canvas.scene().addItem(text)
        return text

    def rect(effect):
        return Stroke(effect, [(1670, 985), (2110, 1225)], shape="rect", block=16, blur=16, feather=14)

    for effect in ("black", "pixel", "blur"):
        text = start()
        layer = canvas.add_mosaic_layer()
        layer.strokes.append(rect(effect))
        layer.engine.apply_rect(layer.strokes[0])

        def edit(index):
            text.set_style(ink_seed=index)
            canvas.notify_text_changed(text)

        measure("edit_under_"+effect, edit)
        if effect == "black":
            measure("dual_composite", lambda i: canvas.export_pair(), 5)
    del layer, text

    canvas.set_image(image, paths[0], offscreen=True)
    engine = canvas.engine
    for effect in ("pixel", "blur"):
        def first_rectangle(index):
            engine._fx_cache.clear()
            engine.apply_rect(rect(effect))

        measure("first_rect_"+effect, first_rectangle, 5)

    pen = Stroke("black", [(44.2, 51.8)], radius=21, feather=38)

    def dot(index):
        engine.begin(pen)
        engine.add_point(pen.points[0])
        engine.finish()

    dot(0)
    measure("warm_black_dab", dot, 11)
    canvas.set_tool("mask")
    canvas.fit()
    canvas.strokes.extend([
        Stroke("black", [(1300.5, 792), (1923, 1081)], shape="rect", feather=62),
        Stroke("erase", [(1774, 650), (1860, 900)], shape="rect", feather=30),
    ])
    for i in range(9):
        x, y = 60+(i%3)*355, 50+(i//3)*580
        canvas.strokes.append(Stroke("black", [(x, y), (x+291, y+288)], shape="rect", feather=45))
    canvas.strokes.append(Stroke("blur", [(1920, 1410), (2787, 1726)], shape="rect", feather=50, blur=15))
    engine.rebuild(canvas.strokes, local_only=True)
    editor = canvas.mask_editor
    editor.select(canvas.active_mosaic, 0)
    assert editor.press(QPointF(1590, 905), Qt.NoModifier)
    editor.move(QPointF(1605, 909), Qt.NoModifier)
    measure("move_first_of_12", lambda i: editor.move(QPointF(1620+i*17, 905+130*math.cos(i*.4)),
                                                      Qt.NoModifier), 21)
    editor.finish()
    preview = engine.layer.copy()
    engine.rebuild(canvas.strokes, local_only=True)
    assert preview == engine.layer
    del engine, preview

    gallery = studio.MangaGallery(window, studio.StrokeTextItem)
    gallery.setAttribute(Qt.WA_DontShowOnScreen, True)
    gallery.show()
    gallery._use_word("ドキドキ")
    gallery.h_button.click()
    gallery.refresh()
    studio.QApplication.processEvents()
    gallery.grab()
    measure("gallery_redraw", lambda i: gallery.grab())
    gallery.reject()
    gallery.deleteLater()

    steps = []
    for _ in range(3):
        assert window.load_files(paths)
        for path in paths[1:]:
            # 模拟看完当前图片再翻页。只测 UI 装载耗时，不含用户停留和屏幕刷新。
            until = time.monotonic()+15
            while time.monotonic() < until:
                window._pump_thumbs()
                pending = getattr(window, "_preload", None)
                if (not window._thumb_queue and not window._thumb_pending and
                        (not pending or pending[1].done())):
                    break
                QTest.qWait(10)
            else:
                raise RuntimeError("缩略图或预读任务超时")
            start_time = time.perf_counter_ns()
            window.next_image()
            steps.append((time.perf_counter_ns()-start_time)/1_000_000)
            assert canvas.src_path == path
    results["next_after_idle"] = round(median(steps), 3)
    return results


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT) as work:
        tempfile.tempdir = work
        studio.SETTINGS_PATH = Path(work) / "settings.json"
        app = studio.QApplication([])
        studio.load_bundled_fonts()
        app.setStyle("Fusion")
        app.setStyleSheet(studio._build_qss())
        window = studio.MainWindow()
        window.setAttribute(Qt.WA_DontShowOnScreen, True)
        window.show()
        app.processEvents()
        try:
            print(json.dumps(benchmark(window, Path(work)), indent=2))
        finally:
            window._cancel_folder_request()
            window._thumb_timer.stop()
            window._save_timer.stop()
            window._thumb_pool.shutdown(wait=True, cancel_futures=True)
            window._export_pool.shutdown(wait=True)
            window.hide()
