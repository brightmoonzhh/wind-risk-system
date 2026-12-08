# -*- coding: utf-8 -*-
"""【S1】求解器系数**调色板**可行性探针（只读、只测；不写盘、不碰 H2、不用 prange）

问题
----
`solver()` 里 `coefficients` 是 **(nx,ny,nz,9) float64 = 2.73 GB**（15 m
37,879,416 格 × 72 B）。内核每轮要把活跃单元（33.97 M）的 9 个系数全读一遍
⇒ **每轮 ≈2.45 GB**，占每轮总流量（4.15 GB）的 60%。

而源码事实（`build_coefficients` 末尾）：9 个数组**只可能取 {0,1} 或 {0.5,1}**
⇒ 去重后最多 **2⁶·2³ = 512** 种 ⇒ 每格只要 9 bit，按 `uint16` 存是 68 MB。

本探针在**真实 15 m 数据已就位的那一刻**（`solver()` 内 coefficients/srcDiv/λ
都在内存）测三件事：

  ① 活跃单元上 9 元组去重后的**种数 K**（判定线：K ≤ 512）
  ② 20 轮「现核」vs「调色板核」的 **max|Δλ|**（判定线：= 0，逐位相同）
  ③ 两核**单轮耗时**（判定线：≥1.8×，即 ≤418 ms/轮）

另外多测一种**更省流量的编码形态**（见下），避免"因为挑了较慢的那种而误杀 W7"。

两种编码形态（都**按构造逐位等价**）
------------------------------------
  P（palette）：`code[f]` = 9 bit 打包；`palette[code]` 存 (c0..c8, den)，
                10 张长度为 K 的小表（各 ≤4 KB，常驻 L1）——本文件按列拆成
                p0..p8 + pd 十个一维数组，避免每格一次 80 B 行读。
  D（decode）： 不查表，直接从 bit **算术还原**：
                c0..c5 = float(bit)；c6..c8 = 0.5 + 0.5*float(bit)。
                0.5/1.0 都是精确 double ⇒ 还原值与原存值逐位相同。

  `den = 2. * (c6 + A*c7 + B*c8)` 在 P 里**按原运算序**预计算；D 里每格现算。
  两种写法都产出**同一个 double**，再去除 ⇒ 与生产核逐位相同。

本文件只被 `WindSolver.solver()` 在 `LIWANWIND_PALETTE_PROBE=1` 时调用；
也可以直接单跑（小网格自检）：`python -X utf8 probe_palette.py --selftest`。
"""
from __future__ import annotations

import math
import os
import sys
import time
from pathlib import Path

import numpy as np
from numba import jit

# 系数值域：下标 0..5 取 {0,1}；6..8 取 {0.5,1}（源码 build_coefficients 末尾）
_LO = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5, 0.5, 0.5)
_HI = (1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0)
_ONE = np.uint16(1)


