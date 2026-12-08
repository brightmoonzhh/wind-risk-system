"""**Estimation model** for compute load / duration / memory (used by the new site frontend for "estimated time").

## Calibration data (all measured on the server, dz=3 / cap=150)

| Horizontal resolution | 3D cell count | Measured duration (engine) | Peak memory | Source |
|---|---|---|---|---|
| 20 m | 23,459,438 | **≈500 s** | — | 2026-10-28 site job `9df296efc7b8`: job total 525.7 s (incl. raster ~25 s) |
| 15 m | 41,705,640 | **665 s** | ≈13 GB | `v15_prod1` 640 s (fast) / 706~715 (slow), median taken |
| 10 m | 93,837,753 | **1,363 s** | ≈24 GB | 2026-10-27 10 m trial run (engine 1,362.9 s + raster 39 s) |

**Why not a single linear formula**: the geometry/initialization chain has a fixed cost (~200~300 s,
independent of cell count), so 20 m does not fall on the 15→10 m line (measured 526 s vs 406 s from
linear extrapolation). Instead this does **piecewise linear interpolation on "3D cell count → seconds"**
(three calibration points), extrapolating past either end with the end segment's slope.

Raster time is counted separately: `15 s + 0.03 s × per thousand planning cells` (≈25/32/54 s for 20/15/10 m;
measured 25/30/39).

⚠️ Still an **estimate**: measured spread is large — the solver is "bimodal" (640~715 s for the same config),
rounds vary 642~921, and a higher cap means more layers and larger error (measured 20 m/cap270 estimated
671 s, actual 495 s). **Assume ±30% error**; the UI must say so too, not present it as a promise.
"""

from __future__ import annotations

#: Calibration points: (3D cell count, engine seconds) — measured at dz=3 / cap=150
_ANCHORS = (
    (23_459_438, 500.0),      # 20 m
    (41_705_640, 665.0),      # 15 m
    (93_837_753, 1363.0),     # 10 m
)

_GB_PER_MCELL = 0.25
_GB_BASE = 2.0

_REF_RES = 15.0
_REF_PLAN_CELLS = 579_245      # planning cells inside the 15 m hull (measured from domain.json)
_REF_LAYERS = 72               # cap 150 / dz 3 (measured)
_REF_CAP = 150.0
_REF_DZ = 3.0

#: Time limit only; the memory limit is instead computed **dynamically from currently free memory** (see mem_limit_gb)
MAX_SECONDS = 45 * 60

#: Memory safety margin: left for the site service, raster/3D export, estimation error (±15%), system cache jitter.
#: Measured: 10 m/dz3 peak ≈24 GB, estimated 25.5 GB (the model itself is ~6% high); margin set to 4 GB
#: (user decision 2026-10-28: 52 GB machine ⇒ cap ~47.6 GB).
MEM_RESERVE_GB = 4.0


def mem_limit_gb() -> tuple[float, float]:
    """Return (allowed cap in GB, currently available GB).

    Rule: `cap = available memory − MEM_RESERVE_GB (4 GB)`, capped at 52 GB.
    Typical values on a 52 GB machine: available ~51.6 GB ⇒ cap **~47.6 GB**
    (34 GB was the earlier hard-coded value; 12 GB margin → 39.6 GB; 6 GB → 45.6 GB; now 4 GB ⇒ ~47.6 GB).
    """
    try:
        from . import config                    # imported as server.estimate
    except ImportError:                         # run directly as a script
        import config
    avail = float(config.available_ram_gb() or 0.0)
    if avail <= 0:                       # fall back to a conservative 48 GB if unavailable
        avail = 48.0
    # Margin 4 GB: avail 51.6 GB ⇒ cap 47.6 GB; avail only 3 GB ⇒ cap 0
    upper = max(0.0, min(avail - MEM_RESERVE_GB, 52.0))
    return round(upper, 1), round(avail, 1)



def _engine_seconds(cells3d: float) -> float:
    """Piecewise linear interpolation over the calibration points (extrapolate beyond either end)."""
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
    """Returns {plan_cells, layers, cells3d, seconds, mem_gb, feasible, reason}."""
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
    # 【2026-10-28】Per user request, the **submission limit is removed**:
    # `feasible` is always True (the frontend no longer disables "Start computing", the backend no longer 409s);
    # over-limit only shows as a `warn` hint (orange), the user decides.
    # `over_mem` / `over_time` booleans are kept, handy for diagnosing "why is it slow".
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
