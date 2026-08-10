"""
Osmo 360専用: 動画開始地点で360度パノラマ静止画を書き出し、
周辺の山・ランドマークの名前をラベルとして重ね描きする(動画へのオーバレイではなく別ファイル出力)。

なぜOsmo 360のみ対応か: Osmo Actionは通常の画角のカメラで周囲全体を写せないため
「周りに何が見えるか」を示す用途にはOsmo 360の360度映像が要る(要件確認済み)。

【既知の制約】カメラの絶対方位(コンパス/ジャイロヨー)はメタデータに存在しない
(dvtm_oq101.protoには加速度センサーのみで方位角情報が無いことをexiftoolの全タグ
ダンプで確認済み)。そのため「カメラの正面がどちらを向いているか」は、
GPSの進行方向(移動している区間の方位)を代替指標として推定するか、
--heading-degで手動指定する。停泊中で船が動いていない場合はGPS進行方向が
信頼できないため、その場合は手動指定を強く推奨する。
"""
import argparse
import math
import subprocess
import sys
from pathlib import Path

import cairo
from PIL import Image, ImageDraw, ImageFont

from generate_start_map import build_map_canvas, latlon_to_world_pixel, draw_marker
from landmarks import find_visible_landmarks
from telemetry import extract_frames, compute_speed_heading

EQUIRECT_W, EQUIRECT_H = 3840, 1920
FISHEYE_FOV = 190  # Osmo 360のレンズ画角は公称値が無いため、実サンプルで見た目が自然だった値を採用

MAP_W, MAP_H = 1600, 1200
JP_FONT_PATH = "/System/Library/Fonts/ヒラギノ角ゴシック W4.ttc"


def probe_stream_count(video_path):
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-select_streams", "v", "-show_entries", "stream=index", "-of", "csv=p=0", video_path],
        capture_output=True, text=True, check=True,
    ).stdout
    return len([l for l in out.splitlines() if l.strip()])


def extract_equirect_frame(video_path, out_png):
    n_video_streams = probe_stream_count(video_path)
    if n_video_streams < 2:
        sys.exit(f"デュアル魚眼ストリームが見つかりません(video streams={n_video_streams})。Osmo 360のOSVファイルを指定してください")

    cmd = [
        "ffmpeg", "-y", "-v", "warning", "-i", video_path,
        "-filter_complex",
        f"[0:v:0][0:v:1]hstack=inputs=2,"
        f"v360=dfisheye:equirect:ih_fov={FISHEYE_FOV}:iv_fov={FISHEYE_FOV}:w={EQUIRECT_W}:h={EQUIRECT_H}",
        "-frames:v", "1", "-update", "1", out_png,
    ]
    subprocess.run(cmd, check=True)


def estimate_front_heading(video_path, speed_threshold_kt=0.5):
    """GPS進行方向からカメラ正面の代替方位を推定する。移動区間が無ければNoneを返す"""
    df = compute_speed_heading(extract_frames(video_path))
    moving = df[df["speed_kt_smooth"] > speed_threshold_kt]
    if moving.empty:
        return None
    rad = moving["heading_deg_smooth"].apply(math.radians)
    cos_mean, sin_mean = rad.apply(math.cos).mean(), rad.apply(math.sin).mean()
    return (math.degrees(math.atan2(sin_mean, cos_mean)) + 360) % 360


def bearing_to_pixel_x(bearing_deg, front_heading_deg, width):
    rel = ((bearing_deg - front_heading_deg + 180) % 360) - 180  # -180..180
    return width / 2 + rel / 360 * width


def elevation_to_pixel_y(elevation_angle_deg, height):
    return height / 2 - (elevation_angle_deg / 90.0) * (height / 2)


