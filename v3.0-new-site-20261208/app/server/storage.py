"""保存预算与历史清理（2026-12-01 用户确认的策略）。

规则
----
1. **提交前预检**：估算本次结果体积 E，要求 ``可用 − E ≥ 保底``（默认 5 GB）；
   不够就按"**复用次数最少 → 最久未被使用（LRU）**"逐个删除参考档，直到满足；
   仍不够则**拒绝提交**（不启动计算）。
2. **完成后的兜底**：结果落盘后若 ``可用 < 保底``，同样按上述顺序删，直到回到保底以上。
3. **历史不设条数上限**（原来 100 条截断已去掉）。
4. **删除单位 = 参考档**：删掉某参考档时，连带删除**同角度 + 同参数**
   （风向 / 分辨率 / 竖向步长 / 封顶 / 风廓线）的**所有**历史条目 ——
   包括不同风速的派生档，因为这些条目都是由它线性缩放出来的。
5. **保护**：排队中 / 运行中的任务所在的参考档一律跳过，不删。

体积估算
--------
``格数 × (每格固定开销 + 每格每层开销 × 层数)``

两项模型（2026-12-01 在 24.04 实例上用两次实跑标定）：
  · 20 m / dz3 / cap150（50 层）→ 361 MB
  · 20 m / dz6 / cap150（25 层）→ 245 MB
反解得：每格固定 ≈ 396 B、每格每层 ≈ 14.2 B。
只有层数项是不够的（dz6 那单按层数算会低估一半：矢量/可视化/元数据是每格固定成本）。
余量默认 1.15；每次实跑后用 ``record_actual`` 回填真实体积，
样本 ≥2 时改用实测比值的中位数修正，让估算随机器与数据自动收紧。

设计约束
--------
本模块**不 import** ``jobs`` / ``config``，只吃传入的路径与列表，便于单测。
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

BYTES_PER_CELL_FIXED = 396.0     # 每格固定开销（矢量 fgb / 可视化 / 元数据）
BYTES_PER_CELL_LAYER = 14.2      # 每格每层开销（三维场与栅格）
DEFAULT_MIN_FREE = 5 * 1024 ** 3
DEFAULT_SAFETY = 1.15


class StorageError(RuntimeError):
    """空间不足且无法腾出（由 HTTP 层转成 507）。"""

    def __init__(self, message: str, detail: dict | None = None) -> None:
        super().__init__(message)
        self.detail = detail or {}


# --------------------------------------------------------------- 基础度量
def free_bytes(path) -> int:
    """可用字节数（不存在时退回最近的已存在父目录）。"""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return int(shutil.disk_usage(str(p)).free)
    except OSError:
        return 0


def dir_bytes(path) -> int:
    """目录占用字节数（不跟随符号链接；出错按 0 计）。"""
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
        # 空的子目录也可能占块，忽略（量级可忽略）
    return total


def _median(vals):
    s = sorted(vals)
    n = len(s)
    if not n:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


# --------------------------------------------------------------- 体积估算
def estimate_bytes(area_m2: float, res: float, dz: float, cap: float,
                   stats: dict | None = None, safety: float | None = None,
                   profile: str = "power") -> int:
    """按网格与层数估算一次计算的产物体积（字节）。"""
    res = max(0.5, float(res or 15))
    dz = max(0.5, float(dz or 3))
    cap = max(1.0, float(cap or 150))
    area_m2 = float(area_m2 or 0)
    if area_m2 <= 0:
        area_m2 = 130.33e6          # 荔湾兜底值
    cells = area_m2 / (res * res)
    layers = max(1.0, math.ceil(cap / dz))
    base = cells * (BYTES_PER_CELL_FIXED + BYTES_PER_CELL_LAYER * layers)
    # 用实测比值修正（样本 ≥2 才启用，避免单点噪声）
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
    """把一次实跑的真实体积记进统计文件，返回最新统计。"""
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


# --------------------------------------------------------------- 参考档分组
def _num(v, default=0.0):
    try:
        return float(v)
    except Exception:                                          # noqa: BLE001
        return default


def group_key(entry: dict) -> tuple:
    """参考档身份：风向 + 分辨率 + 竖向步长 + 封顶 + 风廓线（不含风速）。"""
    return (
        round(_num(entry.get("wind_direction")), 3),
        round(_num(entry.get("horizontal_res")), 3),
        round(_num(entry.get("vertical_res")), 3),
        round(_num(entry.get("height_cap")), 1),
        str(entry.get("profile_type") or "power"),
    )


class Reclaimer:
    """按预算挑选并删除参考档（连同其派生条目）。"""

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
        # 允许删除的根：主库 runs/ + 派生档持久目录 work/derived/
        self.allowed_roots = [Path(p).resolve() for p in
                              (allowed_roots or
                               (self.runs_root, self.work_dir / "derived"))]

    # ---------------------------------------------------------- 环境读数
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

    # ---------------------------------------------------------- 索引
    def cache_index(self) -> dict:
        """run_dir → {file, signature, reuse}（扫 cache 目录，量级=历史条数）。"""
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

    # ---------------------------------------------------------- 分组
    def groups(self, items: list[dict]) -> dict[tuple, dict]:
        """把历史条目按参考档身份聚合，算出每组体积/复用/新旧。"""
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
            # 最后一次被使用的时间：优先用缓存里记的，没记过就退回完成时间
            g["last_used"] = max(g["last_used"], float(ci.get("last_used") or 0.0), ts)
            g["mtime"] = max(g["mtime"], ts)
        return out

    # ---------------------------------------------------------- 删除
    def evict(self, group: dict, idx: dict | None = None) -> dict:
        """删除一个参考档组：结果目录 + 缓存索引 + 历史条目（调用方写回）。"""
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
            # 同名附属：<id>.log、<id>__tmp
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

    # ---------------------------------------------------------- 主入口
    def make_room(self, need_bytes: int, items: list[dict],
                  protect_run_dirs=(), protect_job_ids=(), reason: str = "") -> dict:
        """腾出 ``need_bytes`` 且保证剩余 ≥ 保底；返回执行摘要（不负责写历史）。"""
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
        # 复用次数少的先删；**并列时删"最久没被用过"的**（LRU），
        # 而不是按创建时间 —— 新算出来的结果复用次数往往还是 0，
        # 按创建时间排会误伤"刚算好、还没被用"的结果。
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
        # 若目录估算与实际有偏差，以真实可用空间为准再判一次
        if summary["free_after"] - max(0, need_bytes) >= floor:
            summary["ok"] = True
        return summary
