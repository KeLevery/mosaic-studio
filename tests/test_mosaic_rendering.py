"""以全幅滤镜和全层重放为基准，检查局部渲染的像素、取样范围和缓存边界。"""
import os
import random
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QRect
from mosaic_core import Stroke
from mosaic_engine import MosaicEngine, TILE, TILE_LIMIT


def render_stroke(engine, stroke):
    engine.begin(stroke)
    for point in stroke.points:
        engine.add_point(point)
    engine.finish()


class RegionRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        size = (1235, 861)  # 非整块宽高、透明像素、面积超过预热阈值
        cls.base = Image.frombytes("RGBA", size, random.Random(719).randbytes(4*size[0]*size[1]))

    def test_rectangles_match_full_grid_blur_and_transparency(self):
        actual, expected = MosaicEngine(self.base), MosaicEngine(self.base)
        self.assertTrue(actual.use_regions())
        for effect, points, feather, block, blur in (
            ("pixel", [(243, 201.7), (536.3, 288)], 0, 17, 0),
            ("pixel", [(992.3, 918), (1280, 663)], 17, 128, 0),
            ("blur", [(435, 0), (506.6, 147.8)], 78, 5, 4.5),
            ("blur", [(899, 704), (1300, 870)], 51, 5, 79),
            ("blur", [(-12.9, 209), (164.6, 307)], 4, 5, .75),
            ("erase", [(193, 305), (520, 241)], 53, 17, 3),
        ):
            s = Stroke(effect, points, shape="rect", block=block, blur=blur, feather=feather)
            with patch.object(expected, "use_regions", return_value=False):
                expected.apply_rect(s)
            with patch.object(actual, "effect_image", side_effect=AssertionError("不应计算整图")):
                actual.apply_rect(s)
            self.assertEqual(actual.layer, expected.layer, (effect, points))

    def test_overlapping_brush_tiles_replay_and_erase_match_full(self):
        actual, expected = MosaicEngine(self.base), MosaicEngine(self.base)
        points = [(24.3, 509.8), (273, 297), (763, 582), (1184, 258.5),
                  (1204, 742), (730.7, 800), (50.5, 500), (258, 292), (-8, 35)]
        for k, effect in enumerate(("pixel", "black", "blur", "erase", "pixel")):
            stroke = Stroke(effect, points, radius=23+k, block=15+k, blur=8,
                            feather=0 if k == 1 else 33)
            render_stroke(actual, stroke)
            with patch.object(expected, "use_regions", return_value=False):
                expected.replay([stroke])
            self.assertEqual(actual.layer, expected.layer, effect)
            self.assertLessEqual(len(actual._tiles), TILE_LIMIT)
            self.assertIsNone(actual._before)

    def test_one_tap_saves_one_tile_and_invalidates_after_source_change(self):
        engine = MosaicEngine(self.base)
        stroke = Stroke("pixel", [(42, 48)], radius=10, feather=43, block=23)
        engine.begin(stroke)
        self.assertFalse(engine._before)
        engine.add_point(stroke.points[0])
        self.assertEqual(len(engine._before), 1)
        self.assertEqual(engine._mask.sizeInBytes(), TILE*TILE*4)
        self.assertEqual(sum(q.sizeInBytes() for q in engine._before.values()), TILE*TILE*4)
        engine.finish()
        with patch.object(engine, "_source_region", wraps=engine._source_region) as fetch:
            render_stroke(engine, stroke)
            fetch.assert_not_called()
        new = Image.new("RGBA", self.base.size, (123, 210, 42, 255))
        engine.set_source(new)
        self.assertFalse(engine._tiles)
        render_stroke(engine, stroke)
        self.assertEqual(engine.layer.pixelColor(42, 48).getRgb(), (123, 210, 42, 255))
        for i in range(TILE_LIMIT+3):
            stroke.block = 2+i
            render_stroke(engine, stroke)
        self.assertEqual(len(engine._tiles), TILE_LIMIT)

    def test_only_whole_image_sources_can_share_cached_effects(self):
        cache = {}
        engine = MosaicEngine(self.base, cache)
        original = engine.effect_image("pixel", 15, 0)
        reads = []

        def source(area):
            reads.append(area)
            return Image.new("RGBA", (area.width(), area.height()), "red")

        engine.set_source(self.base, cache, read_region=source)
        stroke = Stroke("pixel", [(92, 98), (143, 139)], shape="rect", block=15)
        engine.apply_rect(stroke)
        self.assertEqual(reads, [QRect(90, 90, 60, 60)])
        self.assertEqual(engine.layer.pixelColor(100, 100).name(), "#ff0000")
        engine.set_source(self.base, cache)
        self.assertIs(original, engine.effect_image("pixel", 15, 0))
        engine.rebuild([stroke])
        self.assertEqual(engine.layer.pixelColor(100, 100), original.pixelColor(100, 100))

    def test_replay_clips_subsequent_strokes_without_repeated_blending(self):
        background = Stroke("black", [(189, 40), (510, 333)], shape="rect", feather=22)
        eraser = Stroke("erase", [(225, 30), (452, 467)], radius=41, feather=72)
        near = Stroke("pixel", [(249, 260), (623, 405)], shape="rect", feather=72)
        far = Stroke("blur", [(711, 530), (1021, 607)], shape="rect", feather=45)
        engine = MosaicEngine(self.base)
        engine.rebuild([background, eraser, near, far])
        clip = QRect(202, 44, 123, 257)
        expected = engine.layer.copy()
        with patch.object(engine, "apply_rect", wraps=engine.apply_rect) as draw:
            engine.replay([eraser, near, far], local_only=True, clip=clip)
            self.assertEqual(draw.call_count, 1)
        self.assertNotEqual(engine.layer.copy(clip), expected.copy(clip))
        self.assertEqual(engine.layer.copy(clip.right()+1, 0, 700, 850),
                         expected.copy(clip.right()+1, 0, 700, 850))
