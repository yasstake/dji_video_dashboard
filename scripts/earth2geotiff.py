"""Batch-convert north-up Earth Studio exports using a spherical Earth."""
import argparse
import json
import sys
from math import atan2, ceil, cos, degrees, hypot, radians, sin, sqrt, tan
from pathlib import Path

import numpy as np
from PIL import Image

from earth_studio_to_geotiff import geotiff_tags

ANGLE_EPS = 1e-10  # degrees, for floating point round-off only


def inspect_export(folder):
    metadata, = folder.glob("*.json")
    frame = json.loads(metadata.read_text(encoding="utf-8"))["cameraFrames"][0]
    coord = frame["coordinate"]
    lat, lon = (radians(coord[k]) for k in ("latitude", "longitude"))
    height = coord["altitude"]
    radius = hypot(*(frame["position"][k] for k in "xyz")) - height
    fov = frame["fovVertical"]
    if not (0 < height and 0 < radius and 0 < fov < 180):
        raise ValueError("高度、地球半径または画角が不正です")

    # Columns of Rx @ Ry @ Rz in Earth-centred coordinates.
    x, y, z = (radians(frame["rotation"][k]) for k in "xyz")
    right = np.array([cos(y)*cos(z), cos(x)*sin(z) + sin(x)*sin(y)*cos(z),
                      sin(x)*sin(z) - cos(x)*sin(y)*cos(z)])
    down = np.array([sin(y), -sin(x)*cos(y), cos(x)*cos(y)])
    east = np.array([-sin(lon), cos(lon), 0])
    up = np.array([cos(lat)*cos(lon), cos(lat)*sin(lon), sin(lat)])
    north = np.cross(up, east)
    heading = degrees(atan2(right @ north, right @ east))
    tilt = degrees(atan2(np.linalg.norm(np.cross(up, down)), -up @ down))
    print(f"{folder.name}  方位 {heading:+.12g}°  傾斜 {tilt:.12g}°", flush=True)
    if not abs(heading) <= ANGLE_EPS:
        raise ValueError("北が0°ではありません")
    if not tilt <= ANGLE_EPS:
        raise ValueError("真下を向いていません")

    image = folder / "footage" / (metadata.stem + "_0.jpeg")
    with Image.open(image) as src:
        w, h = src.size
        src.load()
    focal = h / (2 * tan(radians(fov / 2)))
    return image, lat, lon, height, radius, focal, w, h


def project(image, lat, lon, height, radius, focal, w, h):
    # Intersect the corner rays with the sphere. Also sample the centre
    # of each horizontal edge where latitude can reach its extremum.
    def ground(u, v):
        e, n = u / focal, v / focal
        delta = (2 * radius + height) * height
        depth = delta / (radius + height + sqrt(radius**2 - (e*e + n*n)*delta))
        r = radius + height - depth
        horizontal = r*cos(lat) - depth*n*sin(lat)
        if horizontal <= 0:
            raise ValueError("極を含む画像には対応していません")
        return (degrees(lon + atan2(depth*e, horizontal)),
                degrees(atan2(r*sin(lat) + depth*n*cos(lat), hypot(horizontal, depth*e))))

    xs, ys = zip(*(ground(i*w/2, j*h/2) for i in (-1, 0, 1) for j in (-1, 1)))
    dx = degrees(height / focal / radius / cos(lat))
    dy = degrees(height / focal / radius)
    width = ceil((max(xs) - min(xs)) / dx) + 2
    rows = ceil((max(ys) - min(ys)) / dy) + 2
    west, north = min(xs) - dx, max(ys) + dy
    bounds = west, north - rows*dy, west + width*dx, north
    if west < -180 or bounds[2] > 180 or width*rows > 8*w*h:
        raise ValueError("画像の投影範囲が大きすぎます")
    tags = geotiff_tags(width, rows, bounds)
    with Image.open(image) as im:
        tags[33432] = im.getexif().get(33432, "Google Earth Studio")
        src = np.asarray(im.convert("RGB"))

    # Inverse projection in strips, bilinear sampling, transparent margins.
    out = np.zeros((rows, width, 4), np.uint8)
    b = np.radians(west + (np.arange(width) + .5)*dx) - lon
    for start in range(0, rows, 64):
        tile = out[start:start+64]
        a = np.radians(north - (start + np.arange(len(tile))[:, None] + .5)*dy)
        e = radius*np.cos(a)*np.sin(b)
        n = radius*(np.sin(a)*cos(lat) - np.cos(a)*sin(lat)*np.cos(b))
        radial = radius*(np.sin(a)*sin(lat) + np.cos(a)*cos(lat)*np.cos(b))
        scale = focal / (radius + height - radial)
        u, v = w/2 + scale*e, h/2 - scale*n
        mask = (u >= 0) & (u < w) & (v >= 0) & (v < h)
        u, v = np.clip(u[mask]-.5, 0, w-1), np.clip(v[mask]-.5, 0, h-1)
        i, k = u.astype(int), v.astype(int)
        s, q = (u-i)[:, None], (v-k)[:, None]
        ii, kk = np.minimum(i+1, w-1), np.minimum(k+1, h-1)
        top = (1-s)*src[k, i] + s*src[k, ii]
        bottom = (1-s)*src[kk, i] + s*src[kk, ii]
        tile[mask, :3] = np.rint((1-q)*top + q*bottom)
        tile[mask, 3] = 255
    return Image.fromarray(out), tags


def main():
    parser = argparse.ArgumentParser(description="Earth Studio の北向き先頭画像を一括変換")
    parser.add_argument("folder", type=Path, help="Export またはその親フォルダ")
    parser.add_argument("-o", "--output", type=Path, help="出力先（既定は入力先の GeoTIFF）")
    parser.add_argument("--check", action="store_true", help="入力の検査のみ")
    args = parser.parse_args()
    root = args.folder
    dest = args.output or root / "GeoTIFF"
    folders = [root] if (root / "footage").is_dir() else sorted({
        p.parent for pattern in ("*/footage", "*/*.esp", "*/*.json")
        for p in root.glob(pattern)
    })
    if not folders:
        parser.error("Exportが見つかりません")
    jobs = {}
    failed = False
    for folder in folders:
        try:
            job = inspect_export(folder)
            target = dest / job[0].with_suffix(".tif").name
            if target.name.casefold() in jobs:
                raise ValueError("出力名が重複しています")
            jobs[target.name.casefold()] = target, job
        except (ValueError, OSError, KeyError, IndexError, TypeError, OverflowError) as exc:
            print(f"警告 {folder.name}  {exc}", file=sys.stderr)
            failed = True
    if failed:
        sys.exit("全件停止しました。出力は変更していません。")
    if args.check:
        return
    for target, job in jobs.values():
        if target.exists():
            sys.exit(f"既存ファイルのため停止しました {target}")
    dest.mkdir(parents=True, exist_ok=True)
    for target, job in jobs.values():
        result, tags = project(*job)
        with target.open("xb") as stream:
            result.save(stream, format="TIFF", compression="tiff_lzw", tiffinfo=tags)
        print(target)


if __name__ == "__main__":
    main()
