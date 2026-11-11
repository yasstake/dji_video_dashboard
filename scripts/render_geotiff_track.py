"""
GeoTIFF(静止画の地図/空撮画像)を背景に、GPSテレメトリから求めた現在位置と進行方向を
赤い矢印でマークした動画を生成する。

config.yamlのwidgets(render_overlay.py)とは別の専用スクリプトにしている。あちらは
背景透明で元動画に合成する前提だが、こちらの背景はGeoTIFF画像そのものであり合成対象
ではないため、独立した出力(不透明な.mp4)として扱うのが自然なため。

GeoTIFFはearth_studio_to_geotiff.pyと同じくEPSG:4326のみ対応。ModelTransformationTag
(回転あり)とModelPixelScale+ModelTiepoint(北向き)の両方のタグ形式を読める。
"""
import argparse
import bisect
import math
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cairo
import numpy as np
import pandas as pd
from PIL import Image

from earth_studio_to_geotiff import (
    MODEL_PIXEL_SCALE_TAG,
    MODEL_TIEPOINT_TAG,
    MODEL_TRANSFORMATION_TAG,
)
from render_overlay import (
    HEADING_ARROW_COLOR,
    JST,
    VIDEO_EXTENSIONS,
    check_start_time_sanity,
    gps_datetime_to_jst,
    gps_datetime_to_utc,
    probe_video,
    resolve_reliable_start_utc,
    start_timestamp_str,
)
from telemetry import (
    fill_at_seconds,
    interpolate_gpx_latlon,
    load_gpx_track,
    load_telemetry,
    load_telemetry_from_gpx,
    resample_to_video_seconds,
)

# この速度以下は停泊中とみなし、GPS進行方向(ノイズで大きくぶれる)を信頼しない
STOPPED_SPEED_THRESHOLD_KT = 0.1

# GPX由来の航跡線の色(黄色)
GPX_TRACK_COLOR = (1.0, 0.85, 0.0)

# 出力動画のフレームレート。描画自体は1秒に1枚(GPS更新頻度に合わせる)だが、
# 1fpsのままだとPremiere Proが途中(60フレーム付近)以降を読み込めないため、
# ffmpegで同じ絵を複製して標準的なフレームレートにする。
OUTPUT_FPS = 10
# キーフレーム間隔(フレーム数)。絵は1秒ごとにしか変わらないため、キーフレームを
# 疎にしてもシーク性能はほぼ変わらず、ファイルサイズを大きく減らせる(10秒ごと)
OUTPUT_GOP = OUTPUT_FPS * 10


def read_geo_transform(path):
    """GeoTIFFタグから pixel->geo のアフィン変換 (a,b,c,d,e,f) を読む。

    lon = a*px + b*py + c, lat = d*px + e*py + f
    (earth_studio_to_geotiff.pyのgeotiff_tags()が書き込む値の読み取り側)
    """
    with Image.open(path) as img:
        width, height = img.size
        tags = img.tag_v2
        if MODEL_TRANSFORMATION_TAG in tags:
            m = tags[MODEL_TRANSFORMATION_TAG]
            a, b, c, d, e, f = m[0], m[1], m[3], m[4], m[5], m[7]
        elif MODEL_PIXEL_SCALE_TAG in tags and MODEL_TIEPOINT_TAG in tags:
            pixel_width, pixel_height, _ = tags[MODEL_PIXEL_SCALE_TAG]
            _, _, _, west, north, _ = tags[MODEL_TIEPOINT_TAG]
            a, b, c, d, e, f = pixel_width, 0.0, west, 0.0, -pixel_height, north
        else:
            raise ValueError(f"{path} に地理参照タグがありません(GeoTIFFではない可能性があります)")
    return (a, b, c, d, e, f), width, height


def geo_to_pixel(transform, lat, lon):
    a, b, c, d, e, f = transform
    det = a * e - b * d
    if det == 0:
        raise ValueError("GeoTIFFのアフィン変換が特異です")
    px = (e * (lon - c) - b * (lat - f)) / det
    py = (-d * (lon - c) + a * (lat - f)) / det
    return px, py


