# -*- coding: utf-8 -*-
"""复现 `_build_initial_wind_csv_inmemory` 里写 CSV 那一段的 63.5 s。

已知（15 m 服务器实测）：
  · 整个 `_build_initial_wind_csv_inmemory` = **63.5~65.6 s**；
  · 换成"拼整行 + writelines"只省 **2 s** ⇒ **不是 `np.savetxt` 的锅**。

本探针用**同规模合成数据**（381,419 行 × 7 列，与 15 m 实测量级一致）逐步计时，
定位到底是"格式化"还是"拼矩阵"还是"写盘"：

  A1 `np.char.mod("%.17g", col)` × 7
  A2 `np.char.add` 加引号 × 7
  A3 `np.column_stack` 拼 7 列 object
  A4 `np.savetxt(fmt="%s")`
  B  pandas `to_csv(float_format="%.17g", quoting=QUOTE_ALL)`（候选替代）

只读/只写临时文件（写到 /tmp），不碰工程目录。
"""
import os
import time

import numpy as np
import pandas as pd

N = 381_419
COLS = ["ID_X_MINUS_1", "ID_Y_MINUS_1", "ID_Z", "ID_POINT", "U", "V", "W"]
rng = np.random.default_rng(0)
data = {}
for c in COLS:
    a = rng.standard_normal(N) * 10.0
    a[rng.random(N) < 0.002] = np.nan          # 约 0.2% 空字段（与实测同量级）
    data[c] = a


def t(fn):
    t0 = time.perf_counter()
    r = fn()
    return r, time.perf_counter() - t0


def _q(arr):
    col = np.asarray(arr, dtype=np.float64)
    out = np.char.mod("%.17g", col).astype(object)
    out[~np.isfinite(col)] = ""
    return np.char.add(np.char.add('"', out), '"')


fmt, d1 = t(lambda: [_q(data[c]) for c in COLS])
print("[csv] A1+A2 格式化+引号 ×7        %6.2f s" % d1)

mat, d2 = t(lambda: np.column_stack(fmt))
print("[csv] A3 column_stack              %6.2f s   shape=%s" % (d2, mat.shape))

p1 = "/tmp/probe_csv_a.csv"
_, d3 = t(lambda: np.savetxt(p1, mat, fmt="%s", delimiter=",",
                             header=",".join('"%s"' % c for c in COLS),
                             comments=""))
print("[csv] A4 savetxt                   %6.2f s   %.1f MB"
      % (d3, os.path.getsize(p1) / 1048576))

lines, d4 = t(lambda: np.char.add(
    np.column_stack([np.char.add(x, "\n") for x in
                     [np.char.add(np.char.add(mat[:, 0], ","), mat[:, j])
                      for j in range(1, 7)]]).ravel(), ""))
print("[csv] （仅测拼行）                 %6.2f s" % d4)

df = pd.DataFrame({c: data[c] for c in COLS})
p2 = "/tmp/probe_csv_b.csv"
_, d5 = t(lambda: df.to_csv(p2, index=False, header=True, na_rep="",
                            float_format="%.17g",
                            quoting=1))          # 1 = QUOTE_ALL
print("[csv] B  pandas to_csv(QUOTE_ALL)  %6.2f s   %.1f MB"
      % (d5, os.path.getsize(p2) / 1048576))

_, d6 = t(lambda: pd.read_csv(p2, index_col=[0, 1, 2]))
print("[csv] B' 读回 to_csv 版本           %6.2f s" % d6)
_, d7 = t(lambda: pd.read_csv(p1, header=0, index_col=[0, 1, 2]))
print("[csv] A' 读回 savetxt 版本          %6.2f s" % d7)
print("[csv] 文件大小 A=%.1f MB B=%.1f MB"
      % (os.path.getsize(p1) / 1048576, os.path.getsize(p2) / 1048576))
print("[csv] DONE")
