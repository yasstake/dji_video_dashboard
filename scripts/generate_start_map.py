"""
動画の開始地点を示すHD静止画マップを1枚生成する（動画へのオーバレイではなく別ファイル出力）。

OpenStreetMapのベースタイル + OpenSeaMapの海図・ブイ・水深オーバレイタイルを合成し、
中心に開始地点のマーカーを描く。ヨットの航海記録用途のため地図ソースはOpenSeaMapを採用
（詳細は dashboard_requirements.md / CLAUDE.md 参照）。

タイルサーバ利用規約(https://operations.osmfoundation.org/policies/tiles/)に配慮し、
連絡先入りのUser-Agentを付与し、動画1本につき1回のみのリクエストに留めている。
"""
import argparse
import io
import math
import sys
from pathlib import Path

import requests
import yaml
from PIL import Image, ImageDraw

from render_overlay import VIDEO_EXTENSIONS, check_start_time_sanity, resolve_reliable_start_utc, start_timestamp_str
from telemetry import extract_frames, interpolate_gpx_latlon, load_gpx_track

TILE_SIZE = 256
OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
SEAMARK_URL = "https://tiles.openseamap.org/seamark/{z}/{x}/{y}.png"

RESOLUTIONS = {
    "hd": (1280, 720),
    "full_hd": (1920, 1080),
}