def heading_to_pixel_angle(transform, lat, heading_deg):
    """コンパス方位(北=0、東=90、時計回り)を、GeoTIFF画像上での矢印回転角
    (ラジアン、ctx.rotate()にそのまま渡せる、画像の上方向を基準に時計回り)に変換する。

    北向きのGeoTIFFなら画像の上=北なのでheading_degがそのまま角度になるが、
    傾いたGeoTIFF(earth_studio_to_geotiff.pyの--heading-deg指定時)では画像の上が
    北からずれるため、アフィン変換の線形部分(回転・スケール)の逆行列を経度緯度の
    移動ベクトルに適用して画像上の角度に変換する必要がある。
    経度1度の実距離は緯度によって変わる(cos(緯度)倍)ため、東西方向の移動量は
    cos(緯度)で補正してから変換する。
    """
    a, b, c, d, e, f = transform
    det = a * e - b * d
    heading_rad = math.radians(heading_deg)
    dlon = math.sin(heading_rad) / math.cos(math.radians(lat))
    dlat = math.cos(heading_rad)
    px_dx = (e * dlon - b * dlat) / det
    px_dy = (-d * dlon + a * dlat) / det
    return math.atan2(px_dx, -px_dy)


def track_up_to(gpx_points, gpx_times, cutoff_utc):
    """gpx_points(時刻昇順)のうち、cutoff_utc以前の(lat, lon)だけを返す"""
    idx = bisect.bisect_right(gpx_times, cutoff_utc)
    return [(lat, lon) for _, lat, lon in gpx_points[:idx]]


def parse_time_arg(time_str):
    """--time(HHMMSS)をパースし、(時,分,秒)を返す"""
    if len(time_str) != 6 or not time_str.isdigit():
        raise ValueError(f"--timeはHHMMSS形式の6桁で指定してください: {time_str!r}")
    return int(time_str[0:2]), int(time_str[2:4]), int(time_str[4:6])


def resolve_absolute_start_jst(df, time_str):
    """--time(HHMMSS)を、テレメトリ先頭のGPS日時(JST)と同じ日付のJST時刻として解決する(--video使用時)。

    動画は通常たかだか数十分程度で日付をまたぐことは実質無いため、先頭行の日付を採用すればよい。
    """
    hh, mm, ss = parse_time_arg(time_str)
    base_date = gps_datetime_to_jst(df.iloc[0]["gps_datetime"]).date()
    return datetime(base_date.year, base_date.month, base_date.day, hh, mm, ss, tzinfo=JST)


def resolve_absolute_start_jst_from_gpx(gpx_points, time_str):
    """--time(HHMMSS)を、GPXの記録範囲(JST)に含まれる日付として解決する(--video省略時に使う)。

    GPXは動画と違って複数日にまたがりうるため、resolve_absolute_start_jst()のように
    「先頭行の日付」を当てにできない。そのためGPXに含まれるJST日付それぞれについて指定時刻を
    試し、GPXの実測範囲(先頭〜末尾の時刻)に収まる候補を採用する。候補が0件/複数件なら
    日付を一意に決められないためエラーとする。
    """
    hh, mm, ss = parse_time_arg(time_str)
    first_utc, last_utc = gpx_points[0][0], gpx_points[-1][0]
    jst_dates = sorted({t.astimezone(JST).date() for t, _, _ in gpx_points})
    candidates = []
    for d in jst_dates:
        start_jst = datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=JST)
        if first_utc <= start_jst.astimezone(timezone.utc) <= last_utc:
            candidates.append(start_jst)
    if not candidates:
        raise ValueError(f"--time {time_str} に該当する日時がGPXの記録範囲内に見つかりません")
    if len(candidates) > 1:
        raise ValueError(
            f"--time {time_str} に該当する日時がGPXの記録範囲内に複数(複数日)見つかりました。"
            "日付を一意に決められないため--videoを指定してください"
        )
    return candidates[0]


