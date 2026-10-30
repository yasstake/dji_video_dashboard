import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

SCRIPTS_DIR = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

SPEC = importlib.util.spec_from_file_location("telemetry", SCRIPTS_DIR / "telemetry.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ResampleToVideoSecondsTest(unittest.TestCase):
    def test_aligns_frame_index_with_video_seconds(self):
        df = pd.DataFrame({"sample_time": [0.0, 1.0, 2.0], "value": ["a", "b", "c"]})

        out = MODULE.resample_to_video_seconds(df, duration_seconds=3.0)

        self.assertEqual(list(out["_sec"]), [0, 1, 2])
        self.assertEqual(list(out["value"]), ["a", "b", "c"])

    def test_leading_gps_gap_does_not_shift_the_timeline(self):
        # GPS未ロックで最初の2秒ぶんテレメトリが無いケース。単純に先頭から
        # 1fpsで並べると出力フレーム0がsample_time=2の値になり2秒ずれるが、
        # 動画のt=0起点で埋めるべき。
        df = pd.DataFrame({"sample_time": [2.0, 3.0], "value": ["x", "y"]})

        out = MODULE.resample_to_video_seconds(df, duration_seconds=4.0)

        self.assertEqual(list(out["_sec"]), [0, 1, 2, 3])
        # 先頭の欠測秒は最初に取得できた値で埋める(bfill)
        self.assertEqual(list(out["value"]), ["x", "x", "x", "y"])

    def test_mid_stream_gap_is_forward_filled(self):
        df = pd.DataFrame({"sample_time": [0.0, 1.0, 3.0], "value": ["a", "b", "d"]})

        out = MODULE.resample_to_video_seconds(df, duration_seconds=4.0)

        self.assertEqual(list(out["_sec"]), [0, 1, 2, 3])
        self.assertEqual(list(out["value"]), ["a", "b", "b", "d"])

    def test_frame_count_covers_fractional_duration(self):
        df = pd.DataFrame({"sample_time": [0.0], "value": ["a"]})

        out = MODULE.resample_to_video_seconds(df, duration_seconds=5.13)

        self.assertEqual(len(out), 6)


class InterpolateGpxLatlonTest(unittest.TestCase):
    POINTS = [
        (datetime(2026, 6, 10, 4, 0, 0, tzinfo=timezone.utc), 43.0, 141.0),
        (datetime(2026, 6, 10, 4, 0, 10, tzinfo=timezone.utc), 43.001, 141.002),
    ]

    def test_interpolates_between_bracketing_points(self):
        target = datetime(2026, 6, 10, 4, 0, 5, tzinfo=timezone.utc)

        lat, lon = MODULE.interpolate_gpx_latlon(self.POINTS, target)

        self.assertAlmostEqual(lat, 43.0005)
        self.assertAlmostEqual(lon, 141.001)

    def test_returns_exact_point_on_match(self):
        lat, lon = MODULE.interpolate_gpx_latlon(self.POINTS, self.POINTS[0][0])

        self.assertEqual((lat, lon), (43.0, 141.0))

    def test_returns_none_outside_recorded_range(self):
        before = datetime(2026, 6, 10, 3, 59, 0, tzinfo=timezone.utc)
        after = datetime(2026, 6, 10, 4, 1, 0, tzinfo=timezone.utc)

        self.assertIsNone(MODULE.interpolate_gpx_latlon(self.POINTS, before))
        self.assertIsNone(MODULE.interpolate_gpx_latlon(self.POINTS, after))


if __name__ == "__main__":
    unittest.main()