# ===========================================================================
# 两个实验核：与生产核 `_solver_iterations_flat` **表达式逐字对应**
#   只把"系数从哪读"换掉：c9[f, i] → p_i[code[f]] 或 由 bit 还原。
#   · 生产核里 descending_y 的两个分支**文本完全相同**（方向已编码在
#     `f_cells` 的顺序里，见 WindSolver.py:112-135），故这里只留一个循环。
#   · eps 归约**融合进扫描循环**（W7-3 预演）：某格刚更新完，
#     `lamN1f[f]` 是新值、`lamNf[f]` 仍是旧值，累加顺序 t=0..n-1 不变。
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
# 取生产核（进程内已 import 的那个；单跑时从 engine/src 导入）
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
# 主探针
# ===========================================================================
def run_probe(f_cells, lamN, lamN1, srcDiv, c9, om, A, B, NS, NZ,
              max_iter, thr, desc_y, rounds=20, warm=2, iters_total=950,
              exit_after=None):
    """在真实 solver() 现场测调色板可行性。返回 dict（自检用）。"""
    t_all = time.time()
    n3, ncols = c9.shape
    n = int(f_cells.shape[0])
    print("[S1] 网格 n3=%s  活跃 n=%s  列数=%d" % (f"{n3:,}", f"{n:,}", ncols))
    print("[S1] A=%r B=%r om=%r NS=%d NZ=%d thr=%r 轮数=%d"
          % (A, B, om, NS, NZ, thr, rounds))

    # ---- ① 编码 + 值域核实（只对活跃单元：内核只读活跃单元的系数）----
    t0 = time.time()
    code = np.zeros(n, dtype=np.uint16)
    dom = []
    for i in range(9):
        v = c9[f_cells, i]                       # 33.97 M 个 float64（按 f 升序 ⇒ 近似顺序）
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

    # ---- ② 去重种数 ----
    t0 = time.time()
    uniq, first_t = np.unique(code, return_index=True)
    dt_uniq = time.time() - t0
    K = int(uniq.size)
    print("[S1] 9 元组种数 K = %d（上限 512 = 2^6·2^3）%s"
          % (K, "  ✅" if K <= 512 else "  ❌ 超上限"))

    # ---- ③ palette（按列拆成一维小表；按**原始 9bit 码**直接定址，未用槽位恒 0）----
    rep_f = f_cells[first_t]
    pal = np.zeros((512, 10), dtype=np.float64)
    pal[uniq, :9] = c9[rep_f, :]
    pal[uniq, 9] = 2.0 * (pal[uniq, 6] + A * pal[uniq, 7] + B * pal[uniq, 8])
    p0, p1, p2, p3, p4, p5, p6, p7, p8, pd = (
        np.ascontiguousarray(pal[:, i]) for i in range(10))

    # 编码↔系数 双射自检（逐种比对：由 bit 还原的值 == 原存值）
    dec = np.empty((K, 9), dtype=np.float64)
    for i in range(9):
        bit = ((uniq >> np.uint16(i)) & _ONE).astype(np.float64)
        dec[:, i] = _LO[i] + (_HI[i] - _LO[i]) * bit
    n_rt = int(np.count_nonzero(dec != pal[uniq, :9]))
    print("[S1] 编码↔系数 双射自检：%d 种里 %d 个不一致 %s"
          % (K, n_rt, "✅" if n_rt == 0 else "❌"))

    # ---- ④ 三核 20 轮 A/B ----
    flat = _find_flat_kernel()
    srcf = srcDiv.reshape(-1)
    init = np.array(lamN.reshape(-1), copy=True)
    bufA = init.copy()
    bufB = init.copy()
    f32 = np.ascontiguousarray(f_cells.astype(np.int32))

    def _reset():
        bufA[:] = init
        bufB[:] = init

    # 基线（生产核，int64 f_cells，原样）
    flat(f_cells, bufA, bufB, srcf, c9, om, A, B, NS, NZ, max(1, warm), thr, desc_y)
    _reset()
    t0 = time.perf_counter()
    flat(f_cells, bufA, bufB, srcf, c9, om, A, B, NS, NZ, rounds, thr, desc_y)
    ms_base = (time.perf_counter() - t0) * 1000.0 / rounds
    base_res = bufB.copy()

    # P：palette + int32 f_cells
    _iter_palette(f32, bufA, bufB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd,
                  om, A, B, NS, NZ, max(1, warm), thr)
    _reset()
    t0 = time.perf_counter()
    _iter_palette(f32, bufA, bufB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd,
                  om, A, B, NS, NZ, rounds, thr)
    ms_pal = (time.perf_counter() - t0) * 1000.0 / rounds
    d_pal = _diffstat(bufB, base_res)

    # D：算术解码 + int32 f_cells
    _iter_decode(f32, bufA, bufB, srcf, code, om, A, B, NS, NZ, max(1, warm), thr)
    _reset()
    t0 = time.perf_counter()
    _iter_decode(f32, bufA, bufB, srcf, code, om, A, B, NS, NZ, rounds, thr)
    ms_dec = (time.perf_counter() - t0) * 1000.0 / rounds
    d_dec = _diffstat(bufB, base_res)

    # ---- ⑤ 打印 ----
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
# 小网格自检（不依赖引擎、不碰 H2）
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
