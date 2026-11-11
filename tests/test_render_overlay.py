import contextlib
import importlib.util
import io
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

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

    def test_datetime_advances_every_second_even_with_sparse_gpx(self):
        # GPXが5秒おきの記録でも、時刻表示は欠測埋めで止まらず毎秒進むこと
        video_df = self._video_df([0, 1, 2, 3, 4, 5, 6])
        gpx_points = self._gpx_points([0, 5, 10])

        merged = MODULE.apply_gpx_priority(
            Path("dummy.mp4"), video_df, duration_seconds=7.0, gpx_points=gpx_points,
            smoothing_seconds=2.0, heading_smoothing_seconds=5.0,
        )

        expected = [_raw_gps_datetime(self.start_utc + timedelta(seconds=s)) for s in range(7)]
        self.assertEqual(list(merged["gps_datetime"]), expected)

    def test_position_is_interpolated_between_sparse_gpx_points(self):
        # GPXが5秒おきの記録でも、位置が記録間隔の間止まらず毎秒動くこと(直近値の繰り返しにしない)
        video_df = self._video_df([0, 1, 2, 3, 4, 5, 6])
        gpx_points = self._gpx_points([0, 5, 10])

        merged = MODULE.apply_gpx_priority(
            Path("dummy.mp4"), video_df, duration_seconds=7.0, gpx_points=gpx_points,
            smoothing_seconds=2.0, heading_smoothing_seconds=5.0,
        )

        for i in range(7):
            self.assertAlmostEqual(merged.loc[i, "lat"], 40.0 + i * 0.0001)


class AssignFrameDatetimesTest(unittest.TestCase):
    def test_datetime_advances_every_second_across_telemetry_gap(self):
        # 動画側のGPSが2〜4秒目で欠測していても、時刻表示はffillで止まらず毎秒進むこと
        start_utc = datetime(2026, 6, 10, 4, 0, 0, tzinfo=timezone.utc)
        seconds = [0, 1, 5, 6]
        df = pd.DataFrame({
            "sample_time": [float(s) for s in seconds],
            "lat": [35.0] * len(seconds),
            "lon": [139.0] * len(seconds),
            "gps_datetime": [_raw_gps_datetime(start_utc + timedelta(seconds=s)) for s in seconds],
        })
        frames = MODULE.resample_to_video_seconds(df, 7.0)

        result = MODULE.assign_frame_datetimes(frames, start_utc.timestamp())

        expected = [_raw_gps_datetime(start_utc + timedelta(seconds=s)) for s in range(7)]
        self.assertEqual(list(result["gps_datetime"]), expected)


class CheckStartTimeSanityTest(unittest.TestCase):
    def setUp(self):
        self.start_utc = datetime(2026, 6, 10, 4, 0, 0, tzinfo=timezone.utc)
        self.df = pd.DataFrame({
            "gps_datetime": [
                _raw_gps_datetime(self.start_utc),
                _raw_gps_datetime(self.start_utc + timedelta(seconds=5)),
            ],
        })

    def _run_with_fake_file_time(self, file_dt):
        # st_birthtimeを持たない(=mtimeにフォールバックする)偽のstat結果でPath.statを差し替える
        fake_stat = types.SimpleNamespace(st_mtime=file_dt.timestamp())
        stderr = io.StringIO()
        with mock.patch.object(MODULE.Path, "stat", return_value=fake_stat), \
                contextlib.redirect_stderr(stderr):
            MODULE.check_start_time_sanity(Path("dummy.mp4"), self.df)
        return stderr.getvalue()

    def test_warns_when_file_time_is_far_from_gps_time(self):
        output = self._run_with_fake_file_time(self.start_utc + timedelta(days=1))

        self.assertIn("警告", output)

    def test_no_warning_when_file_time_is_close_to_gps_time(self):
        output = self._run_with_fake_file_time(self.start_utc + timedelta(minutes=1))

        self.assertEqual(output, "")


class InferStartTimeFromFilenameTest(unittest.TestCase):
    def test_parses_dji_filename(self):
        dt = MODULE.infer_start_time_from_filename(Path("DJI_20260612120048_0170_D.MP4"))

        self.assertEqual(dt, datetime(2026, 6, 12, 12, 0, 48, tzinfo=MODULE.JST))

    def test_parses_osmo360_filename(self):
        dt = MODULE.infer_start_time_from_filename(Path("CAM_20260610071814_0002_D.OSV"))

        self.assertEqual(dt, datetime(2026, 6, 10, 7, 18, 14, tzinfo=MODULE.JST))

    def test_returns_none_when_no_timestamp_in_name(self):
        self.assertIsNone(MODULE.infer_start_time_from_filename(Path("clip.mp4")))


