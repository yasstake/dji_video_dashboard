"""
DJI動画(djmdトラック)からexiftool経由でフレーム毎のGPSテレメトリを取り出し、
速度(ノット)・進行方向(度)を計算して波揺れ由来のノイズを平滑化する。

方位は0-360度で循環するため、単純な移動平均ではなく単位ベクトルに変換してから
平均する(循環平均)。単純平均だと350度と10度の平均が180度になってしまうため。
"""
import json
import re
import subprocess

import numpy as np
import pandas as pd

R_EARTH_M = 6371000.0
MPS_TO_KNOTS = 1.94384


def extract_frames(video_path):
    """exiftoolでフレーム毎のGPS情報を抽出し、フレーム順のDataFrameを返す"""
    out = subprocess.run(
        ["exiftool", "-ee", "-j", "-n", "-G3", video_path],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)[0]

    docs = {}
    for key, val in data.items():
        m = re.match(r"Doc(\d+):(.+)", key)
        if not m:
            continue
        n, field = int(m.group(1)), m.group(2)
        docs.setdefault(n, {})[field] = val

    rows = []
    for n in sorted(docs):
        d = docs[n]
        if "GPSLatitude" not in d:
            continue
        rows.append({
            "frame": n,
            "sample_time": d.get("SampleTime"),
            "lat": d.get("GPSLatitude"),
            "lon": d.get("GPSLongitude"),
            "alt": d.get("GPSAltitude") or d.get("AbsoluteAltitude"),
            "gps_datetime": d.get("GPSDateTime"),
        })
    df = pd.DataFrame(rows).sort_values("sample_time").reset_index(drop=True)
    # Osmo 360は前後レンズ分のdjmdストリームが2本あり、同一sample_timeのフレームが
    # 重複して入ってくるため、片方のみ残す(CLAUDE.md記載の既知の仕様)
    return df.drop_duplicates(subset="sample_time", keep="first").reset_index(drop=True)


def _haversine_m(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dphi = np.radians(lat2 - lat1)
    dlambda = np.radians(lon2 - lon1)
    a = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlambda / 2) ** 2
    return R_EARTH_M * 2 * np.arctan2(np.sqrt(a), np.sqrt(1 - a))


def _bearing_deg(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dlambda = np.radians(lon2 - lon1)
    y = np.sin(dlambda) * np.cos(p2)
    x = np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(dlambda)
    return (np.degrees(np.arctan2(y, x)) + 360) % 360


def _circular_rolling_mean(deg_series, window, min_periods=1):
    rad = np.radians(deg_series)
    cos_s = pd.Series(np.cos(rad)).rolling(window, center=True, min_periods=min_periods).mean()
    sin_s = pd.Series(np.sin(rad)).rolling(window, center=True, min_periods=min_periods).mean()
    return (np.degrees(np.arctan2(sin_s, cos_s)) + 360) % 360


def compute_speed_heading(df, smoothing_seconds=2.0, heading_smoothing_seconds=5.0):
    """速度(kt)・進行方向(度)を計算し、波揺れ対策の移動平均を適用したDataFrameを返す

    進行方向はヨットが急に向きを変えるものではないため、速度より長い窓幅
    (デフォルト5秒)で平滑化する。

    GPSは概ね1秒に1回しか更新されないため、動画のフレームレート(数十fps)で
    見ると同じ座標が連続する行がほとんどになる。そのままフレーム間で距離・
    方位を計算すると、座標が変化していない区間がatan2(0,0)=0(=北)という
    誤った移動信号として大量に混入し、平滑化後の進行方向が北に偏ってしまう
    (実データで9割弱のフレームがGPS座標未更新、うち生の方位角の約6割が
    このゼロ偽装になっていたことを確認済み)。そのため距離・方位・所要時間は
    実際にGPS座標が更新された地点(fix)同士の間でのみ計算し、同一fixに属する
    全フレームへその値を割り当てる。
    """
    df = df.copy()
    lat, lon, t = df["lat"].to_numpy(), df["lon"].to_numpy(), df["sample_time"].to_numpy()

    fix_no = ((df["lat"] != df["lat"].shift()) | (df["lon"] != df["lon"].shift())).cumsum().to_numpy()
    _, fix_idx = np.unique(fix_no, return_index=True)
    fix_lat, fix_lon, fix_t = lat[fix_idx], lon[fix_idx], t[fix_idx]

    fix_dist = np.zeros(len(fix_idx))
    fix_dist[1:] = _haversine_m(fix_lat[:-1], fix_lon[:-1], fix_lat[1:], fix_lon[1:])
    fix_dt = np.zeros(len(fix_idx))
    fix_dt[1:] = np.diff(fix_t)
    fix_dt[fix_dt == 0] = np.nan

    fix_speed_mps = np.nan_to_num(fix_dist / fix_dt)
    if len(fix_speed_mps) > 1:
        fix_speed_mps[0] = fix_speed_mps[1]

    fix_heading = np.zeros(len(fix_idx))
    fix_heading[1:] = _bearing_deg(fix_lat[:-1], fix_lon[:-1], fix_lat[1:], fix_lon[1:])
    if len(fix_heading) > 1:
        fix_heading[0] = fix_heading[1]

    group = fix_no - 1
    df["speed_kt_raw"] = fix_speed_mps[group] * MPS_TO_KNOTS
    df["heading_deg_raw"] = fix_heading[group]

    mean_frame_dt = np.nanmedian(np.diff(t)) if len(t) > 1 else 1.0

    def seconds_to_window(seconds):
        window = max(3, int(round(seconds / mean_frame_dt)))
        return window + 1 if window % 2 == 0 else window

    speed_window = seconds_to_window(smoothing_seconds)
    heading_window = seconds_to_window(heading_smoothing_seconds)

    df["speed_kt_smooth"] = df["speed_kt_raw"].rolling(speed_window, center=True, min_periods=1).mean()
    df["heading_deg_smooth"] = _circular_rolling_mean(df["heading_deg_raw"], heading_window)
    return df


def load_telemetry(video_path, smoothing_seconds=2.0, heading_smoothing_seconds=5.0):
    """動画パスから平滑化済みテレメトリDataFrameを直接得るショートカット"""
    df = extract_frames(video_path)
    return compute_speed_heading(
        df, smoothing_seconds=smoothing_seconds, heading_smoothing_seconds=heading_smoothing_seconds
    )
