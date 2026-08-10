"""
観測地点(緯度経度・標高)から見える可能性のある山・ランドマークをOverpass API(OpenStreetMap)で検索し、
地球曲率を考慮した理論上の視認可能距離でフィルタする。

視認可否は簡易版(地球曲率＋対象の標高から理論上の最大視認距離を計算するだけで、
途中の地形による遮蔽は考慮しない)を採用している。理由: 海上のヨットは手前を遮る地形が
少なく、実装コストに見合わないため(詳細は visible_landmarks_requirements.md 参照)。

「有名なもの」の判定は、OSM上でwikidata/wikipediaタグが付与されているかどうかを
プロキシとして使う(名前の知名度を直接測る指標がOSMには無いため)。
"""
import math
import sys
import time

import requests

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
R_EARTH_KM = 6371.0
REFRACTION_COEFF = 3.57  # 標準的な大気屈折を考慮した視認可能距離の係数(km, sqrt(m)単位)

# 検索半径: 高い観測点+非常に高い山(富士山クラス3776m)でも
# 視認可能距離が収まる程度に余裕を持たせた上限(m)
SEARCH_RADIUS_M = 250_000
MAX_RESULTS = 30

# 公開Overpassインスタンスは混雑時に504(Gateway Timeout)や429(Too Many Requests)を
# 返すことがあるため、一時的な失敗として数回リトライする
RETRY_COUNT = 3
RETRY_BACKOFF_SECONDS = 5


def _run_overpass(query):
    last_error = None
    for attempt in range(1, RETRY_COUNT + 1):
        try:
            resp = requests.post(
                OVERPASS_URL, data={"data": query}, timeout=90,
                headers={"User-Agent": "dashboard-overlay-project/0.1 (contact: yass@takibi.net)", "Accept": "*/*"},
            )
            resp.raise_for_status()
            return resp.json()["elements"]
        except (requests.exceptions.HTTPError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_error = e
            if attempt < RETRY_COUNT:
                wait = RETRY_BACKOFF_SECONDS * attempt
                print(f"Overpass APIへのリクエストに失敗({e})。{wait}秒後にリトライします({attempt}/{RETRY_COUNT})",
                      file=sys.stderr)
                time.sleep(wait)
    raise last_error


def _overpass_query(lat, lon, radius_m):
    # 1クエリにまとめると大きな検索半径ではタイムアウトしやすいため、種別ごとに分けて実行する
    peaks = _run_overpass(
        f'[out:json][timeout:60];node["natural"="peak"]["name"](around:{radius_m},{lat},{lon});out body;'
    )
    landmarks = _run_overpass(
        f"""[out:json][timeout:60];
        (
          node["tourism"~"attraction|viewpoint"]["wikidata"](around:{radius_m},{lat},{lon});
          node["historic"]["wikidata"](around:{radius_m},{lat},{lon});
        );
        out body;"""
    )
    return peaks + landmarks


def _haversine_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return R_EARTH_KM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _bearing_deg(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def max_visible_distance_km(observer_alt_m, target_alt_m):
    """地球曲率(標準大気屈折込み)から算出する理論上の最大視認距離"""
    observer_alt_m = max(observer_alt_m, 0)
    target_alt_m = max(target_alt_m, 0)
    return REFRACTION_COEFF * (math.sqrt(observer_alt_m) + math.sqrt(target_alt_m))


def apparent_elevation_angle_deg(observer_alt_m, target_alt_m, distance_km):
    """地球曲率による見かけの地平線降下を補正した、観測点から見た対象の仰角(度)"""
    if distance_km <= 0:
        return 0.0
    drop_km = (distance_km ** 2) / (2 * R_EARTH_KM)  # 地平線降下量(標準的な近似式)
    height_diff_m = (target_alt_m - observer_alt_m) - drop_km * 1000
    return math.degrees(math.atan2(height_diff_m, distance_km * 1000))


def find_visible_landmarks(lat, lon, observer_alt_m, radius_m=SEARCH_RADIUS_M, max_results=MAX_RESULTS):
    elements = _overpass_query(lat, lon, radius_m)

    candidates = []
    for el in elements:
        tags = el.get("tags", {})
        name = tags.get("name")
        if not name:
            continue
        try:
            ele = float(tags.get("ele", 0))
        except ValueError:
            ele = 0.0

        dist_km = _haversine_km(lat, lon, el["lat"], el["lon"])
        max_dist = max_visible_distance_km(observer_alt_m, ele)
        if dist_km > max_dist:
            continue  # 理論上の視認可能距離より遠い

        candidates.append({
            "name": name,
            "lat": el["lat"],
            "lon": el["lon"],
            "elevation_m": ele,
            "distance_km": dist_km,
            "bearing_deg": _bearing_deg(lat, lon, el["lat"], el["lon"]),
            "elevation_angle_deg": apparent_elevation_angle_deg(observer_alt_m, ele, dist_km),
            "is_peak": tags.get("natural") == "peak",
            "notable": "wikidata" in tags or "wikipedia" in tags,
        })

    # 有名(wikidata/wikipediaあり)を優先、同条件内では近い順
    candidates.sort(key=lambda c: (not c["notable"], c["distance_km"]))
    return candidates[:max_results]
