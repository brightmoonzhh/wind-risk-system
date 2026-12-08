"""Save budget and history cleanup (policy confirmed by the user on 2026-12-01).

Rules
-----
1. **Pre-submit check**: estimate this run's size E and require ``free − E ≥ reserve`` (default 5 GB);
   if not enough, delete reference cases one by one in order "**fewest reuses first → least recently
   used (LRU)**" until it fits; if still not enough, **reject the submission** (do not start the compute).
2. **Post-completion fallback**: after the result is written, if ``free < reserve``, delete in the same
   order until back above the reserve.
3. **No count limit on history** (the former 100-entry truncation has been removed).
4. **Deletion unit = reference case**: deleting a reference case also deletes **all** history entries with
   the **same angle + same parameters** (wind direction / resolution / vertical step / cap / wind profile) —
   including the derived cases at other wind speeds, because they are all linearly scaled from it.
5. **Protection**: reference cases of queued / running jobs are always skipped, never deleted.

Size estimation
---------------
``cells × (fixed cost per cell + per-layer cost per cell × layers)``

Two-term model (calibrated on the 24.04 instance with two real runs on 2026-12-01):
  · 20 m / dz3 / cap150 (50 layers) → 361 MB
  · 20 m / dz6 / cap150 (25 layers) → 245 MB
Solving gives: fixed per cell ≈ 396 B, per layer per cell ≈ 14.2 B.
The layer term alone is not enough (for the dz6 case it would underestimate by half: vector/visualization/
metadata are fixed per-cell costs).
Default margin 1.15; after each real run ``record_actual`` backfills the actual size, and with
n ≥ 2 samples the estimate is corrected by the median measured ratio, so it tightens automatically
with the machine and the data.

Design constraint
-----------------
This module **does not import** ``jobs`` / ``config``; it only takes paths and lists from the caller,
which keeps it unit-testable.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import time
from pathlib import Path

__all__ = [
    "StorageError", "Reclaimer", "free_bytes", "dir_bytes",
    "estimate_bytes", "record_actual",
]

BYTES_PER_CELL_FIXED = 396.0     # fixed cost per cell (vector fgb / visualization / metadata)
BYTES_PER_CELL_LAYER = 14.2      # per-layer cost per cell (3D field and rasters)
DEFAULT_MIN_FREE = 5 * 1024 ** 3
DEFAULT_SAFETY = 1.15


class StorageError(RuntimeError):
    """Not enough space and none can be freed (the HTTP layer turns this into 507)."""

    def __init__(self, message: str, detail: dict | None = None) -> None:
        super().__init__(message)
        self.detail = detail or {}


# --------------------------------------------------------------- basic metrics
def free_bytes(path) -> int:
    """Free bytes (falls back to the nearest existing parent directory)."""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return int(shutil.disk_usage(str(p)).free)
    except OSError:
        return 0


def dir_bytes(path) -> int:
    """Bytes used by a directory (does not follow symlinks; errors count as 0)."""
    p = Path(path)
    if not p.exists():
        return 0
    total = 0
    for root, dirs, files in os.walk(p, followlinks=False):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
                total += st.st_size
            except OSError:
                pass
        # empty subdirectories may still occupy blocks; ignored (negligible magnitude)
    return total


def _median(vals):
    s = sorted(vals)
    n = len(s)
    if not n:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


# --------------------------------------------------------------- size estimation
def estimate_bytes(area_m2: float, res: float, dz: float, cap: float,
                   stats: dict | None = None, safety: float | None = None,
                   profile: str = "power") -> int:
    """Estimate the output size in bytes of one run, from the grid and layer count."""
    res = max(0.5, float(res or 15))
    dz = max(0.5, float(dz or 3))
    cap = max(1.0, float(cap or 150))
    area_m2 = float(area_m2 or 0)
    if area_m2 <= 0:
        area_m2 = 130.33e6          # Liwan fallback value
    cells = area_m2 / (res * res)
    layers = max(1.0, math.ceil(cap / dz))
    base = cells * (BYTES_PER_CELL_FIXED + BYTES_PER_CELL_LAYER * layers)
    # Correct with measured ratios (only with n ≥ 2 samples, to avoid single-point noise)
    try:
        key = _stats_key(res, dz, cap)
        rec = (stats or {}).get(key) or {}
        ratios = rec.get("ratios") or []
        if len(ratios) >= 2:
            m = _median(ratios)
            if m and 0.2 < m < 5:
                base = base * m
    except Exception:                                          # noqa: BLE001
        pass
    s = DEFAULT_SAFETY if safety is None else float(safety)
    return int(base * s)


def _stats_key(res, dz, cap) -> str:
    return "r%g_d%g_c%g" % (round(float(res), 2), round(float(dz), 2),
                            round(float(cap), 1))


def record_actual(stats_path, res, dz, cap, actual_bytes: int,
                  estimated_bytes: int, keep: int = 20) -> dict:
    """Record the real size of one actual run into the stats file and return the latest stats."""
    stats_path = Path(stats_path)
    try:
        stats = json.loads(stats_path.read_text(encoding="utf-8"))
        if not isinstance(stats, dict):
            stats = {}
    except Exception:                                          # noqa: BLE001
        stats = {}
    key = _stats_key(res, dz, cap)
    rec = stats.get(key) or {"ratios": [], "actual": [], "n": 0}
    rec["n"] = int(rec.get("n", 0)) + 1
    rec.setdefault("ratios", [])
    rec.setdefault("actual", [])
    if estimated_bytes > 0:
        rec["ratios"].append(round(actual_bytes / estimated_bytes, 3))
    rec["actual"].append(int(actual_bytes))
    rec["ratios"] = rec["ratios"][-keep:]
    rec["actual"] = rec["actual"][-keep:]
    stats[key] = rec
    try:
        stats_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = stats_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(stats, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(stats_path)
    except Exception:                                          # noqa: BLE001
        pass
    return stats


# --------------------------------------------------------------- reference-case grouping
def _num(v, default=0.0):
    try:
        return float(v)
    except Exception:                                          # noqa: BLE001
        return default


def group_key(entry: dict) -> tuple:
    """Reference-case identity: wind direction + resolution + vertical step + cap + wind profile (no wind speed)."""
    return (
        round(_num(entry.get("wind_direction")), 3),
        round(_num(entry.get("horizontal_res")), 3),
        round(_num(entry.get("vertical_res")), 3),
        round(_num(entry.get("height_cap")), 1),
        str(entry.get("profile_type") or "power"),
    )


class Reclaimer:
    """Pick reference cases by budget and delete them (together with their derived entries)."""

    def __init__(self, runs_root, cache_root, work_dir, domain_dir,
                 min_free_bytes: int | None = None,
                 safety: float | None = None,
                 allowed_roots=None):
        self.runs_root = Path(runs_root)
        self.cache_root = Path(cache_root)
        self.work_dir = Path(work_dir)
        self.domain_dir = Path(domain_dir)
        self.min_free = int(min_free_bytes if min_free_bytes is not None
                            else DEFAULT_MIN_FREE)
        self.safety = safety
        self.stats_path = self.work_dir / "size_stats.json"
        # Roots allowed for deletion: main store runs/ + derived-case persistence dir work/derived/
        self.allowed_roots = [Path(p).resolve() for p in
                              (allowed_roots or
                               (self.runs_root, self.work_dir / "derived"))]

    # ---------------------------------------------------------- environment readings
    def free(self) -> int:
        return free_bytes(self.work_dir)

    def stats(self) -> dict:
        try:
            d = json.loads(self.stats_path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:                                      # noqa: BLE001
            return {}

    def area_m2(self) -> float:
        try:
            info = json.loads((self.domain_dir / "domain.json")
                              .read_text(encoding="utf-8"))
            a = float(info.get("area_km2") or 0)
            if a > 0:
                return a * 1e6
        except Exception:                                      # noqa: BLE001
            pass
        return 130.33e6

    def estimate(self, res, dz, cap, profile="power") -> int:
        return estimate_bytes(self.area_m2(), res, dz, cap,
                              stats=self.stats(), safety=self.safety,
                              profile=profile)

    def runs_bytes(self) -> int:
        return dir_bytes(self.runs_root)

    # ---------------------------------------------------------- index
    def cache_index(self) -> dict:
        """run_dir → {file, signature, reuse} (scans the cache dir; scale = number of history entries)."""
        idx: dict[str, dict] = {}
        if not self.cache_root.exists():
            return idx
        for p in self.cache_root.glob("*.json"):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception:                                  # noqa: BLE001
                continue
            rd = d.get("run_dir")
            if not rd:
                continue
            idx[str(Path(rd))] = {
                "file": p,
                "signature": d.get("signature") or p.stem,
                "reuse": int(d.get("reuse") or 0),
                "last_used": float(d.get("last_used_at") or 0.0),
            }
        return idx

    # ---------------------------------------------------------- grouping
    def groups(self, items: list[dict]) -> dict[tuple, dict]:
        """Aggregate history entries by reference-case identity, computing size/reuse/age per group."""
        idx = self.cache_index()
        out: dict[tuple, dict] = {}
        for it in items:
            if not isinstance(it, dict):
                continue
            k = group_key(it)
            g = out.setdefault(k, {
                "key": k, "entries": [], "bytes": 0, "reuse": 0,
                "mtime": 0.0, "last_used": 0.0, "job_ids": [], "run_dirs": [],
            })
            g["entries"].append(it)
            g["job_ids"].append(it.get("job_id"))
            rd = str(Path(it.get("run_dir") or ""))
            ts = _num(it.get("finished_at") or it.get("created_at"))
            if rd and rd != ".":
                g["run_dirs"].append(rd)
                g["bytes"] += dir_bytes(rd)
            ci = idx.get(rd) or {}
            g["reuse"] = max(g["reuse"], int(ci.get("reuse") or 0))
            # Last-used time: prefer the one recorded in the cache, else fall back to the finish time
            g["last_used"] = max(g["last_used"], float(ci.get("last_used") or 0.0), ts)
            g["mtime"] = max(g["mtime"], ts)
        return out

    # ---------------------------------------------------------- deletion
    def evict(self, group: dict, idx: dict | None = None) -> dict:
        """Delete one reference-case group: result dirs + cache index + history entries (the caller writes back)."""
        idx = idx if idx is not None else self.cache_index()
        freed = 0
        dirs = []
        roots = self.allowed_roots
        for rd in group.get("run_dirs") or []:
            p = Path(rd)
            try:
                rp = p.resolve()
                inside = any(rp == r or r in rp.parents for r in roots)
            except Exception:                                  # noqa: BLE001
                inside = False
            if not inside:
                continue
            if p.exists():
                freed += dir_bytes(p)
                shutil.rmtree(p, ignore_errors=True)
                dirs.append(str(p))
            # Same-name attachments: <id>.log, <id>__tmp
            for extra in (p.with_suffix(".log"), Path(str(p) + "__tmp")):
                if extra.exists():
                    freed += dir_bytes(extra)
                    shutil.rmtree(extra, ignore_errors=True) if extra.is_dir() \
                        else extra.unlink(missing_ok=True)
            ci = idx.get(str(Path(rd)))
            if ci and Path(ci["file"]).exists():
                try:
                    Path(ci["file"]).unlink()
                except OSError:
                    pass
        return {
            "key": group["key"],
            "job_ids": list(group.get("job_ids") or []),
            "speeds": sorted({_num(e.get("wind_speed")) for e in group.get("entries") or []}),
            "dirs": dirs,
            "bytes": freed,
        }

    # ---------------------------------------------------------- main entry
    def make_room(self, need_bytes: int, items: list[dict],
                  protect_run_dirs=(), protect_job_ids=(), reason: str = "") -> dict:
        """Free ``need_bytes`` while keeping the remainder ≥ reserve; returns a summary (does not write history)."""
        free0 = self.free()
        floor = self.min_free
        need = int(max(0, floor + max(0, int(need_bytes)) - free0))
        summary = {
            "reason": reason, "need_bytes": need, "need_mb": round(need / 1048576, 1),
            "floor_gb": round(floor / 1024 ** 3, 2),
            "free_before": free0, "free_after": free0,
            "freed": 0, "deleted": [], "removed_job_ids": [],
            "protected": 0, "ok": need <= 0,
        }
        if need <= 0:
            return summary

        protect = {str(Path(p).resolve()) for p in protect_run_dirs if p}
        protect_ids = set(protect_job_ids or ())
        idx = self.cache_index()
        groups = self.groups(items)

        cands = []
        for g in groups.values():
            if any(j in protect_ids for j in g["job_ids"]):
                summary["protected"] += 1
                continue
            if any(str(Path(p).resolve()) in protect for p in g["run_dirs"]):
                summary["protected"] += 1
                continue
            if g["bytes"] <= 0 and not g["run_dirs"]:
                continue
            cands.append(g)
        # Fewest reuses first; **on ties delete the least recently used** (LRU),
        # not by creation time — a freshly computed result usually still has 0 reuses,
        # and sorting by creation time would wrongly hit "just computed, not yet used" results.
        cands.sort(key=lambda g: (g["reuse"], g["last_used"]))

        remaining = need
        for g in cands:
            if remaining <= 0:
                break
            s = self.evict(g, idx)
            summary["deleted"].append(s)
            summary["removed_job_ids"].extend(s["job_ids"])
            summary["freed"] += s["bytes"]
            remaining -= max(s["bytes"], 0)

        summary["free_after"] = self.free()
        summary["ok"] = summary["free_after"] >= floor and remaining <= 0
        # If the directory estimate deviates from reality, re-judge by the actual free space
        if summary["free_after"] - max(0, need_bytes) >= floor:
            summary["ok"] = True
        return summary