def resample_to_absolute_seconds(df, start_utc, duration_seconds):
    """テレメトリを、指定した実時刻(UTC)を起点とした1秒刻み(duration_seconds分)へリサンプルする。

    telemetry.pyのresample_to_video_seconds()は動画のタイムコード(t=0起点)に同期するが、
    --time指定時は動画の尺とは無関係に実時刻(GPSDateTimeから求めたUTC秒)を基準にしたい
    ため、同じffill/bfillの欠測埋め方針で実時刻版を別に用意する。
    """
    df = df.copy()
    df["_utc_sec"] = df["gps_datetime"].apply(lambda s: int(gps_datetime_to_utc(s).timestamp()))
    per_sec = df.drop_duplicates("_utc_sec", keep="first").set_index("_utc_sec")
    start_sec = int(start_utc.timestamp())
    full_index = pd.RangeIndex(start_sec, start_sec + math.ceil(duration_seconds))
    # GPXは動画のGPS(概ね毎秒更新)と違いサンプル間隔が数秒〜数十秒空くことがあるため、
    # 「1秒単位で完全一致するサンプルがあるか」ではなく「範囲として重なっているか」で判定する
    if per_sec.index.max() < full_index.min() or per_sec.index.min() > full_index.max():
        raise ValueError("指定した--timeの範囲が動画のテレメトリと重なっていません")
    # 疎なGPXでもマーカーが止まらないよう、位置は補間・速度/進行方向は区間の値で埋める
    resampled = fill_at_seconds(per_sec, full_index)
    resampled.index.name = "_utc_sec"
    return resampled.reset_index()


def filter_by_absolute_window(df, start_utc, duration_seconds):
    """テレメトリのうち、[start_utc, start_utc+duration_seconds)の実時刻に入る行だけを返す(--jpeg用)"""
    end_utc = start_utc + timedelta(seconds=duration_seconds)
    ts = df["gps_datetime"].apply(gps_datetime_to_utc)
    filtered = df[(ts >= start_utc) & (ts < end_utc)]
    if filtered.empty:
        raise ValueError("指定した--timeの範囲が動画のテレメトリと重なっていません")
    return filtered


def draw_track(surface, transform, width, height, latlon_points):
    """GPXの航跡を黄色の折れ線でsurfaceに描く。GeoTIFF範囲外の座標もcairoが自動的にクリップする。"""
    if len(latlon_points) < 2:
        return
    ctx = cairo.Context(surface)
    ctx.set_source_rgba(*GPX_TRACK_COLOR, 0.9)
    ctx.set_line_width(max(1.5, min(width, height) * 0.004))
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    for i, (lat, lon) in enumerate(latlon_points):
        px, py = geo_to_pixel(transform, lat, lon)
        ctx.line_to(px, py) if i else ctx.move_to(px, py)
    ctx.stroke()


def draw_arrow(ctx, x, y, size, angle_rad):
    """矢羽根型の矢印(先端+燕尾の切り込み)。render_overlay.pyのコンパス針と同じ形状。"""
    ctx.save()
    ctx.translate(x, y)
    ctx.rotate(angle_rad)
    ctx.move_to(0, -size)
    ctx.line_to(size * 0.4, size * 0.55)
    ctx.line_to(0, size * 0.2)
    ctx.line_to(-size * 0.4, size * 0.55)
    ctx.close_path()
    ctx.set_source_rgba(*HEADING_ARROW_COLOR, 1)
    ctx.fill_preserve()
    ctx.set_source_rgba(1, 1, 1, 1)
    ctx.set_line_width(max(1.5, size * 0.08))
    ctx.stroke()
    ctx.restore()


def draw_heading_line(ctx, x, y, size, length, angle_rad):
    """矢印の先端から進行方向に伸びる赤い点線。矢印本体と重ならないよう、根元を少し空けて描く。"""
    ctx.save()
    ctx.translate(x, y)
    ctx.rotate(angle_rad)
    ctx.set_dash([size * 0.35, size * 0.25])
    ctx.set_line_width(max(1.5, size * 0.12))
    ctx.set_source_rgba(*HEADING_ARROW_COLOR, 1)
    ctx.move_to(0, -size * 0.55)
    ctx.line_to(0, -length)
    ctx.stroke()
    ctx.restore()


def draw_stopped_marker(ctx, x, y, size):
    """停泊中(進行方向が推定できない)を示す小さな円。矢印と同系統の配色。"""
    ctx.save()
    ctx.translate(x, y)
    ctx.arc(0, 0, size * 0.3, 0, 2 * math.pi)
    ctx.set_source_rgba(*HEADING_ARROW_COLOR, 1)
    ctx.fill_preserve()
    ctx.set_source_rgba(1, 1, 1, 1)
    ctx.set_line_width(max(1.5, size * 0.08))
    ctx.stroke()
    ctx.restore()


