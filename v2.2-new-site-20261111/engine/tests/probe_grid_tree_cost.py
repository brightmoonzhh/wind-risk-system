# -*- coding: utf-8 -*-
"""复现并拆解 `[AJ探针] 网格(读+转换+建树)=73.91 s`（15 m 服务器）。

背景
----
W8 逐语句打点发现：7 次空间连接里**第一次**（DISPLACEMENT）付了 **73.91 s**
的"网格(读+转换+建树)"，后面 6 次都是 0.00 s（缓存命中）。而日志同时证明
`网格几何**取自内存**（createGrid 直传 591744 点，0 次 DB 读）`——
也就是说这 73.91 s 只可能是下面三行：

    _geoms = np.asarray(shapely.points(gx[None,:], gy[:,None]), dtype=object).reshape(-1)
    bidx   = list(range(len(_geoms)))
    btree  = STRtree(_geoms)

而 `bench_strtree_points.py` 在 591,744 点上标定过 **0.23 s**（本机）。
本探针在**服务器上、用同一份坐标**逐步计时，判定这 74 s 是真实成本还是异常。

只读：只从 `runs/v15_cidx_off/grid_meta.json` 取原点/网格/尺寸，不连 H2、不写文件。
用法：`venv/bin/python -X utf8 probe_grid_tree_cost.py`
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

# 预热：排除 import / GEOS 首次分配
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
