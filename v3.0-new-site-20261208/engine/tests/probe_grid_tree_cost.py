# -*- coding: utf-8 -*-
"""Reproduce and break down `[AJ探针] 网格(读+转换+建树)=73.91 s` (15 m server).

Background
----------
W8 statement-level instrumentation found: of the 7 spatial joins, the **first** one (DISPLACEMENT) paid **73.91 s**
for "grid (read + convert + build tree)", while the following 6 were all 0.00 s (cache hit). The log also proves
`grid geometry **comes from memory** (createGrid passes 591744 points directly, 0 DB reads)` —
in other words these 73.91 s can only be the following three lines:

    _geoms = np.asarray(shapely.points(gx[None,:], gy[:,None]), dtype=object).reshape(-1)
    bidx   = list(range(len(_geoms)))
    btree  = STRtree(_geoms)

Yet `bench_strtree_points.py` calibrated **0.23 s** on 591,744 points (local machine).
This probe times each step **on the server, with the same coordinates**, to decide whether the 74 s is real cost or an anomaly.

Read-only: takes origin/grid/size only from `runs/v15_cidx_off/grid_meta.json`, no H2 connection, no file writes.
Usage: `venv/bin/python -X utf8 probe_grid_tree_cost.py`
"""
import json
import time
from pathlib import Path

import numpy as np
import shapely
from shapely import points as shp_points
from shapely.strtree import STRtree


def timed(fn):
    t0 = time.perf_counter()
    r = fn()
    return r, time.perf_counter() - t0


here = Path(__file__).resolve().parent
_runs = here / "runs"
_cand = [_runs / t / "grid_meta.json" for t in
         ("v15_cidx_off", "whole15_R0a", "whole15_fields", "whole15_R0c")]
_gm = next((p for p in _cand if p.exists()), None)
if _gm is None:
    _gm = next(_runs.glob("v15_*/grid_meta.json"), None)
if _gm is None:
    raise SystemExit("[probe] 找不到任何 15 m 的 grid_meta.json")
print("[probe] 坐标来源：%s" % _gm.parent.name)
meta = json.loads(_gm.read_text(encoding="utf-8"))
g = meta.get("GRID_META", meta)
ox, oy = g["origin_xy"]
mesh = g["meshSize"]
nx, ny = int(g["nx"]), int(g["ny"])

print(f"[probe] shapely {shapely.__version__} · GEOS {shapely.geos_version_string}")
print(f"[probe] nx={nx} ny={ny} 点数={nx*ny:,} mesh={mesh} 原点=({ox},{oy})")

gx = np.array([ox + c * mesh for c in range(nx)], dtype=np.float64)
gy = np.array([oy + r * mesh for r in range(ny)], dtype=np.float64)

# Warm-up: exclude import / first GEOS allocation
_ = shp_points(np.array([0.0, 1.0]), np.array([0.0, 1.0]))
_ = STRtree(np.array([shapely.Point(0, 0), shapely.Point(1, 1)], dtype=object))

pts, d1 = timed(lambda: shp_points(gx[None, :], gy[:, None]))
print("[probe] ① shapely.points(广播)         %8.2f s" % d1)

arr, d2 = timed(lambda: np.asarray(pts, dtype=object).reshape(-1))
print("[probe] ② np.asarray(object).reshape  %8.2f s   (n=%s)" % (d2, f"{arr.size:,}"))

idx, d3 = timed(lambda: list(range(arr.size)))
print("[probe] ③ list(range)                 %8.2f s" % d3)

tree, d4 = timed(lambda: STRtree(arr))
print("[probe] ④ STRtree build               %8.2f s" % d4)

rng = np.random.default_rng(0)
q = rng.choice(arr.size, 2000, replace=False)
_, d5 = timed(lambda: tree.query(arr[q], predicate="intersects"))
print("[probe] ⑤ 2000 次 query(predicate)    %8.3f s" % d5)
print("[probe] 直接成本合计 ①+②+④ = %.2f s" % (d1 + d2 + d4))


def v1():
    return shp_points(np.repeat(gx, ny), np.tile(gy, nx))


p2, dv1 = timed(v1)
print("[probe] V1 points(1D repeat/tile)      %8.2f s" % dv1)
_, dv2 = timed(lambda: STRtree(p2))
print("[probe] V2 STRtree(V1)                 %8.2f s" % dv2)
print("[probe] V 合计 = %.2f s" % (dv1 + dv2))

for n in (100_000, 300_000):
    _, dt = timed(lambda n=n: STRtree(arr[:n]))
    print("[probe] 规模检验 n=%s STRtree %.2f s" % (f"{n:,}", dt))

print("[probe] DONE")
