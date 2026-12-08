# -*- coding: utf-8 -*-
"""【S1】Solver-coefficient **palette** feasibility probe (read-only, measurement only; no disk writes, no H2, no prange)

Question
--------
In `solver()` the `coefficients` are **(nx,ny,nz,9) float64 = 2.73 GB** (15 m,
37,879,416 cells × 72 B). The kernel must read all 9 coefficients of every active cell
(33.97 M) each iteration ⇒ **≈2.45 GB per iteration**, 60% of the per-iteration traffic (4.15 GB).

Source fact (end of `build_coefficients`): the 9 arrays **can only take {0,1} or {0.5,1}**
⇒ after dedup at most **2⁶·2³ = 512** kinds ⇒ 9 bit per cell, `uint16` storage is 68 MB.

This probe measures three things **at the moment the real 15 m data is in place**
(`coefficients`/`srcDiv`/λ all in memory inside `solver()`):

  ① the number of distinct 9-tuples **K** on active cells (decision line: K ≤ 512)
  ② **max|Δλ|** of 20 iterations, "current kernel" vs "palette kernel" (decision line: = 0, bitwise identical)
  ③ **per-iteration time** of both kernels (decision line: ≥1.8×, i.e. ≤418 ms/iter)

It also measures one **lower-traffic encoding form** (see below) so that "W7 gets killed because the slower form was picked" cannot happen.

Two encoding forms (both **bitwise equivalent by construction**)
--------------------------------------------------------------
  P (palette): `code[f]` = packed 9 bit; `palette[code]` holds (c0..c8, den),
               10 small tables of length K (each ≤4 KB, resident in L1) —— this file splits them per
               column into p0..p8 + pd, avoiding one 80 B row read per cell.
  D (decode):  no table lookup, restore **arithmetically** from the bits:
               c0..c5 = float(bit); c6..c8 = 0.5 + 0.5*float(bit).
               0.5/1.0 are exact doubles ⇒ restored values are bitwise identical to the stored ones.

  `den = 2. * (c6 + A*c7 + B*c8)` is precomputed in P **in the original operation order**; in D it is computed per cell.
  Both forms produce **the same double**, then divide ⇒ bitwise identical to the production kernel.

This file is only called by `WindSolver.solver()` when `LIWANWIND_PALETTE_PROBE=1`;
it can also run standalone (small-grid self-test): `python -X utf8 probe_palette.py --selftest`.
"""
from __future__ import annotations

import math
import os
import sys
import time
from pathlib import Path

import numpy as np
from numba import jit

# coefficient ranges: indices 0..5 take {0,1}; 6..8 take {0.5,1} (end of build_coefficients in the source)
_LO = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5, 0.5, 0.5)
_HI = (1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0)
_ONE = np.uint16(1)


# ===========================================================================
# Two experimental kernels: **expression-for-expression identical** to the production kernel `_solver_iterations_flat`
#   only "where the coefficients are read from" changes: c9[f, i] → p_i[code[f]] or restored from bits.
#   · In the production kernel the two descending_y branches are **textually identical** (the direction
#     is already encoded in the order of `f_cells`, see WindSolver.py:112-135), so only one loop is kept here.
#   · The eps reduction is **fused into the sweep loop** (W7-3 rehearsal): right after a cell is updated,
#     `lamN1f[f]` is the new value and `lamNf[f]` is still the old one, and the accumulation order t=0..n-1 is unchanged.
# ===========================================================================
@jit(nopython=True)
def _iter_palette(f_cells, lamNf, lamN1f, srcf, code,
                  p0, p1, p2, p3, p4, p5, p6, p7, p8, pd,
                  om, A, B, NS, NZ, maxIterations, thresholdIterations):
    eps_history = np.zeros(2048)
    n_hist = 0
    iters = 0
    n = f_cells.shape[0]
    for _ in range(maxIterations):
        iters += 1
        for f in range(lamN1f.size):
            lamNf[f] = lamN1f[f]
        s_abs = 0.0
        s_val = 0.0
        for t in range(n):
            f = f_cells[t]
            c = code[t]
            lamN1f[f] = om * ((srcf[f] + (
                p0[c] * lamNf[f + NS]
                + p1[c] * lamN1f[f - NS] + A * (
                    p2[c] * lamNf[f + NZ]
                    + p3[c] * lamN1f[f - NZ]) + B * (
                    p4[c] * lamNf[f + 1]
                    + p5[c] * lamN1f[f - 1]))) / pd[c]
            ) + (1 - om) * lamN1f[f]
            s_abs += math.fabs(lamN1f[f] - lamNf[f])
            s_val += math.fabs(lamN1f[f])
        eps = s_abs / s_val
        if n_hist < eps_history.size:
            eps_history[n_hist] = eps
            n_hist += 1
        if eps < thresholdIterations:
            break
    return eps_history, iters


