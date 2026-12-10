"""
config.yaml のウィジェット定義 + テレメトリから、pycairoで各フレームをRGBA描画し、
透明背景のProRes 4444動画(.mov)としてffmpegへ直接パイプする。

pycairo を採用している理由: Pillow/OpenCVとのベンチマークで
1920x1080 RGBA・同等の描画内容(ゲージ円弧+針+テキスト+半透明パネル)において
pycairoが最速だったため(pycairo 0.47ms/frame, Pillow 1.75ms/frame, OpenCV 2.46ms/frame)。
加えてOpenCVはTrueTypeフォントに対応していないという実用上の弱点もある。

このスクリプトが動画編集ソフトで合成する前提の「オーバレイ単体」を出力する。
実際の動画への焼き込みはしない。
"""
import argparse
import json
import math
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cairo
import numpy as np
import pandas as pd
import yaml

from telemetry import fill_at_seconds, load_gpx_track, load_telemetry, load_telemetry_from_gpx, resample_to_video_seconds

VIDEO_EXTENSIONS = {".mp4", ".mov", ".osv"}

# Osmo 360の魚眼ストリームは正方形(例: 3840x3840)でprobe_video()の解像度をそのまま
# 使うとオーバレイが不適切なアスペクト比になるため、360カメラは既定解像度を明示的に指定する(4K/UHD)
RESOLUTION_360 = (3840, 2160)

JST = timezone(timedelta(hours=9))

# DJIのGPSDateTimeは名目上UTCのはずだが、サンプル2本(Osmo Action/Osmo 360の両方)を
# QuickTimeのCreateDate(コンテナ標準でUTC)およびファイル名(DJIの慣例でローカル/JST時刻)と
# 突き合わせたところ、実際には真のUTCから9時間遅れた値(=正しいJSTから18時間遅れた値)に
# なっていることを確認した(カメラ側のタイムゾーン処理の不具合とみられる、既知の制約)。
# そのため単純なUTC+9ではなく、+18時間で補正してからJSTの壁時計時刻として扱う。
GPS_DATETIME_TO_JST_CORRECTION_HOURS = 18


def gps_datetime_to_utc(gps_datetime_str):
    """exiftoolのGPSDateTime(生値)を真のUTCのdatetimeに変換する。

    生値は真のUTCより9時間遅れている(=正しいJSTから18時間遅れ、CLAUDE.md記載の既知の不具合)ため、
    +9時間補正する。GPXファイル(標準的にUTC)のtrkpt時刻との突き合わせにも使う。
    """
    dt_naive = datetime.strptime(gps_datetime_str, "%Y:%m:%d %H:%M:%S")
    return (dt_naive + timedelta(hours=GPS_DATETIME_TO_JST_CORRECTION_HOURS - 9)).replace(tzinfo=timezone.utc)


def utc_to_gps_datetime(true_utc):
    """真のUTC時刻をDJIのGPSDateTime生値の文字列表現に変換する(gps_datetime_to_utcの逆)"""
    raw = true_utc.astimezone(timezone.utc) - timedelta(hours=GPS_DATETIME_TO_JST_CORRECTION_HOURS - 9)
    return raw.strftime("%Y:%m:%d %H:%M:%S")


def gps_datetime_to_jst(gps_datetime_str):
    """exiftoolのGPSDateTime(生値)をJSTのdatetimeに変換する"""
    return gps_datetime_to_utc(gps_datetime_str).astimezone(JST)


# GPS_DATETIME_TO_JST_CORRECTION_HOURSはサンプル2本から逆算した経験則のため、
# 別の機種/ファームウェアでは成立しない可能性がある。動画ファイル自体の生成時刻
# (OSが記録した時刻)と突き合わせて、補正後のGPS時刻が明らかにおかしい場合に検知する。
# st_birthtime(macOS)はファイル名の埋め込み時刻と秒単位で一致するほど精度が高いことを
# 実データで確認済みのため、閾値は緩くしすぎない(6h等では実際の不具合を見逃す)。
# 実例: GPS未ロックのままGPSDateTimeが全フレーム同一値に固着したクリップで、
# 補正後のGPS時刻とファイル生成時刻の差が約57分になるケースを検知できる必要がある。
START_TIME_SANITY_MAX_DIFF_HOURS = 0.25


