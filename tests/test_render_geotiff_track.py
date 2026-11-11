import importlib.util
import math
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

SCRIPTS_DIR = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

SPEC = importlib.util.spec_from_file_location("render_geotiff_track", SCRIPTS_DIR / "render_geotiff_track.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

RENDER_OVERLAY_SPEC = importlib.util.spec_from_file_location("render_overlay", SCRIPTS_DIR / "render_overlay.py")
RENDER_OVERLAY = importlib.util.module_from_spec(RENDER_OVERLAY_SPEC)
RENDER_OVERLAY_SPEC.loader.exec_module(RENDER_OVERLAY)


class GeoToPixelTest(unittest.TestCase):
    def test_round_trips_with_north_up_transform(self):
        # pixel_width=1e-4deg/px, pixel_height=1e-4deg/px, west=139.0, north=35.0
        transform = (1e-4, 0.0, 139.0, 0.0, -1e-4, 35.0)

        px, py = MODULE.geo_to_pixel(transform, lat=34.999, lon=139.001)

        self.assertAlmostEqual(px, 10.0)
        self.assertAlmostEqual(py, 10.0)

    def test_top_left_pixel_is_northwest_corner(self):
        transform = (1e-4, 0.0, 139.0, 0.0, -1e-4, 35.0)

        px, py = MODULE.geo_to_pixel(transform, lat=35.0, lon=139.0)

        self.assertAlmostEqual(px, 0.0)
        self.assertAlmostEqual(py, 0.0)


class HeadingToPixelAngleTest(unittest.TestCase):
    NORTH_UP = (1e-4, 0.0, 139.0, 0.0, -1e-4, 35.0)

    def test_north_points_up_on_north_up_geotiff(self):
        angle = MODULE.heading_to_pixel_angle(self.NORTH_UP, lat=35.0, heading_deg=0.0)
        self.assertAlmostEqual(angle, 0.0)

    def test_east_points_right_on_north_up_geotiff(self):
        angle = MODULE.heading_to_pixel_angle(self.NORTH_UP, lat=35.0, heading_deg=90.0)
        self.assertAlmostEqual(angle, math.pi / 2)

    def test_south_points_down_on_north_up_geotiff(self):
        angle = MODULE.heading_to_pixel_angle(self.NORTH_UP, lat=35.0, heading_deg=180.0)
        self.assertAlmostEqual(abs(angle), math.pi)

    def test_west_points_left_on_north_up_geotiff(self):
        angle = MODULE.heading_to_pixel_angle(self.NORTH_UP, lat=35.0, heading_deg=270.0)
        self.assertAlmostEqual(angle, -math.pi / 2)

    def test_matches_earth_studio_to_geotiff_rotation_for_rotated_image(self):
        # earth_studio_to_geotiff.py が --heading-deg 90 (画像上方向=東) で書き出した
        # GeoTIFFでは、画像の上方向がheading=90(東)を指すはず。
        geotiff_module_path = SCRIPTS_DIR / "earth_studio_to_geotiff.py"
        spec = importlib.util.spec_from_file_location("earth_studio_to_geotiff", geotiff_module_path)
        geotiff_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(geotiff_module)

        metadata = {
            "cameraFrames": [{
                "coordinate": {"latitude": 35.0, "longitude": 139.0, "altitude": 1000.0},
                "fov": 20.0,
            }],
        }
        _, info = geotiff_module.calculate_bounds(metadata, 1920, 1080, heading_deg=90.0)
        transform = info["transform"]

        angle = MODULE.heading_to_pixel_angle(transform, lat=35.0, heading_deg=90.0)
        self.assertAlmostEqual(angle, 0.0, places=6)


class GpsDatetimeToUtcTest(unittest.TestCase):
    def test_matches_jst_conversion_minus_nine_hours(self):
        # gps_datetime_to_jst()は生値+18時間をJSTとして扱う(既知の不具合の補正)。
        # 真のUTCはJST-9時間のはずなので、+9時間で一致する。
        raw = "2026:08:19 01:00:00"
        utc = RENDER_OVERLAY.gps_datetime_to_utc(raw)
        jst = RENDER_OVERLAY.gps_datetime_to_jst(raw)

        self.assertEqual(utc.tzinfo, timezone.utc)
        self.assertEqual(utc.astimezone(RENDER_OVERLAY.JST), jst)


class LoadGpxTrackTest(unittest.TestCase):
    GPX_1_1 = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
    <trkpt lat="35.100" lon="139.100"><time>2026-08-19T01:00:00Z</time></trkpt>
    <trkpt lat="35.200" lon="139.200"><time>2026-08-19T01:00:10Z</time></trkpt>
    <trkpt lat="35.300" lon="139.300"><time>2026-08-19T01:00:05Z</time></trkpt>
  </trkseg></trk>
</gpx>"""

    def _write(self, content):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".gpx", delete=False)
        f.write(content)
        f.close()
        return f.name

    def test_parses_points_sorted_by_time(self):
        path = self._write(self.GPX_1_1)
        points = MODULE.load_gpx_track(path)

        self.assertEqual([p[1:] for p in points], [(35.100, 139.100), (35.300, 139.300), (35.200, 139.200)])
        self.assertEqual(points[0][0], datetime(2026, 8, 19, 1, 0, 0, tzinfo=timezone.utc))

    def test_skips_trkpt_without_time(self):
        gpx = """<?xml version="1.0"?>
<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
    <trkpt lat="35.1" lon="139.1"></trkpt>
    <trkpt lat="35.2" lon="139.2"><time>2026-08-19T01:00:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
        points = MODULE.load_gpx_track(self._write(gpx))
        self.assertEqual(len(points), 1)

    def test_raises_when_no_timed_points_found(self):
        gpx = """<?xml version="1.0"?>
<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"></gpx>"""
        with self.assertRaises(ValueError):
            MODULE.load_gpx_track(self._write(gpx))


class ParseTimeArgTest(unittest.TestCase):
    def test_parses_hhmmss(self):
        self.assertEqual(MODULE.parse_time_arg("130500"), (13, 5, 0))

    def test_rejects_wrong_length(self):
        with self.assertRaises(ValueError):
            MODULE.parse_time_arg("1305")

    def test_rejects_non_digits(self):
        with self.assertRaises(ValueError):
            MODULE.parse_time_arg("13:05:00")


class ResolveAbsoluteStartJstTest(unittest.TestCase):
    def test_uses_date_of_first_telemetry_row_in_jst(self):
        # gps_datetime生値は+18時間でJSTになる(既知の不具合の補正)ため、
        # "2026:08:19 06:00:00" はJSTで2026-08-20 00:00:00
        df = pd.DataFrame({"gps_datetime": ["2026:08:19 06:00:00"]})

        start = MODULE.resolve_absolute_start_jst(df, "130500")

        self.assertEqual(start, datetime(2026, 8, 20, 13, 5, 0, tzinfo=RENDER_OVERLAY.JST))


class ResolveAbsoluteStartJstFromGpxTest(unittest.TestCase):
    def test_resolves_using_gpx_recorded_range(self):
        gpx_points = [
            (datetime(2026, 8, 19, 4, 0, 0, tzinfo=timezone.utc), 35.0, 139.0),
            (datetime(2026, 8, 19, 6, 0, 0, tzinfo=timezone.utc), 35.1, 139.1),
        ]

        start = MODULE.resolve_absolute_start_jst_from_gpx(gpx_points, "140000")

        self.assertEqual(start, datetime(2026, 8, 19, 14, 0, 0, tzinfo=RENDER_OVERLAY.JST))

    def test_raises_when_time_outside_gpx_range(self):
        gpx_points = [
            (datetime(2026, 8, 19, 4, 0, 0, tzinfo=timezone.utc), 35.0, 139.0),
            (datetime(2026, 8, 19, 6, 0, 0, tzinfo=timezone.utc), 35.1, 139.1),
        ]

        with self.assertRaises(ValueError):
            MODULE.resolve_absolute_start_jst_from_gpx(gpx_points, "235959")

    def test_raises_when_time_matches_multiple_days(self):
        # 複数日にまたがるGPXで、指定時刻がどの日のものか一意に決まらないケース
        gpx_points = [
            (datetime(2026, 8, 18, 0, 0, 0, tzinfo=timezone.utc), 35.0, 139.0),
            (datetime(2026, 8, 19, 12, 0, 0, tzinfo=timezone.utc), 35.1, 139.1),
            (datetime(2026, 8, 20, 12, 0, 0, tzinfo=timezone.utc), 35.2, 139.2),
            (datetime(2026, 8, 21, 0, 0, 0, tzinfo=timezone.utc), 35.3, 139.3),
        ]

        with self.assertRaises(ValueError):
            MODULE.resolve_absolute_start_jst_from_gpx(gpx_points, "150000")


class LoadTelemetryFromGpxTest(unittest.TestCase):
    def test_builds_df_with_dji_compatible_gps_datetime(self):
        t0 = datetime(2026, 8, 19, 4, 0, 0, tzinfo=timezone.utc)
        gpx_points = [
            (t0, 35.000, 139.000),
            (t0 + timedelta(seconds=1), 35.001, 139.000),
            (t0 + timedelta(seconds=2), 35.002, 139.000),
        ]

        df = MODULE.load_telemetry_from_gpx(gpx_points)

        self.assertEqual(list(df["lat"]), [35.000, 35.001, 35.002])
        # gps_datetime列は、gps_datetime_to_utc()(+9時間補正)を通すと元の真のUTCに戻る必要がある
        recovered = [RENDER_OVERLAY.gps_datetime_to_utc(v) for v in df["gps_datetime"]]
        self.assertEqual(recovered, [t0, t0 + timedelta(seconds=1), t0 + timedelta(seconds=2)])
        self.assertIn("speed_kt_smooth", df.columns)
        self.assertIn("heading_deg_smooth", df.columns)


class ResampleToAbsoluteSecondsTest(unittest.TestCase):
    def test_aligns_to_absolute_utc_seconds(self):
        # gps_datetime生値は真のUTCより9時間遅れている(既知の不具合)ため、
        # 生値 "13:05:00"/"13:05:01" の真のUTCは22:05:00/22:05:01
        start_utc = datetime(2026, 8, 19, 22, 5, 0, tzinfo=timezone.utc)
        df = pd.DataFrame({
            "gps_datetime": ["2026:08:19 13:05:00", "2026:08:19 13:05:01"],
            "value": ["a", "b"],
        })

        out = MODULE.resample_to_absolute_seconds(df, start_utc, duration_seconds=3)

        self.assertEqual(list(out["value"]), ["a", "b", "b"])

    def test_fills_gaps_wider_than_one_second_apart(self):
        # GPXロガーは動画のGPS(概ね毎秒更新)と違い、サンプル間隔が数十秒空くことがある。
        # ウィンドウ内に厳密に一致する秒のサンプルが1つも無くても、範囲が重なっていれば
        # 直近の実測値で埋めて処理できるべき。
        start_utc = datetime(2026, 8, 19, 4, 0, 10, tzinfo=timezone.utc)
        df = pd.DataFrame({
            "gps_datetime": ["2026:08:18 19:00:00", "2026:08:18 19:00:30", "2026:08:18 19:01:00"],
            "value": ["a", "b", "c"],
        })

        out = MODULE.resample_to_absolute_seconds(df, start_utc, duration_seconds=3)

        self.assertEqual(list(out["value"]), ["a", "a", "a"])

    def test_interpolates_position_between_sparse_points(self):
        # GPXが10秒おきの記録でも、間の各秒で位置が止まらず(ffillで同じ値が続かず)動くこと。
        # 速度・進行方向は「その区間(次の点)」の値を使う。
        start_utc = datetime(2026, 8, 19, 4, 0, 0, tzinfo=timezone.utc)
        df = pd.DataFrame({
            "gps_datetime": ["2026:08:18 19:00:00", "2026:08:18 19:00:10"],
            "lat": [35.0, 35.1],
            "lon": [139.0, 139.2],
            "speed_kt_smooth": [1.0, 5.0],
            "heading_deg_smooth": [10.0, 50.0],
        })

        out = MODULE.resample_to_absolute_seconds(df, start_utc, duration_seconds=11)

        self.assertAlmostEqual(out["lat"].iloc[5], 35.05)
        self.assertAlmostEqual(out["lon"].iloc[3], 139.06)
        self.assertEqual(out["lat"].nunique(), 11)
        self.assertEqual(list(out["speed_kt_smooth"].iloc[1:10]), [5.0] * 9)
        self.assertEqual(list(out["heading_deg_smooth"].iloc[1:10]), [50.0] * 9)

    def test_raises_when_window_does_not_overlap_telemetry(self):
        df = pd.DataFrame({"gps_datetime": ["2026:08:19 13:05:00"]})
        far_off = datetime(2026, 8, 19, 10, 0, 0, tzinfo=timezone.utc)

        with self.assertRaises(ValueError):
            MODULE.resample_to_absolute_seconds(df, far_off, duration_seconds=5)


class FilterByAbsoluteWindowTest(unittest.TestCase):
    def test_keeps_only_rows_within_window(self):
        # 生値は真のUTCより9時間遅れているので、生値13:04:59-13:05:02の真のUTCは22:04:59-22:05:02
        df = pd.DataFrame({
            "gps_datetime": ["2026:08:19 13:04:59", "2026:08:19 13:05:00", "2026:08:19 13:05:02"],
            "value": ["before", "in", "after"],
        })
        start_utc = datetime(2026, 8, 19, 22, 5, 0, tzinfo=timezone.utc)

        out = MODULE.filter_by_absolute_window(df, start_utc, duration_seconds=2)

        self.assertEqual(list(out["value"]), ["in"])

    def test_raises_when_no_rows_in_window(self):
        df = pd.DataFrame({"gps_datetime": ["2026:08:19 13:05:00"]})
        start_utc = datetime(2026, 8, 19, 10, 0, 0, tzinfo=timezone.utc)

        with self.assertRaises(ValueError):
            MODULE.filter_by_absolute_window(df, start_utc, duration_seconds=5)


class TrackUpToTest(unittest.TestCase):
    def test_returns_only_points_at_or_before_cutoff(self):
        t0 = datetime(2026, 8, 19, 1, 0, 0, tzinfo=timezone.utc)
        points = [
            (t0, 35.0, 139.0),
            (t0.replace(second=10), 35.1, 139.1),
            (t0.replace(second=20), 35.2, 139.2),
        ]
        times = [p[0] for p in points]

        result = MODULE.track_up_to(points, times, t0.replace(second=10))

        self.assertEqual(result, [(35.0, 139.0), (35.1, 139.1)])

    def test_empty_before_first_point(self):
        t0 = datetime(2026, 8, 19, 1, 0, 0, tzinfo=timezone.utc)
        points = [(t0, 35.0, 139.0)]
        result = MODULE.track_up_to(points, [t0], t0 - timedelta(seconds=1))
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
