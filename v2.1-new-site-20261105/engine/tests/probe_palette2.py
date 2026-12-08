# -*- coding: utf-8 -*-
"""【S1b】求解器 719.8 s 的**成本拆解**（只测时间 + 逐位比对，不改生产）

S1（probe_palette.py）已证伪"系数体量支配"：c9 流量 2.45 GB → 0.068 GB
（削 95%），墙钟只 741 → 642 ms（**1.15×**）。⇒ 剩下 642 ms 到底花在哪，必须拆开。

本探针在**同一份真实 15 m 数据**上跑 4 个核（都 20 轮，同一初值）：

  K1 `_k_pal`     copy + eps融合 + 除法        = S1 的调色板核（应 ≈642 ms）
  K2 `_k_nocopy`  **免拷贝** + eps融合 + 除法   ⇒ 省掉每轮 0.61 GB 的整数组复制
                 原理：扫描按平坦下标升序，**前向邻居（f+NS/f+NZ/f+1）本轮还没被写**
                 ⇒ 直接读 lamN1f 拿到旧值，与读 lamNf 逐位相同；旧值另用寄存器
                 `old` 保存（eps 与 (1-om)*old 都用它）。
                 ⚠️ 这是 A-2（2026-09-29 三维核"去拷贝"）的重新检验：
                    那次失败在三维索引核上；平坦核今天必须自己验一遍。
  K3 `_k_nodiv`   copy + eps融合 + **乘倒数**    ⇒ 量"每格一次 divsd"的代价
                 ⚠️ 数值不等价（仅计时用），打印 max|Δλ| 作为佐证
  K4 `_k_noeps`   copy + 除法 + **不累加 eps**   ⇒ 量 eps 归约的代价

判据（本步只看数据，不做决定）：
  · K2 vs K1 的 max|Δλ| = 0 ？→ 免拷贝是否逐位安全
  · 三项代价各占多少 ms → 决定还有没有值得做的 W7 变体
"""
from __future__ import annotations

import math
import os
import sys
import time
from pathlib import Path

import numpy as np
from numba import jit

_LO = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5, 0.5, 0.5)
_HI = (1.0,) * 9
_ONE = np.uint16(1)


# ---- K1：S1 的调色板核（copy + eps 融合 + 除法）---------------------------
@jit(nopython=True)
def _k_pal(f_cells, lamNf, lamN1f, srcf, code,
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


# ---- K2：免拷贝（前向邻居直接读 lamN1f，旧值放寄存器）--------------------
@jit(nopython=True)
def _k_nocopy(lamN1f, f_cells, srcf, code,
              p0, p1, p2, p3, p4, p5, p6, p7, p8, pd,
              om, A, B, NS, NZ, maxIterations, thresholdIterations):
    eps_history = np.zeros(2048)
    n_hist = 0
    iters = 0
    n = f_cells.shape[0]
    for _ in range(maxIterations):
        iters += 1
        s_abs = 0.0
        s_val = 0.0
        for t in range(n):
            f = f_cells[t]
            old = lamN1f[f]
            c = code[t]
            val = om * ((srcf[f] + (
                p0[c] * lamN1f[f + NS]
                + p1[c] * lamN1f[f - NS] + A * (
                    p2[c] * lamN1f[f + NZ]
                    + p3[c] * lamN1f[f - NZ]) + B * (
                    p4[c] * lamN1f[f + 1]
                    + p5[c] * lamN1f[f - 1]))) / pd[c]
            ) + (1 - om) * old
            lamN1f[f] = val
            s_abs += math.fabs(val - old)
            s_val += math.fabs(val)
        eps = s_abs / s_val
        if n_hist < eps_history.size:
            eps_history[n_hist] = eps
            n_hist += 1
        if eps < thresholdIterations:
            break
    return eps_history, iters


# ---- K3：除法 → 乘倒数（数值不等价，仅量代价）-----------------------------
@jit(nopython=True)
def _k_nodiv(f_cells, lamNf, lamN1f, srcf, code,
             p0, p1, p2, p3, p4, p5, p6, p7, p8, rp,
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
                    + p5[c] * lamN1f[f - 1])) * rp[c])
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