# DJI/Osmoのファイル名慣例(<PREFIX>_YYYYMMDDHHMMSS_連番_D.拡張子、ローカル/JST時刻)から
# 撮影開始時刻を推定するための正規表現。連番(4桁)と誤マッチしないよう14桁限定でマッチさせる。
FILENAME_TIMESTAMP_RE = re.compile(r"(\d{14})")


def _file_generation_time_jst(video_path):
    """動画ファイル自体の生成時刻をJSTで返す。(dt_jst, is_start_time)のタプル。

    可能ならst_birthtime(=撮影開始時刻。ファイル名の埋め込み時刻と秒単位で一致するほど精度が
    高いことを実データで確認済み)、無ければst_mtime(=撮影終了時刻)を使う。取得できなければ
    (None, False)を返す。
    """
    try:
        stat = Path(video_path).stat()
    except OSError:
        return None, False
    birthtime = getattr(stat, "st_birthtime", None)
    if birthtime:
        return datetime.fromtimestamp(birthtime, tz=JST), True
    return datetime.fromtimestamp(stat.st_mtime, tz=JST), False


def _gps_file_diff_hours(df, file_dt_jst):
    """GPS開始/終了時刻(既知の不具合を補正済み)のうち、ファイル生成時刻に近い方との差(時間)。
    GPS開始/終了時刻のどちらかにファイル生成時刻が近ければ許容する(動画が長時間でも誤検知しないため)。
    """
    gps_start_jst = gps_datetime_to_jst(df.iloc[0]["gps_datetime"])
    gps_end_jst = gps_datetime_to_jst(df.iloc[-1]["gps_datetime"])
    return min(
        abs((gps_start_jst - file_dt_jst).total_seconds()),
        abs((gps_end_jst - file_dt_jst).total_seconds()),
    ) / 3600


def check_start_time_sanity(video_path, df, max_diff_hours=START_TIME_SANITY_MAX_DIFF_HOURS):
    """動画のGPS時刻(既知の不具合を補正済み)と、動画ファイル自体の生成時刻を突き合わせ、
    極端な差があれば標準エラー出力に警告する。

    GPS_DATETIME_TO_JST_CORRECTION_HOURSの補正が特定の機種/ファームウェア/個体で成立せず、
    開始時刻が大きくずれるケースを早期に検知するためのセーフガード。
    このチェックだけではGPS/ファイルのどちらが正しいかは判定できないため、処理は止めず警告に留める。
    """
    file_dt_jst, _ = _file_generation_time_jst(video_path)
    if file_dt_jst is None:
        return
    diff_hours = _gps_file_diff_hours(df, file_dt_jst)
    if diff_hours > max_diff_hours:
        gps_start_jst = gps_datetime_to_jst(df.iloc[0]["gps_datetime"])
        gps_end_jst = gps_datetime_to_jst(df.iloc[-1]["gps_datetime"])
        print(
            f"[{Path(video_path).name}] 警告: 動画のGPS時刻(開始 {gps_start_jst:%Y-%m-%d %H:%M:%S} JST 〜 "
            f"終了 {gps_end_jst:%Y-%m-%d %H:%M:%S} JST)と、ファイルの生成時刻"
            f"({file_dt_jst:%Y-%m-%d %H:%M:%S} JST)の差が{diff_hours:.1f}時間あります。"
            f"GPSDateTimeの時刻補正(+{GPS_DATETIME_TO_JST_CORRECTION_HOURS}h)がこのファイルでは"
            "成立していない可能性があるため、開始時刻を確認してください。",
            file=sys.stderr,
        )


