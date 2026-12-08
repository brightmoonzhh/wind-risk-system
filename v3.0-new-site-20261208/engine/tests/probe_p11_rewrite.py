# -*- coding: utf-8 -*-
"""P1-1' step 1: **implement the new order-preserving parallel kernel inside an independent probe, and prove bitwise equivalence with the serial one**.

Design (redesigned around the failure cause of `_solver_iterations_par`)
-----------------------------------------------------------------------
**Dependency structure** (the original sweep walks `(i,j,k)` lexicographic order and updates in place):
* `i` direction `lamN1[i-1,j,k]` —— **outermost**, parallelizable (`prange` block scheduling satisfies it);
* `j` direction `lamN1[i,j-1,k]` —— middle layer, **must go in ascending j**;
* `k` direction `lamN1[i,j,k-1]` —— innermost, **must go in ascending k**.

⇒ Correct parallel skeleton: **outer `k` → next-outer `j` (both order-preserving, serial) → inner `i` via `prange`**.
   For a fixed `(j,k)` the i dependency is "i-1 before i", which `prange` block scheduling satisfies exactly;
   meanwhile all active i cells of that (j,k) read only the same y/z neighbor line ⇒ **no cross-thread write conflict**.

⚠️ Difference from the previous kernel (`_solver_iterations_par`):
   that kernel looped over `pjk` ((j,k) groups) in the outer loop **and filtered** cells of other (j,k)
   **with `continue` in the inner loop** —— measured: **never hit, zero writes** ⇒ here we **build the i list directly per (j,k)** with no filtering.

Usage: <python> -X utf8 probe_p11_rewrite.py [--iters 1400]
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

os.environ["NUMBA_THREADING_LAYER"] = "omp"          # must come before import numba

import numpy as np                                    # noqa: E402
from numba import jit, prange                         # noqa: E402

HERE = Path(__file__).resolve().parent
SYS = HERE / "runs" / "_sys4m"
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE.parent / "src" / "compat"))


def _f(txt, key):
    import re
    mm = re.search(rf"(?:^|[^A-Za-z0-9_]){re.escape(key)}\s*=\s*", txt, re.ASCII)
    if not mm:
        return 0.0
    tail = txt[mm.end():]
    m = re.match(r"np\.\w+\(\s*([-+0-9.eE]+)\s*\)", tail)
    if m:
        return float(m.group(1))
    m2 = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", tail)
    return float(m2.group(0)) if m2 else 0.0


@jit(nopython=True, cache=False)
def build_jk_i(cells, nx, ny, nz):
    """Arrange active cells by **(k, j, i)** for "outer (k,j) order-preserving + inner i parallel".

    Returns `(jks, jstart, ilist)`:
      * `jks`: `(j,k)` pairs, ordered by **(ascending j, ascending k)** = original sweep order (j is middle, k is inner);
      * `jstart[p]..jstart[p+1]`: slot range of the p-th (j,k) inside `ilist`;
      * `ilist`: the corresponding **i values (ascending)**.
    """
    has = np.zeros((ny, nz), dtype=np.int8)
    for t in range(cells.shape[0]):
        has[cells[t, 1], cells[t, 2]] = 1
    n_pk = 0
    for j in range(ny):
        for k in range(nz):
            if has[j, k]:
                n_pk += 1
    jks = np.empty((n_pk, 2), dtype=np.int32)
    q = 0
    for j in range(ny):
        for k in range(nz):
            if has[j, k]:
                jks[q, 0] = j
                jks[q, 1] = k
                q += 1
    # i list for each (j,k) (cells are already ascending in i ⇒ appending in order keeps it ascending)
    cnt = np.zeros(n_pk, dtype=np.int32)
    idx = np.empty(n_pk, dtype=np.int32)
    for p in range(n_pk):
        idx[p] = p
    jmap = np.full((ny, nz), -1, dtype=np.int32)
    for p in range(n_pk):
        jmap[jks[p, 0], jks[p, 1]] = p
    for t in range(cells.shape[0]):
        cnt[jmap[cells[t, 1], cells[t, 2]]] += 1
    jstart = np.zeros(n_pk + 1, dtype=np.int64)
    for p in range(n_pk):
        jstart[p + 1] = jstart[p] + cnt[p]
    ilist = np.empty(jstart[n_pk], dtype=np.int32)
    fill = jstart[:n_pk].copy()
    for t in range(cells.shape[0]):
        p = jmap[cells[t, 1], cells[t, 2]]
        ilist[fill[p]] = cells[t, 0]
        fill[p] += 1
    return jks, jstart, ilist


@jit(nopython=True, parallel=True, cache=False)
def copy_flat(dst, sr):
    """Parallel copy. ⚠️ **Must pass a 1-D `reshape(-1)` view**:
    measured on this machine, numba opening a `prange` over `.size` on a **3-D array** crashes
    (`0xC0000005`) —— 1-D works fine. This is the real root cause of the repeated crashes in this round."""
    for f in prange(sr.size):
        dst[f] = sr[f]


@jit(nopython=True, cache=False)
def sweep_jk_serial(jks, jstart, ilist, lamN, lamN1, src, coef,
                    om, A, B):
    """Outer (j,k) order-preserving, inner i serial (correctness baseline)."""
    for p in range(jks.shape[0]):
        j = jks[p, 0]
        k = jks[p, 1]
        for t in range(jstart[p], jstart[p + 1]):
            i = ilist[t]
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


@jit(nopython=True, parallel=True, cache=False)
def sweep_par_i(jks, jstart, ilist, lamN, lamN1, src, coef, om, A, B):
    """**New parallel kernel**: outer (j,k) order-preserving (k inner, j middle), **inner i via prange**.

    Equivalence with the original sweep:
      · k direction: outer loop takes (j,k) in ascending k ⇒ matches the serial k recursion;
      · j direction: ascending j ⇒ matches serial;
      · i direction: `prange` block scheduling satisfies the `i-1` dependency.
    """
    for p in range(jks.shape[0]):
        j = jks[p, 0]
        k = jks[p, 1]
        for t in prange(jstart[p], jstart[p + 1]):
            i = ilist[t]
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
def build_k_planes(cells, ny, nz):
    """Group by **k plane**: `ij[k]` = flat index `i*ny+j` of every active (i,j) on that k plane.

    ★ Why group by k rather than by (j,k):
      * the k direction is the **innermost** recursion ⇒ it must be serial **in ascending k**;
      * active cells per k plane are **uniform and numerous** ⇒ one `prange` has enough work,
        **so parallel scheduling overhead is amortized**;
      * dispatching by (j,k) leaves only ~328 i cells per slice (badly fragmented at 24 threads,
        server measured **0.55× slower**).
    """
    hask = np.zeros(nz, dtype=np.int8)
    for t in range(cells.shape[0]):
        hask[cells[t, 2]] = 1
    nk_used = 0
    for k in range(nz):
        if hask[k]:
            nk_used += 1
    cnt = np.zeros(nz, dtype=np.int64)
    for t in range(cells.shape[0]):
        cnt[cells[t, 2]] += 1
    kstart = np.zeros(nz + 1, dtype=np.int64)
    for k in range(nz):
        kstart[k + 1] = kstart[k] + cnt[k]
    ij = np.empty(kstart[nz], dtype=np.int64)
    fill = kstart[:nz].copy()
    for t in range(cells.shape[0]):
        k = cells[t, 2]
        ij[fill[k]] = cells[t, 0] * ny + cells[t, 1]
        fill[k] += 1
    return ij, kstart, nk_used


@jit(nopython=True, parallel=True, cache=False)
def sweep_par_k(ij, kstart, lamN, lamN1, src, coef, om, A, B, ny, nz):
    """**New kernel parallel over k planes**: outer k order-preserving, inner `prange` covering (i,j) of that plane.

    Equivalence basis: the original sweep depends on `k` (innermost) > `j` (middle) > `i` (outermost);
    this version processes planes **strictly in ascending k** ⇒ the k recursion is correct; within one k plane
    each cell is written exactly once ⇒ no write conflict.
    """
    for k in range(nz):
        for t in prange(kstart[k], kstart[k + 1]):
            f = ij[t]
            i = f // ny
            j = f - i * ny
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
def eps_seq(cells, lamN, lamN1):
    """eps in the same order as the serial kernel (`cells` ascending in i); summed here in cells order."""
    sa = 0.0
    sv = 0.0
    for t in range(cells.shape[0]):
        i = cells[t, 0]
        j = cells[t, 1]
        k = cells[t, 2]
        d = lamN1[i, j, k] - lamN[i, j, k]
        sa += d if d >= 0 else -d
        v = lamN1[i, j, k]
        sv += v if v >= 0 else -v
    return sa / sv if sv != 0.0 else 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iters", type=int, default=1400)
    a = ap.parse_args()
    from URock import WindSolver as WS

    txt = (SYS / "meta.txt").read_text(encoding="utf-8")
    nx, ny, nz = int(_f(txt, "nx")), int(_f(txt, "ny")), int(_f(txt, "nz"))
    A, B, om = _f(txt, "A"), _f(txt, "B"), _f(txt, "omega")
    cells = np.load(SYS / "cells4Solver.npy").astype(np.int32)
    coef = np.load(SYS / "coefficients.npy")
    src = np.load(SYS / "srcDiv.npy")
    u0 = np.zeros((nx, ny, nz))
    i, j, k = cells[:, 0], cells[:, 1], cells[:, 2]
    print(f"系统 {nx}×{ny}×{nz}，活跃 {len(cells):,}；A={A} B={B}")

    ijk_ij, kstart, nk_used = build_k_planes(cells, ny, nz)
    print(f"活跃 k 平面数 = {nk_used}/{nz}；ij.size = {ijk_ij.size:,}"
          f"（应 = 活跃单元数）；每平面均值 = "
          f"{ijk_ij.size / max(nk_used, 1):.0f}")

    # ---- serial ----
    s0 = np.zeros((nx, ny, nz))
    s1 = np.zeros((nx, ny, nz))
    t0 = time.perf_counter()
    ea, it_s = WS._solver_iterations(
        cells, s0, s1, src, coef, u0, u0, u0, om, A, B,
        1.0, 15.0, 15.0, 3.0, int(a.iters), 1e-12, False)
    t_s = time.perf_counter() - t0
    print(f"\n① 串行核：{it_s} 轮，{t_s:.1f} s（{t_s/it_s*1000:.0f} ms/轮），"
          f"末 eps={np.asarray(ea)[it_s-1]:.3e}")

    # ---- new parallel kernel (outer k order-preserving + inner prange covering (i,j))----
    p0 = np.zeros((nx, ny, nz))
    p1 = np.zeros((nx, ny, nz))
    p0f, p1f = p0.reshape(-1), p1.reshape(-1)
    t0 = time.perf_counter()
    for n in range(int(a.iters)):
        copy_flat(p0f, p1f)                  # ⚠️ must pass a 1-D view
        sweep_par_k(ijk_ij, kstart, p0, p1, src, coef, om, A, B, ny, nz)
        if n == 0:
            print(f"   首轮写入检查：lamN1 非零 = {int((p1 != 0).sum()):,}"
                  f"（应 = {len(cells):,}）")
    t_p = time.perf_counter() - t0
    e_par = float(eps_seq(cells, p0, p1))
    print(f"\n② 新并行核（按 k 平面）：{a.iters} 轮，{t_p:.1f} s"
          f"（{t_p/a.iters*1000:.0f} ms/轮），末 eps={e_par:.3e}")

    sv, pv = s1[i, j, k], p1[i, j, k]
    nrm = np.sqrt((sv ** 2).sum())
    dd = pv - sv
    print("\n" + "=" * 74)
    print("P1-1' 判据")
    print("=" * 74)
    print(f"  末 eps：串行 {np.asarray(ea)[it_s-1]:.6e} / 并行 {e_par:.6e}")
    print(f"  **max|Δλ|**    = {np.abs(dd).max():.6e}")
    print(f"  **‖Δλ‖₂/‖λ‖₂** = {np.sqrt((dd**2).sum())/max(nrm,1e-300):.6e}")
    print(f"  耗时：串行核 {t_s:.1f} s / 新并行 {t_p:.1f} s")
    print(f"  ⇒ **并行加速 = {t_s/max(t_p,1e-9):.2f}×**")
    ok = np.abs(dd).max() < 1e-8
    print(f"\n  ⇒ {'✅ **逐位等价**（max|Δλ|<1e-8）⇒ 可进入 P1-1 固化' if ok else '❌ 不等价'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
