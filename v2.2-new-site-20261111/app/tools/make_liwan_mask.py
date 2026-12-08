"""从 DataV 荔湾区边界生成本地掩膜用的 WGS84 环（一次性）。

输出 app/data/liwan_wgs84.json：{"ring": [[lon,lat], ...], "note": "..."}
坐标已经 GCJ-02 → WGS84 反解（与 prep_globe.py 完全同一套公式）。
"""
import json
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
SRC = APP / "work" / "_datav_440103.json"
OUT = APP / "data" / "liwan_wgs84.json"

_A = 6378245.0
_EE = 0.00669342162296594323


def _tf_lat(x, y):
    import math
    r = (-100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y
         + 0.2 * math.sqrt(abs(x)))
    r += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    r += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return r


def _tf_lon(x, y):
    import math
    r = (300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x)))
    r += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    r += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return r


def wgs84_to_gcj02(lon, lat):
    import math
    dlat = _tf_lat(lon - 105.0, lat - 35.0)
    dlon = _tf_lon(lon - 105.0, lat - 35.0)
    rad = lat / 180.0 * math.pi
    magic = 1 - _EE * math.sin(rad) ** 2
    sm = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sm) * math.pi)
    dlon = (dlon * 180.0) / (_A / sm * math.cos(rad) * math.pi)
    return lon + dlon, lat + dlat


def gcj02_to_wgs84(lon, lat, iters=4):
    wlon, wlat = lon, lat
    for _ in range(iters):
        glon, glat = wgs84_to_gcj02(wlon, wlat)
        wlon -= (glon - lon)
        wlat -= (glat - lat)
    return wlon, wlat


d = json.loads(SRC.read_text(encoding="utf-8"))
geom = d["features"][0]["geometry"]
polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
# 取面积最大的那个环（主城区）
best = None
best_n = 0
for poly in polys:
    ring = poly[0]
    if len(ring) > best_n:
        best, best_n = ring, len(ring)

wgs = [gcj02_to_wgs84(x, y) for x, y in best]
# 收尾去重
clean = []
for lon, lat in wgs:
    lon, lat = round(lon, 7), round(lat, 7)
    if not clean or clean[-1] != [lon, lat]:
        clean.append([lon, lat])
if clean[0] != clean[-1]:
    clean.append(clean[0])

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps({
    "name": "荔湾区",
    "crs": "WGS84",
    "note": "阿里 DataV 440103，已做 GCJ-02 → WGS84 反解；用于计算结果按区界外扩裁剪",
    "ring": clean,
}, ensure_ascii=False), encoding="utf-8")
print(f"写入 {OUT}  {len(clean)} 点  {OUT.stat().st_size} B")
print("经度范围", min(p[0] for p in clean), max(p[0] for p in clean))
print("纬度范围", min(p[1] for p in clean), max(p[1] for p in clean))