@jit(nopython=True)
def _iter_decode(f_cells, lamNf, lamN1f, srcf, code,
                 om, A, B, NS, NZ, maxIterations, thresholdIterations):
    eps_history = np.zeros(2048)
    n_hist = 0
    iters = 0
    n = f_cells.shape[0]
    for _ in range(maxIterations):
        iters += 1
        for f in range(lamN1f.size):
            lamNf[f] = lamN1f[f]
        s_abs = 0.0
        s_val = 0.0
        for t in range(n):
            f = f_cells[t]
            ci = int(code[t])
            c0 = float(ci & 1)
            c1 = float((ci >> 1) & 1)
            c2 = float((ci >> 2) & 1)
            c3 = float((ci >> 3) & 1)
            c4 = float((ci >> 4) & 1)
            c5 = float((ci >> 5) & 1)
            c6 = 0.5 + 0.5 * float((ci >> 6) & 1)
            c7 = 0.5 + 0.5 * float((ci >> 7) & 1)
            c8 = 0.5 + 0.5 * float((ci >> 8) & 1)
            lamN1f[f] = om * ((srcf[f] + (
                c0 * lamNf[f + NS]
                + c1 * lamN1f[f - NS] + A * (
                    c2 * lamNf[f + NZ]
                    + c3 * lamN1f[f - NZ]) + B * (
                    c4 * lamNf[f + 1]
                    + c5 * lamN1f[f - 1]))) / (
                2. * (c6 + A * c7 + B * c8))
            ) + (1 - om) * lamN1f[f]
            s_abs += math.fabs(lamN1f[f] - lamNf[f])
            s_val += math.fabs(lamN1f[f])
        eps = s_abs / s_val
        if n_hist < eps_history.size:
            eps_history[n_hist] = eps
            n_hist += 1
        if eps < thresholdIterations:
            break
    return eps_history, iters


# ===========================================================================
# Get the production kernel (the one already imported in this process; when run standalone, import it from engine/src)
# ===========================================================================
def _find_flat_kernel():
    for mod in list(sys.modules.values()):
        fn = getattr(mod, "_solver_iterations_flat", None)
        if fn is not None:
            return fn
    src = Path(__file__).resolve().parents[1] / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from URock.WindSolver import _solver_iterations_flat as fn      # noqa: E402
    return fn


