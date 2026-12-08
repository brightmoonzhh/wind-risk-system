# -*- coding: utf-8 -*-
"""V6 final experiment: **flat indexing + per-k-plane parallelism** ⇒ bitwise equivalent and faster?

Evidence (two facts measured this round)
----------------------------------------
1. **V3 flat indexing** (`lamNf[f ± stride]` instead of `lamN[i±1,j,k]`): **1.68×**,
   and **`max|Δλ| = 0` (bitwise identical)**. The bottleneck is **integer index computation**, not bandwidth.
2. The earlier "per-k-plane parallelism" gave only **1.00×** — that was because **index computation and memory access ran serially**,
   so adding threads brought nothing. **Flattening changes this**.

Design of this version
----------------------
* `k` plane: **outer loop serial, must be in ascending k** (k is the innermost recursion);
* `prange` inside the plane: covers all active (i,j) of that plane — ~127,236 cells per plane, deep enough;
* Copies: **parallel** (must pass a 1-D `reshape(-1)` view).
"""
from __future__ import annotations

import argparse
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
NS = ny * nz
NZ = nz
cells = np.load(SYS / "cells4Solver.npy").astype(np.int32)
coef = np.load(SYS / "coefficients.npy")
src = np.load(SYS / "srcDiv.npy")
N = nx * ny * nz
nc = len(cells)
f_cell = (cells[:, 0].astype(np.int64) * ny + cells[:, 1]) * nz + cells[:, 2]
c9 = coef.reshape(-1, 9)
sf = src.reshape(-1)

# ── Group by k plane (ij is the **flat index f**; grouped by k, original order kept within a group) ──
cnt = np.zeros(nz, dtype=np.int64)
for t in range(nc):
    cnt[cells[t, 2]] += 1
kstart = np.zeros(nz + 1, dtype=np.int64)
for k in range(nz):
    kstart[k + 1] = kstart[k] + cnt[k]
fk = np.empty(kstart[nz], dtype=np.int64)
fill = kstart[:nz].copy()
for t in range(nc):
    k = cells[t, 2]
    fk[fill[k]] = f_cell[t]
    fill[k] += 1
print(f"网格 {N:,}；活跃 {nc:,}；i-stride={NS}  j-stride={NZ}")
print(f"k 平面分组：kstart[-1]={kstart[nz]:,}（应={nc:,}）"
      f"  每面均值={nc/nz:.0f}")


@jit(nopython=True, parallel=True, cache=False)
def copy_flat(dst, sr):
    for f in prange(sr.size):
        dst[f] = sr[f]


@jit(nopython=True, cache=False)
def v0(cells, lamN, lamN1, src, coef, om, A, B):
    for t in range(cells.shape[0]):
        i = cells[t, 0]; j = cells[t, 1]; k = cells[t, 2]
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


@jit(nopython=True, cache=False)
def v3(f_cell, lamNf, lamN1f, srcf, c9, om, A, B, NS_, NZ_):
    for t in range(f_cell.shape[0]):
        f = f_cell[t]
        den = 2.0 * (c9[f, 6] + A * c9[f, 7] + B * c9[f, 8])
        if den == 0.0:
            continue
        lamN1f[f] = om * ((srcf[f] + (
            c9[f, 0] * lamNf[f + NS_]
            + c9[f, 1] * lamN1f[f - NS_] + A * (
                c9[f, 2] * lamNf[f + NZ_]
                + c9[f, 3] * lamN1f[f - NZ_]) + B * (
                c9[f, 4] * lamNf[f + 1]
                + c9[f, 5] * lamN1f[f - 1]))) / den) \
            + (1 - om) * lamN1f[f]


@jit(nopython=True, parallel=True, cache=False)
def v6(fk, kstart, lamNf, lamN1f, srcf, c9, om, A, B, NS_, NZ_, nz_):
    """**Flat + per-k-plane parallel**: outer k serial, prange inside the plane."""
    for k in range(nz_):
        for t in prange(kstart[k], kstart[k + 1]):
            f = fk[t]
            den = 2.0 * (c9[f, 6] + A * c9[f, 7] + B * c9[f, 8])
            if den == 0.0:
                continue
            lamN1f[f] = om * ((srcf[f] + (
                c9[f, 0] * lamNf[f + NS_]
                + c9[f, 1] * lamN1f[f - NS_] + A * (
                    c9[f, 2] * lamNf[f + NZ_]
                    + c9[f, 3] * lamN1f[f - NZ_]) + B * (
                    c9[f, 4] * lamNf[f + 1]
                    + c9[f, 5] * lamN1f[f - 1]))) / den) \
                + (1 - om) * lamN1f[f]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iters", type=int, default=150)
    a = ap.parse_args()
    R = a.iters

    # V0 serial baseline
    a0 = np.zeros((nx, ny, nz)); a1 = np.zeros((nx, ny, nz))
    a0f, a1f = a0.reshape(-1), a1.reshape(-1)
    copy_flat(a0f, a1f)
    v0(cells, a0, a1, src, coef, om, A, B)
    t0 = time.perf_counter()
    for _ in range(R):
        copy_flat(a0f, a1f)
        v0(cells, a0, a1, src, coef, om, A, B)
    t_v0 = (time.perf_counter() - t0) / R

    # V3 flat, serial
    b0 = np.zeros((nx, ny, nz)); b1 = np.zeros((nx, ny, nz))
    b0f, b1f = b0.reshape(-1), b1.reshape(-1)
    copy_flat(b0f, b1f)
    v3(f_cell, b0f, b1f, sf, c9, om, A, B, NS, NZ)
    t0 = time.perf_counter()
    for _ in range(R):
        copy_flat(b0f, b1f)
        v3(f_cell, b0f, b1f, sf, c9, om, A, B, NS, NZ)
    t_v3 = (time.perf_counter() - t0) / R

    # V6 flat + per-k-plane parallel
    d0 = np.zeros((nx, ny, nz)); d1 = np.zeros((nx, ny, nz))
    d0f, d1f = d0.reshape(-1), d1.reshape(-1)
    copy_flat(d0f, d1f)
    v6(fk, kstart, d0f, d1f, sf, c9, om, A, B, NS, NZ, nz)
    t0 = time.perf_counter()
    for _ in range(R):
        copy_flat(d0f, d1f)
        v6(fk, kstart, d0f, d1f, sf, c9, om, A, B, NS, NZ, nz)
    t_v6 = (time.perf_counter() - t0) / R

    i, j, k = cells[:, 0], cells[:, 1], cells[:, 2]
    nrm = np.sqrt((a1[i, j, k] ** 2).sum())
    print(f"\n{'变体':<30} {'ms/轮':>9} {'加速':>8}  max|Δλ| vs V0")
    print(f"{'V0 基线（三维索引）':<30} {t_v0*1000:>9.1f} {1.00:>7.2f}×  0")
    for tag, tt, arr in (("V3 平坦（串行）", t_v3, b1),
                         ("V6 平坦 + k 平面并行", t_v6, d1)):
        dd = arr[i, j, k] - a1[i, j, k]
        print(f"{tag:<30} {tt*1000:>9.1f} {t_v0/tt:>7.2f}×  "
              f"{np.abs(dd).max():.3e}")
    print(f"\n  ‖λ‖₂ = {nrm:.4e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