def latlon_to_world_pixel(lat, lon, zoom):
    """指定ズームでの世界地図全体をピクセル化したときの座標(x, y)"""
    lat_rad = math.radians(lat)
    n = 2.0 ** zoom
    x = (lon + 180.0) / 360.0 * n * TILE_SIZE
    y = (1.0 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2.0 * n * TILE_SIZE
    return x, y


def fetch_tile(url_template, x, y, zoom, session, user_agent):
    url = url_template.format(z=zoom, x=x, y=y)
    resp = session.get(url, headers={"User-Agent": user_agent}, timeout=10)
    if resp.status_code != 200:
        return None
    return Image.open(io.BytesIO(resp.content)).convert("RGBA")


def draw_marker(draw, cx, cy, color=(220, 40, 40)):
    r, stem = 16, 26
    head_cy = cy - stem
    draw.polygon([(cx - r * 0.9, head_cy + r * 0.3), (cx + r * 0.9, head_cy + r * 0.3), (cx, cy)], fill=color)
    draw.ellipse([cx - r, head_cy - r, cx + r, head_cy + r], fill=color, outline=(255, 255, 255), width=3)
    draw.ellipse([cx - 4, head_cy - 4, cx + 4, head_cy + 4], fill=(255, 255, 255))


def build_map_canvas(lat, lon, zoom, width, height, user_agent):
    """OSMベース+OpenSeaMapオーバレイのタイルを合成した地図画像を返す(マーカーなし)。
    generate_landmark_panorama.py の2D地図出力からも再利用する"""
    session = requests.Session()

    cx_px, cy_px = latlon_to_world_pixel(lat, lon, zoom)
    left, top = cx_px - width / 2, cy_px - height / 2

    tile_x0, tile_y0 = int(left // TILE_SIZE), int(top // TILE_SIZE)
    tile_x1, tile_y1 = int((left + width) // TILE_SIZE), int((top + height) // TILE_SIZE)

    canvas = Image.new(
        "RGBA",
        ((tile_x1 - tile_x0 + 1) * TILE_SIZE, (tile_y1 - tile_y0 + 1) * TILE_SIZE),
        (235, 235, 235, 255),
    )

    n_tiles = 2 ** zoom
    for ty in range(tile_y0, tile_y1 + 1):
        for tx in range(tile_x0, tile_x1 + 1):
            wx = tx % n_tiles  # 経度方向は世界地図が周回するのでラップさせる
            px, py = (tx - tile_x0) * TILE_SIZE, (ty - tile_y0) * TILE_SIZE

            base = fetch_tile(OSM_URL, wx, ty, zoom, session, user_agent)
            if base:
                canvas.paste(base, (px, py))

            seamark = fetch_tile(SEAMARK_URL, wx, ty, zoom, session, user_agent)
            if seamark:
                canvas.alpha_composite(seamark, (px, py))

    offset_x, offset_y = int(left - tile_x0 * TILE_SIZE), int(top - tile_y0 * TILE_SIZE)
    cropped = canvas.crop((offset_x, offset_y, offset_x + width, offset_y + height)).convert("RGB")
    # この関数が返すのはcx_px/cy_pxを中心とした画像なので、他の緯度経度をこの画像上の
    # ピクセルに変換したい場合は left/top を基準に (world_pixel - left, world_pixel - top) で求められる
    return cropped, left, top


def build_map(lat, lon, zoom, width, height, user_agent):
    cropped, _, _ = build_map_canvas(lat, lon, zoom, width, height, user_agent)
    draw_marker(ImageDraw.Draw(cropped), width // 2, height // 2)
    return cropped


def resolve_latlon(video_path, gpx_points, label):
    """動画パスから開始地点の緯度経度を求める。gpx_pointsがあればその動画の開始時刻(UTC)で
    GPXを線形補間した値を優先し、GPXの記録範囲外なら動画本体のGPSにフォールバックする"""
    df = extract_frames(str(video_path))
    check_start_time_sanity(video_path, df)
    lat, lon = float(df.iloc[0]["lat"]), float(df.iloc[0]["lon"])
    if gpx_points:
        start_utc = resolve_reliable_start_utc(video_path, df)
        gpx_latlon = interpolate_gpx_latlon(gpx_points, start_utc)
        if gpx_latlon:
            lat, lon = gpx_latlon
            print(f"[{label}] 開始地点をGPXの値で上書き: lat={lat} lon={lon}", file=sys.stderr)
        else:
            print(f"[{label}] 警告: 動画開始時刻がGPXの記録範囲外のため、動画側のGPSを使用します", file=sys.stderr)
    return lat, lon, df


def main():
    ap = argparse.ArgumentParser(description="動画開始地点のOpenSeaMap静止画を生成する")
    ap.add_argument("output", nargs="?", help="出力PNGパス(単一ファイル処理。--input-dir使用時は省略)")
    ap.add_argument("--video", help="開始地点のGPSをexiftoolで取得する元動画(単一ファイル処理)")
    ap.add_argument("--lat", type=float, help="緯度を直接指定する場合(--videoの代わり、単一ファイル処理のみ)")
    ap.add_argument("--lon", type=float, help="経度を直接指定する場合(--videoの代わり、単一ファイル処理のみ)")
    ap.add_argument("--input-dir", help="入力ディレクトリ(一括処理。中の動画ファイルすべてについて開始地点マップを生成する)")
    ap.add_argument("--output-dir", help="出力先ディレクトリ(一括処理。--input-dirと併用)")
    ap.add_argument("--config", default="config.example.yaml", help="outputs.start_position_map設定を読むYAML")
    ap.add_argument("--zoom", type=int, default=13, help="タイルズームレベル")
    ap.add_argument("--user-agent", default="dashboard-overlay-project/0.1 (contact: yass@takibi.net)")
    ap.add_argument("--gpx", help="開始地点の緯度経度をより高精度・広範囲なGPXの値で上書きする場合に指定する"
                                   "(--videoまたは--input-dirと併用。動画開始時刻がGPXの記録範囲外なら動画側のGPSにフォールバック)")
    args = ap.parse_args()

    batch = bool(args.input_dir or args.output_dir)
    single = bool(args.video or args.output or args.lat is not None or args.lon is not None)
    if batch and single:
        ap.error("--input-dir/--output-dirと、--video/--lat/--lon/出力PNGパスは同時に指定できません")
    if batch and not (args.input_dir and args.output_dir):
        ap.error("--input-dirと--output-dirは両方指定してください")
    if not batch and not single:
        ap.error("--video か --lat/--lon のどちらか(単一ファイル処理)、または --input-dir/--output-dir(一括処理)を指定してください")
    if not batch and not args.output:
        ap.error("出力PNGパスを指定してください")
    if args.gpx and not batch and not args.video:
        ap.error("--gpxは--video(または--input-dirによる一括処理)と併用してください(開始時刻の基準が必要なため)")

    config = yaml.safe_load(open(args.config)) or {}
    map_cfg = (config.get("outputs", {}) or {}).get("start_position_map", {})
    if map_cfg.get("source", "openseamap") != "openseamap":
        sys.exit(f"未対応の地図ソース: {map_cfg.get('source')}(openseamapのみ実装済み)")
    width, height = RESOLUTIONS[map_cfg.get("resolution", "hd")]

    gpx_points = load_gpx_track(args.gpx) if args.gpx else None

    if not batch:
        if args.lat is not None and args.lon is not None:
            lat, lon = args.lat, args.lon
        else:
            lat, lon, _ = resolve_latlon(args.video, gpx_points, Path(args.video).name)
        print(f"lat={lat} lon={lon} zoom={args.zoom} size={width}x{height}", file=sys.stderr)
        img = build_map(lat, lon, args.zoom, width, height, args.user_agent)
        img.save(args.output)
        print("done:", args.output)
        return

    input_dir = Path(args.input_dir)
    output_dir = Path(args.output_dir)
    videos = sorted(p for p in input_dir.iterdir() if p.suffix.lower() in VIDEO_EXTENSIONS)
    if not videos:
        ap.error(f"{input_dir} に動画ファイル({', '.join(sorted(VIDEO_EXTENSIONS))})が見つかりません")

    output_dir.mkdir(parents=True, exist_ok=True)
    failed = []
    for video_path in videos:
        try:
            lat, lon, df = resolve_latlon(video_path, gpx_points, video_path.name)
            output_path = output_dir / f"{video_path.stem}_start_map_{start_timestamp_str(df)}.png"
            print(f"[{video_path.name}] lat={lat} lon={lon} zoom={args.zoom} size={width}x{height}", file=sys.stderr)
            img = build_map(lat, lon, args.zoom, width, height, args.user_agent)
            img.save(output_path)
            print("done:", output_path)
        except Exception as e:
            print(f"[{video_path.name}] failed: {e}", file=sys.stderr)
            failed.append(video_path.name)

    print(f"done: {len(videos) - len(failed)}/{len(videos)} succeeded", file=sys.stderr)
    if failed:
        print("failed:", ", ".join(failed), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
