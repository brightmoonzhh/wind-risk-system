# -*- coding: utf-8 -*-
"""**Item-by-item breakdown** of solver performance: where do the 136 ms/iteration actually go?

No guessing, measure every item:
  ① whole-array copy `lamN = lamN1` (4,268,160 float64 = 34 MB)
  ② the sweep body itself (3,817,074 active cells)
  ③ the **memory footprint** of the coefficient array (decides whether it gets cached)
  ④ per-iteration **total memory traffic** estimate (tells bandwidth-bound from compute-bound)
  ⑤ what happens when the coefficients are transposed to (j,k,i,9) (better sweep locality)
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ["NUMBA_THREADING_LAYER"] = "omp"

import numpy as np                        # noqa: E402
from numba import jit, prange             # noqa: E402

HERE = Path(__file__).resolve().parent
SYS = HERE / "runs" / "_sys4m"
nx, ny, nz = 342, 390, 32
A, B = 1.0, 1.7777777777777777
om = 1.9828698665420579
cells = np.load(SYS / "cells4Solver.npy").astype(np.int32)
coef = np.load(SYS / "coefficients.npy")
src = np.load(SYS / "srcDiv.npy")
N = nx * ny * nz
print(f"网格 {nx}x{ny}x{nz} = {N:,} 单元；活跃 {len(cells):,}")


@jit(nopython=True, cache=False)
def only_copy(dst, sr):
    for f in prange(sr.size):
        dst[f] = sr[f]


@jit(nopython=True, cache=False)
def only_sweep(cells, lamN, lamN1, src, coef, om, A, B):
    for t in range(cells.shape[0]):
        i = cells[t, 0]
        j = cells[t, 1]
        k = cells[t, 2]
        den = 2.0 * (coef[i, j, k, 6] + A * coef[i, j, k, 7]
                     + B * coef[i, j, k, 8])
        if den == 0.0:
            continue
        lamN1[i, j, k] = om * ((src[i, j, k] + (
            coef[i, j, k, 0] * lamN[i + 1, j, k]
            + coef[i, j, k, 1] * lamN1[i - 1, j, k] + A * (
                coef[i, j, k, 2] * lamN[i, j + 1, k]
                + coef[i, j, k, 3] * lamN1[i, j - 1, k]) + B * (
                coef[i, j, k, 4] * lamN[i, j, k + 1]
                + coef[i, j, k, 5] * lamN1[i, j, k - 1]))) / den) \
            + (1 - om) * lamN1[i, j, k]


lamN = np.zeros((nx, ny, nz))
lamN1 = np.zeros((nx, ny, nz))
f0, f1 = lamN.reshape(-1), lamN1.reshape(-1)

# ① copy
only_copy(f0, f1)
R = 20
t0 = time.perf_counter()
for _ in range(R):
    only_copy(f0, f1)
t_copy = (time.perf_counter() - t0) / R
print(f"\n① 整数组复制：{t_copy*1000:.1f} ms/轮"
      f"（{N} 个 float64 = {N*8/1048576:.0f} MB 读 + 同样写）")

# ② sweep
only_sweep(cells, lamN, lamN1, src, coef, om, A, B)
t0 = time.perf_counter()
for _ in range(R):
    only_sweep(cells, lamN, lamN1, src, coef, om, A, B)
t_sweep = (time.perf_counter() - t0) / R
print(f"② 扫描本体：{t_sweep*1000:.1f} ms/轮"
      f"（{len(cells):,} 单元 = {t_sweep/len(cells)*1e9:.1f} ns/单元）")

print(f"③ 合计 ≈ {(t_copy+t_sweep)*1000:.1f} ms/轮"
      f"（复制占 {100*t_copy/(t_copy+t_sweep):.0f}%）")

# ③ memory footprint
print(f"\n④ 数组内存足迹：")
for nm, ar in (("coefficients", coef), ("lambdaN", lamN), ("lambdaN1", lamN1),
               ("srcDiv", src)):
    print(f"   {nm:<14} {ar.nbytes/1048576:8.1f} MB  dtype={ar.dtype}")
print(f"   合计 {sum(a.nbytes for a in (coef, lamN, lamN1, src))/1048576:.1f} MB")

# ④ memory traffic per iteration (rough estimate)
mb = 1048576
traffic = (N * 8 * 2                       # copy: read + write lamN1/lamN
           + len(cells) * 9 * 4            # coefficients: 9 float32 per cell
           + len(cells) * 8 * 1            # src
           + len(cells) * 8 * 6            # 6 neighbor λ
           + len(cells) * 8 * 1)           # write λ
print(f"\n⑤ 每轮内存流量粗估 ≈ {traffic/mb:.0f} MB"
      f" ⇒ 按 {t_copy+t_sweep:.4f} s 算带宽 = "
      f"{traffic/mb/1024/(t_copy+t_sweep):.1f} GB/s")
print(f"   （若带宽 ~10 GB/s 量级 ⇒ **内存带宽受限**，加线程无用）")

# ⑤ coefficient transpose experiment (effect of (j,k,i) or (i,j,k) contiguity on neighbor reads)
print(f"\n⑥ 系数数组的连续性：C 序 ⇒ coef[i,j,k,:] 9 个 float32 = 36 B 连续")
print(f"   coef.strides = {coef.strides}")
print(f"   ⇒ 每单元一次 36 B 的连续读（跨 k 相邻则 stride=36 B 连续）")
