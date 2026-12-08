# -*- coding: utf-8 -*-
"""复现 73.9 s 的**第三个假设：Python GC 停顿**。

已知：空进程里 `shapely.points` + `STRtree`（591,744 点）只需 **0.33 s**（服务器实测），
但引擎进程里同样三步 **73.91 s**。本探针检验"进程里有大量 Python 对象时，
创建 59 万个新对象会触发 gen2 全量回收 ⇒ 墙钟暴涨"这一假设：

  A. 造一个"胖堆"（数百万个小对象，模拟引擎进程），**gc 开** ⇒ 计时
  B. 同样胖堆，**gc 关**（`gc.disable()`）⇒ 计时
  C. 同样胖堆，`gc.freeze()` 后 ⇒ 计时

判定：A 显著慢、B/C 回到 ~0.3 s ⇒ 就是 GC 停顿（修法：热点段前后 freeze/disable，
或减少对象数）。只读 grid_meta.json。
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

# 空堆基线
_, d0 = timed(lambda: pair(gx, gy))
print("[probe3] 空堆基线                    %6.2f s" % d0)

# 造胖堆：4,000,000 个小对象（贴近引擎进程的容器数量级）
print("[probe3] 正在造胖堆（4M 小对象）…")
BIG = [{"i": i, "s": str(i)[:6]} for i in range(4_000_000)]
gc.collect()
print("[probe3] 胖堆就绪，对象数=%s" % f"{len(gc.get_objects()):,}")

# A：gc 开
_a, da = timed(lambda: pair(gx, gy))
print("[probe3] A 胖堆 + gc 开               %6.2f s" % da)
del _a
gc.collect()

# B：gc 关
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
