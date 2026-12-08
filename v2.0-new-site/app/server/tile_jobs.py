# -*- coding: utf-8 -*-
"""小区级精算（Tier-2）的任务层：提交、查询、结果路径。

与主库的关系
------------
* 每个精算域（`app/work/tiles/<key>/`）有**自己的 `JobManager`**，
  它的 `domain_dir` 指向该域的 `config/`，`cache/runs/history` 也都在该域下
  —— 所以主库的 12 档缓存与历史**完全不受影响**。
* 精算的 job_id 与域 key 的对应关系记在 `app/work/tiles/_tile_jobs.json`，
  服务重启后仍能查到。
* 历史写入用 `jobs.set_history_override()` 重定向到域内的 `history.json`
  （否则 `get_history()` 这个单例会写到主库）。

分辨率固定 4 m、垂直 3 m（见 `tile_domain` 的模块说明与标定数据）。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import config
from . import jobs
from . import tile_domain as td

#: job_id → 域 key 的索引文件（放在 tiles 根下）
INDEX_PATH = td.TILE_ROOT / "_tile_jobs.json"
_INDEX_LOCK = threading.Lock()

#: 每个域一个 JobManager（键=域 key）。
#:
#: ⚠️ 并发（LIWANwind 阶段 4.1，2026-09-30 实测后启用）
#: ---------------------------------------------------------------
#: 原本这里写的是"单机串行，多开没有意义还会抢内存"。**实测证明前半句是错的**：
#:   串行 2 次 = 78.42 s ｜ 并发 2 次 = 53.79 s ｜ **加速比 1.46×**
#:   且并发产物与串行**逐字节相同**（L1 通过，见
#:   `LIWANwind/engine/tests/verify_par_feasibility.py`）。
#: 后半句是对的：**确实抢内存**，所以上限**硬编码为 2 路**：
#:   · 单进程峰值 1.39–1.64 GB，两进程之和 **2.84 GB**；
#:   · 主机物理 15.22 GB，但**实测可用仅 3.32 GB**；
#:   · 4 路约需 5.7 GB → 必然换页，**比串行还慢**，因此禁止。
#: 另加**运行前可用内存检查**：不足 3.5 GB 时退化为 1 路。
_MANAGERS: dict[str, jobs.JobManager] = {}
_MGR_LOCK = threading.Lock()

#: 全局并发上限（**硬编码 2**，见上面的实测依据）
TILE_MAX_CONCURRENT = 2
#: 允许第 2 路并发所需的最小可用物理内存（GB）。低于此值退化为串行。
#: 可用环境变量 `LIWANWIND_TILE_MIN_FREE_GB` 覆盖（便于调优/测试）。
TILE_MIN_FREE_GB = 3.5
try:
    import os as _os
    TILE_MIN_FREE_GB = float(
        _os.environ.get("LIWANWIND_TILE_MIN_FREE_GB", TILE_MIN_FREE_GB))
except Exception:                                             # noqa: BLE001
    pass
#: 全局并发闸门：无论有多少个精算域，同时在跑的 tile job 不超过 TILE_MAX_CONCURRENT。
_TILE_SLOTS = threading.Semaphore(TILE_MAX_CONCURRENT)


def free_mem_gb() -> float:
    """当前可用物理内存（GB）。取不到时返回一个很大的值（不阻塞任务）。"""
    try:
        import ctypes

        class _MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = _MS()
        m.dwLength = ctypes.sizeof(_MS)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return 1e9
        return m.ullAvailPhys / 1024 ** 3
    except Exception:                                         # noqa: BLE001
        return 1e9


def effective_concurrency() -> int:
    """实际允许的并发数：内存不足时退化为 1。"""
    return TILE_MAX_CONCURRENT if free_mem_gb() >= TILE_MIN_FREE_GB else 1


def acquire_slot(timeout: float | None = None) -> bool:
    """占用一个并发槽。内存不足时**不占用**（由调用方串行执行）。"""
    if effective_concurrency() < TILE_MAX_CONCURRENT:
        return False
    return _TILE_SLOTS.acquire(timeout=timeout) \
        if timeout is not None else _TILE_SLOTS.acquire()


def release_slot(acquired: bool) -> None:
    if acquired:
        try:
            _TILE_SLOTS.release()
        except ValueError:                                    # noqa: PERF203
            pass


# ---------------------------------------------------------------- 索引

def _load_index() -> dict:
    if not INDEX_PATH.exists():
        return {}
    try:
        return json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except Exception:                                         # noqa: BLE001
        return {}


def _save_index(data: dict) -> None:
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(INDEX_PATH)


def register_job(job_id: str, key: str) -> None:
    with _INDEX_LOCK:
        d = _load_index()
        d[job_id] = {"key": key, "ts": time.time()}
        _save_index(d)


def tile_key_of(job_id: str) -> str | None:
    rec = _load_index().get(job_id)
    return rec.get("key") if rec else None


def is_tile_job(job_id: str) -> bool:
    return tile_key_of(job_id) is not None


# ---------------------------------------------------------------- 管理器

def _plugin_dirs() -> list[str]:
    try:
        from .qgis_env import find_plugin_dirs
        return find_plugin_dirs()
    except Exception:                                         # noqa: BLE001
        return []


def manager_for(key: str) -> jobs.JobManager:
    """取（必要时新建）该精算域的 JobManager。"""
    with _MGR_LOCK:
        mgr = _MANAGERS.get(key)
        if mgr is not None:
            return mgr
        dom = td.TILE_ROOT / key
        if not (dom / "config" / "domain.json").exists():
            raise KeyError(f"精算域不存在：{key}")
        mgr = jobs.JobManager(
            domain_dir=dom / "config",
            buildings_path=(dom / "config" / "domain_buildings.fgb"),
            qgis_prefix=config.QGIS_PREFIX,
            plugin_dirs=_plugin_dirs(),
            # ⚠️ 阶段 4.1：进程内是 1（**不**在 JobManager 里开多线程），
            #    并发由上面的**全局信号量** `_TILE_SLOTS` 统一控制 ——
            #    否则"每个域各开 2 路"会变成跨域 4 路，内存必然爆掉。
            max_concurrent=1,
            # ⚠️ 必须显式指定产物落盘位置：config.RUNS_DIR/CACHE_DIR 是全局常量
            #    （指向主库），不覆盖就会把精算结果写进主库
            #    （实测踩过：主库 cache/runs/history 12→13）。
            runs_root=dom / "runs",
            cache_root=dom / "cache",
            # 历史也要写到该域：job 是异步跑的，不能靠"提交时临时重定向"
            history_path=dom / "history.json",
        )
        mgr.start()
        _MANAGERS[key] = mgr
        print(f"[tile] 已为精算域 {key} 启动任务管理器", flush=True)
        return mgr


# ---------------------------------------------------------------- 对外接口

def preflight(ring_wgs84: list[list[float]], direction: float,
              height_cap: float | None = None) -> dict:
    """体检：返回规模/耗时预估。不建域、不计算。"""
    est = td.preflight(ring_wgs84, direction, height_cap)
    return est.to_dict()


def submit_tile(ring_wgs84: list[list[float]], wind_direction: float,
                wind_speed: float, height_cap: float | None = None) -> dict:
    """提交一次精算。会在**后台线程**里建域（要裁建筑/写 FGB，可能几秒）。

    返回 {ok, key, job_id, message, estimate}。job_id 为 None 表示只建了域、
    还没轮到提交（极少见）。
    """
    est = td.preflight(ring_wgs84, wind_direction, height_cap)
    if not est.ok:
        return {"ok": False, "key": None, "job_id": None,
                "message": est.reason, "estimate": est.to_dict()}

    xmin, ymin, xmax, ymax = td.bbox_in_work_crs(ring_wgs84)
    key = td.tile_key(xmin, ymin, xmax, ymax, est.height_cap_m)

    box: dict = {}

    def _work() -> None:
        # ---- 【阶段4.1】全局并发闸门 --------------------------------------
        # 只有在内存充足时才占用槽位（否则 `acquire_slot()` 返回 False，
        # 这一路就串行执行）。**槽位必须持有到任务真正结束**，否则闸门形同虚设。
        got = acquire_slot()
        try:
            dom = td.build_tile_domain(ring_wgs84, est.height_cap_m,
                                       pad_m=0.0)
            box["key"] = dom.key
            mgr = manager_for(dom.key)
            # 历史重定向到该域（否则会写主库）
            jobs.set_history_override(dom.dir / "history.json", dom.runs_dir)
            try:
                job = mgr.submit(wind_speed=float(wind_speed),
                                 wind_direction=float(wind_direction),
                                 horizontal_res=td.TILE_RES,
                                 vertical_res=td.TILE_DZ,
                                 height_cap=float(est.height_cap_m))
            finally:
                jobs.set_history_override(None, None)
            register_job(job.job_id, dom.key)
            box["job_id"] = job.job_id
            print(f"[tile] {dom.key} 提交 {job.job_id} "
                  f"({wind_direction}° / {wind_speed} m/s)"
                  f"{' [并发槽]' if got else ' [串行/内存不足]'}", flush=True)
            # 等这个 job 跑完再放槽：并发上限才真正生效
            _wait_job(mgr, job.job_id)
        except Exception as exc:                              # noqa: BLE001
            import traceback
            traceback.print_exc()
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            release_slot(got)

    def _wait_job(mgr, job_id: str, timeout_s: float = 3600.0) -> None:
        """等到 job 结束（或超时）。用于在任务结束前一直持有并发槽。"""
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            try:
                j = mgr.get(job_id)
            except Exception:                                 # noqa: BLE001
                return
            if j is None:
                return
            st = getattr(j, "status", None) or getattr(j, "state", None)
            st = str(st).lower() if st is not None else ""
            if any(k in st for k in ("done", "finish", "complete", "error",
                                     "fail", "cancel")):
                return
            time.sleep(0.5)

    th = threading.Thread(target=_work, name="tile-submit", daemon=True)
    th.start()
    th.join(timeout=120.0)          # 建域通常 1–5 s；超时就让它继续在后台跑

    if box.get("error"):
        return {"ok": False, "key": box.get("key"), "job_id": None,
                "message": f"建域/提交失败：{box['error']}",
                "estimate": est.to_dict()}
    return {"ok": True, "key": box.get("key"), "job_id": box.get("job_id"),
            "message": "已提交", "estimate": est.to_dict()}


def get_job(job_id: str):
    """按 job_id 找 job。

    ⚠️ 每次 `manager_for()` 都可能新建一个 JobManager（服务重启后尤其如此），
    它的内存 job 表是空的 —— 所以**优先从该域的 runs/<job_id>/job.json 读**，
    只在内存里恰好有活着的任务时才用内存对象（那样能拿到实时进度）。
    """
    key = tile_key_of(job_id)
    if key is None:
        return None
    run_dir = td.TILE_ROOT / key / "runs" / job_id
    jf = run_dir / "job.json"

    # 内存里活着的任务优先（有实时进度/阶段）
    try:
        mgr = manager_for(key)
        job = mgr.get(job_id)
    except KeyError:
        return None
    if job is not None and job.status in ("queued", "running"):
        return job

    if not jf.exists():
        return job
    try:
        jd = json.loads(jf.read_text(encoding="utf-8"))
        res = None
        rf = run_dir / "result.json"
        if rf.exists():
            res = json.loads(rf.read_text(encoding="utf-8"))
    except Exception:                                         # noqa: BLE001
        return job

    # 用磁盘事实重建（内存里那个可能是旧实例）
    j2 = jobs.Job(
        job_id=jd.get("job_id", job_id), signature=jd.get("signature", ""),
        wind_speed=jd.get("wind_speed", 0.0),
        wind_direction=jd.get("wind_direction", 0.0),
        ref_wind_height=jd.get("ref_wind_height", 10.0),
        horizontal_res=jd.get("horizontal_res", td.TILE_RES),
        vertical_res=jd.get("vertical_res", td.TILE_DZ),
        height_cap=jd.get("height_cap", 0.0),
        output_height=jd.get("output_height", 1.5),
        run_dir=str(run_dir),
    )
    j2.status = jd.get("status", "done")
    j2.progress = jd.get("progress", 100.0)
    j2.stage = jd.get("stage", "")
    j2.result = res if res is not None else jd.get("result")
    j2.error = jd.get("error")
    j2.created_at = jd.get("created_at") or 0.0
    j2.started_at = jd.get("started_at")
    j2.finished_at = jd.get("finished_at")
    return j2


def purge(key: str) -> dict:
    """删除一个精算域（含产物与索引）。"""
    n = 0
    with _INDEX_LOCK:
        d = _load_index()
        keep = {}
        for jid, rec in d.items():
            if rec.get("key") == key:
                n += 1
            else:
                keep[jid] = rec
        _save_index(keep)
    ok = td.purge_tile(key)
    return {"ok": ok, "key": key, "removed_jobs": n}