def draw_labels_on_context(ctx, candidates, front_heading_deg, width, height):
    """写真の上・透明背景のどちらにも使えるよう、cairo.Contextに対してラベル一式を描く"""
    placed_rows = []  # 各行に配置済みのx範囲リスト。ラベル同士の重なりを避けるために使う
    row_height = 34
    label_w_guess = 260

    for c in candidates:
        x = bearing_to_pixel_x(c["bearing_deg"], front_heading_deg, width)
        y = elevation_to_pixel_y(c["elevation_angle_deg"], height)

        row = 0
        while True:
            if row >= len(placed_rows):
                placed_rows.append([])
            if all(abs(x - px) > label_w_guess for px in placed_rows[row]):
                placed_rows[row].append(x)
                break
            row += 1
            if row > 6:
                break
        label_y = y - 14 - row * row_height

        ctx.set_source_rgba(1, 1, 0.3, 0.9)
        ctx.set_line_width(2)
        ctx.move_to(x, y)
        ctx.line_to(x, label_y + 10)
        ctx.stroke()
        ctx.arc(x, y, 4, 0, 2 * math.pi)
        ctx.fill()

        label = f"{c['name']} ({c['distance_km']:.1f}km)"
        ctx.select_font_face("Hiragino Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(22)
        ext = ctx.text_extents(label)

        ctx.set_source_rgba(0, 0, 0, 0.55)
        ctx.rectangle(x - ext.width / 2 - 6, label_y - ext.height - 4, ext.width + 12, ext.height + 10)
        ctx.fill()

        ctx.set_source_rgba(1, 1, 1, 1)
        ctx.move_to(x - ext.width / 2, label_y)
        ctx.show_text(label)


def save_composited(photo_png_path, candidates, front_heading_deg, width, height, out_path):
    """背景写真の上にラベルを重ねた合成画像を書き出す"""
    surface = cairo.ImageSurface.create_from_png(photo_png_path)
    draw_labels_on_context(cairo.Context(surface), candidates, front_heading_deg, width, height)
    surface.write_to_png(out_path)


def save_labels_only(candidates, front_heading_deg, width, height, out_path):
    """写真を含まない、ラベルのみの透明背景画像を書き出す(動画編集ソフト等で別レイヤーとして重ねる用途)"""
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    draw_labels_on_context(cairo.Context(surface), candidates, front_heading_deg, width, height)
    surface.write_to_png(out_path)


def _auto_zoom_for_extent(lat, max_distance_km, half_extent_px, min_zoom=3, max_zoom=16):
    """候補地までの最大距離が収まるズームレベルを逆算する(padding 15%)"""
    if max_distance_km <= 0:
        return 12
    required_half_extent_m = max_distance_km * 1000 * 1.15
    meters_per_pixel_at_z0 = 156543.03392 * math.cos(math.radians(lat))
    z = math.log2(meters_per_pixel_at_z0 * half_extent_px / required_half_extent_m)
    return max(min_zoom, min(max_zoom, int(math.floor(z))))


def save_landmark_map(lat, lon, candidates, out_path, user_agent, zoom=None):
    """パノラマとは別に、方位に頼らない通常の2D地図(北が上)上にランドマークをプロットする。
    カメラの絶対方位が不明という制約(CLAUDE.md参照)を受けないので、実際の地理的位置関係を
    確認する用途として、パノラマのラベルと相互補完的に使う想定"""
    if zoom is None:
        max_dist = max((c["distance_km"] for c in candidates), default=0)
        zoom = _auto_zoom_for_extent(lat, max_dist, min(MAP_W, MAP_H) / 2)

    canvas, left, top = build_map_canvas(lat, lon, zoom, MAP_W, MAP_H, user_agent)
    draw = ImageDraw.Draw(canvas)  # このマップはそれ単体で完結した1枚画像として保存するのでRGBのまま(半透明合成は不要)
    font = ImageFont.truetype(JP_FONT_PATH, 20, index=0)

    draw_marker(draw, MAP_W / 2, MAP_H / 2, color=(30, 90, 220))  # 観測地点(自船)は青で区別

    for c in candidates:
        wx, wy = latlon_to_world_pixel(c["lat"], c["lon"], zoom)
        px, py = wx - left, wy - top
        if not (0 <= px <= MAP_W and 0 <= py <= MAP_H):
            continue  # ズーム計算の丸めで極端な外縁になったものは描画対象外

        draw.ellipse([px - 6, py - 6, px + 6, py + 6], fill=(230, 60, 40), outline=(255, 255, 255), width=2)

        label = f"{c['name']} ({c['distance_km']:.1f}km)"
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx, ty = px + 10, py - th - 4
        draw.rectangle([tx - 4, ty - 3, tx + tw + 4, ty + th + 5], fill=(20, 20, 20))
        draw.text((tx, ty), label, font=font, fill=(255, 255, 255))

    canvas.save(out_path)


def main():
    ap = argparse.ArgumentParser(description="Osmo 360動画の開始地点で周辺ランドマーク付きパノラマ画像を生成する(Osmo 360専用)")
    ap.add_argument("video", help="Osmo 360のOSVファイル")
    ap.add_argument("output", help="出力PNGパス(写真+ラベル合成版)。"
                                    "同じ場所に '_photo'(写真のみ)・'_labels'(ラベルのみ透明背景)も同時出力する")
    ap.add_argument("--heading-deg", type=float, default=None,
                     help="カメラ正面の絶対方位(度、北=0)。省略時はGPS進行方向から推定を試みる")
    ap.add_argument("--user-agent", default="dashboard-overlay-project/0.1 (contact: yass@takibi.net)",
                     help="2D地図生成時のタイルサーバ向けUser-Agent")
    args = ap.parse_args()

    out_path = Path(args.output)
    photo_path = out_path.with_name(f"{out_path.stem}_photo{out_path.suffix}")
    labels_path = out_path.with_name(f"{out_path.stem}_labels{out_path.suffix}")
    map_path = out_path.with_name(f"{out_path.stem}_map{out_path.suffix}")

    df = extract_frames(args.video)
    lat, lon, alt = float(df.iloc[0]["lat"]), float(df.iloc[0]["lon"]), float(df.iloc[0]["alt"])

    front_heading = args.heading_deg
    if front_heading is None:
        front_heading = estimate_front_heading(args.video)
        if front_heading is None:
            print("警告: 停泊中などでGPS進行方向が推定できないため、north(0度)を暫定的な正面方向として使用します。"
                  "--heading-degでの手動指定を推奨します。", file=sys.stderr)
            front_heading = 0.0
        else:
            print(f"GPS進行方向からカメラ正面を推定: {front_heading:.1f}度"
                  "(カメラの取り付け角度によっては実際の正面とずれる可能性があります)", file=sys.stderr)

    print(f"lat={lat} lon={lon} alt={alt}m", file=sys.stderr)
    extract_equirect_frame(args.video, str(photo_path))

    candidates = find_visible_landmarks(lat, lon, alt)
    print(f"{len(candidates)}件のランドマーク候補", file=sys.stderr)

    save_composited(str(photo_path), candidates, front_heading, EQUIRECT_W, EQUIRECT_H, str(out_path))
    save_labels_only(candidates, front_heading, EQUIRECT_W, EQUIRECT_H, str(labels_path))
    save_landmark_map(lat, lon, candidates, str(map_path), args.user_agent)

    print("done:", out_path, "(合成版)")
    print("done:", photo_path, "(写真のみ)")
    print("done:", labels_path, "(ラベルのみ・透明背景)")
    print("done:", map_path, "(通常の2D地図上にプロット。カメラ方位に依存しないので正確)")


if __name__ == "__main__":
    main()
