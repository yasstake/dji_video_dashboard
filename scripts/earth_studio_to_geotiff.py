"""Google Earth Studio の真俯瞰画像を WGS 84 GeoTIFF に変換する。

Earth Studio の 3D Tracking Data (JSON) に含まれるカメラ位置・高度と FOV、
画像サイズから地理範囲を自動計算する。北が上の真俯瞰画像専用であり、傾斜画像の
オルソ補正は行わない。
"""

import argparse
import json
import math
import re
import sys
from pathlib import Path

from PIL import Image, TiffImagePlugin


MODEL_PIXEL_SCALE_TAG = 33550
MODEL_TIEPOINT_TAG = 33922
MODEL_TRANSFORMATION_TAG = 34264
GEO_KEY_DIRECTORY_TAG = 34735
GEO_ASCII_PARAMS_TAG = 34737

DEFAULT_VERTICAL_FOV_DEG = 20.0
WGS84_A = 6378137.0
WGS84_E2 = 6.69437999014e-3


def validate_bounds(bounds):
    west, south, east, north = bounds
    if not all(math.isfinite(value) for value in bounds):
        raise ValueError("bounds は有限の数値で指定してください")
    if not (-180 <= west < east <= 180):
        raise ValueError("経度は -180〜180 の範囲で WEST < EAST としてください")
    if not (-90 <= south < north <= 90):
        raise ValueError("緯度は -90〜90 の範囲で SOUTH < NORTH としてください")


