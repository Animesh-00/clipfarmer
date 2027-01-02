import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from src import media, reframe


class HookAndProgressTests(unittest.TestCase):
    def test_write_ass_progress_bar_and_toggle(self):
        segs = [{"start": 0.5, "end": 2.0, "text": "this is insane"}]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "subs.ass")
            media.write_ass(segs, 0.0, 2.0, p, highlight="#FFE600",
                            progress_bar=True)
            with open(p, encoding="utf-8") as f:
                body = f.read()
            p2 = os.path.join(d, "nobar.ass")
            media.write_ass(segs, 0.0, 2.0, p2)
            with open(p2, encoding="utf-8") as f:
                body2 = f.read()
        self.assertIn(",Bar,", body)
        self.assertIn("\\fscx0\\t(0,2000,\\fscx100)", body)
        self.assertEqual(body.count("Dialogue:"), 2)
        self.assertNotIn(",Bar,", body2)
        self.assertEqual(body2.count("Dialogue:"), 1)

    def test_write_ass_hook_headline(self):
        segs = [{"start": 0.5, "end": 2.0, "text": "hello there"}]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "hook.ass")
            media.write_ass(segs, 0.0, 2.5, p,
                            hook="bro really did all that and kept it")
            with open(p, encoding="utf-8") as f:
                body = f.read()
        self.assertIn("Style: Hook,DejaVu Sans,72", body)
        self.assertIn("Dialogue: 1,0:00:00.00,0:00:02.50,Hook,,0,0,0,,", body)
        self.assertIn("BRO REALLY DID", body)
        self.assertIn("\\N", body)
        # hook hidden after its window: no second Hook event
        self.assertEqual(body.count(",Hook,,"), 1)

    def test_hook_rows_limit_lines_and_chars(self):
        rows = media._hook_rows(
            "this is a very long hook line that keeps going on and on forever")
        self.assertLessEqual(len(rows), 3)
        self.assertLessEqual(sum(len(r) for r in rows), 64)
        self.assertEqual(media._hook_rows("  "), [])


class ReframeTests(unittest.TestCase):
    def test_path_expr_is_piecewise_linear_and_clamped(self):
        pts = [(0.0, 100.0, 20.0), (1.0, 160.0, 60.0), (2.0, 130.0, 40.0)]
        ex = reframe._path_expr(pts, 1, 200)
        self.assertTrue(ex.startswith("max(0,min(200,"))
        self.assertIn("if(lt(t,2.00),", ex)
        self.assertIn("if(lt(t,1.00),", ex)
        self.assertIn("100.0+(60.0)*(t-0.00)/1.00", ex)
        self.assertIn("160.0+(-30.0)*(t-1.00)/1.00", ex)
        self.assertEqual(reframe._path_expr([], 1, 200), "100")

    def test_smooth_fills_gaps_and_holds_position(self):
        dets = [(0.4, 0.3, 0.2, 1.0), None, None,
                (0.7, 0.3, 0.2, 1.0), None, None]
        sm = reframe._smooth(dets, fps=2.0)
        self.assertEqual(len(sm), 6)
        self.assertAlmostEqual(sm[0][1], 0.4)
        self.assertAlmostEqual(sm[3][1], 0.7)
        # a short gap holds the smoothed position instead of jumping
        self.assertAlmostEqual(sm[1][1], sm[0][1])

    def test_plan_returns_none_when_opencv_missing(self):
        with mock.patch.dict("sys.modules", {"cv2": None}):
            self.assertIsNone(reframe.plan("x.mp4", 0, 10))

    def test_plan_returns_none_when_no_frames(self):
        fake_cv2 = SimpleNamespace(data=SimpleNamespace(haarcascades="/tmp"))
        with mock.patch.dict("sys.modules", {"cv2": fake_cv2}), \
             mock.patch.object(reframe, "_probe_size", return_value=(1920, 1080)), \
             mock.patch.object(reframe, "_sample_frames", return_value=([], 384, 216)):
            self.assertIsNone(reframe.plan("x.mp4", 0, 10))

    def test_plan_returns_none_when_no_faces(self):
        fake_cv2 = SimpleNamespace(data=SimpleNamespace(haarcascades="/tmp"))
        with mock.patch.dict("sys.modules", {"cv2": fake_cv2}), \
             mock.patch.object(reframe, "_probe_size", return_value=(1920, 1080)), \
             mock.patch.object(reframe, "_sample_frames", return_value=([b"x"] * 10, 384, 216)), \
             mock.patch.object(reframe, "_detect", return_value=[None] * 10):
            self.assertIsNone(reframe.plan("x.mp4", 0, 5))

    def test_plan_builds_crop_path_from_detections(self):
        fake_cv2 = SimpleNamespace(data=SimpleNamespace(haarcascades="/tmp"))
        dets = [(0.5 + 0.01 * i, 0.4, 0.15, 1.0) for i in range(20)]
        with mock.patch.dict("sys.modules", {"cv2": fake_cv2}), \
             mock.patch.object(reframe, "_probe_size", return_value=(1920, 1080)), \
             mock.patch.object(reframe, "_sample_frames", return_value=([b"x"] * 20, 384, 216)), \
             mock.patch.object(reframe, "_detect", return_value=dets):
            p = reframe.plan("x.mp4", 0, 10, 1080, 1920)
        self.assertIsNotNone(p)
        # face is 15% of the source height -> zoom keeps it around 24%
        self.assertAlmostEqual(p["zoom"], 1.6, places=2)
        big_w, big_h = p["scale"]
        self.assertGreaterEqual(big_w, 1080)
        self.assertGreaterEqual(big_h, 1920)
        self.assertIn("if(lt(t,", p["x_expr"])
        self.assertTrue(p["y_expr"].startswith("max(0,min("))
        self.assertEqual(p["faces"], 20)

    def test_plan_zoom_clamped_for_tiny_and_huge_faces(self):
        fake_cv2 = SimpleNamespace(data=SimpleNamespace(haarcascades="/tmp"))
        for fh, lo, hi in ((0.01, 1.75, 1.75), (0.9, 1.05, 1.05)):
            dets = [(0.5, 0.4, fh, 1.0) for _ in range(10)]
            with mock.patch.dict("sys.modules", {"cv2": fake_cv2}), \
                 mock.patch.object(reframe, "_probe_size", return_value=(1920, 1080)), \
                 mock.patch.object(reframe, "_sample_frames",
                                   return_value=([b"x"] * 10, 384, 216)), \
                 mock.patch.object(reframe, "_detect", return_value=dets):
                p = reframe.plan("x.mp4", 0, 5, 1080, 1920)
            self.assertGreaterEqual(p["zoom"], lo)
            self.assertLessEqual(p["zoom"], hi)


if __name__ == "__main__":
    unittest.main()