# ---- K4：copy + 除法，但不累加 eps（量 eps 归约代价）----------------------
@jit(nopython=True)
def _k_noeps(f_cells, lamNf, lamN1f, srcf, code,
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
        eps = 0.0
        if n_hist < eps_history.size:
            eps_history[n_hist] = eps
            n_hist += 1
        if eps < thresholdIterations:
            break
    return eps_history, iters


def _encode(c9, f_cells, n):
    code = np.zeros(n, dtype=np.uint16)
    for i in range(9):
        v = c9[f_cells, i]
        code |= np.left_shift((v != _LO[i]).astype(np.uint16), np.uint16(i))
        del v
    return code


def _ms(fn, args, rounds):
    t0 = time.perf_counter()
    fn(*args, rounds, _THRB[0])
    return (time.perf_counter() - t0) * 1000.0 / rounds


_THRB = [0.0]


def run_probe(f_cells, lamN, lamN1, srcDiv, c9, om, A, B, NS, NZ,
              max_iter, thr, desc_y, rounds=20, warm=2, iters_total=950,
              exit_after=None):
    t_all = time.time()
    _THRB[0] = float(thr)
    n3 = c9.shape[0]
    n = int(f_cells.shape[0])
    print("[S1b] 网格 n3=%s 活跃 n=%s  desc_y=%s  thr=%r"
          % (f"{n3:,}", f"{n:,}", bool(desc_y), thr))

    code = _encode(c9, f_cells, n)
    uniq, first_t = np.unique(code, return_index=True)
    K = int(uniq.size)
    rep_f = f_cells[first_t]
    pal = np.zeros((512, 10), dtype=np.float64)
    pal[uniq, :9] = c9[rep_f, :]
    pal[uniq, 9] = 2.0 * (pal[uniq, 6] + A * pal[uniq, 7] + B * pal[uniq, 8])
    p0, p1, p2, p3, p4, p5, p6, p7, p8, pd = (
        np.ascontiguousarray(pal[:, i]) for i in range(10))
    rp = np.zeros(512, dtype=np.float64)
    rp[uniq] = 1.0 / pal[uniq, 9]                   # 仅 K3 计时用
    f32 = np.ascontiguousarray(f_cells.astype(np.int32))
    print("[S1b] K=%d  f_cells int32=%.0f MB  code uint16=%.0f MB"
          % (K, f32.nbytes / 1048576, code.nbytes / 1048576))

    srcf = srcDiv.reshape(-1)
    init = np.array(lamN.reshape(-1), copy=True)
    tail = (om, A, B, NS, NZ)

    # K1
    bN, bB = init.copy(), init.copy()
    _k_pal(f32, bN, bB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd,
           *tail, max(1, warm), thr)
    bN[:] = init; bB[:] = init
    ms1 = _ms(_k_pal, (f32, bN, bB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd) + tail, rounds)
    res1 = bB.copy()

    # K2（免拷贝：只需要一个缓冲）
    bC = init.copy()
    _k_nocopy(bC, f32, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd, *tail, max(1, warm), thr)
    bC[:] = init
    ms2 = _ms(_k_nocopy, (bC, f32, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd) + tail, rounds)
    d2, n2 = _diffstat(bC, res1)

    # K3
    bN[:] = init; bB[:] = init
    _k_nodiv(f32, bN, bB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, rp, *tail, max(1, warm), thr)
    bN[:] = init; bB[:] = init
    ms3 = _ms(_k_nodiv, (f32, bN, bB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, rp) + tail, rounds)
    d3, n3d = _diffstat(bB, res1)

    # K4
    bN[:] = init; bB[:] = init
    _k_noeps(f32, bN, bB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd, *tail, max(1, warm), thr)
    bN[:] = init; bB[:] = init
    ms4 = _ms(_k_noeps, (f32, bN, bB, srcf, code, p0, p1, p2, p3, p4, p5, p6, p7, p8, pd) + tail, rounds)
    d4, n4 = _diffstat(bB, res1)

    print("[S1b] ┌ K1 copy+eps融合+div   %7.1f ms/轮" % ms1)
    print("[S1b] │ K2 免copy+eps融合+div %7.1f ms/轮  省 %6.1f ms（%.2f×）  max|Δλ| vs K1=%r（%s 格）"
          % (ms2, ms1 - ms2, ms1 / ms2, d2, f"{n2:,}"))
    print("[S1b] │ K3 copy+eps+乘倒数    %7.1f ms/轮  div 代价 %6.1f ms   max|Δλ| vs K1=%r（%s 格）"
          % (ms3, ms1 - ms3, d3, f"{n3d:,}"))
    print("[S1b] └ K4 copy+div 无eps     %7.1f ms/轮  eps 代价 %6.1f ms" % (ms4, ms1 - ms4))
    print("[S1b] 外推 %d 轮：K1=%.1f s  K2=%.1f s  K3=%.1f s（K3 数值不等价，仅参考）"
          % (iters_total, ms1 * iters_total / 1000, ms2 * iters_total / 1000,
             ms3 * iters_total / 1000))
    print("[S1b] 探针总计 %.1f s" % (time.time() - t_all))

    res = dict(K=K, ms1=ms1, ms2=ms2, ms3=ms3, ms4=ms4,
               d2=d2, n2=n2, d3=d3, n3d=n3d)
    if exit_after is None:
        exit_after = os.environ.get("LIWANWIND_PALETTE_PROBE_EXIT", "0").strip() == "1"
    sys.stdout.flush()
    if exit_after:
        print("[S1b] PROBE DONE")
        sys.stdout.flush()
        raise SystemExit(0)
    return res


def _diffstat(a, b):
    d = a - b
    m = float(np.max(np.abs(d)))
    nd = int(np.count_nonzero(d))
    del d
    return m, nd


def _selftest():
    """小网格自检：K1 与 K2 必须逐位相同（前提：f_cells 按平坦下标升序）。"""
    rng = np.random.default_rng(20261022)
    nx, ny, nz = 12, 10, 6
    n3 = nx * ny * nz
    ii, jj, kk = np.meshgrid(np.arange(nx), np.arange(ny), np.arange(nz),
                             indexing="ij")
    act = ((ii >= 1) & (ii < nx - 1) & (jj >= 1) & (jj < ny - 1)
           & (kk >= 1) & (kk < nz - 1))
    f_cells = (((ii * ny + jj) * nz + kk)[act]).astype(np.int64)
    assert np.all(np.diff(f_cells) > 0), "f_cells 不是升序"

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
    ok = (res["d2"] == 0.0)
    print("[selftest] %s（K2 vs K1 max|Δλ|=%r，%d 格）"
          % ("PASS" if ok else "FAIL", res["d2"], res["n2"]))
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print("用法: python -X utf8 probe_palette2.py --selftest")
    raise SystemExit(2)