# ===========================================================================
# Main probe
# ===========================================================================
def run_probe(f_cells, lamN, lamN1, srcDiv, c9, om, A, B, NS, NZ,
              max_iter, thr, desc_y, rounds=20, warm=2, iters_total=950,
              exit_after=None):
    """Measure palette feasibility live inside solver(). Returns a dict (for the self-test)."""
    t_all = time.time()
    n3, ncols = c9.shape
    n = int(f_cells.shape[0])
    print("[S1] 网格 n3=%s  活跃 n=%s  列数=%d" % (f"{n3:,}", f"{n:,}", ncols))
    print("[S1] A=%r B=%r om=%r NS=%d NZ=%d thr=%r 轮数=%d"
          % (A, B, om, NS, NZ, thr, rounds))

    # ---- ① encoding + range verification (active cells only: the kernel reads coefficients of active cells only)----
    t0 = time.time()
    code = np.zeros(n, dtype=np.uint16)
    dom = []
    for i in range(9):
        v = c9[f_cells, i]                       # 33.97 M float64 (f ascending ⇒ near-sequential)
        lo, hi = _LO[i], _HI[i]
        n_hi = int(np.count_nonzero(v == hi))
        n_bad = int(np.count_nonzero((v != lo) & (v != hi)))
        code |= np.left_shift((v != lo).astype(np.uint16), np.uint16(i))
        dom.append((i, lo, hi, n - n_hi - n_bad, n_hi, n_bad))
        del v
    dt_enc = time.time() - t0
    for i, lo, hi, n_lo, n_hi, n_bad in dom:
        flag = "OK" if n_bad == 0 else "!! 违规 %d" % n_bad
        print("[S1] 值域 c%d ∈ {%g,%g}: %s=%s  %s=%s  违规=%d  %s"
              % (i, lo, hi, "%g" % lo, f"{n_lo:,}", "%g" % hi, f"{n_hi:,}",
                 n_bad, flag))

    # ---- ② number of distinct kinds ----
    t0 = time.time()
    uniq, first_t = np.unique(code, return_index=True)
    dt_uniq = time.time() - t0
    K = int(uniq.size)
    print("[S1] 9 元组种数 K = %d（上限 512 = 2^6·2^3）%s"
          % (K, "  ✅" if K <= 512 else "  ❌ 超上限"))

    # ---- ③ palette (split into 1-D small tables per column; addressed directly by the **original 9-bit code**, unused slots stay 0)----
    rep_f = f_cells[first_t]
    pal = np.zeros((512, 10), dtype=np.float64)
    pal[uniq, :9] = c9[rep_f, :]
    pal[uniq, 9] = 2.0 * (pal[uniq, 6] + A * pal[uniq, 7] + B * pal[uniq, 8])
    p0, p1, p2, p3, p4, p5, p6, p7, p8, pd = (
        np.ascontiguousarray(pal[:, i]) for i in range(10))

    # code↔coefficient bijection self-check (per kind: value restored from the bits == stored value)
    dec = np.empty((K, 9), dtype=np.float64)
    for i in range(9):
        bit = ((uniq >> np.uint16(i)) & _ONE).astype(np.float64)
        dec[:, i] = _LO[i] + (_HI[i] - _LO[i]) * bit
    n_rt = int(np.count_nonzero(dec != pal[uniq, :9]))
    print("[S1] 编码↔系数 双射自检：%d 种里 %d 个不一致 %s"
          % (K, n_rt, "✅" if n_rt == 0 else "❌"))

    # ---- ④ A/B of the three kernels over 20 iterations ----
    flat = _find_flat_kernel()
    srcf = srcDiv.reshape(-1)
    init = np.array(lamN.reshape(-1), copy=True)
    bufA = init.copy()
    bufB = init.copy()
    f32 = np.ascontiguousarray(f_cells.astype(np.int32))

    def _reset():
        bufA[:] = init
        bufB[:] = init

    # baseline (production kernel, int64 f_cells, as-is)
    flat(f_cells, bufA, bufB, srcf, c9, om, A, B, NS, NZ, max(1, warm), thr, desc_y)
    _reset()
    t0 = time.perf_counter()
    flat(f_cells, bufA, bufB, srcf, c9, om, A, B, NS, NZ, rounds, thr, desc_y)
    ms_base = (time.perf_counter() - t0) * 1000.0 / rounds
    base_res = bufB.copy()

    # P: palette + int32 f_cells
    _iter_palette(f32, bufA, bufB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd,
                  om, A, B, NS, NZ, max(1, warm), thr)
    _reset()
    t0 = time.perf_counter()
    _iter_palette(f32, bufA, bufB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd,
                  om, A, B, NS, NZ, rounds, thr)
    ms_pal = (time.perf_counter() - t0) * 1000.0 / rounds
    d_pal = _diffstat(bufB, base_res)

    # D: arithmetic decode + int32 f_cells
    _iter_decode(f32, bufA, bufB, srcf, code, om, A, B, NS, NZ, max(1, warm), thr)
    _reset()
    t0 = time.perf_counter()
    _iter_decode(f32, bufA, bufB, srcf, code, om, A, B, NS, NZ, rounds, thr)
    ms_dec = (time.perf_counter() - t0) * 1000.0 / rounds
    d_dec = _diffstat(bufB, base_res)

    # ---- ⑤ print ----
    print("[S1] 20 轮 max|Δλ|：palette=%r（%s 格）  decode=%r（%s 格）"
          % (d_pal[0], f"{d_pal[1]:,}", d_dec[0], f"{d_dec[1]:,}"))
    print("[S1] ms/轮：现核=%.1f  palette=%.1f（%.2f×）  decode=%.1f（%.2f×）"
          % (ms_base, ms_pal, ms_base / ms_pal, ms_dec, ms_base / ms_dec))
    print("[S1] 外推 %d 轮：现核=%.1f s  palette=%.1f s  decode=%.1f s"
          % (iters_total, ms_base * iters_total / 1000.0,
             ms_pal * iters_total / 1000.0, ms_dec * iters_total / 1000.0))
    print("[S1] 编码 %.1f s  去重 %.1f s  探针总计 %.1f s"
          % (dt_enc, dt_uniq, time.time() - t_all))

    res = dict(K=K, bad=sum(d[5] for d in dom), rt=n_rt,
               maxdiff_pal=d_pal[0], ndiff_pal=d_pal[1],
               maxdiff_dec=d_dec[0], ndiff_dec=d_dec[1],
               ms_base=ms_base, ms_pal=ms_pal, ms_dec=ms_dec,
               iters_total=iters_total)

    if exit_after is None:
        exit_after = os.environ.get("LIWANWIND_PALETTE_PROBE_EXIT", "0").strip() == "1"
    sys.stdout.flush()
    if exit_after:
        print("[S1] PROBE DONE")
        sys.stdout.flush()
        raise SystemExit(0)
    return res