def build_frame_surface(base, width, height):
    """GeoTIFF背景画像(RGB)から、まだマーカーを描いていないcairo surfaceを作る"""
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    arr = np.ndarray(shape=(height, width, 4), dtype=np.uint8, buffer=surface.get_data())
    arr[:, :, 0] = base[:, :, 2]
    arr[:, :, 1] = base[:, :, 1]
    arr[:, :, 2] = base[:, :, 0]
    arr[:, :, 3] = 255
    surface.mark_dirty()
    return surface


def draw_marker(surface, transform, width, height, lat, lon, heading_deg, speed_kt, arrow_size, heading_line_length):
    """位置・進行方向のマーカー(矢印+点線、または停止中は円)をsurfaceに描く。
    範囲外ならFalseを返し何も描かない。"""
    px, py = geo_to_pixel(transform, lat, lon)
    if not (0 <= px < width and 0 <= py < height):
        return False
    if speed_kt > STOPPED_SPEED_THRESHOLD_KT:
        angle = heading_to_pixel_angle(transform, lat, heading_deg)
        draw_heading_line(cairo.Context(surface), px, py, arrow_size, heading_line_length, angle)
        draw_arrow(cairo.Context(surface), px, py, arrow_size, angle)
    else:
        # 停止中はGPS進行方向がノイズで大きくぶれ矢印の向きが信頼できないため、
        # 向きを持たない小さな円で位置のみ示す
        draw_stopped_marker(cairo.Context(surface), px, py, arrow_size)
    return True


def render_video(geotiff_path, video_path, output_path, df, arrow_size_pct, heading_line_length_pct, gpx_points=None, timecode=None, anchor_epoch=None):
    """df は呼び出し側で1秒刻みにリサンプル済みであること
    (resample_to_video_seconds、または--time指定時はresample_to_absolute_seconds)。

    timecodeを指定すると("HH:MM:SS:00")、出力動画にその時刻を起点とするQuickTimeタイムコード
    トラックを埋め込む(--time指定時、指定した実時刻から始まる動画であることを示すため)。

    anchor_epochを指定すると、GPX航跡の切り出し時刻(cutoff)をrow.gps_datetime(GPSメタデータが
    壊れていると信頼できない)ではなく、anchor_epoch + row.sample_timeから計算する。
    --video使用時にresolve_reliable_start_utc()から求めた値を渡す想定
    (--video省略のgpx_onlyモードではgps_datetime自体がGPX由来で正しいためNoneのままでよい)。
    """
    transform, width, height = read_geo_transform(geotiff_path)
    with Image.open(geotiff_path) as source:
        base = np.asarray(source.convert("RGB"))
    arrow_size = min(width, height) * arrow_size_pct / 100.0
    heading_line_length = min(width, height) * heading_line_length_pct / 100.0
    gpx_times = [t for t, _, _ in gpx_points] if gpx_points else None

    print(f"[{video_path.name}] geotiff={width}x{height} fps={OUTPUT_FPS} frames={len(df)}", file=sys.stderr)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{width}x{height}",
        "-r", "1",
        "-i", "-",
    ]
    if timecode:
        cmd += ["-timecode", timecode]
    cmd += [
        "-vf", f"fps={OUTPUT_FPS}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-g", str(OUTPUT_GOP),
        "-movflags", "+faststart",
        str(output_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)

    out_of_bounds = 0
    for i, row in enumerate(df.itertuples()):
        surface = build_frame_surface(base, width, height)
        if gpx_points:
            if anchor_epoch is not None:
                cutoff = datetime.fromtimestamp(anchor_epoch + float(row.sample_time), tz=timezone.utc)
            else:
                cutoff = gps_datetime_to_utc(row.gps_datetime)
            track = track_up_to(gpx_points, gpx_times, cutoff)
            # GPXの記録間隔が疎だと航跡の先端が最後の記録点で止まるため、現在時刻の補間位置まで伸ばす
            current = interpolate_gpx_latlon(gpx_points, cutoff)
            if current is not None:
                track.append(current)
            draw_track(surface, transform, width, height, track)
        if not draw_marker(
            surface, transform, width, height,
            row.lat, row.lon, row.heading_deg_smooth, row.speed_kt_smooth,
            arrow_size, heading_line_length,
        ):
            out_of_bounds += 1

        surface.flush()
        proc.stdin.write(bytes(surface.get_data()))
        if i % 20 == 0:
            print(f"[{video_path.name}] frame {i}/{len(df)}", file=sys.stderr)

    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}) for {video_path}")
    if out_of_bounds == len(df):
        raise RuntimeError(f"{video_path} のGPS軌跡が{geotiff_path}の範囲外です(矢印を1回も描画できませんでした)")
    if out_of_bounds:
        print(
            f"警告: {out_of_bounds}/{len(df)} フレームでGPS位置がGeoTIFFの範囲外のため矢印を描画していません",
            file=sys.stderr,
        )
    print("done:", output_path)


