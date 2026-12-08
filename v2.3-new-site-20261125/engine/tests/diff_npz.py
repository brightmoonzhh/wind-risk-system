# -*- coding: utf-8 -*-
"""比对两次 15 m 运行的 3D 风场（HWS = hypot(u,v)），只读 npz。

用法：python diff_npz.py <ref_run_dir> <new_run_dir>
输出：max|ΔHWS|、>0.01 格数、非零数、最大差格 ijk。
"""
import sys
import numpy as np


def hws(d):
    u = d["u"].astype(np.float64)
    v = d["v"].astype(np.float64)
    return np.sqrt(u * u + v * v)


a = np.load(sys.argv[1].rstrip("/") + "/solver_fields.npz")
b = np.load(sys.argv[2].rstrip("/") + "/solver_fields.npz")
ha, hb = hws(a), hws(b)
d = hb - ha
ad = np.abs(d)
i = int(np.argmax(ad.ravel()))
idx = np.unravel_index(i, ad.shape)
print("[diff] %s  vs  %s" % (sys.argv[2], sys.argv[1]))
print("[diff] 3D 格数 %s" % f"{ad.size:,}")
print("[diff] HWS max|Δ| = %.6f   >0.01 = %s (%.6f%%)   非零 = %s (%.3f%%)"
      % (ad.max(), f"{int((ad > 0.01).sum()):,}",
         100.0 * (ad > 0.01).sum() / ad.size,
         f"{int((ad != 0).sum()):,}", 100.0 * (ad != 0).sum() / ad.size))
print("[diff] p50=%.3g p99=%.3g p99.9=%.3g" %
      (np.percentile(ad, 50), np.percentile(ad, 99), np.percentile(ad, 99.9)))
print("[diff] 最大差格 ijk=%s  ref=%.4f new=%.4f Δ=%+.4f"
      % (idx, ha.ravel()[i], hb.ravel()[i], d.ravel()[i]))