def infer_start_time_from_filename(video_path):
    """DJI/Osmoのファイル名慣例(<PREFIX>_YYYYMMDDHHMMSS_連番_D.拡張子、ローカル/JST時刻)から
    撮影開始時刻を推定する。マッチしない/日時としてパースできない場合はNoneを返す。
    """
    m = FILENAME_TIMESTAMP_RE.search(Path(video_path).stem)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=JST)
    except ValueError:
        return None


def resolve_reliable_start_utc(video_path, df, max_diff_hours=START_TIME_SANITY_MAX_DIFF_HOURS):
    """動画のtelemetry先頭行(df.iloc[0])が指す実時刻をUTCで返す(--gpxとの実時刻突き合わせに使う)。

    通常はGPSDateTime(既知の不具合を補正済み)をそのまま使うが、check_start_time_sanity()と
    同じ基準でファイル生成時刻と乖離が大きい場合は、GPSメタデータ自体が壊れている
    (GPS未ロックで値が固着する等、CLAUDE.md記載の実例)と判断し、ファイル名(DJI/Osmoの命名規則)、
    それも無理ならファイルの生成時刻(st_birthtime優先。無ければst_mtimeは撮影終了時刻のため、
    動画長を差し引いて開始時刻を逆算する)から推定した時刻にフォールバックする。
    GPX側は本体のGPSより信頼できる前提のため、動画側のGPS時刻が壊れていてもGPXとの
    マッピングだけは救えるようにするための処置。
    """
    gps_start_utc = gps_datetime_to_utc(df.iloc[0]["gps_datetime"])
    file_dt_jst, is_start_time = _file_generation_time_jst(video_path)
    if file_dt_jst is None or _gps_file_diff_hours(df, file_dt_jst) <= max_diff_hours:
        return gps_start_utc

    fallback_start_jst = infer_start_time_from_filename(video_path)
    source = "ファイル名"
    if fallback_start_jst is None:
        if is_start_time:
            fallback_start_jst = file_dt_jst
        else:
            duration = float(df.iloc[-1]["sample_time"]) - float(df.iloc[0]["sample_time"])
            fallback_start_jst = file_dt_jst - timedelta(seconds=duration)
        source = "ファイルの生成時刻"
    print(
        f"[{Path(video_path).name}] 警告: GPSDateTimeがファイル生成時刻と大きく乖離しているため信頼できないと判断し、"
        f"時刻表示および--gpxとの突き合わせに使う開始時刻を{source}から推定した"
        f"{fallback_start_jst:%Y-%m-%d %H:%M:%S} JST(GPS由来は{gps_start_utc.astimezone(JST):%Y-%m-%d %H:%M:%S} JST)"
        "にフォールバックします。",
        file=sys.stderr,
    )
    return fallback_start_jst.astimezone(timezone.utc)


def is_360_video(path):
    return Path(path).suffix.lower() == ".osv"


def probe_video(path):
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", path],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)
    v = next(s for s in data["streams"] if s["codec_type"] == "video" and s.get("nb_frames"))
    num, den = v["r_frame_rate"].split("/")
    # 動画本来のタイムコード(尺)。ストリーム側に無い場合はコンテナ全体のdurationで代替する
    duration = float(v.get("duration") or data["format"]["duration"])
    return int(v["width"]), int(v["height"]), int(num), int(den), duration


def pct(v, base):
    if isinstance(v, str) and v.endswith("%"):
        return float(v[:-1]) / 100.0 * base
    return float(v)


def to_dms(deg, is_lat):
    hemi = ("N" if deg >= 0 else "S") if is_lat else ("E" if deg >= 0 else "W")
    deg = abs(deg)
    d = int(deg)
    m_full = (deg - d) * 60
    m = int(m_full)
    s = (m_full - m) * 60
    return f"{d}°{m:02d}'{s:05.2f}\"{hemi}"


def panel(ctx, x, y, w, h, alpha=0.35):
    ctx.set_source_rgba(0, 0, 0, alpha)
    r = 14
    ctx.new_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()
    ctx.fill()


