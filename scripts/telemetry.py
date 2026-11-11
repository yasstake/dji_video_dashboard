"""
DJI動画(djmdトラック)からexiftool経由でフレーム毎のGPSテレメトリを取り出し、
速度(ノット)・進行方向(度)を計算して波揺れ由来のノイズを平滑化する。

方位は0-360度で循環するため、単純な移動平均ではなく単位ベクトルに変換してから
平均する(循環平均)。単純平均だと350度と10度の平均が180度になってしまうため。
"""
import bisect
import json
import math
import re
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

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
    if not rows:
        # GPS未接続で撮影した動画(Osmo ActionをGPSリモコン無しで使った場合など)は
        # GPS行が1つも無い。呼び出し側がGPXで代替できるよう空のDataFrameを返す
        return pd.DataFrame(columns=["frame", "sample_time", "lat", "lon", "alt", "gps_datetime"])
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


def fill_at_seconds(per_sec, target_index):
    """実測点(per_sec、整数秒インデックス)から、target_indexの各秒の値を求める。

    GPXのように記録間隔が数秒〜十数秒と疎なデータを直近値の繰り返し(ffill)で埋めると、
    マーカーが記録間隔の間止まり、次の点で飛ぶ(=フレームが抜けたように見える)。そのため:
    * 位置(lat/lon)は実測点の間を時刻で線形補間する
    * 速度・進行方向は、compute_speed_heading()が点iに「点i-1→iの区間」の値を持たせているので、
      区間の途中の秒には次の点の値(bfill)を使う(その区間の実際の動きと一致する)
    * それ以外の列や、記録範囲の外側はffill/bfill(端の値)で埋める

    target_indexだけにreindexすると、target内に実測値が1つも無い場合(サンプル間隔がtarget幅より
    広い)に補間の参照先ごと切り捨てられるため、一旦実測値のインデックスと合流させてから取り出す。
    """
    merged = per_sec.reindex(per_sec.index.union(target_index)).sort_index()
    interp_cols = [c for c in ("lat", "lon") if c in merged.columns]
    segment_cols = [c for c in merged.columns if c.startswith(("speed_kt", "heading_deg"))]
    if interp_cols:
        merged[interp_cols] = merged[interp_cols].astype(float).interpolate(method="index", limit_area="inside")
    if segment_cols:
        merged[segment_cols] = merged[segment_cols].bfill()
    return merged.ffill().bfill().loc[target_index]


def resample_to_video_seconds(df, duration_seconds):
    """テレメトリを、元動画のタイムコード(t=0起点)に同期した1秒刻みへリサンプルする。

    GPS取得開始の遅延(起動直後はGPSが未ロック)や途中の欠測があると、
    単純に取得できたサンプルを先頭から1fpsで並べただけでは、出力フレームNが
    元動画のN秒目からずれてしまう(先頭が欠測なら丸ごとそのズレ分だけ後ろにシフトする)。
    そのため0秒〜動画長(duration_seconds)の整数秒インデックスを動画側の尺で作り直し、
    各秒に実測値があればそれを、欠測ならffill/bfill(先頭欠測は最初の実測値)で埋める。
    """
    df = df.copy()
    df["_sec"] = df["sample_time"].astype(int)
    per_sec = df.drop_duplicates("_sec", keep="first").set_index("_sec")
    full_index = pd.RangeIndex(0, math.ceil(duration_seconds))
    resampled = per_sec.reindex(full_index).ffill().bfill()
    resampled.index.name = "_sec"
    return resampled.reset_index()


def load_gpx_track(path):
    """GPXファイルからtrkpt(緯度・経度・時刻)を時刻昇順のリスト[(datetime(UTC), lat, lon), ...]で読む。

    GPXのバージョンによって名前空間URIが異なる(1.0/1.1)ため、タグのローカル名のみで判定する。
    時刻がないtrkptはこの機能では時刻で絞り込めないため読み飛ばす。
    """
    root = ET.parse(path).getroot()

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    points = []
    for trkpt in root.iter():
        if local(trkpt.tag) != "trkpt":
            continue
        lat, lon = trkpt.get("lat"), trkpt.get("lon")
        time_el = next((c for c in trkpt if local(c.tag) == "time"), None)
        if lat is None or lon is None or time_el is None or not time_el.text:
            continue
        t = datetime.fromisoformat(time_el.text.replace("Z", "+00:00"))
        t = t.astimezone(timezone.utc) if t.tzinfo else t.replace(tzinfo=timezone.utc)
        points.append((t, float(lat), float(lon)))

    points.sort(key=lambda p: p[0])
    if not points:
        raise ValueError(f"{path} に時刻付きのtrkptが見つかりません")
    return points


def interpolate_gpx_latlon(gpx_points, target_utc):
    """gpx_points(時刻昇順)から、target_utc(UTC datetime)時点の緯度経度を線形補間で求める。

    generate_start_map.py / generate_landmark_panorama.py が、動画開始時点1点だけの
    位置をGPXの方が高精度・広範囲な場合に上書きする用途(render_overlay.pyの
    apply_gpx_priority()の単一時刻版)。target_utcがGPXの記録範囲(先頭trkpt〜末尾trkptの
    時刻)外ならNoneを返し、呼び出し側は動画本体のGPSにフォールバックする。
    """
    times = [t for t, _, _ in gpx_points]
    if target_utc < times[0] or target_utc > times[-1]:
        return None
    idx = bisect.bisect_left(times, target_utc)
    if times[idx] == target_utc or idx == 0:
        _, lat, lon = gpx_points[idx]
        return lat, lon
    (t0, lat0, lon0), (t1, lat1, lon1) = gpx_points[idx - 1], gpx_points[idx]
    frac = (target_utc - t0).total_seconds() / (t1 - t0).total_seconds()
    return lat0 + (lat1 - lat0) * frac, lon0 + (lon1 - lon0) * frac


def load_telemetry_from_gpx(gpx_points, smoothing_seconds=2.0, heading_smoothing_seconds=5.0):
    """GPXの航跡点から、DJI動画のテレメトリと同じ列構成(lat/lon/gps_datetime/speed_kt_smooth/
    heading_deg_smooth)のDataFrameを作る。GPXの方が高精度・広範囲(動画の前後も含む)な場合に、
    位置・進行方向・速度をGPXから推定するために使う(compute_speed_heading()を再利用)。

    gps_datetime列は、既存コードがすべてrender_overlay.gps_datetime_to_utc()(生値に+9時間補正)
    経由で読む前提のため、GPXの真のUTC時刻をそのまま文字列化せず-9時間した値を格納する
    (DJIの生値と同じ「補正すれば真のUTCに戻る」形式に揃えている)。
    """
    times = [t for t, _, _ in gpx_points]
    df = pd.DataFrame({
        "sample_time": [(t - times[0]).total_seconds() for t in times],
        "lat": [p[1] for p in gpx_points],
        "lon": [p[2] for p in gpx_points],
        "gps_datetime": [(t - timedelta(hours=9)).strftime("%Y:%m:%d %H:%M:%S") for t in times],
    })
    return compute_speed_heading(df, smoothing_seconds=smoothing_seconds, heading_smoothing_seconds=heading_smoothing_seconds)


def load_telemetry(video_path, smoothing_seconds=2.0, heading_smoothing_seconds=5.0):
    """動画パスから平滑化済みテレメトリDataFrameを直接得るショートカット"""
    df = extract_frames(video_path)
    if df.empty:
        return df
    return compute_speed_heading(
        df, smoothing_seconds=smoothing_seconds, heading_smoothing_seconds=heading_smoothing_seconds
    )
