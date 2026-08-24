import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

SCRIPTS_DIR = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

SPEC = importlib.util.spec_from_file_location("render_overlay", SCRIPTS_DIR / "render_overlay.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _raw_gps_datetime(true_utc):
    """真のUTC時刻を、DJIのGPSDateTime生値の文字列表現に変換する(gps_datetime_to_utcの逆)。"""
    return (true_utc - timedelta(hours=9)).strftime("%Y:%m:%d %H:%M:%S")


class ApplyGpxPriorityTest(unittest.TestCase):
    def setUp(self):
        self.start_utc = datetime(2026, 6, 10, 4, 0, 0, tzinfo=timezone.utc)

    def _video_df(self, seconds):
        return pd.DataFrame({
            "sample_time": [float(s) for s in seconds],
            "lat": [35.0 + s * 0.0001 for s in seconds],
            "lon": [139.0 + s * 0.0001 for s in seconds],
            "gps_datetime": [_raw_gps_datetime(self.start_utc + timedelta(seconds=s)) for s in seconds],
            "speed_kt_smooth": [1.0] * len(seconds),
            "heading_deg_smooth": [10.0] * len(seconds),
        })

    def _gpx_points(self, seconds):
        return [
            (self.start_utc + timedelta(seconds=s), 40.0 + s * 0.0001, 135.0 + s * 0.0001)
            for s in seconds
        ]

    def test_prefers_gpx_and_falls_back_to_video_outside_gpx_range(self):
        video_df = self._video_df([0, 1, 2, 3, 4])
        gpx_points = self._gpx_points([1, 2, 3])

        merged = MODULE.apply_gpx_priority(
            Path("dummy.mp4"), video_df, duration_seconds=5.0, gpx_points=gpx_points,
            smoothing_seconds=2.0, heading_smoothing_seconds=5.0,
        )

        self.assertEqual(list(merged["_sec"]), [0, 1, 2, 3, 4])
        # GPXの記録範囲外(先頭・末尾)は動画本来のテレメトリ(lat=35.x)にフォールバック
        self.assertAlmostEqual(merged.loc[0, "lat"], 35.0)
        self.assertAlmostEqual(merged.loc[4, "lat"], 35.0004)
        # GPXの記録範囲内(1〜3秒)はGPX側の値(lat=40.x)を優先度1で採用
        for i in (1, 2, 3):
            self.assertAlmostEqual(merged.loc[i, "lat"], 40.0 + i * 0.0001)

    def test_uses_gpx_for_every_frame_when_it_fully_covers_the_video(self):
        video_df = self._video_df([0, 1, 2])
        gpx_points = self._gpx_points([-1, 0, 1, 2, 3])

        merged = MODULE.apply_gpx_priority(
            Path("dummy.mp4"), video_df, duration_seconds=3.0, gpx_points=gpx_points,
            smoothing_seconds=2.0, heading_smoothing_seconds=5.0,
        )

        for i in (0, 1, 2):
            self.assertAlmostEqual(merged.loc[i, "lat"], 40.0 + i * 0.0001)


if __name__ == "__main__":
    unittest.main()
