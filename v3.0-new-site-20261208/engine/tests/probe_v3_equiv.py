# -*- coding: utf-8 -*-
"""V3 equivalence check: flat λ + (N,9) packing ⇒ **bit-for-bit identical**?

V3 changes only "where the data is read from", **not the order or count of any float op** ⇒ it must be
bit-for-bit identical. This script runs N rounds and compares the λ of V0 and V3 bit by bit.
"""
from __future__ import annotations

import os
import sys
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
nc = len(cells)
NS = ny * nz                       # stride along i
NZ = nz                            # stride along j
# flat index (int64 to avoid overflow)
f_cell = (cells[:, 0].astype(np.int64) * ny + cells[:, 1]) * nz + cells[:, 2]
c9 = coef.reshape(-1, 9)
print(f"网格 {N:,}；活跃 {nc:,}；i-stride={NS}  j-stride={NZ}")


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
def copy_flat(dst, sr):
    for f in prange(sr.size):
        dst[f] = sr[f]


@jit(nopython=True, parallel=True, cache=False)
def v5_par(f_cell, lamNf, lamN1f, srcf, c9, om, A, B, NS_, NZ_):
    """V3 **parallel version**: three-color-block schedule (split f_cell into 3 groups by f%(3*NZ), prange each group).

    ⚠️ Exploratory version: only used to see "whether parallelism finally pays off after flattening".
    """
    n3 = 3 * NZ_
    for c in range(n3):
        for t in prange(f_cell.shape[0]):
            f = f_cell[t]
            if f % n3 != c:
                continue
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
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--iters", type=int, default=150)
    a = ap.parse_args()

    # V0
    a0 = np.zeros((nx, ny, nz)); a1 = np.zeros((nx, ny, nz))
    for _ in range(a.iters):
        copy_flat(a0.reshape(-1), a1.reshape(-1))
        v0(cells, a0, a1, src, coef, om, A, B)

    # V3
    b0 = np.zeros((nx, ny, nz)); b1 = np.zeros((nx, ny, nz))
    b0f, b1f = b0.reshape(-1), b1.reshape(-1)
    sf = src.reshape(-1)
    for _ in range(a.iters):
        copy_flat(b0f, b1f)
        v3(f_cell, b0f, b1f, sf, c9, om, A, B, NS, NZ)

    i, j, k = cells[:, 0], cells[:, 1], cells[:, 2]
    d = a1[i, j, k] - b1[i, j, k]
    print(f"\n{a.iters} 轮后：")
    print(f"  **max|Δλ| = {np.abs(d).max():.6e}**")
    print(f"  ‖Δλ‖₂/‖λ‖₂ = "
          f"{np.sqrt((d**2).sum())/max(np.sqrt((a1[i,j,k]**2).sum()),1e-300):.6e}")
    print(f"  ⇒ {'✅ 逐位相同' if np.abs(d).max() == 0.0 else '❌ 有差异'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