def render_jpeg(geotiff_path, video_path, output_path, df, arrow_size_pct, heading_line_length_pct, gpx_points=None, anchor_epoch=None):
    """動画全体でのクリップ平均位置・平均進行方向・平均速度を使い、1枚のJPEG画像だけを出力する。

    動画のタイムコード同期(resample_to_video_seconds)は1秒ごとの連続フレームを
    作るためのものであり、1枚だけの平均値レンダリングには不要なので使わない。
    進行方向は循環量のため、単純平均ではなく単位ベクトルに変換してから平均する
    (CLAUDE.md記載のheading_deg_smooth算出と同じ考え方)。

    anchor_epochはrender_video()と同じ用途(GPSメタデータが壊れている場合の
    航跡カットオフ時刻のフォールバック)。
    """
    transform, width, height = read_geo_transform(geotiff_path)
    with Image.open(geotiff_path) as source:
        base = np.asarray(source.convert("RGB"))
    arrow_size = min(width, height) * arrow_size_pct / 100.0
    heading_line_length = min(width, height) * heading_line_length_pct / 100.0

    lat = df["lat"].mean()
    lon = df["lon"].mean()
    speed_kt = df["speed_kt_smooth"].mean()
    heading_rad = np.radians(df["heading_deg_smooth"].to_numpy())
    heading_deg = (math.degrees(math.atan2(np.mean(np.sin(heading_rad)), np.mean(np.cos(heading_rad)))) + 360) % 360

    surface = build_frame_surface(base, width, height)
    if gpx_points:
        # JPEGはクリップ全体の1枚まとめなので、航跡はこの動画が撮影された時点(=末尾のGPS時刻)までとする
        if anchor_epoch is not None:
            cutoff = datetime.fromtimestamp(anchor_epoch + float(df.iloc[-1]["sample_time"]), tz=timezone.utc)
        else:
            cutoff = gps_datetime_to_utc(df.iloc[-1]["gps_datetime"])
        gpx_times = [t for t, _, _ in gpx_points]
        draw_track(surface, transform, width, height, track_up_to(gpx_points, gpx_times, cutoff))
    if not draw_marker(surface, transform, width, height, lat, lon, heading_deg, speed_kt, arrow_size, heading_line_length):
        raise RuntimeError(f"{video_path} のクリップ平均位置が{geotiff_path}の範囲外です")
    surface.flush()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.ndarray(shape=(height, width, 4), dtype=np.uint8, buffer=surface.get_data())
    rgb = arr[:, :, [2, 1, 0]]  # cairo ARGB32はメモリ上B,G,R,A順(リトルエンディアン)
    Image.fromarray(rgb).save(output_path, quality=95)
    print("done:", output_path)


def default_time_output_path(start_jst, args):
    """--time指定時に--outputを省略した場合の自動ファイル名(コマンドを実行したディレクトリ、YYMMDD_hhmmss)。

    一括処理時のファイル名(main()内)と同じ命名規則。単一ファイル処理では出力先ディレクトリの
    指定手段が無いため、コマンドを実行したディレクトリに書き出す。
    `make install`で導入されるラッパー(util/bin_wrapper.sh.tmpl)はrepoのvenvを使うために
    実行前にリポジトリのディレクトリへcdするため、単純にPath.cwd()を使うとリポジトリの
    ディレクトリになってしまう。ラッパーが元のディレクトリをDASHBOARD_INVOKED_FROMに
    退避しているので、それがあれば優先する(スクリプトを直接実行した場合はcwdのままでよい)。
    """
    stamp = f"{start_jst:%y%m%d}_{args.time}"
    out_dir = Path(os.environ.get("DASHBOARD_INVOKED_FROM") or Path.cwd())
    return out_dir / f"{stamp}.{'jpg' if args.jpeg else 'mp4'}"


