# -*- coding: utf-8 -*-
"""Reproduce the **third hypothesis for the 73.9 s: Python GC pauses**.

Known: in an empty process `shapely.points` + `STRtree` (591,744 points) needs only **0.33 s** (measured on the server),
yet in the engine process the same three steps take **73.91 s**. This probe tests the hypothesis that "when the process holds a lot of Python objects,
creating 590k new objects triggers a full gen2 collection ⇒ wall clock explodes":

  A. Build a "fat heap" (millions of small objects, mimicking the engine process), **gc on** ⇒ time it
  B. Same fat heap, **gc off** (`gc.disable()`) ⇒ time it
  C. Same fat heap, after `gc.freeze()` ⇒ time it

Verdict: if A is clearly slow and B/C drop back to ~0.3 s ⇒ it is GC pauses (fix: freeze/disable around the hot section,
or reduce the object count). Reads grid_meta.json only.
"""
import gc
import json
import time
from pathlib import Path

import numpy as np
from shapely import points as shp_points
from shapely.strtree import STRtree


def timed(fn):
    t0 = time.perf_counter()
    r = fn()
    return r, time.perf_counter() - t0


def pair(gx, gy):
    p = shp_points(gx[None, :], gy[:, None])
    a = np.asarray(p, dtype=object).reshape(-1)
    t = STRtree(a)
    return p, a, t


here = Path(__file__).resolve().parent
_gm = here / "runs" / "v15_cidx_off" / "grid_meta.json"
if not _gm.exists():
    _gm = next((here / "runs").glob("v15_*/grid_meta.json"))
_m = json.loads(_gm.read_text(encoding="utf-8"))
g = _m.get("GRID_META", _m)
ox, oy = g["origin_xy"]
gx = np.array([ox + c * g["meshSize"] for c in range(int(g["nx"]))])
gy = np.array([oy + r * g["meshSize"] for r in range(int(g["ny"]))])
print(f"[probe3] 点数={gx.size*gy.size:,}")

# Empty-heap baseline
_, d0 = timed(lambda: pair(gx, gy))
print("[probe3] 空堆基线                    %6.2f s" % d0)

# Build the fat heap: 4,000,000 small objects (close to the container count of the engine process)
print("[probe3] 正在造胖堆（4M 小对象）…")
BIG = [{"i": i, "s": str(i)[:6]} for i in range(4_000_000)]
gc.collect()
print("[probe3] 胖堆就绪，对象数=%s" % f"{len(gc.get_objects()):,}")

# A: gc on
_a, da = timed(lambda: pair(gx, gy))
print("[probe3] A 胖堆 + gc 开               %6.2f s" % da)
del _a
gc.collect()

# B: gc off
gc.disable()
_b, db = timed(lambda: pair(gx, gy))
gc.enable()
print("[probe3] B 胖堆 + gc 关               %6.2f s" % db)
del _b
gc.collect()

# C：freeze
gc.freeze()
_c, dc = timed(lambda: pair(gx, gy))
gc.unfreeze()
print("[probe3] C 胖堆 + gc.freeze()         %6.2f s" % dc)
del _c

print("[probe3] DONE")