def _number(value):
    """Earth Studio JSON の数値または {value: 数値} から float を得る。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    if isinstance(value, dict):
        for key in ("value", "degrees", "absolute"):
            if key in value:
                result = _number(value[key])
                if result is not None:
                    return result
    return None


def _coordinate_values(coordinate):
    """通常形式と Earth Studio 内部の normalized 形式の経緯度高度を読む。"""
    if not isinstance(coordinate, dict):
        return None

    latitude = next((_number(coordinate[key]) for key in ("latitude", "lat") if key in coordinate), None)
    longitude = next(
        (_number(coordinate[key]) for key in ("longitude", "lon", "lng") if key in coordinate), None
    )
    altitude = next(
        (_number(coordinate[key]) for key in ("altitude", "elevation", "alt") if key in coordinate), None
    )
    if latitude is not None and longitude is not None:
        return latitude, longitude, altitude

    # Track Point はこの normalized 形式で出力される版がある。
    attributes = ((coordinate.get("position") or {}).get("attributes") or [])
    if len(attributes) < 2:
        return None

    by_name = {}
    values = []
    for attribute in attributes:
        value_object = attribute.get("value") or {}
        relative = _number(value_object.get("relative"))
        item = (relative, bool(value_object.get("logarithmic") or attribute.get("logarithmic")))
        values.append(item)
        name = str(attribute.get("type") or attribute.get("name") or "").lower()
        if relative is not None:
            by_name[name] = item

    def named(fragment, fallback_index):
        match = next((value for name, value in by_name.items() if fragment in name), None)
        return match if match is not None else (
            values[fallback_index] if len(values) > fallback_index else (None, False)
        )

    # Earth Studio内部形式の並びは longitude, latitude, altitude。
    lon_relative, _ = named("longitude", 0)
    lat_relative, _ = named("latitude", 1)
    alt_relative, altitude_is_logarithmic = named("altitude", 2)
    if lon_relative is None or lat_relative is None:
        return None
    longitude = lon_relative * 360.0 - 180.0
    latitude = lat_relative * 180.0 - 90.0
    if alt_relative is None:
        altitude = None
    elif altitude_is_logarithmic:
        # Earth Studioの高度範囲は1〜65,117,481m。logarithmic=trueでは
        # relativeはこの範囲の対数補間値になる。
        altitude = 65117481.0**alt_relative
    else:
        altitude = 1.0 + alt_relative * (65117481.0 - 1.0)
    return latitude, longitude, altitude


def _frame_coordinate(frame):
    coordinate = _coordinate_values(frame.get("coordinate"))
    if coordinate is None:
        # 一部の変換ツールがフレーム直下へ経緯度を移している形式も許容する。
        coordinate = _coordinate_values(frame)
    if coordinate is None or coordinate[2] is None:
        raise ValueError("選択したcameraFrameからlatitude/longitude/altitudeを取得できません")
    latitude, longitude, altitude = coordinate
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("cameraFrameの緯度経度がWGS 84の範囲外です")
    return latitude, longitude, altitude


def _find_fov(metadata, frame):
    """追跡JSONの版差を許容して垂直FOVを探す。"""
    keys = ("verticalFov", "verticalFOV", "fov", "fieldOfView", "field_of_view")
    containers = [frame, frame.get("camera") or {}, metadata, metadata.get("camera") or {}]
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in keys:
            if key in container:
                value = _number(container[key])
                if value is not None:
                    return value, f"JSON:{key}"
    return DEFAULT_VERTICAL_FOV_DEG, "Earth Studio既定値"


def _find_heading(metadata, frame):
    """JSONにUI方位が直接ある場合のみ取得する（ECEF rotationは対象外）。"""
    keys = ("heading", "headingDeg", "headingDegrees", "pan", "azimuth")
    containers = [frame, frame.get("camera") or {}, metadata, metadata.get("camera") or {}]
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in keys:
            if key in container:
                value = _number(container[key])
                if value is not None:
                    return value % 360.0, f"JSON:{key}"
    return 0.0, "JSONに直接方位なし（北=0度）"


def _track_points(metadata):
    for point in metadata.get("trackPoints") or []:
        coordinate = _coordinate_values(point.get("coordinate") or point)
        if coordinate is not None and coordinate[2] is not None:
            yield str(point.get("name") or "(unnamed)"), coordinate


def _local_distance_m(lat1, lon1, lat2, lon2):
    """近距離のTrack Point選択用のequirectangular距離。"""
    mean_lat = math.radians((lat1 + lat2) / 2.0)
    x = math.radians(lon2 - lon1) * math.cos(mean_lat)
    y = math.radians(lat2 - lat1)
    return WGS84_A * math.hypot(x, y)


def _ground_altitude(metadata, camera_coordinate, half_width, half_height):
    """画角内でカメラ直下に最も近いTrack Pointの標高を採用する。"""
    latitude, longitude, camera_altitude = camera_coordinate
    candidates = []
    for name, (point_lat, point_lon, point_alt) in _track_points(metadata):
        if point_alt < camera_altitude:
            candidates.append((_local_distance_m(latitude, longitude, point_lat, point_lon), name, point_alt))
    if not candidates:
        return 0.0, "Track Pointなし（海抜0m）"

    distance, name, altitude = min(candidates)
    visible_radius = math.hypot(half_width, half_height)
    if distance > max(100.0, visible_radius * 1.1):
        return 0.0, "画角内のTrack Pointなし（海抜0m）"
    return altitude, f"Track Point:{name}（中心から約{distance:.0f}m）"


def calculate_bounds(
    metadata, width, height, frame_index=0, fov_deg=None, ground_altitude=None, heading_deg=None
):
    """カメラ情報から (west, south, east, north) と計算情報を返す。

    真俯瞰では地表面と撮像面が平行なので、ピンホールカメラの投影は平面上で
    線形になる。Earth StudioのFOVは垂直方向として扱い、画像比から水平幅を得る。
    """
    frames = metadata.get("cameraFrames")
    if not isinstance(frames, list) or not frames:
        raise ValueError("JSONにcameraFramesがありません。3D Tracking DataのJSONを指定してください")
    if not (-len(frames) <= frame_index < len(frames)):
        raise ValueError(f"frame {frame_index} は範囲外です（0〜{len(frames) - 1}）")
    if width <= 0 or height <= 0:
        raise ValueError("画像サイズが不正です")

    frame = frames[frame_index]
    camera_coordinate = _frame_coordinate(frame)
    latitude, longitude, camera_altitude = camera_coordinate
    detected_fov, fov_source = _find_fov(metadata, frame)
    vertical_fov = float(fov_deg) if fov_deg is not None else detected_fov
    if not (0 < vertical_fov < 120):
        raise ValueError("FOVは0より大きく120度未満で指定してください")

    # 最初は海抜0mとしてTrack Pointが画角内か判定する。
    provisional_half_height = camera_altitude * math.tan(math.radians(vertical_fov) / 2.0)
    provisional_half_width = provisional_half_height * width / height
    if ground_altitude is None:
        ground_altitude, ground_source = _ground_altitude(
            metadata, camera_coordinate, provisional_half_width, provisional_half_height
        )
    else:
        ground_altitude = float(ground_altitude)
        ground_source = "--ground-altitude"

    camera_height_agl = camera_altitude - ground_altitude
    if camera_height_agl <= 0:
        raise ValueError("カメラ高度は地表高度より高くなければなりません")
    half_height = camera_height_agl * math.tan(math.radians(vertical_fov) / 2.0)
    half_width = half_height * width / height

    detected_heading, heading_source = _find_heading(metadata, frame)
    heading = float(heading_deg) if heading_deg is not None else detected_heading
    if not math.isfinite(heading):
        raise ValueError("headingは有限の数値で指定してください")
    heading %= 360.0

    # WGS 84楕円体の局所曲率半径でメートルを経緯度差へ変換する。
    lat_rad = math.radians(latitude)
    sin_lat = math.sin(lat_rad)
    denominator = math.sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
    prime_vertical_radius = WGS84_A / denominator
    meridian_radius = WGS84_A * (1.0 - WGS84_E2) / denominator**3
    cos_lat = math.cos(lat_rad)
    if abs(cos_lat) < 1e-8:
        raise ValueError("極点付近はこのEPSG:4326変換に対応していません")

    meters_per_degree_lon = math.radians(1.0) * prime_vertical_radius * cos_lat
    meters_per_degree_lat = math.radians(1.0) * meridian_radius
    pixel_width_m = half_width * 2.0 / width
    pixel_height_m = half_height * 2.0 / height
    angle = math.radians(heading)
    cos_heading = math.cos(angle)
    sin_heading = math.sin(angle)

    # PixelIsAreaなので画像外周左上(x=0,y=0)を基準とする。
    # 画像上方向の方位がheading、画像右方向はheading+90度。
    top_left_east = -half_width * cos_heading + half_height * sin_heading
    top_left_north = half_width * sin_heading + half_height * cos_heading
    transform = (
        pixel_width_m * cos_heading / meters_per_degree_lon,
        -pixel_height_m * sin_heading / meters_per_degree_lon,
        longitude + top_left_east / meters_per_degree_lon,
        -pixel_width_m * sin_heading / meters_per_degree_lat,
        -pixel_height_m * cos_heading / meters_per_degree_lat,
        latitude + top_left_north / meters_per_degree_lat,
    )

    def pixel_to_coordinate(x, y):
        a, b, c, d, e, f = transform
        return a * x + b * y + c, d * x + e * y + f

    corners = (
        pixel_to_coordinate(0, 0),
        pixel_to_coordinate(width, 0),
        pixel_to_coordinate(0, height),
        pixel_to_coordinate(width, height),
    )
    bounds = (
        min(point[0] for point in corners),
        min(point[1] for point in corners),
        max(point[0] for point in corners),
        max(point[1] for point in corners),
    )
    try:
        validate_bounds(bounds)
    except ValueError as exc:
        raise ValueError(f"自動計算した範囲をEPSG:4326 GeoTIFFで表現できません: {exc}") from exc

    info = {
        "camera": camera_coordinate,
        "camera_height_agl": camera_height_agl,
        "fov_deg": vertical_fov,
        "fov_source": "--fov-deg" if fov_deg is not None else fov_source,
        "heading_deg": heading,
        "heading_source": "--heading-deg" if heading_deg is not None else heading_source,
        "ground_altitude": ground_altitude,
        "ground_source": ground_source,
        "frame_index": frame_index,
        "transform": transform,
    }
    return bounds, info


def load_metadata(path):
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"追跡JSONが見つかりません: {path}")
    try:
        with path.open(encoding="utf-8-sig") as file:
            metadata = json.load(file)
    except json.JSONDecodeError as exc:
        raise ValueError(f"追跡JSONを解析できません: {exc}") from exc
    if not isinstance(metadata, dict):
        raise ValueError("追跡JSONのルートはobjectでなければなりません")
    return metadata


def infer_frame_index(image_path, frame_count):
    """単一フレームなら0、連番画像ならファイル末尾の番号を使う。"""
    if frame_count == 1:
        return 0
    match = re.search(r"(\d+)$", Path(image_path).stem)
    if match:
        index = int(match.group(1))
        if index < frame_count:
            return index
    raise ValueError("画像名からフレーム番号を判定できません。--frameを指定してください")


def geotiff_tags(width, height, bounds, transform=None):
    """EPSG:4326、PixelIsArea の GeoTIFF タグを組み立てる。"""
    west, south, east, north = bounds
    tags = TiffImagePlugin.ImageFileDirectory_v2()
    if transform is None:
        pixel_width = (east - west) / width
        pixel_height = (north - south) / height
        tags.tagtype[MODEL_PIXEL_SCALE_TAG] = 12  # TIFF DOUBLE
        tags[MODEL_PIXEL_SCALE_TAG] = (pixel_width, pixel_height, 0.0)
        tags.tagtype[MODEL_TIEPOINT_TAG] = 12
        tags[MODEL_TIEPOINT_TAG] = (0.0, 0.0, 0.0, west, north, 0.0)
    else:
        a, b, c, d, e, f = transform
        # GeoTIFF ModelTransformationTagはrow-majorの4x4同次変換行列。
        tags.tagtype[MODEL_TRANSFORMATION_TAG] = 12
        tags[MODEL_TRANSFORMATION_TAG] = (
            a, b, 0.0, c,
            d, e, 0.0, f,
            0.0, 0.0, 1.0, 0.0,
            0.0, 0.0, 0.0, 1.0,
        )
    tags.tagtype[GEO_KEY_DIRECTORY_TAG] = 3  # TIFF SHORT
    tags[GEO_KEY_DIRECTORY_TAG] = (
        1, 1, 0, 3,
        1024, 0, 1, 2,       # GTModelTypeGeoKey = Geographic
        1025, 0, 1, 1,       # GTRasterTypeGeoKey = PixelIsArea
        2048, 0, 1, 4326,    # GeographicTypeGeoKey = EPSG:4326
    )
    tags.tagtype[GEO_ASCII_PARAMS_TAG] = 2  # TIFF ASCII
    tags[GEO_ASCII_PARAMS_TAG] = "WGS 84|"
    return tags


def convert(input_path, output_path, bounds, compression="tiff_deflate", transform=None):
    validate_bounds(bounds)
    input_path = Path(input_path)
    output_path = Path(output_path)
    if not input_path.is_file():
        raise FileNotFoundError(f"入力画像が見つかりません: {input_path}")

    with Image.open(input_path) as source:
        source.load()
        image = source.convert("RGBA" if "A" in source.getbands() else "RGB")
        tags = geotiff_tags(image.width, image.height, bounds, transform)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(output_path, format="TIFF", compression=compression, tiffinfo=tags)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Earth Studioの真俯瞰画像を追跡JSONからWGS 84 GeoTIFFへ変換する",
        epilog=(
            "通常は input output --metadata tracking.json だけで実行できます。"
            "Earth StudioではCamera Tilt=0にし、北向き以外は--heading-degを指定してください。"
        ),
    )
    parser.add_argument("input", help="Earth Studioから書き出したPNG/JPEG画像")
    parser.add_argument("output", help="出力GeoTIFF (.tif/.tiff)")
    parser.add_argument("--metadata", help="Earth Studioの3D Tracking Data JSON")
    parser.add_argument("--frame", type=int, help="cameraFramesの番号（省略時は画像名の連番から判定）")
    parser.add_argument("--fov-deg", type=float, help="垂直FOVを上書き（JSONになければ既定20度）")
    parser.add_argument(
        "--heading-deg", type=float,
        help="画像上方向の方位（北=0、東=90、時計回り。JSONに直接方位がなければ既定0）",
    )
    parser.add_argument("--ground-altitude", type=float, help="地表標高(m)を上書き")
    parser.add_argument(
        "--bounds", type=float, nargs=4, metavar=("WEST", "SOUTH", "EAST", "NORTH"),
        help="自動計算を使わず画像外周のWGS 84経緯度を直接指定",
    )
    parser.add_argument(
        "--compression", choices=("tiff_deflate", "raw"), default="tiff_deflate",
        help="TIFF圧縮方式（既定: tiff_deflate）",
    )
    parser.add_argument("--overwrite", action="store_true", help="既存の出力ファイルを上書きする")
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    output = Path(args.output)
    if output.exists() and not args.overwrite:
        parser.error(f"出力ファイルが既に存在します（上書きするには --overwrite）: {output}")
    if output.suffix.lower() not in {".tif", ".tiff"}:
        parser.error("出力ファイルの拡張子は .tif または .tiff にしてください")
    if args.bounds is None and args.metadata is None:
        parser.error("--metadataを指定してください（手動指定する場合のみ--boundsを使用）")
    if args.bounds is not None and args.heading_deg is not None:
        parser.error("--heading-degは--metadataによる自動計算時のみ指定できます")

    try:
        with Image.open(args.input) as source:
            width, height = source.size
        info = None
        transform = None
        if args.bounds is not None:
            bounds = tuple(args.bounds)
        else:
            metadata = load_metadata(args.metadata)
            frame_index = args.frame
            if frame_index is None:
                frame_index = infer_frame_index(args.input, len(metadata.get("cameraFrames") or []))
            bounds, info = calculate_bounds(
                metadata, width, height, frame_index, args.fov_deg, args.ground_altitude,
                args.heading_deg,
            )
            # 北向きでは互換性の高いPixelScale+Tiepoint、回転時だけ変換行列を使う。
            if not math.isclose(info["heading_deg"], 0.0, abs_tol=1e-12):
                transform = info["transform"]
        convert(args.input, output, bounds, args.compression, transform)
    except (FileNotFoundError, OSError, ValueError) as exc:
        parser.error(str(exc))

    if info:
        lat, lon, altitude = info["camera"]
        print(
            f"camera: lat={lat:.8f}, lon={lon:.8f}, altitude={altitude:.2f}m, "
            f"AGL={info['camera_height_agl']:.2f}m", file=sys.stderr
        )
        print(
            f"FOV: {info['fov_deg']:.4g}deg ({info['fov_source']}), "
            f"ground: {info['ground_altitude']:.2f}m ({info['ground_source']})", file=sys.stderr
        )
        print(
            f"heading: {info['heading_deg']:.4g}deg ({info['heading_source']})", file=sys.stderr
        )
    west, south, east, north = bounds
    print(f"done: {output} (EPSG:4326, bounds={west},{south},{east},{north})")


if __name__ == "__main__":
    main()