def render_one(geotiff_path, video_path, output_path, df, args, gpx_points, start_jst, anchor_epoch=None):
    """--jpeg/--timeの組み合わせに応じて処理を振り分け、1本の動画/GeoTIFF静止画を生成する。

    start_jstは--time指定時の切り出し起点(呼び出し側で解決済み。--video使用時は
    resolve_absolute_start_jst()、--video省略時はresolve_absolute_start_jst_from_gpx()を使う)。
    Noneなら通常モード(動画本来の尺、probe_video基準)。
    video_pathはprint/エラーメッセージのラベル用(--video省略時は--gpxのパスを渡す想定で、
    実際にファイルとして開かれることはない)。
    anchor_epochはrender_video()/render_jpeg()と同じ用途(--video使用時のみ呼び出し側で
    resolve_reliable_start_utc()から計算して渡す。gpx_onlyモードではNoneのまま)。
    """
    timecode = f"{args.time[0:2]}:{args.time[2:4]}:{args.time[4:6]}:00" if start_jst else None

    if args.jpeg:
        clip_df = (
            filter_by_absolute_window(df, start_jst.astimezone(timezone.utc), args.duration_seconds)
            if start_jst else df
        )
        render_jpeg(
            geotiff_path, video_path, output_path, clip_df,
            args.arrow_size_pct, args.heading_line_length_pct, gpx_points, anchor_epoch,
        )
        return

    if start_jst:
        frames_df = resample_to_absolute_seconds(df, start_jst.astimezone(timezone.utc), args.duration_seconds)
    else:
        _, _, _, _, duration = probe_video(str(video_path))
        frames_df = resample_to_video_seconds(df, duration)
    render_video(
        geotiff_path, video_path, output_path, frames_df,
        args.arrow_size_pct, args.heading_line_length_pct, gpx_points, timecode, anchor_epoch,
    )


