"""打码工坊回归测试。仅在项目内的临时目录创建素材与输出。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, PngImagePlugin
from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QFocusEvent, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
import mosaic_studio as studio


class StudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = studio.QApplication.instance() or studio.QApplication([])

    def setUp(self):
        temp = TemporaryDirectory(dir=studio.APP_DIR)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        settings = patch.object(studio, "SETTINGS_PATH", self.root / "settings.json")
        settings.start()
        self.addCleanup(settings.stop)
        self.win = studio.MainWindow()
        self.addCleanup(self.release_window)
        self.win.ck_auto.setChecked(False)
        self.files = []
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", "sample")
        for i in range(3):
            path = self.root / f"{i}.png"
            Image.new("RGB", (80, 60), (200, i, 100)).save(path, pnginfo=meta)
            self.files.append(path)
        self.assertTrue(self.win.load_files(self.files))

    def release_window(self):
        w = self.win
        w._save_timer.stop()
        w._thumb_timer.stop()
        w._thumb_pool.shutdown(wait=True, cancel_futures=True)
        w._export_pool.shutdown(wait=True)
        w._flush_bg_exports()
        w.hide()
        w.deleteLater()
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def draw_rect(self, left=5):
        canvas = self.win.canvas
        canvas.snapshot()
        stroke = studio.core.Stroke("black", [(left, 5), (left + 10, 22)], shape="rect")
        canvas.active_mosaic.strokes.append(stroke)
        canvas.engine.apply_rect(stroke)
        canvas.mark_edited()

    def test_single_export_while_editing(self):
        w = self.win
        src = self.files[0]
        self.draw_rect()
        w.export_current()
        self.assertNotIn(src, w._exported)
        self.assertTrue(w.file_list.item(0).text().startswith("…"))
        self.draw_rect(30)
        w._flush_bg_exports()
        self.assertNotIn(src, w._exported)
        self.assertTrue(w.canvas._dirty)
        w.export_current()
        deadline = time.monotonic() + 5
        while w._bg_futures and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertIn(src, w._exported)
        self.assertTrue(w.file_list.item(0).text().startswith("✓"))
        w.canvas.undo()
        self.assertNotIn(src, w._exported)
        w._load_index(1)
        w._load_index(0)
        w.canvas.redo()
        w._save_current_edit()
        self.assertIn(src, w._exported)

    def test_auto_next_and_failure(self):
        w = self.win
        w.ck_auto.setChecked(True)
        self.draw_rect()
        with patch.object(w, "_encode_and_write_job", side_effect=OSError("写盘失败")), \
                patch.object(studio.QMessageBox, "critical") as alert:
            w.export_current()
            self.assertEqual(w.index, 1)
            w._flush_bg_exports()
            self.app.processEvents()
            alert.assert_called_once()
        self.assertNotIn(self.files[0], w._exported)
        self.assertIn(self.files[0], w._edits)
        w._load_index(0)
        self.assertEqual(len(w.canvas.strokes), 1)

    def test_batch_pixels_metadata_and_progress(self):
        self.draw_rect()
        self.win._load_index(2)
        progress = []
        ok, errors, folder = self.win.export_batch_paths(
            self.files, lambda n, name: progress.append(n))
        self.assertEqual((ok, errors), (3, []))
        self.assertEqual(progress, [1, 2, 3])
        for version, pixel in (("马赛克", (0, 0, 0)), ("无信息", (200, 0, 100))):
            with Image.open(folder / version / "0.png") as img:
                self.assertNotIn("prompt", img.info)
                self.assertEqual(img.convert("RGB").getpixel((8, 8)), pixel)
        with Image.open(self.files[0]) as original:
            self.assertIn("prompt", original.info)
        self.assertFalse(list(folder.rglob("*.tmp")))

    def test_duplicate_stems_and_failed_item(self):
        w = self.win
        w.output_root = self.root / "out"
        paths = [self.root / name for name in ["a.png", "a.jpg", "a (2).png", "broken.png"]]
        for i, p in enumerate(paths[:3]):
            Image.new("RGB", (20 + i, 10)).save(p)
        paths[3].write_bytes(b"bad")
        w.load_files(paths)
        progress = []
        ok, errors, folder = w.export_batch_paths(paths, lambda n, name: progress.append(n))
        self.assertEqual((ok, len(errors)), (3, 1))
        self.assertEqual(progress, [1, 2, 3, 4])
        for i, name in enumerate(["a.png", "a (3).png", "a (2).png"]):
            with Image.open(folder / "马赛克" / name) as image:
                self.assertEqual(image.width, 20 + i)
        self.assertTrue((folder / "无信息/a (3).jpg").exists())
        self.assertNotIn(paths[3], w._exported)

    def test_bad_image_does_not_change_target(self):
        w = self.win
        path = self.root / "bad.jpg"
        path.write_bytes(b"bad")
        w.load_files([path, self.files[0]])
        self.assertEqual(w.index, 1)
        with patch.object(studio.QMessageBox, "warning"):
            w.file_list.setCurrentRow(0)
            self.assertFalse(w.load_files([path]))
        self.assertEqual(w.canvas.src_path, self.files[0])
        self.assertEqual(w.file_list.currentRow(), 1)
        self.assertEqual(w.files[w.index], self.files[0])

    def test_inline_undo_redo_survives_switch(self):
        w = self.win
        w._new_text_at(studio.QPointF(8, 8))
        w.inline_edit.setPlainText("画面")
        w._close_inline_editor()
        self.assertTrue(w.canvas.texts[0].fit_box)
        w.canvas.undo()
        self.assertFalse(w.canvas.texts)
        w.next_image()
        self.assertNotIn(self.files[0], w._edits)
        w.prev_image()
        w.canvas.redo()
        item = w.canvas.texts[0]
        self.assertEqual(item.text, "画面")
        item.setSelected(True)
        w._sync_style_panel(item)
        old = item.size
        w.sp_size.setValue(int(old) + 3)
        self.assertEqual(item.size, old + 3)
        w.canvas.undo()
        self.assertEqual(w.canvas.texts[0].size, old)

    def test_transparency_and_queued_thumbnails(self):
        path = self.root / "alpha.png"
        palette = Image.new("P", (32, 32), 0)
        palette.putpalette([255, 50, 30, 10, 0, 20])
        palette.save(path, transparency=0)
        self.win._pump_thumbs()
        self.win.load_files([path])
        self.assertTrue(self.win.canvas.src_has_alpha)
        self.win.export_current()
        self.win._flush_bg_exports()
        with Image.open(self.root / "打码/马赛克/alpha.png") as img:
            self.assertEqual(img.convert("RGBA").getpixel((2, 2))[3], 0)
        self.win._pump_thumbs()
        for fut in self.win._thumb_pending:
            fut.result(timeout=5)
        self.win._pump_thumbs()
        self.assertFalse(self.win.file_list.item(0).icon().isNull())

    def test_text_edits_and_preset_are_individually_undoable(self):
        w = self.win
        w._new_text_at(studio.QPointF(20, 20))
        w.inline_edit.setPlainText("第一版")
        w._close_inline_editor()
        item = w.canvas.texts[0]
        w._open_inline_editor(item)
        w.inline_edit.setPlainText("第二版")
        w._close_inline_editor()
        self.assertEqual(w.txt_content.toPlainText(), "第二版")
        before = item.to_dict()
        w._apply_cute_style()
        self.assertEqual(item.color, "#FF5FA2")
        w.canvas.undo()
        self.assertEqual(w.canvas.texts[0].to_dict(), before)
        w.canvas.undo()
        self.assertEqual(w.canvas.texts[0].text, "第一版")

    def test_failed_staging_keeps_existing_output(self):
        out = self.root / "export"
        (out / "马赛克").mkdir(parents=True)
        output = out / "马赛克/0.png"
        output.write_bytes(b"previous")
        real_temp = studio.tempfile.NamedTemporaryFile

        def staged_file(**kwargs):
            if kwargs["dir"].name == "无信息":
                raise OSError("磁盘空间不足")
            return real_temp(**kwargs)

        with patch.object(studio.tempfile, "NamedTemporaryFile", side_effect=staged_file):
            with self.assertRaises(OSError):
                self.win._encode_and_write_job(self.files[0], out, None, None, False)
        self.assertEqual(output.read_bytes(), b"previous")
        self.assertFalse(list(out.rglob("*.tmp")))

    def test_source_protected_and_no_partial_writes(self):
        src = self.root / "马赛克" / "original.png"
        src.parent.mkdir()
        src.write_bytes(self.files[0].read_bytes())
        old = src.read_bytes()
        with self.assertRaises(ValueError):
            studio.MainWindow._encode_and_write_job(src, self.root, None, None, False)
        self.assertEqual(src.read_bytes(), old)
        self.assertFalse((self.root / "无信息/original.png").exists())

    def test_open_files_respects_cancel(self):
        w = self.win
        self.draw_rect()
        with patch.object(studio.QFileDialog, "getOpenFileNames", return_value=([str(self.files[2])], "")), \
                patch.object(w, "_confirm_switch_folder", return_value=False) as confirm:
            w.open_files()
            confirm.assert_called_once()
        self.assertEqual(w.files, self.files)
        self.assertTrue(w.canvas.has_marks())

    def canvas_for_mouse(self):
        path = self.root / "page.png"
        Image.new("RGB", (600, 540), (112, 78, 80)).save(path)
        self.assertTrue(self.win.load_files([path, self.files[1]]))
        self.win.setAttribute(Qt.WA_DontShowOnScreen, True)
        # 像素级拖动断言需要 600×540 的底图在 100% 下完整显示。
        self.win.resize(1240, 780)
        self.win.show()
        self.app.processEvents()
        c = self.win.canvas
        c.fit()
        c.setFocus()
        return c

    def drag(self, start, end, modifiers=Qt.NoModifier):
        c = self.win.canvas
        QTest.mousePress(c.viewport(), Qt.LeftButton, modifiers, c.mapFromScene(start))
        QTest.mouseMove(c.viewport(), c.mapFromScene(end))
        QTest.mouseRelease(c.viewport(), Qt.LeftButton, modifiers, c.mapFromScene(end))
        self.app.processEvents()

    def wheel(self, pos, delta, mods=Qt.NoModifier, *, horizontal=0, pixels=0):
        vp = self.win.canvas.viewport()
        event = QWheelEvent(QPointF(pos), QPointF(vp.mapToGlobal(pos)), QPoint(0, pixels),
                            QPoint(horizontal, delta), Qt.NoButton, mods, Qt.NoScrollPhase, False)
        self.app.sendEvent(vp, event)
        self.app.processEvents()

    def brush_canvas(self, radius=24):
        c = self.canvas_for_mouse()
        self.win._set_tool("brush")
        self.win._set_effect("black")
        self.win.sl_feather.setValue(0)
        c.set_brush(radius)
        c.zoom_100()
        return c

    def test_wheel_keeps_anchor_circle_and_rendered_brush_in_sync(self):
        c = self.brush_canvas()
        vp = c.viewport()
        pos = c.mapFromScene(QPointF(247, 206))
        point = c.mapToScene(pos)
        for steps in (3, -6, 3):
            self.wheel(pos, 120 * steps)
            zoom = c.zoom_factor()
            self.assertLess((c.mapToScene(pos) - point).manhattanLength(), 1e-6)
            self.assertEqual((c.brush, self.win.sp_brush.value(), self.win.sl_brush.value()), (24, 24, 24))
            self.assertAlmostEqual(vp.cursor().pixmap().deviceIndependentSize().width(), 54, delta=1)
            QTest.mouseClick(vp, Qt.LeftButton, Qt.NoModifier, pos)
            self.assertAlmostEqual(c.strokes[-1].radius * zoom, 24)
            layer = c.engine.layer
            width = sum(layer.pixelColor(x, round(point.y())).alpha() for x in range(layer.width())) / 255
            self.assertAlmostEqual(width * zoom, 48, delta=0.8)
            c.undo()
        self.assertAlmostEqual(c.zoom_factor(), 1.)
        self.assertFalse(c.strokes)

    def test_wheel_shortcuts_high_resolution_and_large_eraser(self):
        c = self.brush_canvas(120)
        pos = c.mapFromScene(QPointF(250, 260))
        changes = []
        c.brush_changed.connect(changes.append)
        for mod in (Qt.NoModifier, Qt.ControlModifier):
            self.wheel(pos, 0, mod)
            self.wheel(pos, 0, mod, horizontal=-120)
        self.assertEqual(changes, [])
        self.assertEqual(c.zoom_factor(), 1)
        for _ in range(4):
            self.wheel(pos, 30, Qt.ControlModifier)
        self.assertEqual(c.brush, 123)
        self.assertEqual(c.zoom_factor(), 1)
        self.assertEqual(changes, [121, 122, 123])
        QTest.mouseClick(c.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        before = c.engine.layer.copy()
        self.win._set_tool("eraser")
        self.wheel(pos, 60)
        self.wheel(pos, 0, pixels=60)
        self.assertAlmostEqual(c.zoom_factor(), 1.15)
        self.assertEqual(c.engine.layer, before)
        self.assertTrue(c.cursor_item.isVisible() and c.cursor_ring.isVisible())
        self.assertAlmostEqual(c.cursor_item.rect().width() * c.zoom_factor(), 246.)
        self.assertAlmostEqual(c.cursor_ring.rect().width() * c.zoom_factor(), 247.2)
        self.assertLess((c.cursor_item.rect().center() - c.mapToScene(pos)).manhattanLength(), 1e-6)
        QTest.mouseClick(c.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        self.assertAlmostEqual(c.strokes[-1].radius * c.zoom_factor(), 123.)
        self.assertEqual(c.engine.layer.pixelColor(250, 260).alpha(), 0)
        self.wheel(pos, -120, Qt.ControlModifier)
        self.assertEqual(c.brush, 120)
        self.assertFalse(c.cursor_item.isVisible() or c.cursor_ring.isVisible())

    def test_extreme_zoom_and_transformed_tiny_mask_round_trip(self):
        c = self.brush_canvas(4)
        w = self.win
        pos = c.mapFromScene(QPointF(300, 270))
        self.wheel(pos, 4800)
        self.assertEqual(c.zoom_factor(), 20)
        QTest.mouseClick(c.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        self.assertAlmostEqual(c.strokes[0].radius, .2)
        self.assertGreater(c.engine.layer.pixelColor(300, 270).alpha(), 0)
        w._set_tool("mask")
        c.mask_editor.modify(dx=2)
        self.assertAlmostEqual(c.strokes[0].placement[2], .4)
        w._set_tool("brush")
        self.wheel(pos, -6000)
        self.assertEqual(c.zoom_factor(), .05)
        c.set_brush(300)
        w.sl_feather.setValue(100)
        QTest.mousePress(c.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        self.assertIsNone(c.engine._dab_img)
        QTest.mouseRelease(c.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        self.assertEqual(c.strokes[-1].radius, 6000)
        self.assertGreater(c.engine.layer.pixelColor(300, 270).alpha(), 250)
        before = c.render_full()
        saved = self.root / "zoom.mosaic.json"
        with patch.object(studio.QFileDialog, "getSaveFileName", return_value=(str(saved), "")):
            self.assertTrue(w.save_draft())
        with patch.object(w, "_refresh_folders"), patch.object(studio.QMessageBox, "warning") as warn:
            self.assertTrue(w._read_draft(saved), str(warn.call_args))
        self.assertEqual(c.render_full(), before)
        self.assertEqual([s.radius for s in c.strokes], [.2, 6000])

    def test_fast_drag_and_lost_release_never_extend_after_focus_change(self):
        c = self.brush_canvas(8)
        vp = c.viewport()
        p, end = c.mapFromScene(QPointF(160, 175)), c.mapFromScene(QPointF(280, 175))
        QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, p)
        QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, end)
        for x in (160, 230, 280):
            self.assertEqual(c.engine.layer.pixelColor(x, 175).alpha(), 255)
        for focus_out in (True, False):
            QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, p)
            if focus_out:
                self.app.sendEvent(c, QFocusEvent(QEvent.FocusOut))
                self.assertIsNone(c._active)
            pos = p + QPoint(80, 90)
            event = QMouseEvent(QEvent.MouseMove, QPointF(pos), QPointF(vp.mapToGlobal(pos)),
                                Qt.NoButton, Qt.NoButton, Qt.NoModifier)
            self.app.sendEvent(vp, event)
            self.assertIsNone(c._active)
            QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, pos)
            self.assertEqual(c.engine.layer.pixelColor(240, 265).alpha(), 0)

    def test_quick_erase_restores_brush_and_one_undo(self):
        c = self.brush_canvas(45)
        vp = c.viewport()
        pos = c.mapFromScene(QPointF(300, 270))
        QTest.mouseClick(vp, Qt.RightButton, Qt.NoModifier, pos)
        self.assertFalse(c.strokes or c._undo)
        QTest.mouseClick(vp, Qt.LeftButton, Qt.NoModifier, pos)
        before = c.render_full()
        c.set_brush(10)
        QTest.mousePress(vp, Qt.RightButton, Qt.NoModifier, pos)
        self.assertEqual(c._cursor_key[0], "eraser")
        QTest.mouseMove(vp, pos + QPoint(19, 0))
        QTest.mouseRelease(vp, Qt.RightButton, Qt.NoModifier, pos + QPoint(30, 0))
        self.assertEqual((c.tool, c.effect, c._cursor_key[0]), ("brush", "black", "brush"))
        self.assertEqual(c.strokes[-1].effect, "erase")
        self.assertEqual(c.engine.layer.pixelColor(330, 270).alpha(), 0)
        c.undo()
        self.assertEqual(c.render_full(), before)

    def test_zoom_mid_stroke_uses_current_radius_and_undo_is_one_action(self):
        c = self.brush_canvas()
        vp = c.viewport()
        pos = c.mapFromScene(QPointF(300, 270))
        QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, pos - QPoint(60, 0))
        QTest.mouseMove(vp, pos)
        self.wheel(pos, 360)
        QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, pos + QPoint(75, 0))
        self.assertEqual(len(c.strokes), 2)
        self.assertEqual(c.strokes[0].radius, 24)
        self.assertAlmostEqual(c.strokes[1].radius * c.zoom_factor(), 24)
        self.assertEqual(c.strokes[0].points[-1], c.strokes[1].points[0])
        after = c.render_full()
        c.undo()
        self.assertFalse(c.strokes)
        c.redo()
        self.assertEqual(c.render_full(), after)

    def test_peek_changes_only_viewport_and_does_not_leak_into_redo_or_export(self):
        c = self.brush_canvas()
        w = self.win
        vp = c.viewport()
        pos = c.mapFromScene(QPointF(302, 260))
        QTest.mouseClick(vp, Qt.LeftButton, Qt.NoModifier, pos)
        hidden = c.add_mosaic_layer()
        c.set_layer_visible(hidden.item, False)
        c.set_active_mosaic(c.mosaic_layers[0])
        QTest.mouseClick(vp, Qt.LeftButton, Qt.NoModifier, pos + QPoint(85, 0))
        before = c._state()
        expected = c.render_full()

        def pixel():
            img = vp.grab().toImage()
            return img.pixelColor(round(pos.x() * img.devicePixelRatioF()),
                                  round(pos.y() * img.devicePixelRatioF())).getRgb()[:3]

        self.assertEqual(pixel(), (0, 0, 0))
        QTest.keyPress(c, Qt.Key_QuoteLeft)
        self.assertEqual(pixel(), (112, 78, 80))
        self.assertEqual(c._state(), before)
        c.undo()
        QTest.keyRelease(c, Qt.Key_QuoteLeft)
        c.redo()
        self.assertEqual(c._state(), before)
        self.assertEqual([ml.item.isVisible() for ml in c.mosaic_layers], [True, False])
        self.assertEqual(pixel(), (0, 0, 0))
        c._begin_peek()
        w.export_current()
        w._flush_bg_exports()
        self.assertFalse(c._peeking)
        self.assertEqual(c.render_full(), expected)
        self.assertIn(c.src_path, w._exported)

    def test_margin_clicks_do_not_mark_or_discard_redo_but_strokes_can_enter_image(self):
        c = self.brush_canvas(8)
        vp = c.viewport()
        pos = c.mapFromScene(QPointF(220, 205))
        QTest.mouseClick(vp, Qt.LeftButton, Qt.NoModifier, pos)
        c.undo()
        self.wheel(pos, -960)
        outside = c.mapFromScene(QPointF(-120, 208))
        self.assertTrue(vp.rect().contains(outside))
        QTest.mouseClick(vp, Qt.LeftButton, Qt.NoModifier, outside)
        self.win._set_tool("rect")
        self.drag(QPointF(-120, 208), QPointF(-60, 370))
        self.assertFalse(c.strokes or c._undo)
        self.assertEqual(len(c._redo), 1)
        self.win._set_tool("brush")
        QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, outside)
        QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, pos)
        self.assertEqual(len(c.strokes), 1)
        self.assertEqual(c.engine.layer.pixelColor(10, 206).alpha(), 255)
        self.assertFalse(c._redo)

    def test_black_mask_mouse_transform_cancel_and_undo(self):
        c = self.canvas_for_mouse()
        w = self.win
        w._set_tool("rect")
        w._set_effect("black")
        w.sl_feather.setValue(0)
        self.drag(QPointF(45, 55), QPointF(155, 125))
        self.assertIs(c.mask_editor.selected, c.strokes[0])
        self.drag(QPointF(99, 80), QPointF(259, 180))
        self.assertEqual(c.engine.layer.pixelColor(100, 80).alpha(), 0)
        self.assertEqual(c.engine.layer.pixelColor(259, 180).alpha(), 255)
        frame = studio.MaskFrame.from_stroke(c.strokes[0])
        corner = frame.transform().map(frame.handles(c.zoom_factor())["br"])
        self.drag(corner, corner + QPointF(50, 20))
        bigger = studio.MaskFrame.from_stroke(c.strokes[0])
        self.assertEqual(frame.bounds().topLeft(), bigger.bounds().topLeft())
        self.assertAlmostEqual(bigger.width, frame.width + 50, delta=1.5)
        rot = bigger.transform().map(bigger.handles(c.zoom_factor())["rot"])
        self.drag(rot, QPointF(bigger.x + 55, bigger.y), Qt.ShiftModifier)
        self.assertEqual(w.mask_angle.value(), 90)
        self.assertEqual(len(c.strokes), 1)
        self.assertEqual(len(c._undo), 4)
        saved = c.strokes[0].placement
        after = c.engine.layer.copy()
        QTest.mousePress(c.viewport(), Qt.LeftButton, Qt.NoModifier, c.mapFromScene(bigger.bounds().center()))
        QTest.mouseMove(c.viewport(), c.mapFromScene(QPointF(125, 116)))
        QTest.keyClick(c, Qt.Key_Escape)
        QTest.mouseRelease(c.viewport(), Qt.LeftButton, Qt.NoModifier, c.mapFromScene(QPointF(125, 116)))
        self.assertEqual(c.engine.layer, after)
        self.assertEqual(len(c._undo), 4)
        c.undo()
        self.assertEqual(studio.MaskFrame.from_stroke(c.strokes[0]), bigger)
        c.redo()
        self.assertEqual(c.strokes[0].placement, saved)
        self.assertEqual(c.engine.layer, after)
        w.mask_soft.setValue(55)
        self.assertEqual(c.strokes[0].feather, 55)
        self.assertNotEqual(c.engine.layer, after)
        c.mask_editor.modify(reset=True)
        self.assertIsNone(c.strokes[0].placement)
        QTest.keyClick(c, Qt.Key_Delete)
        self.assertFalse(c.strokes)
        c.undo()
        w._set_tool("mask")
        self.assertIs(c.mask_editor.selected, c.strokes[0])
        QTest.keyClick(c, Qt.Key_Down, Qt.ShiftModifier)
        self.assertEqual(c.strokes[0].placement[1], frame.y - 100 + 10)

    def test_rotated_resize_and_overlapping_masks(self):
        f = studio.MaskFrame(135, 124, 132, 65, 37)
        initial = f.transform().map(f.rect().bottomRight())
        bigger = f.dragged("br", initial, initial + QPointF(32, 60), True)
        self.assertAlmostEqual(f.width / f.height, bigger.width / bigger.height)
        self.assertLess((f.transform().map(f.rect().topLeft()) -
                         bigger.transform().map(bigger.rect().topLeft())).manhattanLength(), .001)
        c = self.canvas_for_mouse()
        self.win._set_tool("rect")
        self.win._set_effect("black")
        self.drag(QPointF(100, 100), QPointF(180, 155))
        self.drag(QPointF(134, 124), QPointF(250, 194), Qt.AltModifier)
        self.assertEqual(len(c.strokes), 2)
        self.assertEqual(c.mask_editor.index, 1)
        self.drag(QPointF(112, 118), QPointF(400, 300))
        self.assertEqual(c.mask_editor.index, 0)
        self.assertIsNone(c.strokes[1].placement)
        self.assertGreater(c.engine.layer.pixelColor(200, 155).alpha(), 200)

    def test_black_brush_keeps_later_eraser(self):
        c = self.canvas_for_mouse()
        c.strokes.extend([
            studio.core.Stroke("black", [(32, 49), (122, 49)], radius=18, feather=24),
            studio.core.Stroke("erase", [(260, 41), (310, 58)], shape="rect"),
        ])
        c.engine.rebuild(c.strokes)
        self.win._set_tool("mask")
        self.drag(QPointF(65, 49), QPointF(265, 49))
        self.assertEqual(c.engine.layer.pixelColor(65, 49).alpha(), 0)
        self.assertGreater(c.engine.layer.pixelColor(242, 49).alpha(), 220)
        self.assertEqual(c.engine.layer.pixelColor(283, 49).alpha(), 0)
        moved = c.engine.layer.copy()
        c.engine.rebuild(c.strokes)
        self.assertEqual(c.engine.layer, moved)

    def test_bubble_presets_and_editing(self):
        c = self.canvas_for_mouse()
        w = self.win
        w._comic_preset("mist")
        item = c.selected_text()
        center = item._scene_center()
        self.assertEqual(item.bubble, "mist")
        self.assertEqual(item.stroke_color, "#FFFFFF")
        self.assertGreater(item.stroke_w, 0)
        self.assertEqual(item.text.count("\n"), 4)
        # 采样气泡顶部的留白，排除文字描边。
        probe = item.mapToScene(item._bubble.boundingRect().center() -
                                QPointF(0, item._bubble.boundingRect().height() * .37))
        red = c.render_full().pixelColor(probe.toPoint()).red()
        self.assertTrue(112 < red < 255)
        item.setSelected(True)
        w._open_inline_editor(item)
        w.inline_edit.setPlainText("一\n二二二\n三三")
        w._close_inline_editor()
        self.assertEqual(item._scene_center(), center)
        for start, stop in ((0, 1), (1, 4), (4, 6)):
            bounds = QRectF()
            for glyph in item._char_paths[start:stop]:
                bounds = bounds.united(glyph.boundingRect())
            self.assertAlmostEqual(bounds.center().x(), item._bubble.boundingRect().center().x(), places=4)
        before = item.to_dict()
        w._comic_preset("speech")
        self.assertEqual(len(c.texts), 1)
        self.assertEqual(item.text, before["text"])
        self.assertEqual(item.stroke_w, 0)
        self.assertEqual(item.tail, "bl")
        self.assertEqual(item._scene_center(), center)
        local = item._bubble.boundingRect()
        def inside(x, y):
            return item._bubble.contains(QPointF(local.x()+x*local.width(), local.y()+y*local.height()))
        self.assertTrue(inside(.10, .93))
        self.assertTrue(inside(.15, .825))
        self.assertFalse(inside(.90, .93))
        w.cb_tail.setCurrentIndex(w.cb_tail.findData("br"))
        self.assertTrue(inside(.90, .93))
        self.assertFalse(inside(.10, .93))
        c.undo()
        c.undo()
        self.assertEqual(c.texts[0].to_dict(), before)

    def test_compact_toolbar_and_individual_hearts_at_small_zoom(self):
        c = self.canvas_for_mouse()
        w = self.win
        w.resize(860, 620)
        self.app.processEvents()
        c.fit()
        self.assertLess(c.zoom_factor(), .51)
        self.assertTrue(w.btn_batch.isVisible() and w.btn_export.isVisible())
        self.assertTrue(all(b.toolButtonStyle() == Qt.ToolButtonIconOnly for b in w._toolbar_labels))
        w._comic_preset("pink")
        w.ck_accents.setChecked(False)
        w._comic_preset("trail")
        for heart in c.texts[1:]:
            self.assertIs(c._text_at(heart._scene_center()), heart)
        near = c.texts[-2]
        pos = c.mapFromScene(near._scene_center())
        QTest.mouseClick(c.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        self.assertIs(c.selected_text(), near)
        w.resize(1200, 740)
        self.app.processEvents()
        self.assertTrue(all(b.toolButtonStyle() == Qt.ToolButtonTextBesideIcon for b in w._toolbar_labels))

    def test_pink_letters_and_hearts_are_editable(self):
        c = self.canvas_for_mouse()
        w = self.win
        w._comic_preset("pink")
        pink = c.selected_text()
        self.assertTrue(pink.vertical and pink.hand and pink.accents)
        self.assertEqual([t for _, t in pink._heart_paths], ["accent"] * 3)
        self.assertEqual(studio.StrokeTextItem.from_dict(pink.to_dict()).to_dict(), pink.to_dict())
        w.ck_accents.setChecked(False)
        self.assertFalse(pink._heart_paths)
        w._comic_preset("trail")
        self.assertEqual(len(c.texts), 7)
        self.assertEqual({t.text for t in c.texts[1:]}, {"♡", "♥"})
        for item in c.texts[1:]:
            self.assertIs(c._text_at(item._scene_center()), item)
        heart = min(c.texts[1:], key=lambda t: t.size)
        start, size = heart._scene_center(), heart.size
        end = start - QPointF(110, 5)
        self.drag(start, end)
        self.assertLess((heart._scene_center() - end).manhattanLength(), 2)
        self.assertEqual(heart.size, size)
        c.undo()
        c.undo()
        self.assertEqual(len(c.texts), 1)
        c.redo()
        self.assertEqual(len(c.texts), 7)
        w._comic_preset("outline")
        w._comic_preset("solid")
        self.assertEqual([item.text for item in c.texts[-2:]], ["♡", "♥"])
        w._comic_preset("speech")
        self.assertEqual(c.texts[-2].text, "♥")
        self.assertEqual(c.texts[-1].bubble, "speech")
        self.assertTrue(c.texts[-1]._char_paths)

    def test_draft_round_trip_multiple_pages_and_corrupt_source(self):
        w = self.win
        c = self.canvas_for_mouse()
        w._comic_preset("mist")
        c.selected_text().set_text("换行\n还在")
        w._set_tool("rect")
        w._set_effect("black")
        self.drag(QPointF(85, 94), QPointF(282, 160))
        w.mask_dims["width"].setValue(183)
        w.mask_angle.setValue(27)
        first = c.render_full()
        before = c._state()
        w.next_image()
        w._comic_preset("pink")
        w._comic_preset("trail")
        second = c.render_full()
        folder = self.root / "草稿"
        folder.mkdir()
        saved = folder / "测试.mosaic.json"
        with patch.object(studio.QFileDialog, "getSaveFileName", return_value=(str(folder/"测试"), "")):
            self.assertTrue(w.save_draft())
        self.assertTrue(saved.exists())
        self.assertFalse(list(folder.glob("*.tmp")))
        self.assertTrue(w._confirm_switch_folder())
        self.assertTrue(w.load_files(self.files))
        with patch.object(w, "_refresh_folders"), patch.object(studio.QMessageBox, "warning") as warn:
            self.assertTrue(w._read_draft(saved), str(warn.call_args))
        self.assertEqual(w.index, 1)
        self.assertEqual(c.render_full(), second)
        w.prev_image()
        self.assertEqual(c._state(), before)
        self.assertEqual(c.render_full(), first)
        self.assertFalse(c._undo)
        w._set_tool("mask")
        self.assertEqual(w.mask_dims["width"].value(), 183)
        self.assertEqual(w.mask_angle.value(), 27)
        self.assertEqual(w.tabs.currentIndex(), 0)
        self.assertFalse(w._exported)
        Image.new("RGB", (10, 12)).save(self.files[1])
        with patch.object(studio.QMessageBox, "warning") as alert:
            self.assertFalse(w._read_draft(saved))
            alert.assert_called_once()
        self.assertEqual(c.render_full(), first)

    def test_invalid_draft_keeps_current_picture_and_previous_draft(self):
        w = self.win
        self.draw_rect()
        saved = self.root / "台词.mosaic.json"
        with patch.object(studio.QFileDialog, "getSaveFileName", return_value=(str(saved), "")):
            self.assertTrue(w.save_draft())
        previous = saved.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("写入失败")), \
                patch.object(studio.QMessageBox, "warning"):
            self.assertFalse(w.save_draft())
        self.assertEqual(saved.read_bytes(), previous)
        self.assertFalse(list(self.root.glob("*.tmp")))
        data = json.loads(previous)
        data["pages"][0]["layers"][0]["strokes"][0]["placement"] = [11, 8, -100, 15, 0]
        saved.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(studio.QMessageBox, "warning"):
            self.assertFalse(w._read_draft(saved))
        self.assertIsNone(w.canvas.strokes[0].placement)

    def test_copy_text_mask_and_precision_across_resolutions(self):
        w = self.win
        c = self.canvas_for_mouse()
        w._comic_preset("speech")
        original = c.selected_text()
        w.duplicate_object()
        self.assertEqual(len(c.texts), 2)
        self.assertNotEqual(original._scene_center(), c.selected_text()._scene_center())
        w.center_object()
        self.assertLess((c.selected_text()._scene_center()-QPointF(300, 270)).manhattanLength(), .01)
        w.copy_object()
        w.next_image()
        w.paste_object()
        item = c.selected_text()
        self.assertEqual(item.text, original.text)
        self.assertLess((item._scene_center()-QPointF(40, 30)).manhattanLength(), .01)
        w._nudge_or_switch(-1)
        self.assertEqual(w.index, 1)
        self.assertAlmostEqual(item._scene_center().x(), 39)
        w.delete_object()
        self.assertFalse(c.texts)
        c.undo()
        self.assertTrue(c.texts)
        w.prev_image()
        w._set_tool("rect")
        w._set_effect("black")
        w.sl_feather.setValue(0)
        self.drag(QPointF(335, 200), QPointF(505, 317))
        for name, value in dict(x=450, y=270, width=150, height=90).items():
            w.mask_dims[name].setValue(value)
        w.mask_angle.setValue(-34)
        w.copy_object()
        w.next_image()
        w.paste_object()
        self.assertEqual(c.strokes[0].placement, (60., 30., 20., 10., -34))
        self.assertEqual(c.engine.layer.pixelColor(60, 30).alpha(), 255)
        w.center_object()
        self.assertEqual(c.strokes[0].placement[:2], (40., 30.))
        c.undo()
        c.undo()
        self.assertFalse(c.strokes)

    def test_manual_zoom_and_pan_return_per_page_until_fit_or_new_group(self):
        c = self.brush_canvas()
        w = self.win
        point = c.mapFromScene(QPointF(172, 195))
        self.wheel(point, 840)
        QTest.mousePress(c.viewport(), Qt.MiddleButton, Qt.NoModifier, point)
        QTest.mouseMove(c.viewport(), point + QPoint(93, -51))
        QTest.mouseRelease(c.viewport(), Qt.MiddleButton, Qt.NoModifier, point + QPoint(93, -51))
        zoom, center = c.manual_view()
        for _ in range(2):
            w._toggle_focus_view()
            self.app.processEvents()
            self.assertLess((c.manual_view()[1] - center).manhattanLength() * zoom, 2)
        w.next_image()
        self.app.processEvents()
        self.assertIsNone(c.manual_view())
        w.prev_image()
        self.app.processEvents()
        self.assertAlmostEqual(c.zoom_factor(), zoom)
        self.assertLess((c.manual_view()[1] - center).manhattanLength() * zoom, 2)
        self.assertFalse(w._edits or c._dirty or c._undo)
        c.fit()
        w.next_image()
        w.prev_image()
        self.app.processEvents()
        self.assertIsNone(c.manual_view())
        self.wheel(point, 360)
        w.next_image()
        Image.new("RGB", (500, 470), "teal").save(w.files[0])
        w.prev_image()
        self.app.processEvents()
        self.assertIsNone(c.manual_view())
        self.wheel(point, 360)
        w.next_image()
        self.assertTrue(w._views)
        self.assertTrue(w.load_files(self.files))
        self.assertFalse(w._views)

    def test_first_stroke_filter_and_export_badges_follow_undo_redo(self):
        c = self.brush_canvas()
        w = self.win
        w.file_filter.setCurrentIndex(1)
        self.assertFalse(w._visible_rows)
        QTest.mouseClick(c.viewport(), Qt.LeftButton, Qt.NoModifier, c.mapFromScene(QPointF(200, 200)))
        row = w.file_list.item(0)
        self.assertTrue(row.text().startswith("●"))
        self.assertEqual(w._visible_rows, {0})
        c.undo()
        self.assertFalse(row.text().startswith("●"))
        self.assertFalse(w._visible_rows)
        c.redo()
        self.assertEqual(w._visible_rows, {0})
        w.export_current()
        w._flush_bg_exports()
        self.assertTrue(row.text().startswith("✓"))
        self.assertFalse(w._visible_rows)
        c.undo()  # 已导出的图片清掉最后一个笔迹，也要重新导出
        self.assertEqual(w._visible_rows, {0})
        c.redo()
        self.assertTrue(row.text().startswith("✓"))
        self.assertFalse(w._visible_rows)

    def test_cancel_batch_does_not_close_modified_draft_even_after_single_export(self):
        w = self.win
        saved = self.root / "pending.mosaic.json"
        with patch.object(studio.QFileDialog, "getSaveFileName", return_value=(str(saved), "")):
            self.assertTrue(w.save_draft())
        self.draw_rect()
        w.export_current()
        w._flush_bg_exports()
        self.assertIn(w.files[0], w._exported)
        buttons = [object() for _ in range(4)]
        with patch.object(studio, "QMessageBox") as boxes:
            box = boxes.return_value
            box.addButton.side_effect = buttons * 2
            box.clickedButton.return_value = buttons[1]
            with patch.object(studio.BatchExportDialog, "exec", return_value=studio.QDialog.Rejected):
                self.assertFalse(w._confirm_switch_folder("关闭程序"))
            with patch.object(studio.BatchExportDialog, "exec", lambda dlg: dlg._run_export()):
                self.assertTrue(w._confirm_switch_folder("关闭程序"))

    def test_search_enter_opens_result_and_escape_clears_only_search(self):
        w = self.win
        self.canvas_for_mouse()
        w.file_filter.setCurrentIndex(3)
        w._focus_search()
        w.search.setText("none")
        QTest.keyClick(w.search, Qt.Key_Return)
        self.assertEqual(w.index, 0)
        w.search.setText("1.png")
        QTest.keyClick(w.search, Qt.Key_Return)
        self.assertEqual(w.index, 1)
        w._focus_search()
        QTest.keyClick(w.search, Qt.Key_Escape)
        self.assertEqual(w.search.text(), "")
        self.assertEqual(w._visible_rows, {0, 1})
        self.assertEqual(w.file_filter.currentIndex(), 3)

    def test_search_filter_navigation_and_focus(self):
        w = self.win
        c = self.canvas_for_mouse()
        w.resize(1080, 700)
        self.app.processEvents()
        w.tabs.setCurrentIndex(1)
        self.assertEqual(c.tool, "text")
        w._comic_preset("pink")
        w.next_image()
        w.file_filter.setCurrentIndex(1)
        self.assertEqual(w._visible_rows, {0})
        w.prev_image()
        self.assertEqual(w.index, 0)
        w.next_image()
        self.assertEqual(w.index, 0)
        w.search.setText("1.png")
        self.assertFalse(w._visible_rows)
        w.file_filter.setCurrentIndex(0)
        self.assertEqual(w._visible_rows, {1})
        dlg = studio.BatchExportDialog(w)
        self.assertEqual(dlg._selected_paths(), [self.files[1]])
        dlg.deleteLater()
        width = c.viewport().width()
        w._toggle_focus_view()
        self.app.processEvents()
        self.assertGreater(c.viewport().width(), width)
        w._focus_search()
        self.assertFalse(w._focus_view)
        w._set_tool("rect")
        w._set_effect("black")
        self.drag(QPointF(80, 95), QPointF(260, 155))
        self.assertTrue(c.mask_editor.selected)
        for i in range(4):
            w.tabs.setCurrentIndex(i)
            self.app.processEvents()
            self.assertEqual(w.tabs.currentWidget().horizontalScrollBar().maximum(), 0)

    def test_handwritten_spacing_and_angle_remain_editable(self):
        w = self.win
        c = self.canvas_for_mouse()
        w._comic_preset("pink")
        item = c.selected_text()
        center = item._scene_center()
        original = c.render_full()
        w.sp_tilt.setValue(30)
        self.assertNotEqual(c.render_full(), original)
        h = item._text_path.boundingRect().height()
        w.sp_spacing.setValue(152)
        self.assertGreater(item._text_path.boundingRect().height(), h)
        self.assertEqual((item.tilt, item.spacing), (30, 152))
        self.assertLess((item._scene_center() - center).manhattanLength(), .01)
        after = c.render_full()
        w.next_image()
        w.prev_image()
        self.assertEqual(c.render_full(), after)
        c.undo()
        self.assertEqual(c.texts[0].spacing, 100)
        c.undo()
        self.assertEqual(c.render_full(), original)

    def test_brush_can_switch_tool_before_release(self):
        w = self.win
        c = self.canvas_for_mouse()
        w._set_effect("black")
        pos = c.mapFromScene(QPointF(60, 75))
        QTest.mousePress(c.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        QTest.mouseMove(c.viewport(), c.mapFromScene(QPointF(147, 140)))
        w._set_tool("mask")
        QTest.mouseRelease(c.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        self.assertEqual(len(c.strokes), 1)
        self.assertIs(c._state()[0][0]["strokes"][0].points, c.strokes[0].points)
        after = c.render_full()
        c.undo()
        self.assertNotEqual(c.render_full(), after)
        c.redo()
        self.assertEqual(c.render_full(), after)

    def test_background_folders_count_once_and_ignore_outdated_results(self):
        w = self.win
        top = self.root / "组图"
        for name in ("10", "2", ".隐藏", "打码", "无信息"):
            path = top / name
            path.mkdir(parents=True)
            Image.new("RGB", (20, 20)).save(path / "pic.png")
        w._refresh_folders(top / "10")
        old = w._folder_request
        w._refresh_folders(top)
        self.assertTrue(old[1].is_set())
        w._folder_request[0].result(timeout=4)
        w._pump_thumbs()
        self.assertEqual(w._sibling_dirs, [top, top / "2", top / "10"])
        self.assertEqual(w.cb_folder.currentText(), "全部（组图） (2)")
        self.assertEqual(len(studio._scan_folder_images(top)), 2)

    def test_load_legacy_styles_and_ignore_bad_values(self):
        settings = {"effect": "black", "text_style": {"family": "KaiTi", "chars": 4, "tilt": None,
                    "hand": True, "spacing": "bad", "size": 43, "scale_x": 0}}
        studio.SETTINGS_PATH.write_text(json.dumps(settings), encoding="utf-8")
        w = self.win
        w._load_settings()
        self.assertEqual(w.canvas.effect, "black")
        self.assertEqual((w.sp_size.value(), w.sp_chars.value()), (43, 4))
        self.assertEqual((w.sp_tilt.value(), w.sp_spacing.value()), (13, 100))
        self.assertEqual(w.canvas.text_style["scale_x"], 1.0)
        self.assertTrue(w.ck_hand.isChecked())

    def test_export_mode_keeps_selection_and_existing_clean(self):
        w = self.win
        c = self.canvas_for_mouse()
        self.assertIsNone(c.engine._mask)
        w._comic_preset("pink")
        item = c.selected_text()
        a, b = c.export_pair()
        self.assertIs(a, b)
        self.assertIs(c.selected_text(), item)
        c.scene().clearSelection()
        self.assertEqual(a, c.render_full())
        self.draw_rect()
        self.assertIsNone(c.engine._mask)
        self.assertFalse(w.masked_only)
        w.export_mode.setCurrentIndex(1)
        w.export_current()
        w._flush_bg_exports()
        self.assertTrue((self.root / "打码/马赛克/page.png").exists())
        self.assertFalse((self.root / "打码/无信息").exists())
        self.assertIn(c.src_path, w._exported)
        w.export_mode.setCurrentIndex(0)
        self.assertFalse(w._exported)
        w.export_current()
        w._flush_bg_exports()
        original = self.root / "打码/无信息/page.png"
        old = original.read_bytes()
        w.export_mode.setCurrentIndex(1)
        ok, errors, _ = w.export_batch_paths(w.files)
        self.assertEqual((ok, errors), (2, []))
        self.assertEqual(old, original.read_bytes())
        self.assertFalse((original.parent / "1.png").exists())

    def test_batch_stop_and_output_change(self):
        w = self.win
        self.draw_rect()
        calls = iter([False, True])
        ok, errors, folder = w.export_batch_paths(w.files, stop_requested=lambda: next(calls))
        self.assertEqual((ok, errors), (1, []))
        self.assertEqual(w._exported, {self.files[0]})
        self.assertFalse((folder / "马赛克/1.png").exists())
        with patch.object(studio.QFileDialog, "getExistingDirectory", return_value=str(self.root / "新目录")):
            w.choose_output()
        self.assertFalse(w._exported)
        self.assertFalse(w._export_states)
        self.assertEqual(w.output_root, self.root / "新目录")

    def test_rollback_when_second_output_is_locked(self):
        folder = self.root / "out"
        a, b = folder / "马赛克/0.png", folder / "无信息/0.png"
        for path in (a, b):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"old")
        real = Path.replace
        def locked(src, dst):
            if dst == b:
                raise PermissionError("文件正被使用")
            return real(src, dst)
        with patch.object(Path, "replace", locked):
            with self.assertRaises(PermissionError):
                self.win._encode_and_write_job(self.files[0], folder, None, None, False)
        self.assertEqual(a.read_bytes(), b"old")
        self.assertEqual(b.read_bytes(), b"old")
        self.assertFalse(list(folder.rglob("*.tmp")))
        with self.assertRaises(ValueError):
            self.win._encode_and_write_job(self.files[0], folder, None, None, False, protected={a})

    def pink_text(self):
        c = self.canvas_for_mouse()
        self.win._comic_preset("pink")
        t = c.selected_text()
        t.set_style(size=70, stroke_w=4)
        t.setRotation(23)
        self.win._sync_style_panel(t)
        self.app.processEvents()
        return self.win, c, t

    @staticmethod
    def accent_center(t, i):
        return t.mapToScene(t._accent_paths[i].boundingRect().center())

    def test_rotated_accent_move_scale_history_and_reselection(self):
        w, c, t = self.pink_text()
        initial = c._state()
        n = len(c._undo)
        letters = (t.pos(), t.transformOriginPoint(), t._text_path, t._rect)
        other = t._accent_paths[1:]
        left = self.accent_center(t, 0)
        end = left + QPointF(-78, 24)
        self.drag(left, end)
        self.assertEqual(w.cb_accent.currentIndex(), 1)
        self.assertEqual(t.accent_index, 0)
        self.assertLess((self.accent_center(t, 0) - end).manhattanLength(), 2.5)
        self.assertEqual(len(c._undo), n+1)
        moved = c._state()
        center = self.accent_center(t, 0)
        grip = t.mapToScene(studio.hearts.grip(t, 0).center())
        self.drag(grip, center + (grip - center)*1.65)
        self.assertAlmostEqual(t.accent_edits[0][2], 165, delta=7)
        self.assertEqual(w.sp_accent_size.value(), t.accent_edits[0][2])
        self.assertLess((self.accent_center(t, 0) - center).manhattanLength(), .001)
        self.assertEqual(letters, (t.pos(), t.transformOriginPoint(), t._text_path, t._rect))
        self.assertEqual(other, t._accent_paths[1:])
        self.assertEqual(len(c._undo), n+2)
        enlarged = c._state()
        rendered = c.render_full()
        c.scene().clearSelection()
        self.assertIsNone(t.accent_index)
        self.assertFalse(w.accent_panel.isVisible())
        self.assertIs(c._text_at(center), t)
        self.assertEqual(c.render_full(), rendered)
        QTest.mouseClick(c.viewport(), Qt.LeftButton, Qt.NoModifier, c.mapFromScene(center))
        self.assertEqual(t.accent_index, 0)
        self.assertEqual(len(c._undo), n+2)
        c.undo()
        self.assertEqual(c._state(), moved)
        c.undo()
        self.assertEqual(c._state(), initial)
        c.redo()
        c.redo()
        self.assertEqual(c._state(), enlarged)
        self.assertEqual(c.render_full(), rendered)

    def test_accent_cancel_nudge_hide_and_reset(self):
        w, c, t = self.pink_text()
        p = self.accent_center(t, 1)
        to = c.mapFromScene(p + QPointF(54, 40))
        undo = len(c._undo)
        for cancel in ("escape", "right"):
            QTest.mousePress(c.viewport(), Qt.LeftButton, Qt.NoModifier, c.mapFromScene(p))
            QTest.mouseMove(c.viewport(), to)
            self.assertNotEqual(t.accent_edits, studio.hearts.DEFAULT)
            if cancel == "escape":
                QTest.keyClick(c, Qt.Key_Escape)
            else:
                QTest.mouseClick(c.viewport(), Qt.RightButton, Qt.NoModifier, to)
            QTest.mouseRelease(c.viewport(), Qt.LeftButton, Qt.NoModifier, to)
            self.assertEqual(t.accent_edits, studio.hearts.DEFAULT)
            self.assertEqual(len(c._undo), undo)
        QTest.keyClick(c, Qt.Key_Up, Qt.ShiftModifier)
        QTest.keyClick(c, Qt.Key_Left)
        self.assertLess((self.accent_center(t, 1) - p - QPointF(-1, -10)).manhattanLength(), .001)
        QTest.keyClick(c, Qt.Key_Delete)
        self.assertEqual(len(c.texts), 1)
        self.assertTrue(t._accent_paths[1].isEmpty())
        self.assertEqual(w.sp_accent_size.value(), 0)
        QTest.keyClick(c, Qt.Key_Escape)
        self.assertIsNone(t.accent_index)
        self.assertEqual(w.cb_accent.currentIndex(), 0)
        w.cb_accent.setCurrentIndex(2)
        w.b_accent_reset.click()
        self.assertEqual(t.accent_edits, studio.hearts.DEFAULT)
        self.assertEqual(self.accent_center(t, 1), p)

    def test_three_heart_controls_survive_edits_stretch_and_copy(self):
        w, c, t = self.pink_text()
        expected = ((-35, -28, 135), (42, 21, 64), (0, 49, 207))
        for i, (x, y, pct) in enumerate(expected):
            w.cb_accent.setCurrentIndex(i+1)
            w.sp_accent_size.setValue(pct)
            w.sp_accent_x.setValue(x)
            w.sp_accent_y.setValue(y)
            self.assertEqual(studio.hearts.pixels(t, i), (x, y, pct))
        edits = t.accent_edits
        w.txt_content.setPlainText("去惹")
        self.assertEqual(t.accent_edits, edits)
        w.sp_size.setValue(140)
        w.sp_scale_x.setValue(150)
        self.assertEqual(w.sp_accent_y.value(), 98)
        for i, (x, y, pct) in enumerate(expected):
            w.cb_accent.setCurrentIndex(i+1)
            self.assertEqual((w.sp_accent_x.value(), w.sp_accent_y.value(),
                              w.sp_accent_size.value()), (3*x, 2*y, pct))
        w.cb_accent.setCurrentIndex(2)
        w.b_scale0.click()
        self.assertEqual((w.sp_accent_x.value(), w.sp_accent_y.value()), (84, 42))
        w.ck_accents.setChecked(False)
        self.assertIsNone(t.accent_index)
        self.assertTrue(w.accent_panel.isHidden())
        w.ck_accents.setChecked(True)
        self.assertEqual(t.accent_edits, edits)
        w.duplicate_object()
        other = c.selected_text()
        self.assertIsNot(other, t)
        self.assertEqual(other.accent_edits, edits)
        w.cb_accent.setCurrentIndex(3)
        w.b_accent_reset.click()
        self.assertEqual(t.accent_edits, edits)
        self.assertEqual(other.accent_edits, edits[:2] + studio.hearts.DEFAULT[2:])
        c.scene().clearSelection()
        w._comic_preset("pink")
        self.assertEqual(c.selected_text().accent_edits, studio.hearts.DEFAULT)

    def test_tiny_or_overlapping_accents_remain_individually_reachable(self):
        w, c, t = self.pink_text()
        w.cb_accent.setCurrentIndex(1)
        w.sp_accent_size.setValue(5)
        c.resetTransform()
        c.scale(.25, .25)
        c._refresh_handles()
        point = self.accent_center(t, 0)
        self.drag(point, point + QPointF(-64, 40))
        self.assertLess((self.accent_center(t, 0) - point - QPointF(-64, 40)).manhattanLength(), 6)
        self.assertEqual(w.sp_accent_size.value(), 5)
        w.b_accent_reset.click()
        c.fit()
        for i in range(3):
            w.cb_accent.setCurrentIndex(i+1)
            w.center_object()
            self.assertLess((self.accent_center(t, i) - QPointF(300, 270)).manhattanLength(), .01)
        self.drag(QPointF(300, 270), QPointF(367, 294))
        self.assertEqual(t.accent_index, 2)
        self.assertLess((self.accent_center(t, 2) - QPointF(367, 294)).manhattanLength(), 2.5)
        for i in (0, 1):
            self.assertLess((self.accent_center(t, i) - QPointF(300, 270)).manhattanLength(), .01)
        self.assertEqual(w.quick_buttons[3].text(), "隐藏")
        w.quick_buttons[3].click()
        self.assertTrue(t._accent_paths[2].isEmpty())
        w.cb_accent.setCurrentIndex(0)
        self.assertEqual(w.quick_buttons[3].text(), "删除")

    def test_accent_group_drag_and_edit_while_switching_pages(self):
        w, c, t = self.pink_text()
        w.cb_accent.setCurrentIndex(1)
        c.modify_accent(dx=-56, dy=-20, percent=166)
        c.modify_accent(dx=w.sp_accent_x.maximum() + 1)
        self.assertEqual(studio.hearts.decode(t.accent_edits), t.accent_edits)
        c.modify_accent(dx=-56)
        edits = t.accent_edits
        word = t.mapToScene(t._char_paths[0].boundingRect().center())
        before = [self.accent_center(t, i) for i in range(3)]
        self.drag(word, word + QPointF(46, 35))
        self.assertEqual(w.cb_accent.currentIndex(), 0)
        self.assertIsNone(t.accent_index)
        self.assertEqual(t.accent_edits, edits)
        for i, center in enumerate(before):
            self.assertLess((self.accent_center(t, i) - center - QPointF(46, 35)).manhattanLength(), 2.5)
        point = self.accent_center(t, 1)
        QTest.mousePress(c.viewport(), Qt.LeftButton, Qt.NoModifier, c.mapFromScene(point))
        QTest.mouseMove(c.viewport(), c.mapFromScene(point + QPointF(72, 43)))
        changed = t.accent_edits
        self.assertNotEqual(changed, edits)
        w.next_image()
        QTest.mouseRelease(c.viewport(), Qt.LeftButton)
        self.assertIsNone(c._accent_drag)
        self.assertFalse(w.accent_panel.isVisible())
        w.prev_image()
        self.assertEqual(c.texts[0].accent_edits, changed)
        c.undo()
        self.assertEqual(c.texts[0].accent_edits, edits)

    def test_ink_shapes_deterministic_with_custom_characters_and_fallback(self):
        w, c, t = self.pink_text()
        self.assertTrue(w.ck_ink.isChecked() and t.brush_ink)
        for text in ("哦？", "去惹", "好美！", "嗯嗯～", "Hello?!"):
            w.txt_content.setPlainText(text)
            self.assertEqual(len(t._char_paths), len(text))
            self.assertTrue(all(not p.isEmpty() for p in t._char_paths))
            ink = t._text_path
            restored = studio.StrokeTextItem.from_dict(t.to_dict())
            self.assertEqual(restored._text_path, ink)
            w.ck_ink.setChecked(False)
            self.assertNotEqual(t._text_path, ink)
            w.ck_ink.setChecked(True)
            self.assertEqual(t._text_path, ink)
        w.ck_hand.setChecked(False)
        self.assertFalse(w.ck_ink.isEnabled())
        ordinary = c.render_full()
        w.ck_ink.setChecked(False)
        self.assertEqual(c.render_full(), ordinary)

    def test_accent_draft_legacy_validation_and_export(self):
        w, c, t = self.pink_text()
        path = c.src_path
        for i, pct in enumerate((145, 0, 77)):
            w.cb_accent.setCurrentIndex(i+1)
            c.modify_accent(dx=-56+42*i, dy=16*i, percent=pct)
        saved = self.root / "手写.mosaic.json"
        w._draft_path = saved
        self.assertTrue(w.save_draft())
        rendered = c.render_full()
        state = c._state()
        w.next_image()
        ok, errors, out = w.export_batch_paths([path])
        self.assertEqual((ok, errors), (1, []))
        for mode in ("无信息", "马赛克"):
            image = studio.QImage(str(out / mode / path.name))
            self.assertEqual(image.convertToFormat(rendered.format()), rendered)
        w.prev_image()
        self.assertEqual(c._state(), state)
        with patch.object(w, "_refresh_folders"), patch.object(studio.QMessageBox, "warning") as warn:
            self.assertTrue(w._read_draft(saved), str(warn.call_args))
            self.assertEqual(c._state(), state)
            self.assertEqual(c.render_full(), rendered)
            doc = json.loads(saved.read_text("utf-8"))
            data = doc["pages"][0]["texts"][0]
            for value in ([], [[0, 0, 501]]*3, [[0, 0, True]]*3, [[float("nan"), 0, 60]]*3):
                data["accent_edits"] = value
                saved.write_text(json.dumps(doc), "utf-8")
                self.assertFalse(w._read_draft(saved))
                self.assertEqual(c._state(), state)
            data.pop("brush_ink")
            data.pop("accent_edits")
            saved.write_text(json.dumps(doc), "utf-8")
            self.assertTrue(w._read_draft(saved))
            self.assertFalse(c.texts[0].brush_ink)
            self.assertEqual(c.texts[0].accent_edits, studio.hearts.DEFAULT)

    def test_ink_cache_and_inline_hearts_after_reflow(self):
        w, c, t = self.pink_text()
        w.txt_content.setPlainText("晚霞♥\n嗯嗯？！")
        w._set_vertical(False)
        w.cb_accent.setCurrentIndex(2)
        c.modify_accent(dx=43, dy=-29, percent=73)
        edits = t.accent_edits
        self.assertEqual(len(t._inline_hearts), 1)
        inline = t._inline_hearts[0][0]
        w.sp_accent_x.setValue(-12)
        self.assertEqual(t._inline_hearts[0][0], inline)
        w.sp_accent_x.setValue(43)
        w.b_fit_box.setChecked(True)
        self.assertEqual(t.accent_edits, edits)
        full = c.render_full()
        studio.lettering._font_source.cache_clear()
        t.set_text(t.text)
        self.assertEqual(c.render_full(), full)
        self.assertEqual(t.accent_edits, edits)
        w._save_settings()
        defaults = json.loads(studio.SETTINGS_PATH.read_text("utf-8"))["text_style"]
        self.assertTrue(defaults["brush_ink"])
        self.assertNotIn("accent_edits", defaults)

    def test_manga_gallery_cancel_preview_and_full_phrase(self):
        w = self.win
        c = self.canvas_for_mouse()
        initial, history = c._state(), len(c._undo)
        phrase = "好きっ！今天好开心"

        def trial(g):
            g.setAttribute(Qt.WA_DontShowOnScreen, True)
            g.resize(700, 510)
            g.show()
            g.input.setText(phrase)
            g.h_button.click()
            g.tones["sakura"].click()
            g.light.click()
            g.refresh()
            self.app.processEvents()
            self.assertEqual(len(g.cards), 12)
            self.assertTrue(g.width() <= 700 and g.height() <= 510)
            for card in g.cards.values():
                self.assertEqual(card.item.text, phrase[:4])
                self.assertEqual(card.item.manga_palette, "sakura")
                self.assertFalse(card.item.vertical)
                self.assertTrue(card.light)
                self.assertTrue(g.rect().contains(card.geometry()))
            self.assertFalse(g.grab().isNull())
            self.assertEqual(c._state(), initial)
            self.assertEqual(len(c._undo), history)

        def cancel(g):
            trial(g)
            QTest.keyClick(g, Qt.Key_Escape)
            return g.result()

        def apply(g):
            trial(g)
            QTest.mouseClick(g.cards["spark"], Qt.LeftButton)
            return g.result()

        with patch.object(studio.MangaGallery, "exec", cancel):
            w._open_manga_gallery()
        self.assertEqual(c._state(), initial)
        self.assertEqual(len(c._undo), history)
        with patch.object(studio.MangaGallery, "exec", apply):
            w._open_manga_gallery()
        t = c.selected_text()
        self.assertEqual((t.manga_style, t.manga_palette, t.text), ("spark", "sakura", phrase))
        self.assertFalse(t.vertical)
        self.assertEqual(len(c._undo), history+1)
        self.assertTrue(w.manga_options.isVisible())
        c.undo()
        self.assertEqual(c._state(), initial)
        self.assertTrue(w.manga_options.isHidden())

    def test_manga_all_palettes_both_directions_and_serialization(self):
        seen = set()
        for key, style in studio.manga.LOOKS.items():
            for vertical in (False, True):
                for palette in studio.manga.PALETTES:
                    with self.subTest(key=key, vertical=vertical, palette=palette):
                        t = studio.StrokeTextItem(text=style.sample, size=63,
                                                  **studio.manga.preset(key, 63, vertical, palette))
                        self.assertTrue(t._manga_marks)
                        self.assertEqual(len(t._char_paths), len(style.sample))
                        self.assertTrue(all(not p.isEmpty() for p in t._char_paths))
                        self.assertTrue(all(t._rect.contains(part[0].boundingRect()) for part in t._manga_marks))
                        frame = studio.QImage(360, 360, studio.QImage.Format_ARGB32_Premultiplied)
                        frame.fill(Qt.white)
                        painter = studio.QPainter(frame)
                        try:
                            painter.translate(QPointF(180, 180) - t.transformOriginPoint())
                            t.paint(painter, None)
                        finally:
                            painter.end()
                        if palette != "original":
                            self.assertEqual(frame.allGray(), palette == "mono")
                        if vertical and palette == "original":
                            seen.add(bytes(frame.constBits()))
                        other = studio.StrokeTextItem.from_dict(t.to_dict())
                        self.assertEqual(t.to_dict(), other.to_dict())
                        self.assertEqual(t._text_path, other._text_path)
        self.assertEqual(len(seen), 12)

    def test_manga_word_menu_changes_only_the_preview(self):
        w = self.win
        c = self.canvas_for_mouse()
        initial = c._state()
        g = studio.MangaGallery(w, studio.StrokeTextItem)
        g.setAttribute(Qt.WA_DontShowOnScreen, True)
        g.show()
        self.app.processEvents()
        words = {a.text(): a for group in g.words.menu().actions() for a in group.menu().actions()}
        self.assertEqual(len(words), 32)
        g.input.setText("自己写的")
        words["ドキドキ"].trigger()
        self.assertEqual(g.phrase(), "ドキドキ")
        self.assertTrue(all(card.item.text == "ドキドキ" for card in g.cards.values()))
        g.input.undo()
        self.assertEqual(g.input.text(), "自己写的")
        words["咔嚓"].trigger()
        self.assertEqual(g.phrase(), "咔嚓")
        g.reject()
        g.deleteLater()
        self.assertEqual(c._state(), initial)

    def test_sound_catalog_and_cross_language_lookup(self):
        from mosaic_manga_gallery import PHRASES
        from mosaic_words import BY_JA, GROUPS, SOUNDS, WRITINGS, find_sounds, fold
        self.assertGreaterEqual(len(GROUPS), 22)
        self.assertEqual(len(BY_JA), len(SOUNDS))
        self.assertEqual(len(WRITINGS), len(SOUNDS) * 2)
        self.assertGreaterEqual(len(WRITINGS), 352)
        self.assertEqual(len({''.join(c for c in fold(w) if c.isalnum()) for w in WRITINGS}),
                         len(WRITINGS))
        self.assertTrue(all(w in WRITINGS for _, quick in PHRASES for w in quick))
        for s in SOUNDS:
            for word in (s.ja, s.zh, s.romaji.upper(), ''.join(c for c in s.zh if c.isalnum()),
                         ''.join(c for c in s.ja if c.isalnum())):
                self.assertEqual(find_sounds(word)[0], s)
        for group in GROUPS:
            self.assertEqual(find_sounds(group), find_sounds(group=group))
        self.assertEqual(find_sounds(" ﾄﾞｷﾄﾞｷ ")[0], find_sounds("どきどき")[0])
        self.assertEqual(find_sounds("ｄｏｋｉｄｏｋｉ")[0].ja, "ドキドキ")
        self.assertEqual(find_sounds("心跳声"), find_sounds("心跳"))
        self.assertEqual(find_sounds("心跳 紧张")[0].zh, "怦怦")
        self.assertEqual(find_sounds("雨声 大雨")[0].ja, "ザーザー")
        self.assertEqual(find_sounds("小猫")[0].zh, "喵～")
        self.assertEqual(find_sounds("亲吻")[0].ja, "ちゅっ")
        self.assertEqual(find_sounds("雨声", group="心动脸红"), [])
        self.assertEqual(find_sounds("雨声", favorites={"しとしと"}), [BY_JA["しとしと"]])
        self.assertEqual(find_sounds(favorites=set()), [])

    def test_intimate_sounds_and_phrases(self):
        from mosaic_words import find_sounds
        sounds = find_sounds(group="亲密喘息")
        phrases = find_sounds(group="亲密短句")
        self.assertTrue({"哦齁齁齁", "啊啊啊啊", "咕~"} <= {s.zh for s in sounds})
        self.assertTrue({"不行了", "要去了"} <= {s.zh for s in phrases})
        extra = find_sounds("淫靡")
        self.assertCountEqual(find_sounds("亲密"), sounds + phrases + extra)
        self.assertCountEqual(find_sounds("性爱"), sounds + phrases + extra)
        self.assertEqual(find_sounds("呻吟 哦吼")[0].zh, "哦齁齁齁")
        self.assertEqual(find_sounds("亲密 短句 快了", favorites={"いっちゃう"})[0].zh, "要去了")
        for query in ("咕~", "咕～", "咕〜"):
            self.assertEqual([s.zh for s in find_sounds(query)], ["咕~"])

    def test_rhythm_search_keeps_pauses_and_disambiguates_scenes(self):
        from mosaic_words import find_sounds
        groups = ("贴身拍击", "床架摇响", "湿黏摩擦", "缠绵低语")
        self.assertCountEqual(find_sounds("淫靡"), [s for g in groups for s in find_sounds(group=g)])
        self.assertEqual(find_sounds("肉体碰撞 吱呀声")[0].zh, "吱呀、吱呀")
        self.assertEqual(find_sounds("肉体碰撞 加快")[0].zh, "啪啪啪！")
        self.assertEqual(find_sounds("床架 咯吱咯吱")[0].group, "床架摇响")
        self.assertEqual(find_sounds("吱呀")[0].scene, "推门吱响")
        self.assertEqual(find_sounds("咯吱咯吱")[0].scene, "搔痒怕痒")
        self.assertEqual(find_sounds("湿黏 水花")[0].zh, "啪唧啪唧")
        self.assertEqual(find_sounds("别停", group="缠绵低语")[0].zh, "别停…")
        self.assertEqual(find_sounds("ぎしあっ", favorites={"ギシッ、あっ"}), [])
        self.assertEqual(find_sounds("ぎしっあっ", favorites={"ギシッ、あっ"})[0].zh, "吱呀…啊…")

    def test_sound_picker_mouse_favorites_filter_and_settings(self):
        from mosaic_word_picker import WordPicker
        from mosaic_words import GROUPS
        w = self.win
        p = WordPicker(w, w.word_favorites)
        p.setAttribute(Qt.WA_DontShowOnScreen, True)
        p.resize(600, 390)
        p.show()
        self.app.processEvents()

        def click(row, col):
            rect = p.table.visualItemRect(p.table.item(row, col))
            QTest.mouseClick(p.table.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
            self.app.processEvents()

        self.assertEqual(p.table.horizontalScrollBar().maximum(), 0)
        p.groups.setCurrentRow(2 + GROUPS.index("风雨雷电"))
        p.search.setText("细雨")
        self.assertEqual([s.ja for s in p.rows], ["しとしと"])
        click(0, 3)
        self.assertTrue(p.isVisible())
        self.assertEqual(w.word_favorites, {"しとしと"})
        w._save_settings()
        p.reset.click()
        p.groups.setCurrentRow(1)
        self.assertEqual(len(p.rows), 1)
        click(0, 3)
        self.assertFalse(p.rows)
        self.assertTrue(p.empty.isVisible())
        self.assertIsNone(p.choice)
        p.reset.click()
        p.search.setText("未收录的场景")
        QTest.keyClick(p.search, Qt.Key_Return)
        self.assertTrue(p.isVisible())
        p.search.setText("心跳")
        self.app.processEvents()
        click(0, 2)
        self.assertEqual(p.choice, "怦怦")
        self.assertEqual(p.result(), studio.QDialog.Accepted)
        p.deleteLater()
        self.assertEqual(w.word_favorites, set())
        w._load_settings()
        self.assertEqual(w.word_favorites, {"しとしと"})
        studio.SETTINGS_PATH.write_text(json.dumps({"word_favorites": [None, {}, "?", "ぽっ", "ぽっ"]}),
                                        encoding="utf-8")
        w._load_settings()
        self.assertEqual(w.word_favorites, {"ぽっ"})

    def test_sound_picker_keyboard_and_cancel(self):
        from mosaic_word_picker import WordPicker
        for query, keys, expected in (
                ("どきどき", (Qt.Key_Return,), "ドキドキ"),
                ("咔嚓", (Qt.Key_Enter,), "咔嚓"),
                ("咕〜", (Qt.Key_Return,), "咕~"),
                ("吱呀吱呀", (Qt.Key_Return,), "吱呀、吱呀"),
                ("啪啪", (Qt.Key_Down, Qt.Key_Return), "啪、啪"),
                ("ぺちっぱん", (Qt.Key_Return,), "ぺちっ、パン"),
                ("雨声", (Qt.Key_Down, Qt.Key_Right, Qt.Key_Return), "淅淅沥沥"),
                ("心跳", (Qt.Key_Escape,), None)):
            p = WordPicker(self.win, set())
            p.setAttribute(Qt.WA_DontShowOnScreen, True)
            p.show()
            p.search.setText(query)
            self.app.processEvents()
            for i, key in enumerate(keys):
                QTest.keyClick(p.search if not i else p.table, key)
            self.assertEqual(p.choice, expected)
            self.assertFalse(p.isVisible())
            p.deleteLater()

    def test_sound_library_previews_whole_word_and_respects_cancel(self):
        from mosaic_word_picker import WordPicker
        w = self.win
        c = self.canvas_for_mouse()
        before = c._state()
        g = studio.MangaGallery(w, studio.StrokeTextItem)
        g.input.setText("自写台词")
        g.h_button.click()
        g.tones["sakura"].click()

        def select(picker):
            picker.search.setText("小鸟啼鸣")
            picker.pick_cell(0, 1)
            return picker.result()

        with patch.object(WordPicker, "exec", select):
            g.library.click()
        self.assertEqual(g.phrase(), "チュンチュン")
        self.assertNotIn("前 4 字", g.note.text())
        self.assertTrue(all(card.item.text == g.phrase() and not card.item.vertical
                            and card.item.manga_palette == "sakura" for card in g.cards.values()))
        with patch.object(WordPicker, "exec", return_value=studio.QDialog.Rejected):
            g.library.click()
        self.assertEqual(g.phrase(), "チュンチュン")
        g.input.undo()
        self.assertEqual(g.input.text(), "自写台词")
        g.reject()
        g.deleteLater()
        self.assertEqual(c._state(), before)

    def test_sound_word_new_layer_position_undo_and_cancel(self):
        from mosaic_word_picker import WordPicker
        w = self.win
        c = self.canvas_for_mouse()
        w._comic_preset("peach", phrase="晚安")
        original = c.selected_text()
        original.setRotation(8)
        original.set_style(size=39)
        original.setPos(QPointF(300, 270) - original.transformOriginPoint())
        before = c._state()
        depth = len(c._undo)
        with patch.object(WordPicker, "exec", return_value=studio.QDialog.Rejected), \
             patch.object(studio.MangaGallery, "exec") as gallery:
            w.b_words.click()
            gallery.assert_not_called()

        def pick(p):
            p.search.setText("心跳")
            p.pick_cell(0, 3)
            p.pick_cell(0, 1)
            return p.result()

        def cancel(g):
            self.assertEqual(g.original, "")
            self.assertEqual(g.phrase(), "ドキドキ")
            g.reject()
            return g.result()

        def apply(g):
            self.assertEqual(g.phrase(), "ドキドキ")
            g.tones["sakura"].click()
            g.cards["pulse"].click()
            return g.result()

        with patch.object(WordPicker, "exec", pick), patch.object(studio.MangaGallery, "exec", cancel):
            w._open_manga_gallery(from_library=True)
        self.assertEqual(w.word_favorites, {"ドキドキ"})
        self.assertEqual(c._state(), before)
        self.assertEqual(len(c._undo), depth)
        self.assertIs(c.selected_text(), original)
        saved = original.to_dict()
        with patch.object(WordPicker, "exec", pick), patch.object(studio.MangaGallery, "exec", apply):
            w.b_words.click()
        added = c.selected_text()
        self.assertEqual(len(c.texts), 2)
        self.assertEqual(original.to_dict(), saved)
        self.assertEqual((added.text, added.manga_style, added.manga_palette), ("ドキドキ", "pulse", "sakura"))
        rect = added.mapRectToScene(added.content_bounds())
        self.assertFalse(rect.intersects(original.mapRectToScene(original.content_bounds())))
        self.assertTrue(QRectF(0, 0, 600, 540).contains(rect))
        self.assertEqual(len(c._undo), depth + 1)
        after = c._state()
        c.undo()
        self.assertEqual(c._state(), before)
        c.redo()
        self.assertEqual(c._state(), after)

    def test_ink_dictionary_variants_and_optical_layout(self):
        ink = studio.ink
        chars = set("".join(studio.WRITINGS))
        self.assertEqual({ch for ch in chars if not ink.strokes_for(ch)}, set())
        for kind in ("soft", "fine", "bold"):
            for ch in chars:
                self.assertFalse(ink.outline(ch, kind, 0).isEmpty(), (kind, ch))
        self.assertNotEqual(ink.outline("ド", "soft", 0), ink.outline("ド", "soft", 1))
        t = studio.StrokeTextItem(text="ドキドキ", size=78, **studio.manga.preset("pulse", 78, False))
        original = t._text_path
        for kind in ("fine", "bold"):
            t.set_style(ink_kind=kind)
            self.assertNotEqual(original, t._text_path)
        for flow in ("straight", "fade", "arc", "rush"):
            t.set_style(ink_flow=flow, ink_kind="soft")
            self.assertNotEqual(original, t._text_path)
        t.set_style(ink_kind="auto", ink_flow="auto", ink_seed=1)
        self.assertNotEqual(original, t._text_path)
        t.set_style(ink_seed=0)
        self.assertEqual(original, t._text_path)
        for word in ("ぎゅっ", "はぁはぁ", "ドカーン", "きらきら", "淅淅沥沥", "哦？", "去惹",
                     "哦齁齁齁", "啊啊啊啊", "咕~", "不行了", "要去了",
                     "吱呀、吱呀", "ギシッ、あっ", "啪嗒、啪！", "滋溜滋溜", "别停…"):
            for vertical in (False, True):
                for key in studio.manga.LOOKS:
                    t.set_style(text=word, **studio.manga.preset(key, 78, vertical))
                    self.assertEqual(len(t._char_paths), len(word))
                    for i, path in enumerate(t._char_paths):
                        self.assertTrue(t.content_bounds().contains(path.boundingRect()), (word, key))
                        if i:
                            self.assertFalse(path.intersects(t._char_paths[i-1]), (word, key, i))

    def test_ink_wrapping_and_unlisted_text(self):
        for vertical in (False, True):
            t = studio.StrokeTextItem(text="ぎゅっ！\nねー", size=72, chars=1,
                                      **studio.manga.preset("peach", 72, vertical, ink_flow="straight"))
            boxes = [p.boundingRect() for p in t._char_paths]
            self.assertEqual(len(boxes), 6)
            for a, b in ((0, 1), (1, 2), (2, 3), (4, 5)):
                self.assertTrue(boxes[a].bottom() < boxes[b].top() if vertical else
                                boxes[a].right() < boxes[b].left())
            self.assertTrue(boxes[4].right() < boxes[0].left() if vertical else
                            boxes[4].top() > boxes[0].bottom())
            t.set_style(text="A♥️ 風\n山", chars=7)
            self.assertEqual(len(t._char_paths), 3)
            self.assertTrue(all(not p.isEmpty() for p in t._char_paths))

    def test_ink_breaks_at_pauses_and_avoids_lone_endings(self):
        def split(text, limit):
            tokens = [("nl" if ch == "\n" else "char", ch) for ch in text]
            lines = studio.ink._lines(tokens, limit, True, None, 60, 60)
            return ["".join(ch for _, ch in row) for row in lines]

        self.assertEqual(split("咚咚咚…心跳加速！", 7), ["咚咚咚…", "心跳加速！"])
        self.assertEqual(split("きらきらふわふわ", 7), ["きらきらふわ", "ふわ"])
        self.assertEqual(split("心跳「ぎゅっ！」", 3), ["心跳", "「ぎゅっ！」"])
        self.assertEqual(split("ぎゅっ！\n\nねー", 1), ["ぎゅっ！", "", "ねー"])
        self.assertEqual(split("ドキドキ！", 4), ["ドキドキ！"])
        self.assertEqual(split("咕~咕~", 1), ["咕~", "咕~"])

    def test_ink_panel_and_selected_gallery_are_lossless(self):
        w, c, t = self.pink_text()
        w.txt_content.setPlainText("ぎゅっ！\nぎゅっ！")
        w.cb_accent.setCurrentIndex(2)
        c.modify_accent(dx=42, dy=-19, percent=78)
        t.set_style(scale_x=1.13, scale_y=.81)
        t.set_glyph_edits(((1, .1, -.2, 126, 12), (6, .23, -.09, 77, -7)))
        initial, center = c._state(), t._scene_center()
        history = len(c._undo)
        controls = w.ink_controls
        controls.pen.setCurrentIndex(controls.pen.findData("fine"))
        controls.flow.setCurrentIndex(controls.flow.findData("arc"))
        controls.remix.click()
        self.assertEqual((t.ink_kind, t.ink_flow, t.ink_seed), ("fine", "arc", 1))
        self.assertEqual(len(c._undo), history+3)
        self.assertLess((center-t._scene_center()).manhattanLength(), .001)
        expected = {}

        def trial(g):
            self.assertEqual(g.ink_controls.options(), controls.options())
            self.assertEqual(g.cards["pulse"].item.text, t.text[:4])
            g.full.click()
            g.ink_controls.remix.click()
            g.h_button.click()
            preview = g.cards["pulse"].item
            self.assertEqual(preview.glyph_edits, t.glyph_edits)
            self.assertEqual(preview.accent_edits, t.accent_edits)
            self.assertEqual(preview.rotation(), t.rotation())
            expected["ink"] = preview._text_path
            expected["hearts"] = preview._accent_paths
            g.cards["pulse"].click()
            return g.result()

        with patch.object(studio.MangaGallery, "exec", trial):
            w._open_manga_gallery()
        self.assertEqual(t.ink_seed, 2)
        self.assertEqual(t._text_path, expected["ink"])
        self.assertEqual(t._accent_paths, expected["hearts"])
        for _ in range(4):
            c.undo()
        self.assertEqual(c._state(), initial)
        for _ in range(4):
            c.redo()
        t = c.texts[0]
        self.assertEqual(t._text_path, expected["ink"])
        self.assertEqual(t._accent_paths, expected["hearts"])

    def test_letter_drag_rotate_scale_cancel_nudge_and_reset(self):
        w, c, t = self.pink_text()
        w.txt_content.setPlainText("ドキドキ")
        t.set_style(vertical=False, scale_x=1.23, scale_y=.86)
        initial = c._state()
        d = studio.glyphs.LetterDialog(w, t)
        self.addCleanup(d.deleteLater)
        d.setAttribute(Qt.WA_DontShowOnScreen, True)
        d.show()
        self.app.processEvents()
        v = d.view

        def drag(a, b, cancel=False):
            QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, a.toPoint())
            QTest.mouseMove(v, b.toPoint())
            if cancel:
                QTest.keyClick(v, Qt.Key_Escape)
            QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, b.toPoint())
            self.app.processEvents()

        center = v.matrix().map(d.item._char_paths[1]).boundingRect().center()
        drag(center, center+QPointF(11, -27))
        self.assertEqual(v.index, 1)
        self.assertLess((v.frame()[0].center()-center-QPointF(11, -27)).manhattanLength(), .1)
        knob = v.frame()[1]
        drag(knob, knob+QPointF(27, 0))
        self.assertGreater(d.angle_spin.value(), 0)
        grip = v.frame()[2]
        drag(grip, grip+QPointF(12, 8))
        self.assertGreater(d.scale_spin.value(), 100)
        self.assertEqual(len(d.past), 3)
        snapshot = d.item.glyph_edits
        self.assertEqual(len(snapshot), 1)
        center = v.frame()[0].center()
        drag(center, center+QPointF(-9, 32), cancel=True)
        self.assertTrue(d.isVisible())
        self.assertEqual(d.item.glyph_edits, snapshot)
        start = d.x_spin.value()
        QTest.keyClick(v, Qt.Key_Right, Qt.ShiftModifier)
        self.assertAlmostEqual(d.x_spin.value(), start+10)
        d.b_undo.click()
        self.assertEqual(d.item.glyph_edits, snapshot)
        d.b_redo.click()
        self.assertAlmostEqual(d.x_spin.value(), start+10)
        d.selector.setCurrentIndex(3)
        d.angle_spin.setValue(-16)
        self.assertEqual(len(d.item.glyph_edits), 2)
        d.reset_one.click()
        self.assertEqual(len(d.item.glyph_edits), 1)
        d.reset_all.click()
        self.assertEqual(d.item.glyph_edits, ())
        self.assertFalse(d.apply.isEnabled())
        self.assertEqual(c._state(), initial)
        d.reject()

    def test_letter_apply_is_atomic_and_does_not_move_other_letters_or_hearts(self):
        w, c, t = self.pink_text()
        w.txt_content.setPlainText("去惹")
        w.cb_accent.setCurrentIndex(2)
        c.modify_accent(dx=22, dy=8, percent=68)
        before, history = c._state(), len(c._undo)
        paths = [t.mapToScene(p) for p in t._char_paths+t._accent_paths]
        center = t._scene_center()

        def edit(d):
            d.scale_spin.setValue(145)
            d.angle_spin.setValue(11)
            d.y_spin.setValue(-51)
            d.x_spin.setValue(12)
            self.assertTrue(d.apply.isEnabled())
            self.assertEqual(c._state(), before)
            if accept:
                d.apply.click()
            else:
                d.reject()
            return d.result()

        with patch.object(studio.glyphs.LetterDialog, "exec", edit):
            accept = False
            w.b_letters.click()
            self.assertEqual((c._state(), len(c._undo)), (before, history))
            accept = True
            w.b_letters.click()
        self.assertEqual(len(c._undo), history+1)
        self.assertLess((center-t._scene_center()).manhattanLength(), .001)
        after = [t.mapToScene(p) for p in t._char_paths+t._accent_paths]
        self.assertNotEqual(after[0], paths[0])
        self.assertEqual(after[1:], paths[1:])
        self.assertTrue(t.content_bounds().contains(t._char_paths[0].boundingRect()))
        manual = t.glyph_edits
        c.undo()
        self.assertEqual(c._state(), before)
        c.redo()
        self.assertEqual(c.texts[0].glyph_edits, manual)

    def test_letter_edits_follow_typing_without_counting_spaces_or_hearts(self):
        edits = ((0, .4, .5, 87, 6), (2, -.3, -.25, 104, -8))
        t = studio.StrokeTextItem(text="キ ♡ ラ\nッ", hand=True, brush_ink=True, glyph_edits=edits)
        t.set_text("キ♥️ ラッ")
        self.assertEqual(t.glyph_edits, edits)
        t.set_text("キ♥️ ララッ")
        self.assertEqual([r[0] for r in t.glyph_edits], [0, 3])
        t.set_text("ピララッ")
        self.assertEqual([r[0] for r in t.glyph_edits], [0, 3])
        t.set_text("ララッ")
        self.assertEqual(t.glyph_edits, edits[1:])
        t.set_text("♡")
        self.assertEqual((t.glyph_edits, t._char_paths), ((), []))

    def test_letter_edits_survive_inline_cancel_and_composition_in_either_editor(self):
        w, c, t = self.pink_text()
        edits = ((1, -.12, .15, 112, -21),)
        t.set_glyph_edits(edits)
        before, history = c._state(), len(c._undo)
        w._open_inline_editor(t)
        w.inline_edit.clear()
        w.inline_edit.setPlainText("去")
        QTest.keyClick(w.inline_edit, Qt.Key_Escape)
        self.assertEqual((c._state(), len(c._undo)), (before, history))
        w._open_inline_editor(t)
        w.inline_edit.clear()
        w.inline_edit.setPlainText("去")
        w.inline_edit.setPlainText("去惹")
        w._close_inline_editor()
        self.assertEqual(t.glyph_edits, edits)
        self.assertEqual(len(c._undo), history+1)
        self.app.sendEvent(w.txt_content, QFocusEvent(QEvent.FocusIn))
        w.txt_content.clear()
        w.txt_content.setPlainText("咚")
        w.txt_content.setPlainText("咚咚")
        self.app.sendEvent(w.txt_content, QFocusEvent(QEvent.FocusOut))
        self.assertEqual((t.text, t.glyph_edits), ("咚咚", edits))
        self.assertIsNone(w._panel_before)

    def test_ink_draft_validation_persistence_export_and_legacy(self):
        c = self.canvas_for_mouse()
        w = self.win
        options = dict(ink_kind="fine", ink_flow="rush", ink_seed=11)
        w._comic_preset("spark", phrase="きらきら", vertical=False, ink_options=options)
        edits = ((1, -.01, .17, 95, -8), (3, .04, -.12, 114, 11))
        t = c.selected_text()
        t.set_glyph_edits(edits)
        w.duplicate_object()
        self.assertEqual(c.selected_text().glyph_edits, edits)
        src, state, image = c.src_path, c._state(), c.render_full()
        saved = self.root / "笔触.mosaic.json"
        w._draft_path = saved
        self.assertTrue(w.save_draft())
        w.next_image()
        ok, errors, folder = w.export_batch_paths([src])
        self.assertEqual((ok, errors), (1, []))
        for kind in ("无信息", "马赛克"):
            exported = studio.QImage(str(folder / kind / src.name))
            self.assertEqual(exported.convertToFormat(image.format()), image)
        with patch.object(w, "_refresh_folders"), patch.object(studio.QMessageBox, "warning") as warn:
            self.assertTrue(w._read_draft(saved), str(warn.call_args))
            self.assertEqual(c._state(), state)
            self.assertEqual(c.render_full(), image)
            doc = json.loads(saved.read_text("utf-8"))
            record = doc["pages"][0]["texts"][0]
            invalid_edits = (None, [1], [[4, 0, 0, 80, 0]], [[0, 0, 0, 10, 0]],
                             [[1, float("nan"), 0, 100, 0]], [edits[0], edits[0]])
            invalid = [("ink_kind", "other"), ("ink_flow", "other"), ("ink_seed", True),
                       ("ink_seed", -1), ("ink_seed", 65536)]
            for key, value in invalid + [("glyph_edits", v) for v in invalid_edits]:
                old, record[key] = record[key], value
                saved.write_text(json.dumps(doc), "utf-8")
                self.assertFalse(w._read_draft(saved), (key, value))
                self.assertEqual(c._state(), state)
                record[key] = old
            for key in (*options, "glyph_edits"):
                record.pop(key)
            saved.write_text(json.dumps(doc), "utf-8")
            self.assertTrue(w._read_draft(saved))
            self.assertEqual((c.texts[0].ink_kind, c.texts[0].glyph_edits), ("classic", ()))
            self.assertEqual(c.texts[1].glyph_edits, edits)

    def test_manga_cycle_preserves_text_anchor_rotation_and_adjusted_hearts(self):
        w, c, t = self.pink_text()
        w.txt_content.setPlainText("晚安～\nまたねっ")
        w.cb_accent.setCurrentIndex(2)
        c.modify_accent(dx=44, dy=17, percent=146)
        before = t._scene_center()
        manual, phrase = t.accent_edits, t.text
        original = c._state()
        w._comic_preset("pulse", palette="mono")
        for key in ("pulse", "shiver", "cream"):
            if key != "pulse":
                w.b_manga_next.click()
            self.assertIs(c.selected_text(), t)
            self.assertEqual((t.manga_style, t.manga_palette), (key, "mono"))
            self.assertEqual(t.accent_edits, manual)
            self.assertTrue(t.accents)
            self.assertLess((t._scene_center()-before).manhattanLength(), .001)
            self.assertEqual((t.text, t.rotation(), t.size), (phrase, 23, 70))
            self.assertIn(studio.manga.LOOKS[key].name, w.b_manga.text())
        self.assertEqual(len(c.texts), 1)
        for _ in range(3):
            c.undo()
        self.assertEqual(c._state(), original)
        c.redo()
        self.assertEqual((c.texts[0].manga_style, c.texts[0].accent_edits), ("pulse", manual))

    def test_manga_preview_existing_original_and_single_heart(self):
        w = self.win
        c = self.canvas_for_mouse()
        w._comic_preset("solid")
        original_heart = c.selected_text().to_dict()
        w._comic_preset("ink", phrase="そっと…\nあっ！", vertical=False)
        self.assertEqual(len(c.texts), 2)
        self.assertEqual(c.texts[0].to_dict(), original_heart)
        t = c.selected_text()
        old = t.to_dict()

        def apply(g):
            self.assertEqual(g.original, t.text)
            self.assertTrue(g.input.isReadOnly())
            self.assertFalse(g.vertical)
            g.examples.click()
            self.assertEqual(g.cards["tone"].item.text, studio.manga.LOOKS["tone"].sample)
            g.tones["mono"].click()
            g.v_button.click()
            g.cards["tone"].click()
            return g.result()

        with patch.object(studio.MangaGallery, "exec", apply):
            w._open_manga_gallery()
        self.assertEqual((t.text, t.vertical, t.manga_palette), (old["text"], True, "mono"))
        self.assertEqual(t.manga_style, "tone")
        self.assertEqual(c.texts[0].to_dict(), original_heart)
        w._comic_preset("speech")
        self.assertFalse(t.manga_style)
        self.assertFalse(t._manga_marks)
        self.assertTrue(w.manga_options.isHidden())
        self.assertEqual(t.bubble, "speech")

    def test_manga_marks_power_and_remove_are_reversible(self):
        c = self.canvas_for_mouse()
        w = self.win
        w._comic_preset("echo")
        t = c.selected_text()
        t.setRotation(-34)
        center = t.mapToScene(t._text_path.boundingRect().center())
        original = c.render_full()
        n = len(c._undo)
        w.ck_manga_marks.setChecked(False)
        self.assertFalse(t._manga_marks)
        self.assertLess((t.mapToScene(t._text_path.boundingRect().center())-center).manhattanLength(), .001)
        unmarked = c.render_full()
        self.assertNotEqual(unmarked, original)
        w.sp_manga_amount.setValue(152)
        self.assertEqual(t.manga_amount, 152)
        self.assertNotEqual(unmarked, c.render_full())
        w.sp_manga_amount.setValue(0)
        self.assertEqual(t.manga_amount, 0)
        w.b_clear_manga.click()
        self.assertFalse(t.manga_style)
        self.assertTrue(w.manga_options.isHidden())
        self.assertEqual(len(c._undo), n+4)
        for _ in range(4):
            c.undo()
        self.assertEqual(c.render_full(), original)

    def test_manga_vertical_kana_long_vowel_and_punctuation(self):
        for vertical in (True, False):
            t = studio.StrokeTextItem(text="ドキッー…", size=90,
                                      **studio.manga.preset("spark", 90, vertical))
            first, _, small, bar, ellipsis = (cp.boundingRect() for cp in t._char_paths)
            self.assertLess(small.height(), first.height()*.75)
            for mark in (bar, ellipsis):
                if vertical:
                    self.assertGreater(mark.height(), mark.width()*1.8)
                else:
                    self.assertGreater(mark.width(), mark.height()*1.8)
            t.set_style(fit_box=True, box_w=260, box_h=300)
            self.assertEqual(t._text_path, studio.StrokeTextItem.from_dict(t.to_dict())._text_path)
            self.assertTrue(t.boundingRect().contains(t._body))

    def test_manga_hollow_color_modes_and_preserved_group_geometry(self):
        w = self.win
        c = self.canvas_for_mouse()
        w._comic_preset("hollow", phrase="心动！")
        t = c.selected_text()
        initial = c.render_full()
        for mode in ("multi", "grad", "rainbow"):
            w.cb_fill.setCurrentIndex(w.cb_fill.findData(mode))
            self.assertEqual(t.manga_style, "hollow")
            self.assertNotEqual(c.render_full(), initial)
        w.sp_scale_x.setValue(128)
        w.sp_scale_y.setValue(83)
        w.sp_rot.setValue(-28)
        center = t._scene_center()
        w.b_manga_prev.click()
        self.assertEqual(t.manga_style, "spark")
        self.assertLess((t._scene_center() - center).manhattanLength(), .001)
        self.assertEqual((t.scale_x, t.scale_y, t.rotation()), (1.28, .83, -28))
        expected = c.render_full()
        self.assertEqual(t.to_dict(), studio.StrokeTextItem.from_dict(t.to_dict()).to_dict())
        c.scene().clearSelection()
        self.assertEqual(c.render_full(), expected)

    def test_manga_draft_validation_copy_export_and_legacy(self):
        c = self.canvas_for_mouse()
        w = self.win
        src = c.src_path
        w._comic_preset("tone", phrase="咚！", palette="mono")
        w.sp_manga_amount.setValue(138)
        w.duplicate_object()
        self.assertEqual(c.selected_text().manga_amount, 138)
        w.b_manga_next.click()
        c.selected_text().moveBy(165, 38)
        w.ck_manga_marks.setChecked(False)
        image, state = c.render_full(), c._state()
        saved = self.root / "字效.mosaic.json"
        w._draft_path = saved
        self.assertTrue(w.save_draft())
        w.next_image()
        ok, errors, folder = w.export_batch_paths([src])
        self.assertEqual((ok, errors), (1, []))
        for kind in ("无信息", "马赛克"):
            exported = studio.QImage(str(folder / kind / src.name))
            self.assertEqual(exported.convertToFormat(image.format()), image)
        with patch.object(w, "_refresh_folders"), patch.object(studio.QMessageBox, "warning") as warn:
            self.assertTrue(w._read_draft(saved), str(warn.call_args))
            self.assertEqual(c._state(), state)
            self.assertEqual(c.render_full(), image)
            doc = json.loads(saved.read_text("utf-8"))
            record = doc["pages"][0]["texts"][0]
            for key, value in (("manga_amount", 161), ("manga_amount", -1), ("manga_amount", True),
                               ("manga_marks", 1), ("manga_style", "other"), ("manga_palette", "other")):
                old, record[key] = record[key], value
                saved.write_text(json.dumps(doc), "utf-8")
                self.assertFalse(w._read_draft(saved))
                self.assertEqual(c._state(), state)
                record[key] = old
            for key in ("manga_style", "manga_amount", "manga_marks", "manga_palette"):
                record.pop(key)
            saved.write_text(json.dumps(doc), "utf-8")
            self.assertTrue(w._read_draft(saved))
            self.assertEqual(c.texts[0].manga_style, "")
            self.assertEqual(c.texts[0].manga_palette, "original")

    def test_preloaded_page_matches_source_and_respects_external_changes(self):
        w, files = self.win, self.files
        self.assertEqual(w._preload[0], files[1])
        self.assertIsNotNone(w._preload[1].result(timeout=5))
        with patch.object(studio, "_open_image_oriented", wraps=studio._open_image_oriented) as read:
            w.next_image()
            read.assert_not_called()
            self.assertEqual(w.canvas.base_img.getpixel((0, 0)), (200, 1, 100, 255))
            self.assertEqual(w._preload[0], files[2])
            w._preload[1].result(timeout=5)
            Image.new("RGBA", (132, 93), (12, 15, 64, 79)).save(files[2])
            w.next_image()
            read.assert_called_once_with(files[2])
        self.assertEqual(w.canvas.base_img.size, (132, 93))
        self.assertTrue(w.canvas.src_has_alpha)
        self.assertIsNone(w._preload)
        w.prev_image()
        self.assertEqual(w._preload[0], files[0])

    def test_preload_respects_filter_budget_orientation_and_group(self):
        w = self.win
        w._preload[1].result(timeout=5)
        w.search.setText("2.png")
        self.assertEqual(w._preload[0], self.files[2])
        w._preload[1].result(timeout=5)
        photo = self.root / "EXIF.jpg"
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (65, 43), (20, 40, 100)).save(photo, exif=exif)
        with patch.object(studio, "PRELOAD_BYTES", 64):
            self.assertIsNone(studio._preload_image(photo))
        self.assertTrue(w.load_files([self.files[0], photo]))
        self.assertEqual(w._preload[0], photo)
        stamp, ready = w._preload[1].result(timeout=5)
        self.assertEqual(stamp, studio.drafts.stamp(photo))
        self.assertEqual(ready.base.size, (43, 65))
        w.next_image()
        self.assertEqual(w.canvas.img_item.img, ready.raster)
        self.assertEqual(w.canvas.base_img.size, (43, 65))
        self.assertFalse(w.canvas.src_has_alpha)
        self.assertTrue(w.load_files([self.files[1]]))
        self.assertIsNone(w._preload)

    def test_slow_and_failed_preloads_never_replace_another_page(self):
        from concurrent.futures import Future
        w = self.win
        w._drop_preload()
        slow = Future()
        slow.set_running_or_notify_cancel()
        w._preload = self.files[1], slow
        w.search.setText("2.png")
        self.assertIs(w._preload[1], slow)
        self.assertEqual(w._preload_target, self.files[2])
        self.assertIsNone(w._take_preload(self.files[1]))
        slow.set_exception(OSError("文件正在写入"))
        w._pump_thumbs()
        self.assertEqual(w._preload[0], self.files[2])
        w._preload[1].result(timeout=5)
        w.next_image()
        self.assertEqual(w.canvas.src_path, self.files[2])
        self.assertEqual(w.canvas.base_img.getpixel((0, 0)), (200, 2, 100, 255))

    def test_old_engine_lifetime_and_single_layer_restore(self):
        import weakref
        w, c = self.win, self.win.canvas
        self.assertIs(c.layer_item.owner, c.active_mosaic)
        gone = weakref.ref(c.engine)
        w.next_image()
        self.assertIsNone(gone())
        w._comic_preset("pink")
        gone = weakref.ref(c.engine)
        c.undo()
        self.assertIsNone(gone())
        c.redo()
        w.prev_image()
        with patch.object(studio, "MosaicLayer", wraps=studio.MosaicLayer) as create:
            w.next_image()
        self.assertEqual(create.call_count, 1)
        self.assertEqual(len(c.texts), 1)

    def test_gallery_caches_only_the_current_render(self):
        g = studio.MangaGallery(self.win, studio.StrokeTextItem)
        self.addCleanup(g.deleteLater)
        g._use_word("ドキドキ")
        card = g.cards["pulse"]
        card.resize(169, 155)
        first = card.grab().toImage()
        item = card.item
        cache = card._preview
        with patch.object(item, "paint", wraps=item.paint) as paint:
            g.refresh()
            self.assertIs(card.item, item)
            self.assertEqual(first, card.grab().toImage())
            self.assertIs(cache, card._preview)
            paint.assert_not_called()
            g.light.click()
            self.assertNotEqual(first, card.grab().toImage())
            card.resize(170, 156)
            card.grab()
            self.assertEqual(paint.call_count, 2)
        g.ink_controls.remix.click()
        card.grab()
        self.assertIsNot(item, card.item)
        self.assertIs(card._preview_key[0], card.item)

    def test_later_transformed_masks_stay_exact_during_drag(self):
        c = self.canvas_for_mouse()
        c.set_tool("mask")
        c.strokes.extend([
            studio.core.Stroke("black", [(56, 81), (206, 191)], shape="rect", feather=28),
            studio.core.Stroke("black", [(181, 141), (469, 310)], shape="rect", feather=54,
                               placement=(347.5, 225.6, 310, 151, 29)),
            studio.core.Stroke("black", [(345, 196), (589, 435)], shape="rect", feather=38,
                               placement=(490, 296, 199, 187, -18)),
            studio.core.Stroke("pixel", [(190, 93), (279, 362)], shape="rect", feather=39),
            studio.core.Stroke("erase", [(169, 84), (356, 209), (18, 319)], radius=17, feather=45),
            studio.core.Stroke("blur", [(230, 319), (403, 403)], shape="rect", feather=24),
        ])
        c.engine.rebuild(c.strokes)
        before = c.engine.layer.copy()
        editor = c.mask_editor
        editor.select(c.active_mosaic, 0)
        self.assertTrue(editor.press(QPointF(125, 129), Qt.NoModifier))
        reference = studio.MosaicEngine(c.base_img)
        for x, y in ((56, 95), (112, 166), (440, 231), (634, 395), (730, 640),
                     (708, 598), (77, 60), (32, 396), (-221, 315), (252, 205)):
            editor.move(QPointF(x, y), Qt.NoModifier)
            reference.rebuild(c.strokes)
            self.assertEqual(c.engine.layer, reference.layer, (x, y))
        editor.finish(cancel=True)
        self.assertEqual(c.engine.layer, before)

    def test_source_change_skips_black_and_recomputes_only_sampled_pixels(self):
        w, c, t = self.pink_text()
        upper = c.add_mosaic_layer()
        with patch.object(c, "_draw_layers", wraps=c._draw_layers) as draw:
            t.set_style(text="去惹")
            c.notify_text_changed(t)
            black = studio.core.Stroke("black", [(95, 68), (200, 111)], shape="rect", feather=80)
            upper.strokes.append(black)
            upper.engine.apply_rect(black)
            with patch.object(upper.engine, "rebuild", wraps=upper.engine.rebuild) as replay:
                t.moveBy(-13, 20)
                c.notify_text_changed(t)
                replay.assert_not_called()
            draw.assert_not_called()

        def equivalent():
            below = c._visible_layers(above=upper.item.zValue())
            base = studio.qimage_to_pil(c._composite(below)) if below else c.base_img
            ref = studio.MosaicEngine(base)
            with patch.object(ref, "use_regions", return_value=False):
                ref.rebuild(upper.strokes)
            self.assertEqual(upper.engine.layer, ref.layer)

        for effect in ("pixel", "blur"):
            s = studio.core.Stroke(effect, [(199, 194), (402, 361)], shape="rect",
                                   block=21, feather=33, blur=9)
            upper.strokes.append(s)
            upper.engine.apply_rect(s)
            equivalent()
        t.set_style(text="きゅん", **studio.manga.preset("tone", 70, True))
        c.notify_text_changed(t)
        equivalent()
        c.set_layer_visible(t, False)
        equivalent()
        c.set_layer_visible(t, True)
        equivalent()
        t.moveBy(-820, -160)
        with patch.object(t, "paint", wraps=t.paint) as paint:
            c.notify_text_changed(t)
            paint.assert_not_called()
        equivalent()
        c.apply_layer_order([t, upper.item, c.mosaic_layers[0].item])
        self.assertTrue(upper._uses_base)
        equivalent()

    def test_preview_warmup_skips_large_full_frame_but_keeps_small_cache(self):
        c = self.win.canvas
        c.set_tool("brush")
        c.effect = "blur"
        c.warm_effect()
        self.assertTrue(c.engine._fx_cache)
        c.set_image(Image.new("RGBA", (1366, 900)), self.files[0], offscreen=True)
        with patch.object(c.engine, "effect_image", side_effect=AssertionError("不应预热大图")):
            c.warm_effect()
        self.assertFalse(c.engine._fx_cache)

    def test_dual_export_respects_stack_and_reuses_text_only_when_it_is_below(self):
        w, c, text = self.pink_text()
        lower = c.active_mosaic
        upper = c.add_mosaic_layer()
        upper.strokes.append(studio.core.Stroke("black", [(257, 162), (492, 281)], shape="rect", feather=23))
        upper.engine.rebuild(upper.strokes)
        expected, plain = c.render_full(), c.render_full(False)
        with patch.object(text, "paint", wraps=text.paint) as paint:
            full, clean = c.export_pair()
            self.assertEqual(paint.call_count, 1)
        self.assertEqual((full, clean), (expected, plain))
        self.assertNotEqual(full, clean)
        lower.strokes.append(studio.core.Stroke("black", [(118, 315), (399, 481)], shape="rect"))
        c.sync_mosaic_sources(force=True)
        self.assertEqual(c.export_pair(), (c.render_full(), c.render_full(False)))
        self.assertEqual(c.export_pair(True), (c.render_full(), None))
        self.assertIs(c.selected_text(), text)
        c.set_layer_visible(upper.item, False)
        self.assertEqual(c.export_pair(), (c.render_full(), c.render_full(False)))
        c.set_layer_visible(text, False)
        self.assertEqual(c.export_pair(), (c.render_full(), None))

    def test_unedited_metadata_removed_once_and_oriented_fallback_is_clean(self):
        png = self.root / "元数据.png"
        info = PngImagePlugin.PngInfo()
        for name in ("prompt", "workflow", "parameters", "XML:com.adobe.xmp"):
            info.add_text(name, "offline-test")
        Image.new("RGBA", (32, 41), (44, 133, 100, 70)).save(png, pnginfo=info)
        with patch.object(studio.clean_comfyui, "clean_png", wraps=studio.clean_comfyui.clean_png) as clean:
            pair = self.win._encode_and_write_job(png, self.root / "results", None, None, True)
            self.assertEqual(clean.call_count, 1)
        for path in pair:
            with Image.open(path) as img:
                self.assertFalse(img.text)
                self.assertEqual(img.getpixel((17, 13)), (44, 133, 100, 70))
        exif = Image.Exif()
        exif[274], exif[270] = 6, "offline-test"
        for ext in (".jpg", ".png"):
            path = self.root / ("方向"+ext)
            Image.new("RGB", (32, 45), "blue").save(path, exif=exif)
            for output in self.win._encode_and_write_job(path, self.root / ext[1:], None, None, False):
                with Image.open(output) as result:
                    self.assertEqual(result.size, (45, 32))
                    self.assertFalse(result.getexif())
                    self.assertNotIn(b"offline-test", output.read_bytes())

    def test_switch_drops_old_layer_rows_before_clearing_scene(self):
        w = self.win
        c = self.canvas_for_mouse()
        w._comic_preset("pink")
        counts = []
        c.layers_resetting.connect(lambda: counts.append(w.layer_list.count()))
        for _ in range(10):
            w.next_image()
            self.assertEqual(w.layer_list.count(), 2)
            w.prev_image()
            self.assertEqual(w.layer_list.count(), 3)
            self.assertEqual(c.texts[0].text, "哦？")
            c.texts[0].setSelected(True)
            c.text_selected.emit(c.texts[0])
        self.assertTrue(counts)
        self.assertEqual(set(counts), {0})

    def test_comics_and_mask_export_identical_after_switch(self):
        c = self.canvas_for_mouse()
        w = self.win
        path = c.src_path
        w._set_tool("rect")
        w._set_effect("black")
        self.drag(QPointF(12, 55), QPointF(182, 118))
        c.mask_editor.modify(angle=-18, dx=45, dy=310, feather=26)
        mask = c.strokes[0].placement
        w._comic_preset("speech")
        w._comic_preset("trail")
        w._set_tool("mask")
        expected = c.render_full()
        clean = c.render_full(False)
        self.assertNotEqual(expected, clean)
        c.mask_editor.clear()
        self.assertEqual(expected, c.render_full())
        w._load_index(1)
        ok, errors, folder = w.export_batch_paths([path])
        self.assertEqual((ok, errors), (1, []))
        for name, target in (("马赛克", expected), ("无信息", clean)):
            image = studio.QImage(str(folder / name / path.name))
            self.assertEqual(image.convertToFormat(target.format()), target)
        w._load_index(0)
        self.assertEqual(c.strokes[0].placement, mask)
        self.assertEqual(c.render_full(), expected)


if __name__ == "__main__":
    unittest.main()
