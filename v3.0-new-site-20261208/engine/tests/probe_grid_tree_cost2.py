# -*- coding: utf-8 -*-
"""Reproduce the **second hypothesis** for the 73.9 s: the slowness is not the algorithm but the **process state** (large RSS / JVM started / memory fragmentation).

The first probe (`probe_grid_tree_cost.py`) needed only **0.33 s** for the same three steps in an empty process,
while inside the engine process the same three steps took **73.91 s**. This probe re-measures after "fattening" the process:

  ① Start a `-Xmx6g` JVM (same as the engine, jpype in the same process);
  ② Allocate ~4 GB of numpy arrays to raise RSS (then release part of it to create fragmentation);
  ③ Run `shapely.points` + `STRtree` over the same coordinates again, timing each step.

Verdict:
  · If it also becomes tens of seconds here ⇒ it is caused by the **process state** (memory/JVM/fragmentation), i.e. "machine/runtime environment cost",
    which can only be worked around by reducing one-off allocations or switching algorithms;
  · If it is still ~0.3 s here ⇒ the 73.9 s in the engine comes from somewhere else, and sub-step timing must be instrumented into the pipeline.

Usage: `venv/bin/python -X utf8 probe_grid_tree_cost2.py` (reads grid_meta.json only, writes nothing to disk)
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


here = Path(__file__).resolve().parent
_gm = here / "runs" / "v15_cidx_off" / "grid_meta.json"
if not _gm.exists():
    _gm = next((here / "runs").glob("v15_*/grid_meta.json"))
meta = json.loads(_gm.read_text(encoding="utf-8"))
g = meta.get("GRID_META", meta)
ox, oy = g["origin_xy"]
mesh, nx, ny = g["meshSize"], int(g["nx"]), int(g["ny"])
gx = np.array([ox + c * mesh for c in range(nx)], dtype=np.float64)
gy = np.array([oy + r * mesh for r in range(ny)], dtype=np.float64)
print(f"[probe2] 点数={nx*ny:,}")

# ---- ① JVM (same parameters as the engine) ----
try:
    import jpype
    if not jpype.isJVMStarted():
        jpype.startJVM("-Xmx6g", "-Xms512m", "-XX:+UseSerialGC")
        _big = jpype.JArray(jpype.JByte)(3 * 1024 ** 3)   # occupy 3 GB of Java heap
        print("[probe2] JVM 已起（-Xmx6g，占 3 GB Java 堆）")
except Exception as e:                                        # noqa: BLE001
    print(f"[probe2] JVM 未起（{e!r}）—— 仅测内存因素")

# ---- ② Raise RSS + create fragmentation ----
_buf = [np.ones(1 << 27, dtype=np.float64) for _ in range(4)]   # 4 × 1 GB
print(f"[probe2] 已分配 numpy {sum(b.nbytes for b in _buf)/2**30:.1f} GB，释放其中 3 块")
_buf = _buf[:1]
gc.collect()

# ---- ③ Timing ----
_ = shp_points(np.array([0.0, 1.0]), np.array([0.0, 1.0]))
pts, d1 = timed(lambda: shp_points(gx[None, :], gy[:, None]))
print("[probe2] ① shapely.points(广播)      %8.2f s" % d1)
arr, d2 = timed(lambda: np.asarray(pts, dtype=object).reshape(-1))
print("[probe2] ② np.asarray(object)         %8.2f s" % d2)
tree, d4 = timed(lambda: STRtree(arr))
print("[probe2] ④ STRtree build             %8.2f s" % d4)
print("[probe2] 合计 ①+②+④ = %.2f s" % (d1 + d2 + d4))

# Once more (should the second pass be faster/slower?)
pts2, e1 = timed(lambda: shp_points(gx[None, :], gy[:, None]))
tree2, e4 = timed(lambda: STRtree(np.asarray(pts2, dtype=object).reshape(-1)))
print("[probe2] 第二轮合计 = %.2f s" % (e1 + e4))
print("[probe2] DONE")
