# -*- coding: utf-8 -*-
"""核对：今天的结果 vs 10-08 标杆（whole15_fields）的 3D 场差异是否 == K3 记录的 9.4208。

只读 npz，不碰任何产物。
"""
import numpy as np
from pathlib import Path

R = Path("runs")
a = np.load(R / "whole15_fields" / "solver_fields.npz")
b = np.load(R / "v15_w7lite" / "solver_fields.npz")

def hws(d):
    u = d["u"].astype(np.float64)
    v = d["v"].astype(np.float64)
    return np.sqrt(u * u + v * v)

ha, hb = hws(a), hws(b)
d = hb - ha
ad = np.abs(d)
print("[K3核对] 3D 格数 %s" % f"{ad.size:,}")
print("[K3核对] HWS max|Δ| = %.6f   (>0.01 格数 = %s, %.6f%%)"
      % (ad.max(), f"{int((ad > 0.01).sum()):,}", 100.0 * (ad > 0.01).sum() / ad.size))
print("[K3核对] p50=%.3g p99=%.3g p99.9=%.3g  非零=%s"
      % (np.percentile(ad, 50), np.percentile(ad, 99), np.percentile(ad, 99.9),
         f"{int((ad != 0).sum()):,}"))
i = int(np.argmax(ad.ravel()))
idx = np.unravel_index(i, ad.shape)
print("[K3核对] 最大差格 ijk=%s  base=%.4f new=%.4f Δ=%+.4f"
      % (idx, ha.ravel()[i], hb.ravel()[i], d.ravel()[i]))
