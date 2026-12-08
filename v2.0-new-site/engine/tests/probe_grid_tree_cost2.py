# -*- coding: utf-8 -*-
"""复现 73.9 s 的**第二个假设**：不是算法慢，而是**进程状态**（大 RSS / 有 JVM / 内存碎片）慢。

第一版探针（`probe_grid_tree_cost.py`）在空进程里同样的三步只要 **0.33 s**，
而引擎进程里同样的三步花了 **73.91 s**。本探针把进程"变胖"后重测：

  ① 起一个 `-Xmx6g` 的 JVM（与引擎一样，jpype 进同进程）；
  ② 灌 ~4 GB numpy 数组把 RSS 抬起来（再释放一部分，制造碎片）；
  ③ 再跑同一份坐标的 `shapely.points` + `STRtree`，逐步计时。

判定：
  · 若这里也变成几十秒 ⇒ 是**进程状态**（内存/JVM/碎片）导致的，属于"机器/运行环境成本"，
    只能靠减少一次性分配或换算法绕开；
  · 若这里仍然 ~0.3 s ⇒ 引擎里那 73.9 s 另有出处，需要进管线埋子计时。

用法：`venv/bin/python -X utf8 probe_grid_tree_cost2.py`（只读 grid_meta.json，不写盘）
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

# ---- ① JVM（与引擎同参数）----
try:
    import jpype
    if not jpype.isJVMStarted():
        jpype.startJVM("-Xmx6g", "-Xms512m", "-XX:+UseSerialGC")
        _big = jpype.JArray(jpype.JByte)(3 * 1024 ** 3)   # 占 3 GB Java 堆
        print("[probe2] JVM 已起（-Xmx6g，占 3 GB Java 堆）")
except Exception as e:                                        # noqa: BLE001
    print(f"[probe2] JVM 未起（{e!r}）—— 仅测内存因素")

# ---- ② 抬 RSS + 制造碎片 ----
_buf = [np.ones(1 << 27, dtype=np.float64) for _ in range(4)]   # 4 × 1 GB
print(f"[probe2] 已分配 numpy {sum(b.nbytes for b in _buf)/2**30:.1f} GB，释放其中 3 块")
_buf = _buf[:1]
gc.collect()

# ---- ③ 计时 ----
_ = shp_points(np.array([0.0, 1.0]), np.array([0.0, 1.0]))
pts, d1 = timed(lambda: shp_points(gx[None, :], gy[:, None]))
print("[probe2] ① shapely.points(广播)      %8.2f s" % d1)
arr, d2 = timed(lambda: np.asarray(pts, dtype=object).reshape(-1))
print("[probe2] ② np.asarray(object)         %8.2f s" % d2)
tree, d4 = timed(lambda: STRtree(arr))
print("[probe2] ④ STRtree build             %8.2f s" % d4)
print("[probe2] 合计 ①+②+④ = %.2f s" % (d1 + d2 + d4))

# 再来一次（第二次应当更快/更慢？）
pts2, e1 = timed(lambda: shp_points(gx[None, :], gy[:, None]))
tree2, e4 = timed(lambda: STRtree(np.asarray(pts2, dtype=object).reshape(-1)))
print("[probe2] 第二轮合计 = %.2f s" % (e1 + e4))
print("[probe2] DONE")