def label_value(ctx, x, y, w, h, label, value, value_size=None, show_label=True):
    panel(ctx, x, y, w, h)
    value_size = value_size or h * 0.5

    if show_label:
        label_size = h * 0.22
        ctx.set_source_rgba(1, 1, 1, 0.75)
        ctx.select_font_face("Helvetica", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(label_size)
        ctx.move_to(x + w * 0.05, y + label_size + h * 0.08)
        ctx.show_text(label)
        value_y = y + h * 0.85
    else:
        # ラベルなしの場合はパネル内で値を縦方向に中央寄せする
        value_y = y + h * 0.5 + value_size * 0.35

    ctx.set_source_rgba(1, 1, 1, 1)
    ctx.select_font_face("Helvetica", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    ctx.set_font_size(value_size)
    ctx.move_to(x + w * 0.05, value_y)
    ctx.show_text(value)


# 進行方向の針の色。「いろは Vivid」の赤をイメージした鮮やかな赤(#E6142B)
HEADING_ARROW_COLOR = (0.906, 0.078, 0.169)


def draw_compass(ctx, x, y, w, h, heading_deg):
    cx, cy = x + w / 2, y + h / 2
    r = min(w, h) / 2 * 0.85
    panel(ctx, x, y, w, h)

    ctx.set_source_rgba(1, 1, 1, 0.5)
    ctx.set_line_width(max(1.5, r * 0.02))
    ctx.arc(cx, cy, r, 0, 2 * math.pi)
    ctx.stroke()

    ctx.select_font_face("Helvetica", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    ctx.set_font_size(r * 0.28)
    for label, ang in [("N", 0), ("E", 90), ("S", 180), ("W", 270)]:
        rad = math.radians(ang)
        tx = cx + math.sin(rad) * r * 0.78
        ty = cy - math.cos(rad) * r * 0.78
        ext = ctx.text_extents(label)
        ctx.move_to(tx - ext.width / 2, ty + ext.height / 2)
        ctx.set_source_rgba(1, 1, 1, 1 if label == "N" else 0.6)
        ctx.show_text(label)

    # 矢羽根型の三角形(先端+燕尾の切り込み)を進行方向に回転させて描く
    ctx.save()
    ctx.translate(cx, cy)
    ctx.rotate(math.radians(heading_deg))
    ctx.set_source_rgba(*HEADING_ARROW_COLOR, 1)
    ctx.move_to(0, -r * 0.85)
    ctx.line_to(r * 0.32, r * 0.5)
    ctx.line_to(0, r * 0.18)
    ctx.line_to(-r * 0.32, r * 0.5)
    ctx.close_path()
    ctx.fill_preserve()
    ctx.set_source_rgba(1, 1, 1, 0.9)
    ctx.set_line_width(max(1, r * 0.015))
    ctx.stroke()
    ctx.restore()

    ctx.set_source_rgba(1, 1, 1, 0.9)
    ctx.arc(cx, cy, r * 0.05, 0, 2 * math.pi)
    ctx.fill()

    label = f"{round(heading_deg) % 360:3d}°"
    ctx.select_font_face("Helvetica", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    ctx.set_font_size(h * 0.16)
    ext = ctx.text_extents(label)
    ctx.set_source_rgba(0, 0, 0, 0.35)
    ctx.rectangle(cx - ext.width / 2 - 8, y + h + h * 0.06, ext.width + 16, h * 0.24)
    ctx.fill()
    ctx.move_to(cx - ext.width / 2, y + h + h * 0.24)
    ctx.set_source_rgba(1, 1, 1, 1)
    ctx.show_text(label)


def render_frame(ctx, widgets, row, W, H):
    for wdg in widgets:
        if not wdg.get("enabled", True):
            continue
        x = pct(wdg["position"]["x"], W)
        y = pct(wdg["position"]["y"], H)
        w = pct(wdg["size"]["width"], W)
        h = pct(wdg["size"]["height"], H)
        t = wdg["type"]

        if t == "speed":
            label_value(ctx, x, y, w, h, None, f"{row.speed_kt_smooth:4.1f} kt", value_size=h * 0.55, show_label=False)
        elif t == "datetime":
            dt_jst = gps_datetime_to_jst(row.gps_datetime)
            label_value(ctx, x, y, w, h, "TIME (JST)", dt_jst.strftime(wdg.get("format", "%Y-%m-%d %H:%M:%S")), value_size=h * 0.45)
        elif t == "position":
            panel(ctx, x, y, w, h)
            ctx.select_font_face("Helvetica", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            ctx.set_font_size(h * 0.22)
            ctx.set_source_rgba(1, 1, 1, 0.75)
            ctx.move_to(x + w * 0.05, y + h * 0.35)
            ctx.show_text("POSITION")
            ctx.set_source_rgba(1, 1, 1, 1)
            ctx.set_font_size(h * 0.32)
            ctx.move_to(x + w * 0.05, y + h * 0.68)
            ctx.show_text(to_dms(row.lat, True))
            ctx.move_to(x + w * 0.05, y + h * 0.95)
            ctx.show_text(to_dms(row.lon, False))
        elif t == "heading":
            draw_compass(ctx, x, y, w, h, row.heading_deg_smooth)


def unpremultiply_bgra(buf, W, H):
    # cairoのARGB32はプリマルチプライ済み(BGRAバイト順、リトルエンディアン)のため、
    # ffmpegへ渡す前にストレートアルファへ変換する(そのままだと半透明の縁が暗く滲む)
    arr = np.ndarray(shape=(H, W, 4), dtype=np.uint8, buffer=buf).copy()
    a = arr[:, :, 3].astype(np.float32)
    safe_a = np.where(a == 0, 1, a)
    for c in range(3):
        arr[:, :, c] = np.clip(arr[:, :, c].astype(np.float32) * 255.0 / safe_a, 0, 255).astype(np.uint8)
    return arr


def start_timestamp_str(df):
    """テレメトリの先頭行(=動画開始時点)のGPS時刻(JST)をファイル名向けの文字列にする"""
    dt_jst = gps_datetime_to_jst(df.iloc[0]["gps_datetime"])
    return dt_jst.strftime("%Y%m%dT%H%M%S")


def video_anchor_epoch(video_path, df):
    """動画のt=0が指す実時刻(UTC epoch秒)を返す。間引く前のdfの先頭行(実測GPS)の開始時刻から
    sample_time(動画開始からの経過秒)を差し引いて求める(GPS取得が動画開始より遅れて始まった場合を考慮)。
    """
    return resolve_reliable_start_utc(video_path, df).timestamp() - df.iloc[0]["sample_time"]


def assign_frame_datetimes(frames, anchor_epoch):
    """1秒刻みにリサンプルした各フレームのgps_datetimeを、動画t=0の実時刻+フレーム秒数で振り直す。

    リサンプル時の欠測埋め(ffill)のままだと、GPSの欠測区間や記録間隔が数秒おきのGPXでは
    同じ時刻が数秒続いてしまい、時刻表示が毎秒更新されない。時刻は位置と違い
    フレーム番号から正確に決まるため、実測値ではなく計算値を使う。
    """
    frames = frames.copy()
    frames["gps_datetime"] = [
        utc_to_gps_datetime(datetime.fromtimestamp(round(anchor_epoch + sec), tz=timezone.utc))
        for sec in frames["_sec"]
    ]
    return frames


def apply_gpx_priority(video_path, df, duration_seconds, gpx_points, smoothing_seconds, heading_smoothing_seconds):
    """動画本来のタイムコードに同期した1秒刻みのテレメトリを作りつつ、GPX側にデータがある秒は
    優先度1でGPX(gpx_points)の値に差し替える。GPXは動画本体のDJIメタデータより高精度かつ
    動画の前後を含む航跡である一方、GPXの記録範囲外でマッピングできない秒は、従来通り
    動画本来のテレメトリ(df)にフォールバックする。

    突き合わせは実時刻(UTC epoch秒)で行う。動画のt=0が指す実時刻は、まだ間引く前のdfの
    先頭行(実測GPS)の開始時刻(UTC変換後)からsample_time(動画開始からの経過秒)を
    差し引いて求める(GPS取得が動画開始より遅れて始まった場合を考慮)。開始時刻は
    resolve_reliable_start_utc()で求めるため、GPSDateTime自体が壊れている場合は
    ファイル名/ファイル生成時刻からの推定値に自動フォールバックする。
    """
    video_frames = resample_to_video_seconds(df, duration_seconds)
    anchor_epoch = video_anchor_epoch(video_path, df)
    video_frames["_utc_sec"] = (anchor_epoch + video_frames["_sec"]).round().astype(int)

    gpx_df = load_telemetry_from_gpx(
        gpx_points, smoothing_seconds=smoothing_seconds, heading_smoothing_seconds=heading_smoothing_seconds,
    )
    gpx_df["_utc_sec"] = gpx_df["gps_datetime"].apply(lambda s: int(gps_datetime_to_utc(s).timestamp()))
    gpx_per_sec = gpx_df.drop_duplicates("_utc_sec", keep="first").set_index("_utc_sec")
    gpx_lo, gpx_hi = gpx_per_sec.index.min(), gpx_per_sec.index.max()

    mapped_cols = ["lat", "lon", "speed_kt_smooth", "heading_deg_smooth"]
    # 疎なGPXでも位置が記録間隔ごとに止まらないよう、位置は補間・速度/進行方向は区間の値で埋める
    gpx_at_frames = fill_at_seconds(
        gpx_per_sec[mapped_cols], pd.Index(video_frames["_utc_sec"].to_numpy()),
    ).reset_index(drop=True)

    mappable = video_frames["_utc_sec"].between(gpx_lo, gpx_hi).to_numpy()
    merged = video_frames.drop(columns="_utc_sec")
    for col in mapped_cols:
        merged.loc[mappable, col] = gpx_at_frames.loc[mappable, col].to_numpy()

    print(
        f"[{video_path.name}] GPX優先度1: {int(mappable.sum())}/{len(merged)}秒をGPXで置換"
        f"(範囲外の{int((~mappable).sum())}秒は動画側のテレメトリにフォールバック)",
        file=sys.stderr,
    )
    return assign_frame_datetimes(merged, anchor_epoch)


def estimate_start_utc_without_gps(video_path, duration_seconds):
    """動画本体にGPSが無い場合の撮影開始時刻(UTC)を、ファイル名(DJI/Osmoの命名規則、JST)、
    それも無理ならファイルの生成時刻から推定する(resolve_reliable_start_utc()のフォールバックと同じ優先順)。
    """
    start_jst = infer_start_time_from_filename(video_path)
    if start_jst is None:
        file_dt_jst, is_start_time = _file_generation_time_jst(video_path)
        if file_dt_jst is None:
            raise ValueError("動画にGPSが無く、ファイル名/生成時刻からも開始時刻を推定できません")
        start_jst = file_dt_jst if is_start_time else file_dt_jst - timedelta(seconds=duration_seconds)
    return start_jst.astimezone(timezone.utc)


def telemetry_from_gpx_only(video_path, gpx_points, smoothing_seconds=2.0, heading_smoothing_seconds=5.0):
    """動画本体にGPSが無い(GPSリモコン未接続のOsmo Action等)場合に、GPXだけからテレメトリを作る。

    撮影開始時刻はestimate_start_utc_without_gps()で推定し、動画の0秒〜尺の各秒に対応する
    実時刻のGPX値を割り当てる。GPXの記録範囲と動画が全く重ならない場合は描画できないため例外を投げる。
    一部だけ重なる場合、範囲外の秒はGPXの端の値で埋める(動画側に代替のGPSが無いため)。
    """
    _, _, _, _, duration = probe_video(str(video_path))
    start_utc = estimate_start_utc_without_gps(video_path, duration)
    start_epoch = int(start_utc.timestamp())
    video_utc_secs = pd.Index([start_epoch + s for s in range(math.ceil(duration))])

    gpx_df = load_telemetry_from_gpx(
        gpx_points, smoothing_seconds=smoothing_seconds, heading_smoothing_seconds=heading_smoothing_seconds,
    )
    gpx_df["_utc_sec"] = gpx_df["gps_datetime"].apply(lambda s: int(gps_datetime_to_utc(s).timestamp()))
    gpx_per_sec = gpx_df.drop_duplicates("_utc_sec", keep="first").set_index("_utc_sec")
    gpx_lo, gpx_hi = gpx_per_sec.index.min(), gpx_per_sec.index.max()

    in_range = ((video_utc_secs >= gpx_lo) & (video_utc_secs <= gpx_hi))
    if not in_range.any():
        raise ValueError(
            f"動画にGPSが無く、撮影時刻({start_utc.astimezone(JST):%Y-%m-%d %H:%M:%S} JST〜{duration:.0f}秒)が"
            f"GPXの記録範囲({datetime.fromtimestamp(gpx_lo, tz=JST):%H:%M:%S}〜"
            f"{datetime.fromtimestamp(gpx_hi, tz=JST):%H:%M:%S} JST)外のためスキップします"
        )

    cols = ["lat", "lon", "speed_kt_smooth", "heading_deg_smooth"]
    df = fill_at_seconds(gpx_per_sec[cols], video_utc_secs).reset_index(drop=True)
    df.insert(0, "sample_time", [float(s) for s in range(len(df))])
    df["gps_datetime"] = [
        utc_to_gps_datetime(datetime.fromtimestamp(t, tz=timezone.utc)) for t in video_utc_secs
    ]
    print(
        f"[{Path(video_path).name}] 動画にGPSが無いため、GPXのみでテレメトリを作成"
        f"(開始時刻 {start_utc.astimezone(JST):%Y-%m-%d %H:%M:%S} JST、"
        f"GPX範囲内 {int(in_range.sum())}/{len(df)}秒、範囲外の秒はGPXの端の値で埋めます)",
        file=sys.stderr,
    )
    return df


def load_video_telemetry(video_path, gpx_points, smoothing_seconds, heading_smoothing_seconds):
    """動画本体のテレメトリを読み、GPSが無ければ--gpxから作る。どちらも無ければ例外を投げる。"""
    df = load_telemetry(
        str(video_path), smoothing_seconds=smoothing_seconds, heading_smoothing_seconds=heading_smoothing_seconds,
    )
    if not df.empty:
        return df
    if not gpx_points:
        raise ValueError("動画にGPSデータがありません(--gpxを指定すればGPXから作成できます)")
    return telemetry_from_gpx_only(video_path, gpx_points, smoothing_seconds, heading_smoothing_seconds)


def render_video(video_path, config, output_path, df, gpx_points=None, smoothing_seconds=2.0, heading_smoothing_seconds=5.0):
    W, H, fps_num, fps_den, duration = probe_video(str(video_path))
    out_res = (config.get("video", {}) or {}).get("output", {}).get("resolution")
    if out_res:
        W, H = out_res["width"], out_res["height"]
    elif is_360_video(video_path):
        W, H = RESOLUTION_360

    # GPSの値は概ね1秒に1回しか更新されないため、動画本来のフレームレートで
    # 描画する必要はない。1秒ごとに間引いた上で、元動画のタイムコード(t=0起点)に
    # 同期するようリサンプルしてから固定1fpsで出力する
    if gpx_points:
        df = apply_gpx_priority(video_path, df, duration, gpx_points, smoothing_seconds, heading_smoothing_seconds)
    else:
        df = assign_frame_datetimes(resample_to_video_seconds(df, duration), video_anchor_epoch(video_path, df))

    print(f"[{video_path.name}] resolution={W}x{H} fps=1 duration={duration:.2f}s (source={fps_num}/{fps_den})", file=sys.stderr)
    widgets = config["widgets"]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{W}x{H}",
        "-r", "1",
        "-i", "-",
        "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
        "-vendor", "apl0", "-alpha_bits", "16",
        str(output_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)

    for i, row in enumerate(df.itertuples()):
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, W, H)
        ctx = cairo.Context(surface)
        render_frame(ctx, widgets, row, W, H)
        surface.flush()
        frame = unpremultiply_bgra(surface.get_data(), W, H)
        proc.stdin.write(frame.tobytes())
        if i % 20 == 0:
            print(f"[{video_path.name}] frame {i}/{len(df)}", file=sys.stderr)

    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}) for {video_path}")
    print("done:", output_path)


def main():
    ap = argparse.ArgumentParser(description="GPSテレメトリからダッシュボードオーバレイ動画(透明背景)を生成する")
    ap.add_argument("config", help="オーバレイ設定YAML")
    ap.add_argument("--video", help="元のDJI動画ファイル(単一ファイル処理。--outputと併用)")
    ap.add_argument("--output", help="出力先.mov(単一ファイル処理。--videoと併用)")
    ap.add_argument("--input-dir", help="入力ディレクトリ(一括処理。中の動画ファイルをすべて処理する)")
    ap.add_argument("--output-dir", help="出力先ディレクトリ(一括処理。--input-dirと併用)")
    ap.add_argument("--smoothing-seconds", type=float, default=2.0, help="速度の移動平均の窓幅(秒)")
    ap.add_argument("--heading-smoothing-seconds", type=float, default=5.0, help="進行方向の移動平均の窓幅(秒)")
    ap.add_argument(
        "--gpx",
        help="位置・進行方向・速度・日時を優先度1で採用するGPXファイル(時刻付きtrkpt必須)。"
             "動画本体のDJIメタデータより高精度で、動画の前後を含む航跡を想定。"
             "GPXの記録範囲外でマッピングできない秒は、従来通り動画本体のテレメトリにフォールバックする",
    )
    args = ap.parse_args()

    batch = bool(args.input_dir or args.output_dir)
    single = bool(args.video or args.output)
    if batch and single:
        ap.error("--video/--outputと--input-dir/--output-dirは同時に指定できません")
    if batch and not (args.input_dir and args.output_dir):
        ap.error("--input-dirと--output-dirは両方指定してください")
    if single and not (args.video and args.output):
        ap.error("--videoと--outputは両方指定してください")
    if not batch and not single:
        ap.error("--video/--outputか、--input-dir/--output-dirのいずれかを指定してください")

    config = yaml.safe_load(open(args.config))
    gpx_points = load_gpx_track(args.gpx) if args.gpx else None

    if single:
        video_path = Path(args.video)
        df = load_video_telemetry(video_path, gpx_points, args.smoothing_seconds, args.heading_smoothing_seconds)
        check_start_time_sanity(video_path, df)
        render_video(
            video_path, config, Path(args.output), df,
            gpx_points, args.smoothing_seconds, args.heading_smoothing_seconds,
        )
        return

    input_dir = Path(args.input_dir)
    output_dir = Path(args.output_dir)
    videos = sorted(p for p in input_dir.iterdir() if p.suffix.lower() in VIDEO_EXTENSIONS)
    if not videos:
        ap.error(f"{input_dir} に動画ファイル({', '.join(sorted(VIDEO_EXTENSIONS))})が見つかりません")

    failed = []
    for video_path in videos:
        try:
            df = load_video_telemetry(video_path, gpx_points, args.smoothing_seconds, args.heading_smoothing_seconds)
            check_start_time_sanity(video_path, df)
            output_path = output_dir / f"{video_path.stem}_overlay_{start_timestamp_str(df)}.mov"
            render_video(
                video_path, config, output_path, df,
                gpx_points, args.smoothing_seconds, args.heading_smoothing_seconds,
            )
        except Exception as e:
            print(f"[{video_path.name}] failed: {e}", file=sys.stderr)
            failed.append(video_path.name)

    print(f"done: {len(videos) - len(failed)}/{len(videos)} succeeded", file=sys.stderr)
    if failed:
        print("failed:", ", ".join(failed), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
