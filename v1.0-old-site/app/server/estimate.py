"""计算量 / 耗时 / 内存的**估算模型**（新站前端"预计时间"用）。

## 标定数据（全部是服务器上的实测，dz=3 / cap=150）

| 水平分辨率 | 3D 单元数 | 实测耗时（引擎） | 峰值内存 | 来源 |
|---|---|---|---|---|
| 20 m | 23,459,438 | **≈500 s** | — | 2026-10-28 站点任务 `9df296efc7b8`：job 总 525.7 s（含建栅格 ~25 s） |
| 15 m | 41,705,640 | **665 s** | ≈13 GB | `v15_prod1` 640 s（快）/ 706~715（慢）取中值 |
| 10 m | 93,837,753 | **1,363 s** | ≈24 GB | 2026-10-27 10 m 试跑（引擎 1,362.9 s + 栅格 39 s） |

**为什么不用单一线性式**：几何/初始化链有固定开销（约 200~300 s 与格数无关），
所以 20 m 并不落在 15→10 m 的直线上（实测 526 s vs 线性外推 406 s）。
这里改为**在"3D 单元数 → 秒"上做分段线性插值**（三点定标），两端按端段斜率外推。

建栅格耗时另算：`15 s + 0.03 s × 每千个规划格`（20/15/10 m 分别 ≈25/32/54 s，实测 25/30/39）。

⚠️ 仍是**估算**：实测散布很大——求解器有"双峰"（同配置 640~715 s）、轮数 642~921 不等，
而且封顶越高层数越多、误差越大（实测 20 m/cap270 估 671 s、实际 495 s）。
**误差按 ±30% 理解**，界面也要这么标，不要当承诺。
"""

from __future__ import annotations

#: 标定点：(3D 单元数, 引擎秒数) —— dz=3 / cap=150 实测
_ANCHORS = (
    (23_459_438, 500.0),      # 20 m
    (41_705_640, 665.0),      # 15 m
    (93_837_753, 1363.0),     # 10 m
)

_GB_PER_MCELL = 0.25
_GB_BASE = 2.0

_REF_RES = 15.0
_REF_PLAN_CELLS = 579_245      # 15 m 凸包内规划格数（domain.json 实测）
_REF_LAYERS = 72               # cap 150 / dz 3（实测）
_REF_CAP = 150.0
_REF_DZ = 3.0

#: 只看耗时上限；内存上限改成**按当前可用内存动态算**（见 mem_limit_gb）
MAX_SECONDS = 45 * 60

#: 内存安全余量：留给站点服务、栅格/3D 导出、估算误差（±15%）、系统缓存抖动。
#: 实测：10 m/dz3 峰值 ≈24 GB，估算 25.5 GB（模型本身高约 6%），余量按 4 GB 取（用户 2026-10-28 指定：52 GB 机器 ⇒ 上限 ~47.6 GB）。
MEM_RESERVE_GB = 4.0


def mem_limit_gb() -> tuple[float, float]:
    """返回 (允许上限 GB, 当前可用 GB)。

    规则：`上限 = 可用内存 − MEM_RESERVE_GB（4 GB）`，上限不超过 52 GB。
    52 GB 机器的典型值：可用 ~51.6 GB ⇒ 上限 **~47.6 GB**
    （34 GB 是早先手写的值；12 GB 余量 → 39.6 GB；6 GB → 45.6 GB；现 4 GB ⇒ ~47.6 GB）。
    """
    try:
        from . import config                    # 作为 server.estimate 导入
    except ImportError:                         # 直接以脚本方式跑
        import config
    avail = float(config.available_ram_gb() or 0.0)
    if avail <= 0:                       # 取不到就按 48 GB 保守估
        avail = 48.0
    # 余量 4 GB：可用 51.6 GB ⇒ 上限 47.6 GB；可用只剩 3 GB ⇒ 上限 0
    upper = max(0.0, min(avail - MEM_RESERVE_GB, 52.0))
    return round(upper, 1), round(avail, 1)



def _engine_seconds(cells3d: float) -> float:
    """按标定点做分段线性插值（两端外推）。"""
    pts = _ANCHORS
    if cells3d <= pts[0][0]:
        (c0, s0), (c1, s1) = pts[0], pts[1]
        return s0 + (cells3d - c0) * (s1 - s0) / (c1 - c0)
    if cells3d >= pts[-1][0]:
        (c0, s0), (c1, s1) = pts[-2], pts[-1]
        return s1 + (cells3d - c1) * (s1 - s0) / (c1 - c0)
    for (c0, s0), (c1, s1) in zip(pts, pts[1:]):
        if c0 <= cells3d <= c1:
            return s0 + (cells3d - c0) * (s1 - s0) / (c1 - c0)
    return pts[-1][1]


def estimate(horizontal_res: float, vertical_res: float,
             height_cap: float, plan_cells_ref: int | None = None,
             layers_ref: int | None = None) -> dict:
    """返回 {plan_cells, layers, cells3d, seconds, mem_gb, feasible, reason}。"""
    plan0 = plan_cells_ref or _REF_PLAN_CELLS
    lay0 = layers_ref or _REF_LAYERS
    res = max(1.0, float(horizontal_res))
    dz = max(0.5, float(vertical_res))
    cap = max(1.0, float(height_cap))

    plan = plan0 * (_REF_RES / res) ** 2
    layers = max(1, int(round(lay0 * (cap / _REF_CAP) * (_REF_DZ / dz))))
    cells3d = plan * layers

    engine_s = _engine_seconds(cells3d)
    raster_s = 15.0 + 0.03 * (plan / 1000.0)
    seconds = engine_s + raster_s
    mem_gb = _GB_PER_MCELL * (cells3d / 1e6) + _GB_BASE

    limit_gb, avail_gb = mem_limit_gb()
    # 【2026-10-28】按用户要求**取消提交限制**：
    # `feasible` 恒为 True（前端不再禁用「开始计算」、后端不再 409），
    # 超限只作为 `warn` 提示（橙色），由用户自行决定。
    # 仍保留 `over_mem` / `over_time` 两个布尔量，方便排查"为什么会卡"。
    over_mem = mem_gb > limit_gb
    over_time = seconds > MAX_SECONDS
    warn = ""
    if over_mem:
        warn = (f"预计内存 {mem_gb:.0f} GB，超过建议上限 {limit_gb:.0f} GB"
                f"（可用 {avail_gb:.0f} GB，预留 {MEM_RESERVE_GB:.0f} GB）；"
                f"仍可提交，但可能触发交换/OOM")
    elif over_time:
        warn = (f"预计耗时 {seconds/60:.0f} 分钟，超过建议值 "
                f"{MAX_SECONDS//60} 分钟；仍可提交")
    reason = warn
    feasible = True

    return {
        "horizontal_res": res,
        "vertical_res": dz,
        "height_cap": cap,
        "plan_cells": int(round(plan)),
        "layers": int(layers),
        "cells3d": int(round(cells3d)),
        "seconds": int(round(seconds)),
        "engine_seconds": int(round(engine_s)),
        "raster_seconds": int(round(raster_s)),
        "mem_gb": round(mem_gb, 1),
        "mem_limit_gb": limit_gb,
        "ram_available_gb": avail_gb,
        "over_mem": over_mem,
        "over_time": over_time,
        "warn": warn,
        "feasible": feasible,
        "reason": reason,
        "note": "估算值：20/15/10 m 三点实测标定；误差约 ±30%",
    }