class ResolveReliableStartUtcTest(unittest.TestCase):
    def _df(self, gps_start_utc, gps_end_utc, sample_time_start=0.0, sample_time_end=20.0):
        return pd.DataFrame({
            "gps_datetime": [_raw_gps_datetime(gps_start_utc), _raw_gps_datetime(gps_end_utc)],
            "sample_time": [sample_time_start, sample_time_end],
        })

    def test_uses_gps_time_when_close_to_file_time(self):
        gps_start = datetime(2026, 6, 10, 4, 0, 0, tzinfo=timezone.utc)
        df = self._df(gps_start, gps_start + timedelta(seconds=20))
        fake_stat = types.SimpleNamespace(st_mtime=(gps_start + timedelta(minutes=1)).timestamp())

        with mock.patch.object(MODULE.Path, "stat", return_value=fake_stat), \
                contextlib.redirect_stderr(io.StringIO()):
            result = MODULE.resolve_reliable_start_utc(Path("dummy.mp4"), df)

        self.assertEqual(result, gps_start)

    def test_falls_back_to_filename_when_gps_time_diverges(self):
        # 実例(DJI_20260612120048_0170_D.MP4)を模したケース:
        # GPSDateTimeが全フレーム固着し、補正後のGPS時刻がファイル生成時刻から約57分ずれている
        gps_start = datetime(2026, 6, 12, 2, 3, 55, tzinfo=timezone.utc)  # +18h補正後は11:03:55 JST相当
        df = self._df(gps_start, gps_start)
        file_dt_jst = datetime(2026, 6, 12, 12, 1, 0, tzinfo=MODULE.JST)
        fake_stat = types.SimpleNamespace(st_mtime=file_dt_jst.timestamp())
        video_path = Path("DJI_20260612120048_0170_D.MP4")

        stderr = io.StringIO()
        with mock.patch.object(MODULE.Path, "stat", return_value=fake_stat), \
                contextlib.redirect_stderr(stderr):
            result = MODULE.resolve_reliable_start_utc(video_path, df)

        expected = datetime(2026, 6, 12, 12, 0, 48, tzinfo=MODULE.JST).astimezone(timezone.utc)
        self.assertEqual(result, expected)
        self.assertIn("ファイル名", stderr.getvalue())

    def test_falls_back_to_file_birthtime_when_filename_unparseable(self):
        gps_start = datetime(2026, 6, 12, 2, 3, 55, tzinfo=timezone.utc)
        df = self._df(gps_start, gps_start)
        file_dt_jst = datetime(2026, 6, 12, 12, 0, 48, tzinfo=MODULE.JST)
        fake_stat = types.SimpleNamespace(st_birthtime=file_dt_jst.timestamp())
        video_path = Path("clip_without_timestamp.mp4")

        stderr = io.StringIO()
        with mock.patch.object(MODULE.Path, "stat", return_value=fake_stat), \
                contextlib.redirect_stderr(stderr):
            result = MODULE.resolve_reliable_start_utc(video_path, df)

        self.assertEqual(result, file_dt_jst.astimezone(timezone.utc))
        self.assertIn("ファイルの生成時刻", stderr.getvalue())

    def test_falls_back_to_file_mtime_minus_duration_when_no_birthtime(self):
        gps_start = datetime(2026, 6, 12, 2, 3, 55, tzinfo=timezone.utc)
        duration = 23.0
        df = self._df(gps_start, gps_start, sample_time_start=0.0, sample_time_end=duration)
        file_end_jst = datetime(2026, 6, 12, 12, 1, 11, tzinfo=MODULE.JST)  # st_mtimeは撮影終了時刻
        fake_stat = types.SimpleNamespace(st_mtime=file_end_jst.timestamp())
        video_path = Path("clip_without_timestamp.mp4")

        with mock.patch.object(MODULE.Path, "stat", return_value=fake_stat), \
                contextlib.redirect_stderr(io.StringIO()):
            result = MODULE.resolve_reliable_start_utc(video_path, df)

        expected_start_jst = file_end_jst - timedelta(seconds=duration)
        self.assertEqual(result, expected_start_jst.astimezone(timezone.utc))


if __name__ == "__main__":
    unittest.main()


class TelemetryFromGpxOnlyTest(unittest.TestCase):
    """動画本体にGPSが無い場合に、ファイル名の撮影時刻とGPXからテレメトリを作れること"""

    def setUp(self):
        # GPX: 2026-06-24 00:00:00〜00:01:00 UTC (= 09:00〜09:01 JST)、北へ10秒ごとに移動
        t0 = datetime(2026, 6, 24, 0, 0, 0, tzinfo=timezone.utc)
        self.gpx = [(t0 + timedelta(seconds=10 * i), 35.0 + 0.0001 * i, 135.0) for i in range(7)]

    def _run(self, filename, duration):
        with mock.patch.object(MODULE, "probe_video", return_value=(1920, 1080, 30, 1, duration)), \
                contextlib.redirect_stderr(io.StringIO()):
            return MODULE.telemetry_from_gpx_only(Path(filename), self.gpx)

    def test_maps_video_seconds_to_gpx_by_filename_time(self):
        # ファイル名 09:00:20 JST = GPXの3点目(00:00:20 UTC)
        df = self._run("DJI_20260624090020_0001_D.MP4", 5.0)
        self.assertEqual(len(df), 5)
        self.assertEqual(list(df["sample_time"]), [0.0, 1.0, 2.0, 3.0, 4.0])
        self.assertAlmostEqual(df.iloc[0]["lat"], 35.0002)
        self.assertEqual(
            MODULE.gps_datetime_to_utc(df.iloc[0]["gps_datetime"]),
            datetime(2026, 6, 24, 0, 0, 20, tzinfo=timezone.utc),
        )

    def test_position_is_interpolated_between_sparse_gpx_points(self):
        # GPXは10秒おきの記録だが、間の各秒も位置が補間されて毎秒動くこと
        df = self._run("DJI_20260624090020_0001_D.MP4", 5.0)
        for i in range(5):
            self.assertAlmostEqual(df.iloc[i]["lat"], 35.0002 + 0.00001 * i)

    def test_raises_when_video_outside_gpx_range(self):
        with self.assertRaises(ValueError):
            self._run("DJI_20260624080000_0001_D.MP4", 30.0)

    def test_load_video_telemetry_requires_gpx_when_video_has_no_gps(self):
        empty = pd.DataFrame(columns=["sample_time", "lat", "lon", "gps_datetime"])
        with mock.patch.object(MODULE, "load_telemetry", return_value=empty):
            with self.assertRaises(ValueError):
                MODULE.load_video_telemetry(Path("DJI_20260624090020_0001_D.MP4"), None, 2.0, 5.0)
