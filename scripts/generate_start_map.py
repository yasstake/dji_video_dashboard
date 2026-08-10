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

import requests
import yaml
from PIL import Image, ImageDraw

from telemetry import extract_frames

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


def main():
    ap = argparse.ArgumentParser(description="動画開始地点のOpenSeaMap静止画を生成する")
    ap.add_argument("--video", help="開始地点のGPSをexiftoolで取得する元動画")
    ap.add_argument("--lat", type=float, help="緯度を直接指定する場合(--videoの代わり)")
    ap.add_argument("--lon", type=float, help="経度を直接指定する場合(--videoの代わり)")
    ap.add_argument("--config", default="config.example.yaml", help="outputs.start_position_map設定を読むYAML")
    ap.add_argument("--zoom", type=int, default=13, help="タイルズームレベル")
    ap.add_argument("--user-agent", default="dashboard-overlay-project/0.1 (contact: yass@takibi.net)")
    ap.add_argument("output", help="出力PNGパス")
    args = ap.parse_args()

    if args.lat is not None and args.lon is not None:
        lat, lon = args.lat, args.lon
    elif args.video:
        df = extract_frames(args.video)
        lat, lon = float(df.iloc[0]["lat"]), float(df.iloc[0]["lon"])
    else:
        sys.exit("--video か --lat/--lon のどちらかを指定してください")

    config = yaml.safe_load(open(args.config)) or {}
    map_cfg = (config.get("outputs", {}) or {}).get("start_position_map", {})
    if map_cfg.get("source", "openseamap") != "openseamap":
        sys.exit(f"未対応の地図ソース: {map_cfg.get('source')}(openseamapのみ実装済み)")
    width, height = RESOLUTIONS[map_cfg.get("resolution", "hd")]

    print(f"lat={lat} lon={lon} zoom={args.zoom} size={width}x{height}", file=sys.stderr)
    img = build_map(lat, lon, args.zoom, width, height, args.user_agent)
    img.save(args.output)
    print("done:", args.output)


if __name__ == "__main__":
    main()
