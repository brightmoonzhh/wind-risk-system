# -*- coding: utf-8 -*-
"""W26 probe: red-black SOR vs lexicographic Gauss-Seidel.

Pure synthetic 3D 7-point stencil; no engine, no H2.
Small grid (86 x 98 x 32) for a quick, crash-free run.
A = 1.0 (x/y same mesh), B = 25.0 (mesh=15, dz=3).
"""
import math
import os
import time

import numpy as np
from numba import jit, prange, set_num_threads, get_num_threads

NX, NY, NZ = 86, 98, 32
NS = NY * NZ
A = 1.0
B = 25.0
DEN = 2.0 * (1.0 + A + B)
OM = 1.977


@jit(nopython=True)
def gs_serial(lam, src, n, max_rounds, thr):
    eps = 1.0
    for it in range(max_rounds):
        s_abs = 0.0
        s_val = 0.0
        for f in range(n):
            old = lam[f]
            val = OM * ((src[f] + (
                lam[f + NS] + lam[f - NS] + A * (lam[f + NZ] + lam[f - NZ])
                + B * (lam[f + 1] + lam[f - 1]))) / DEN) + (1.0 - OM) * old
            lam[f] = val
            s_abs += math.fabs(val - old)
            s_val += math.fabs(val)
        eps = s_abs / s_val
        if eps < thr:
            return it + 1, eps
    return max_rounds, eps


@jit(nopython=True)
def rb_serial_step(lam, src, idx, cnt):
    s_abs = 0.0
    s_val = 0.0
    for t in range(cnt):
        f = idx[t]
        old = lam[f]
        val = OM * ((src[f] + (
            lam[f + NS] + lam[f - NS] + A * (lam[f + NZ] + lam[f - NZ])
            + B * (lam[f + 1] + lam[f - 1]))) / DEN) + (1.0 - OM) * old
        lam[f] = val
        s_abs += math.fabs(val - old)
        s_val += math.fabs(val)
    return s_abs, s_val


@jit(nopython=True, parallel=True)
def rb_par_step(lam, src, idx, cnt):
    s_abs = 0.0
    s_val = 0.0
    for t in prange(cnt):
        f = idx[t]
        old = lam[f]
        val = OM * ((src[f] + (
            lam[f + NS] + lam[f - NS] + A * (lam[f + NZ] + lam[f - NZ])
            + B * (lam[f + 1] + lam[f - 1]))) / DEN) + (1.0 - OM) * old
        lam[f] = val
        s_abs += math.fabs(val - old)
        s_val += math.fabs(val)
    return s_abs, s_val


def rb_run(lam, src, red, black, max_rounds, thr, par):
    step = rb_par_step if par else rb_serial_step
    eps = 1.0
    it = 0
    while it < max_rounds:
        it += 1
        a1, v1 = step(lam, src, red, red.size)
        a2, v2 = step(lam, src, black, black.size)
        eps = (a1 + a2) / (v1 + v2)
        if eps < thr:
            return it, eps
    return max_rounds, eps


def main():
    n = NX * NY * NZ
    rng = np.random.default_rng(7)
    src = np.zeros(n, dtype=np.float64)
    lam0 = rng.random(n) * 0.001
    thr = 1e-4
    mr = 4000

    ii, jj, kk = np.meshgrid(np.arange(NX), np.arange(NY), np.arange(NZ),
                             indexing="ij")
    par = ((ii + jj + kk) & 1).reshape(-1)
    red = np.nonzero(par == 0)[0].astype(np.int64)
    black = np.nonzero(par == 1)[0].astype(np.int64)
    print("cells=%d red=%d black=%d" % (n, red.size, black.size), flush=True)

    lam = lam0.copy()
    t0 = time.perf_counter()
    r1, e1 = gs_serial(lam, src, n, mr, thr)
    t1 = time.perf_counter()

    lam = lam0.copy()
    t2 = time.perf_counter()
    r2, e2 = rb_run(lam, src, red, black, mr, thr, False)
    t3 = time.perf_counter()

    nth = os.environ.get("NUMBA_NUM_THREADS")
    if nth:
        set_num_threads(int(nth))
    print("threads=%d" % get_num_threads(), flush=True)
    lam = lam0.copy()
    t4 = time.perf_counter()
    r3, e3 = rb_run(lam, src, red, black, mr, thr, True)
    t5 = time.perf_counter()

    print("=" * 72)
    print("GS   serial  : %5d rounds %8.3f s %7.3f ms/r eps=%.3e"
          % (r1, t1 - t0, 1000 * (t1 - t0) / r1, e1))
    print("RB   serial  : %5d rounds %8.3f s %7.3f ms/r eps=%.3e"
          % (r2, t3 - t2, 1000 * (t3 - t2) / max(r2, 1), e2))
    print("RB   parallel: %5d rounds %8.3f s %7.3f ms/r eps=%.3e"
          % (r3, t5 - t4, 1000 * (t5 - t4) / max(r3, 1), e3))
    if r3:
        print("rounds ratio RB/GS = %.2f" % (r3 / max(r1, 1)))
        print("per-round speedup (RB serial -> parallel) = %.2fx"
              % ((1000 * (t3 - t2) / max(r2, 1))
                 / (1000 * (t5 - t4) / max(r3, 1))))


if __name__ == "__main__":
    main()