def _diffstat(a, b):
    d = a - b
    m = float(np.max(np.abs(d)))
    nd = int(np.count_nonzero(d))
    del d
    return m, nd


# ===========================================================================
# Small-grid self-test (does not depend on the engine, does not touch H2)
# ===========================================================================
def _selftest():
    rng = np.random.default_rng(20261022)
    nx, ny, nz = 12, 10, 6
    n3 = nx * ny * nz
    ii, jj, kk = np.meshgrid(np.arange(nx), np.arange(ny), np.arange(nz),
                             indexing="ij")
    act = ((ii >= 1) & (ii < nx - 1) & (jj >= 1) & (jj < ny - 1)
           & (kk >= 1) & (kk < nz - 1))
    f_cells = (((ii * ny + jj) * nz + kk)[act]).astype(np.int64)

    c9 = np.empty((n3, 9), dtype=np.float64)
    for i in range(6):
        c9[:, i] = rng.integers(0, 2, n3).astype(np.float64)
    for i in range(6, 9):
        c9[:, i] = 0.5 + 0.5 * rng.integers(0, 2, n3).astype(np.float64)

    lam0 = (rng.standard_normal(n3) * 0.01).reshape(nx, ny, nz)
    src = (rng.standard_normal(n3) * 0.1).reshape(nx, ny, nz)
    res = run_probe(f_cells, lam0, lam0.copy(), src, c9,
                    om=1.98, A=1.0, B=25.0, NS=ny * nz, NZ=nz,
                    max_iter=5, thr=0.0, desc_y=False,
                    rounds=5, warm=1, iters_total=5, exit_after=False)
    ok = (res["bad"] == 0 and res["rt"] == 0
          and res["maxdiff_pal"] == 0.0 and res["maxdiff_dec"] == 0.0)
    print("[selftest] %s（K=%d bad=%d rt=%d Δpal=%r Δdec=%r）"
          % ("PASS" if ok else "FAIL", res["K"], res["bad"], res["rt"],
             res["maxdiff_pal"], res["maxdiff_dec"]))
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print("用法: python -X utf8 probe_palette.py --selftest")
    raise SystemExit(2)
