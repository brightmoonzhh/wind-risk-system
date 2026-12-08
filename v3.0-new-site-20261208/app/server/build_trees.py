"""Convert the 'historical tree-fall points' shp into website JSON (WGS84 lon/lat + attributes).

Purpose
-------
· **Coordinate system**: the source shp is `EPSG:4526` (CGCS2000 / 3-degree GK zone 38,
  False_Easting=38500000, carrying the zone-38 prefix) — **exactly the same** as the
  engine computation domain and rasters, so it can be fed to the model directly; but the
  **website basemap is AMap (GCJ-02)**, so it must be converted to WGS84 before display,
  and then `gcj.js` on the frontend applies the offset.
· The data's own `X`/`Y` columns are already WGS84 lon/lat; this conversion uses them for
  a **cross-check**.

Usage
-----
    python build_trees.py [<shp>] [<out.json>]

Default output `app/web/static/trees_points.json`:
    {"count": 225, "crs_src": "EPSG:4526", "crs_out": "EPSG:4326",
     "points": [[lon, lat, 日期, 地址, 树种, 规格, 棵树, 所属片, 处理方, 备注], ...]}
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pyogrio

_HERE = Path(__file__).resolve().parent

DEFAULT_SHP = Path(os.environ.get("LW_TREES_SHP", _HERE.parent.parent / "data" / "LIWANtree" / "24-26树木倒伏点位pj.shp"))
DEFAULT_OUT = Path(os.environ.get("LW_TREES_OUT", _HERE.parent / "web" / "trees_points.json"))


def main(argv: list[str]) -> int:
    shp = Path(argv[0]) if len(argv) > 0 else DEFAULT_SHP
    out = Path(argv[1]) if len(argv) > 1 else DEFAULT_OUT
    if shp.is_dir():
        cand = sorted(shp.glob("*.shp"))
        if not cand:
            print(f"[trees] 目录里没有 .shp：{shp}")
            return 2
        shp = cand[0]

    info = pyogrio.read_info(str(shp))
    src_crs = str(info.get("crs") or "")
    gdf = pyogrio.read_dataframe(str(shp)).to_crs(4326)

    pts = []
    max_err = 0.0
    for _, r in gdf.iterrows():
        g = r.geometry
        if g is None or g.is_empty:
            continue
        lon, lat = float(g.x), float(g.y)
        # Cross-check: the data's own X/Y are already WGS84
        try:
            ex = abs(float(r["X"]) - lon)
            ey = abs(float(r["Y"]) - lat)
            max_err = max(max_err, ex, ey)
        except Exception:                                     # noqa: BLE001
            pass
        d = r["日期"]
        try:
            ds = d.strftime("%Y-%m-%d")
        except Exception:                                     # noqa: BLE001
            ds = str(d)[:10]
        pts.append([
            round(lon, 8), round(lat, 8), ds,
            str(r["地址"] or ""), str(r["树种"] or ""), str(r["规格"] or ""),
            int(r["棵树"]) if r["棵树"] == r["棵树"] else 1,
            str(r["所属片"] or ""), str(r["处理方"] or ""), str(r["备注"] or ""),
        ])

    payload = {
        "count": len(pts),
        "crs_src": src_crs,
        "crs_out": "EPSG:4326",
        "crs_src_epsg": 4526,
        "bounds": [min(p[0] for p in pts), min(p[1] for p in pts),
                   max(p[0] for p in pts), max(p[1] for p in pts)],
        "points": pts,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    b = payload["bounds"]
    print(f"[trees] {len(pts)} 点 · 源 {src_crs} → 4326")
    print(f"[trees] 包围盒 lon {b[0]:.5f}~{b[2]:.5f} · lat {b[1]:.5f}~{b[3]:.5f}")
    print(f"[trees] 与数据自带 X/Y 的最大偏差 {max_err:.2e} 度（应 <1e-6）")
    print(f"[trees] 已写 {out} ({out.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