def main():
    ap = argparse.ArgumentParser(description="GeoTIFF上に現在位置・進行方向を赤い矢印でマークした動画を生成する")
    ap.add_argument("geotiff", help="背景に使うGeoTIFF(EPSG:4326。earth_studio_to_geotiff.py等で生成)")
    ap.add_argument(
        "--video",
        help="GPSテレメトリを取得する元のDJI動画(単一ファイル処理。--outputと併用)。"
             "--time指定時は省略可(その場合--gpxが必須になり、日時・位置をGPXから推定する)",
    )
    ap.add_argument(
        "--output",
        help="出力先動画(.mp4、単一ファイル処理。--jpeg指定時は出力先.jpg)。"
             "--time指定時は省略可(カレントディレクトリにYYMMDD_hhmmss.mp4として自動生成する)",
    )
    ap.add_argument("--input-dir", help="入力ディレクトリ(一括処理。中の動画ファイルをすべて同じGeoTIFF上で処理する)")
    ap.add_argument("--output-dir", help="出力先ディレクトリ(一括処理。--input-dirと併用)")
    ap.add_argument("--smoothing-seconds", type=float, default=2.0, help="速度の移動平均の窓幅(秒)")
    ap.add_argument("--heading-smoothing-seconds", type=float, default=5.0, help="進行方向の移動平均の窓幅(秒)")
    ap.add_argument("--arrow-size-pct", type=float, default=6.0, help="矢印の大きさ(GeoTIFFの短辺に対する%%)")
    ap.add_argument("--heading-line-length-pct", type=float, default=20.0, help="進行方向の点線の長さ(GeoTIFFの短辺に対する%%)")
    ap.add_argument(
        "--jpeg", action="store_true",
        help="動画を出力せず、クリップ全体の平均位置・平均進行方向・平均速度でマーカーを描いた1枚のJPEG画像だけを出力する",
    )
    ap.add_argument(
        "--gpx",
        help="航跡を重ねて描くGPXファイル(時刻付きtrkpt必須)。各フレーム/JPEGの時刻までの航跡を黄色で描画する。"
             "--videoを省略する場合は必須(位置・進行方向・速度もこのGPXから推定する)",
    )
    ap.add_argument(
        "--time",
        help="動画本来の尺ではなく、この実時刻(JST、HHMMSS形式)を起点に--duration-seconds分だけを切り出す。"
             "出力動画には指定時刻を起点とするタイムコードを埋め込み、一括処理時のファイル名はYYMMDD_hhmmss.mp4になる。"
             "--videoを省略した場合、日時はGPXの記録範囲から推定する",
    )
    ap.add_argument("--duration-seconds", type=float, default=60.0, help="--time指定時に切り出す長さ(秒、デフォルト60)")
    args = ap.parse_args()
    if args.time:
        parse_time_arg(args.time)  # 早期にフォーマットを検証する

    batch = bool(args.input_dir or args.output_dir)
    gpx_only = bool(args.time) and not args.video and not batch

    if batch and args.video:
        ap.error("--videoと--input-dir/--output-dirは同時に指定できません")
    if batch and not (args.input_dir and args.output_dir):
        ap.error("--input-dirと--output-dirは両方指定してください")
    if args.video and not args.output and not args.time:
        ap.error("--videoと--outputは両方指定してください(--time指定時は--outputを省略できます)")
    if gpx_only and not args.gpx:
        ap.error("--videoを省略する場合は、--time指定時に--gpxも指定してください(日時・位置をGPXから推定します)")
    if not batch and not args.video and not gpx_only:
        ap.error("--video/--outputか、--input-dir/--output-dirか、--videoを省略する場合は--time/--gpxを指定してください")

    geotiff_path = Path(args.geotiff)
    gpx_points = load_gpx_track(args.gpx) if args.gpx else None

    if gpx_only:
        df = load_telemetry_from_gpx(
            gpx_points, smoothing_seconds=args.smoothing_seconds, heading_smoothing_seconds=args.heading_smoothing_seconds,
        )
        start_jst = resolve_absolute_start_jst_from_gpx(gpx_points, args.time)
        output_path = Path(args.output) if args.output else default_time_output_path(start_jst, args)
        render_one(geotiff_path, Path(args.gpx), output_path, df, args, gpx_points, start_jst)
        return

    if args.video:
        video_path = Path(args.video)
        df = load_telemetry(
            str(video_path),
            smoothing_seconds=args.smoothing_seconds,
            heading_smoothing_seconds=args.heading_smoothing_seconds,
        )
        check_start_time_sanity(video_path, df)
        start_jst = resolve_absolute_start_jst(df, args.time) if args.time else None
        output_path = Path(args.output) if args.output else default_time_output_path(start_jst, args)
        anchor_epoch = resolve_reliable_start_utc(video_path, df).timestamp() - float(df.iloc[0]["sample_time"]) if gpx_points else None
        render_one(geotiff_path, video_path, output_path, df, args, gpx_points, start_jst, anchor_epoch)
        return

    input_dir = Path(args.input_dir)
    output_dir = Path(args.output_dir)
    videos = sorted(p for p in input_dir.iterdir() if p.suffix.lower() in VIDEO_EXTENSIONS)
    if not videos:
        ap.error(f"{input_dir} に動画ファイル({', '.join(sorted(VIDEO_EXTENSIONS))})が見つかりません")

    failed = []
    for video_path in videos:
        try:
            df = load_telemetry(
                str(video_path),
                smoothing_seconds=args.smoothing_seconds,
                heading_smoothing_seconds=args.heading_smoothing_seconds,
            )
            check_start_time_sanity(video_path, df)
            start_jst = resolve_absolute_start_jst(df, args.time) if args.time else None
            if start_jst:
                stamp = f"{start_jst:%y%m%d}_{args.time}"
                output_path = output_dir / f"{stamp}.{'jpg' if args.jpeg else 'mp4'}"
            elif args.jpeg:
                output_path = output_dir / f"{start_timestamp_str(df)}.jpg"
            else:
                output_path = output_dir / f"{video_path.stem}_geotiff_track_{start_timestamp_str(df)}.mp4"
            anchor_epoch = resolve_reliable_start_utc(video_path, df).timestamp() - float(df.iloc[0]["sample_time"]) if gpx_points else None
            render_one(geotiff_path, video_path, output_path, df, args, gpx_points, start_jst, anchor_epoch)
        except Exception as e:
            print(f"[{video_path.name}] failed: {e}", file=sys.stderr)
            failed.append(video_path.name)

    print(f"done: {len(videos) - len(failed)}/{len(videos)} succeeded", file=sys.stderr)
    if failed:
        print("failed:", ", ".join(failed), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
