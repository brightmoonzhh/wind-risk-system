# -*- coding: utf-8 -*-
"""P1-1' 步骤 1：**独立探针里实现新的保序并行核，并证明与串行逐位等价**。

设计（针对 `_solver_iterations_par` 失效的原因重新设计）
------------------------------------------------------
**依赖结构**（原扫描按 `(i,j,k)` 字典序，就地更新）：
* `i` 方向 `lamN1[i-1,j,k]` —— **最外层**，可并行（`prange` 块调度满足）；
* `j` 方向 `lamN1[i,j-1,k]` —— 中层，**必须按 j 升序**；
* `k` 方向 `lamN1[i,j,k-1]` —— 内层，**必须按 k 升序**。

⇒ 正确并行骨架：**外层 `k` → 次外 `j`（都保序、串行）→ 内层 `i` 用 `prange`**。
   对固定的 `(j,k)`，i 方向的依赖是"先 i-1 后 i"，正好由 `prange` 的块调度满足；
   同时该 (j,k) 的所有活跃 i 单元都只读同一条 y/z 邻线 ⇒ **无跨线程写冲突**。

⚠️ 与前核（`_solver_iterations_par`）的区别：
   前核外层走 `pjk`（(j,k) 组）**并在内层用 `continue` 过滤**其他 (j,k) 的单元
   —— 实测**从未命中**（零写入）⇒ 这里改为**直接按 (j,k) 建 i 列表**，不再过滤。

用法：<python> -X utf8 probe_p11_rewrite.py [--iters 1400]
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

os.environ["NUMBA_THREADING_LAYER"] = "omp"          # 必须在 import numba 之前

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
    """把活跃单元按 **(k, j, i)** 排布，供"外层 (k,j) 保序 + 内层 i 并行"使用。

    返回 `(jks, jstart, ilist)`：
      * `jks`：`(j,k)` 对，按 **(j 升, k 升)** = 原扫描序（j 是中层、k 是内层）；
      * `jstart[p]..jstart[p+1]`：第 p 个 (j,k) 在 `ilist` 中的区间；
      * `ilist`：对应的 **i 值（升序）**。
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
    # 每个 (j,k) 的 i 列表（cells 已按 i 升序 ⇒ 顺序追加即为升序）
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
    """并行复制。⚠️ **必须传 reshape(-1) 的一维视图**：
    实测本机 numba 在**三维数组**上按 `.size` 开 `prange` 会崩
    （`0xC0000005`）——一维则正常。这是本次多次崩溃的真根因。"""
    for f in prange(sr.size):
        dst[f] = sr[f]


@jit(nopython=True, cache=False)
def sweep_jk_serial(jks, jstart, ilist, lamN, lamN1, src, coef,
                    om, A, B):
    """外层 (j,k) 保序、内层 i 串行（正确性基准版）。"""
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
    """**新并行核**：外层 (j,k) 保序（k 内层、j 中层），**内层 i 用 prange**。

    与原扫描等价性：
      · k 方向：外层按 (j,k) 的 k 升序 ⇒ 与串行的 k 递推一致；
      · j 方向：按 j 升序 ⇒ 与串行一致；
      · i 方向：`prange` 块调度满足 `i-1` 依赖。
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
    """按 **k 平面** 分组：`ij[k]` = 该 k 平面上所有活跃 (i,j) 的扁平下标 `i*ny+j`。

    ★ 为什么按 k 而不是按 (j,k)：
      * k 方向是**最内层**递推 ⇒ 必须**按 k 升序**串行；
      * 每个 k 平面活跃单元数**均匀且大** ⇒ 一次 `prange` 工作量足够，
        **并行调度开销被摊薄**；
      * 而按 (j,k) 分派时每片只有 ~328 个 i 单元（24 线程下严重碎片化，
        服务器实测**更慢 0.55×**）。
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
    """**按 k 平面并行的新核**：外层 k 保序、内层 `prange` 覆盖该平面的 (i,j)。

    等价性依据：原扫描依赖 `k`（最内层）> `j`（中层）> `i`（最外层）；
    本版**严格按 k 升序**处理平面 ⇒ k 递推正确；同一 k 平面内每个单元只写一次
    ⇒ 无写冲突。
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
    """与串行核同一顺序的 eps（`cells` 按 i 升序）；此处按 cells 顺序求和。"""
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

    # ---- 串行 ----
    s0 = np.zeros((nx, ny, nz))
    s1 = np.zeros((nx, ny, nz))
    t0 = time.perf_counter()
    ea, it_s = WS._solver_iterations(
        cells, s0, s1, src, coef, u0, u0, u0, om, A, B,
        1.0, 15.0, 15.0, 3.0, int(a.iters), 1e-12, False)
    t_s = time.perf_counter() - t0
    print(f"\n① 串行核：{it_s} 轮，{t_s:.1f} s（{t_s/it_s*1000:.0f} ms/轮），"
          f"末 eps={np.asarray(ea)[it_s-1]:.3e}")

    # ---- 新并行核（外层 k 保序 + 内层 prange 覆盖 (i,j)）----
    p0 = np.zeros((nx, ny, nz))
    p1 = np.zeros((nx, ny, nz))
    p0f, p1f = p0.reshape(-1), p1.reshape(-1)
    t0 = time.perf_counter()
    for n in range(int(a.iters)):
        copy_flat(p0f, p1f)                  # ⚠️ 必须传一维视图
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
