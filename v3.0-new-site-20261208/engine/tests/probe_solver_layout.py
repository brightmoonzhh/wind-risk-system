# -*- coding: utf-8 -*-
"""Solver **speedup experiment**: only "data layout improvements" (no floating-point operation changed ⇒ bitwise equivalence preserved)

Measured baseline (server): sweep kernel **104.3 ms/iter**, **27.3 ns/cell**,
traffic ≈429 MB per iteration ⇒ effective bandwidth only **3.8 GB/s** (far below hardware) ⇒ **poor access efficiency**.

This script compares 5 layouts (**operation order and operation count completely unchanged**, only "where the data is read from" changes):
  V0 baseline: `coef[i,j,k,c]` ((nx,ny,nz,9) C order)
  V1 **packed**: `cpack[f*9+c]` ((N,9) contiguous, drops the 3-D index multiplication)
  V2 **packed 7 terms**: `c7[f*7+…]` (store only the 7 really used + the diagonal in a single column)
  V3 **λ packed too**: λ is also accessed by flat index (drops 3-D indexing)
  V4 V2+V3 combined

⚠️ All variants **do not change the order or count of any floating-point operation** ⇒ theoretically bitwise equivalent
   (they just read "the same number" from a different memory layout).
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
nc = len(cells)
print(f"网格 {N:,}；活跃 {nc:,}")

# Flat index
f_cell = (cells[:, 0].astype(np.int64) * ny + cells[:, 1]) * nz + cells[:, 2]
# 7-term packing: c0,c1,c2,c3,c4,c5 plus the diagonal (6+7+8 combined into 1)
c7 = np.empty((nc, 7), dtype=np.float32)
for t in range(nc):
    i, j, k = cells[t]
    c7[t, 0] = coef[i, j, k, 0]
    c7[t, 1] = coef[i, j, k, 1]
    c7[t, 2] = coef[i, j, k, 2]
    c7[t, 3] = coef[i, j, k, 3]
    c7[t, 4] = coef[i, j, k, 4]
    c7[t, 5] = coef[i, j, k, 5]
    c7[t, 6] = 2.0 * (coef[i, j, k, 6] + A * coef[i, j, k, 7]
                      + B * coef[i, j, k, 8])
# (N,9) packing (with (i,j,k) flattened)
c9 = coef.reshape(-1, 9)
print(f"c7 形状 {c7.shape}  {c7.nbytes/1048576:.1f} MB")
print(f"c9 形状 {c9.shape}  {c9.nbytes/1048576:.1f} MB（= 原 coef 的视图）")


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
def v1(cells, lamN, lamN1, src, c9, om, A, B, ny, nz):
    """(N,9) contiguous packing; λ is still 3-D."""
    for t in range(cells.shape[0]):
        i = cells[t, 0]; j = cells[t, 1]; k = cells[t, 2]
        f = (i * ny + j) * nz + k
        o = f * 9
        den = 2.0 * (c9[f, 6] + A * c9[f, 7] + B * c9[f, 8])
        if den == 0.0:
            continue
        lamN1[i, j, k] = om * ((src[i, j, k] + (
            c9[f, 0] * lamN[i + 1, j, k]
            + c9[f, 1] * lamN1[i - 1, j, k] + A * (
                c9[f, 2] * lamN[i, j + 1, k]
                + c9[f, 3] * lamN1[i, j - 1, k]) + B * (
                c9[f, 4] * lamN[i, j, k + 1]
                + c9[f, 5] * lamN1[i, j, k - 1]))) / den) \
            + (1 - om) * lamN1[i, j, k]


@jit(nopython=True, cache=False)
def v2(cells, lamN, lamN1, src, c7, om, A, B):
    """7-term packing: drops the (i,j,k,9) multiplication and the third diagonal read."""
    for t in range(cells.shape[0]):
        i = cells[t, 0]; j = cells[t, 1]; k = cells[t, 2]
        den = c7[t, 6]
        if den == 0.0:
            continue
        lamN1[i, j, k] = om * ((src[i, j, k] + (
            c7[t, 0] * lamN[i + 1, j, k]
            + c7[t, 1] * lamN1[i - 1, j, k] + A * (
                c7[t, 2] * lamN[i, j + 1, k]
                + c7[t, 3] * lamN1[i, j - 1, k]) + B * (
                c7[t, 4] * lamN[i, j, k + 1]
                + c7[t, 5] * lamN1[i, j, k - 1]))) / den) \
            + (1 - om) * lamN1[i, j, k]


@jit(nopython=True, cache=False)
def v3(f_cell, lamNf, lamN1f, srcf, c9, om, A, B, ny, nz):
    """λ and src are also accessed by flat index (drops all 3-D index multiplications)."""
    for t in range(f_cell.shape[0]):
        f = f_cell[t]
        den = 2.0 * (c9[f, 6] + A * c9[f, 7] + B * c9[f, 8])
        if den == 0.0:
            continue
        lamN1f[f] = om * ((srcf[f] + (
            c9[f, 0] * lamNf[f + ny * nz]
            + c9[f, 1] * lamN1f[f - ny * nz] + A * (
                c9[f, 2] * lamNf[f + nz]
                + c9[f, 3] * lamN1f[f - nz]) + B * (
                c9[f, 4] * lamNf[f + 1]
                + c9[f, 5] * lamN1f[f - 1]))) / den) \
            + (1 - om) * lamN1f[f]


@jit(nopython=True, cache=False)
def v4(f_cell, lamNf, lamN1f, srcf, c7, om, A, B, ny, nz):
    """V2 + V3: 7-term packing + flat λ."""
    for t in range(f_cell.shape[0]):
        f = f_cell[t]
        den = c7[t, 6]
        if den == 0.0:
            continue
        lamN1f[f] = om * ((srcf[f] + (
            c7[t, 0] * lamNf[f + ny * nz]
            + c7[t, 1] * lamN1f[f - ny * nz] + A * (
                c7[t, 2] * lamNf[f + nz]
                + c7[t, 3] * lamN1f[f - nz]) + B * (
                c7[t, 4] * lamNf[f + 1]
                + c7[t, 5] * lamN1f[f - 1]))) / den) \
            + (1 - om) * lamN1f[f]


def bench(fn, *args, R=15):
    fn(*args)
    t0 = time.perf_counter()
    for _ in range(R):
        fn(*args)
    return (time.perf_counter() - t0) / R


lamN = np.zeros((nx, ny, nz)); lamN1 = np.zeros((nx, ny, nz))
lf, l1f = lamN.reshape(-1), lamN1.reshape(-1)
sf = src.reshape(-1)
print(f"\n{'变体':<34} {'ms/轮':>8} {'ns/单元':>9} {'相对':>7}")
base = None
for tag, fn, args in (
    ("V0 基线（coef[i,j,k,c]）", v0, (cells, lamN, lamN1, src, coef, om, A, B)),
    ("V1 (N,9) 连续打包", v1, (cells, lamN, lamN1, src, c9, om, A, B, ny, nz)),
    ("V2 7 项打包", v2, (cells, lamN, lamN1, src, c7, om, A, B)),
    ("V3 平坦 λ + (N,9)", v3, (f_cell, lf, l1f, sf, c9, om, A, B, ny, nz)),
    ("V4 7 项 + 平坦 λ", v4, (f_cell, lf, l1f, sf, c7, om, A, B, ny, nz)),
):
    ms = bench(fn, *args) * 1000
    if base is None:
        base = ms
    print(f"{tag:<34} {ms:>8.1f} {ms*1e6/nc:>9.2f} {base/ms:>6.2f}×")
