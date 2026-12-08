"""Job management: submission, queueing, execution, status queries, result cache.

Design notes
------------
* **One subprocess per job**: every URock computation runs in its own subprocess
  for crash isolation + JVM memory reclaim.
* **Signature cache**: the same parameter set (direction/speed/grid/cap/building
  data) is computed only once, then answered instantly. This is key to the site
  experience — a single URock run takes minutes, so recomputing on every request
  is not viable.
* **Single concurrency**: by default only 1 computation runs at a time (memory
  constraint). Configurable.
* **Live progress**: parses the `[STAGE]` / `[PCT]` markers on the subprocess stdout.
* **Cancellable**: a single URock run takes 30–40 minutes with no intermediate
  checkpoints, so "cancel" is necessarily a discard-style interrupt — kill the
  whole subprocess tree (the runner itself hosts a JVM); partial output is never cached.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path

from . import config
from . import derive_scaled
from . import gdal_ops
from . import storage

STAGE_RE = re.compile(r"^\[(STAGE|PCT|ERROR|WARN|INFO|DONE)\]\s*(.*)$")

# Temporary artifact dir for derived tiers (non-reference wind speeds):
# **not part of the precompute library**, wiped on service restart.
# Kept outside the precompute library so runs/ is not bloated by wind-speed
# combinations and is not picked up by the history index scan.
DERIVED_TMP_DIR = config.WORK_DIR.parent / "_derived_runtime"
# **Persistent** dir for derived-tier artifacts (2026-11-04): derived results go
# into history, and history entries must still be openable after a service
# restart, so they cannot live in _derived_runtime (wiped at startup).
# Still kept separate from the precompute library runs/, so derived tiers never
# pollute the main library.
DERIVED_DIR = config.WORK_DIR / "derived"

# While a derived tier waits for the reference tier, the reference progress is
# reported as its own, but **capped at 99**: the real reference computation is
# ~99.5% of the whole chain (30–40 min), the final wind-speed scaling takes only
# 0.1–0.2 s. The cap prevents "progress 100% but no result yet" (a false
# completion hurts trust more than slowness).
DERIVED_REF_PROGRESS_MAX = 99.0


# ===========================================================================
# Job model
# ===========================================================================

@dataclass
class Job:
    job_id: str
    signature: str
    wind_speed: float
    wind_direction: float
    ref_wind_height: float
    horizontal_res: float
    vertical_res: float
    height_cap: float
    output_height: float

    # Linearly scaled derived tier (see app/server/derive_scaled.py):
    # scaled from the reference wind-speed tier (config.REF_WIND_SPEED), URock
    # was never run for it.
    speed_scale: float = 1.0
    derived_from: str | None = None

    # 【2026-11-18】Wind profile: power (default) / urban / user.
    #   A user profile gives **absolute wind speeds**, independent of the input
    #   speed ⇒ such jobs never take the derived-scaling path and are always the
    #   "reference tier"; profile_points only matters for user ([[z, v], ...]).
    profile_type: str = "power"
    profile_points: list | None = None

    # Whether a derived tier writes its artifacts into the precompute library
    # (runs//cache//history).
    # ⚠️ Must be False: the precompute library may contain **only the 12
    #    reference tiers** (data isolation requested by the user on 2026-09-28).
    #    Derivation is compute-on-demand, recomputing takes 0.1–0.2 s, so there is
    #    no retention value; once persisted, the library/history would be
    #    flooded by wind-speed combinations and "what is in the library" would
    #    become unknowable.
    persist_artifacts: bool = True
    # This reference tier is run only to fulfil some non-reference wind-speed
    # request (intermediate artifact): it writes no history; history records only
    # the derived tier the user actually requested.
    serves_derived: bool = False

    status: str = "queued"          # queued|running|done|failed|cancelled
    progress: float = 0.0
    stage: str = "排队中"
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    run_dir: str = ""
    result: dict | None = None
    log_tail: list[str] = field(default_factory=list)

    @property
    def elapsed_s(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at or time.time()
        return round(end - self.started_at, 1)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["elapsed_s"] = self.elapsed_s
        d.pop("log_tail", None)
        return d


def wind_signature(wind_speed: float, wind_direction: float,
                   ref_wind_height: float, horizontal_res: float,
                   vertical_res: float, height_cap: float,
                   output_height: float, domain_tag: str,
                   profile_key: str = "") -> str:
    """Parameter fingerprint. Wind direction is rounded to whole degrees (URock's input is whole-degree anyway).

    ⚠️ **Wind speed is deliberately excluded from the fingerprint** (changed on
    2026-09-24 when linear scaling was introduced):

    * Rationale: the URock wind field is strictly linear in the reference wind
      speed (measured in §5.4, see the notes in derive_scaled.py);
    * Result: the library stores only one ``config.REF_WIND_SPEED`` (10 m/s)
      reference tier per direction; other speeds are derived by
      ``derive_scaled.py`` in seconds instead of being recomputed for 30 minutes;
    * **It does not invalidate existing caches**: all 12 tiers in the library were
      computed at 10 m/s and the v in the fingerprint was already 10.0, so old and
      new keys are bit-identical (the 12 cached tiers still hit; verified by measurement).
    """
    key = json.dumps({
        "v": round(float(config.REF_WIND_SPEED), 1),
        "d": int(round(float(wind_direction))) % 360,
        "h": round(float(ref_wind_height), 1),
        "dx": round(float(horizontal_res), 2),
        "dz": round(float(vertical_res), 2),
        "cap": round(float(height_cap), 1),
        "oz": round(float(output_height), 2),
        "domain": domain_tag,
        # 【2026-11-18】Wind profile: enters the fingerprint **only when not the
        # default (power)**, guaranteeing the existing 12 power cache tiers still
        # hit bit-for-bit (keys totally unchanged).
        **({"profile": profile_key} if profile_key else {}),
    }, sort_keys=True)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def derived_signature(ref_sig: str, wind_speed: float) -> str:
    """Cache key of a derived tier (reference tier + concrete wind speed)."""
    return hashlib.sha256(
        f"{ref_sig}|v{round(float(wind_speed), 1):.1f}".encode()).hexdigest()[:16]


def _purge_derived_runtime() -> None:
    """Wipe the derived-tier temporary artifact dir (called at service startup; failure does not affect the service)."""
    import shutil

    try:
        if DERIVED_TMP_DIR.exists():
            shutil.rmtree(DERIVED_TMP_DIR, ignore_errors=True)
            print(f"[job] 已清空派生档临时目录：{DERIVED_TMP_DIR}", flush=True)
    except Exception:                                         # noqa: BLE001
        pass


# ===========================================================================
# Job manager
# ===========================================================================

class JobManager:
    def __init__(self, domain_dir: Path, buildings_path: Path,
                 qgis_prefix: str | None, plugin_dirs: list[str],
                 max_concurrent: int = 1,
                 runs_root: Path | None = None,
                 cache_root: Path | None = None):
        self.domain_dir = Path(domain_dir)
        self.buildings_path = Path(buildings_path)
        self.qgis_prefix = qgis_prefix
        self.plugin_dirs = plugin_dirs
        self.max_concurrent = max(1, int(max_concurrent))
        # Artifact locations are overridable (default = global constants, i.e.
        # the main library app/work/library). The hook exists for
        # tests/isolation: tests must never write junk into the main library
        # runs/cache.
        self.runs_root = Path(runs_root) if runs_root else Path(config.RUNS_DIR)
        self.cache_root = Path(cache_root) if cache_root else Path(config.CACHE_DIR)
        # ⚠️ The dirs must be created here: `_write_cache` raises when the parent
        #    dir is missing (previously the exception was silently swallowed and
        #    it looked like "cache never hits, everything recomputes"). Measured.
        for _d in (self.runs_root, self.cache_root):
            try:
                _d.mkdir(parents=True, exist_ok=True)
            except Exception:                                 # noqa: BLE001
                pass

        self.jobs: dict[str, Job] = {}
        self._by_signature: dict[str, str] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._lock = threading.RLock()
        self._workers: list[threading.Thread] = []
        self._stop = threading.Event()
        # Running subprocesses (job_id → Popen); used to kill the process tree on cancel
        self._procs: dict[str, subprocess.Popen] = {}
        # job_ids already requested to cancel: the worker checks this when picking a
        # queued job, to avoid a pointless launch
        self._cancel_requested: set[str] = set()
        # Derived requests waiting for a reference tier (reference signature →
        # [(derived job_id, wind speed), ...]): after the reference tier finishes,
        # _fulfil_pending fulfils them all, so the user need not resubmit
        self._pending: dict[str, list[tuple[str, float]]] = {}
        # Derived jobs whose "reuse count" has already been bumped (ensures one
        # derivation bumps only once, see _apply_derivation)
        self._bump_done: set[str] = set()

    # ------------------------------------------------------------ life cycle
    def reindex_reference_cache(self) -> int:
        """Re-register existing "reference wind-speed tiers" from history as reusable reference tiers.

        【2026-12-04】Background: the reusable index comes only from
        `work/cache/*.json`. Some historical directories have results but no
        cache file (written by an older version, or the cache was cleaned up), so
        the outcome was — even though the library has a 10 m/s reference tier,
        submitting 12 m/s still **re-queues a real computation**, `_bump_reuse`
        never triggers, and the admin panel's "call count" always shows 0.

        This scans history at service startup and restores missing reference
        tiers into the index and cache files; the fingerprint still uses
        `wind_signature` (including domain_tag), so a changed domain is not
        mistaken for a match.
        """
        n = 0
        try:
            items = get_history().list()
        except Exception:                                     # noqa: BLE001
            return 0
        ref_speed = float(config.REF_WIND_SPEED)
        for it in items:
            try:
                if abs(float(it.get("wind_speed") or 0) - ref_speed) > 1e-6:
                    continue
                if it.get("derived_from"):
                    continue
                rd = it.get("run_dir")
                if not rd or not Path(rd).exists():
                    continue
                result_file = Path(rd) / "result.json"
                if not result_file.exists():
                    continue
                prof = str(it.get("profile_type") or "power").lower()
                if prof not in ("power", "urban"):
                    continue          # user profiles do not scale linearly, not in the reference index
                sig = wind_signature(
                    ref_speed, it.get("wind_direction") or 0.0,
                    it.get("ref_wind_height") or config.REF_WIND_HEIGHT,
                    it.get("horizontal_res") or config.HORIZONTAL_RES,
                    it.get("vertical_res") or config.VERTICAL_RES,
                    it.get("height_cap") if it.get("height_cap") is not None
                    else config.HEIGHT_CAP,
                    it.get("output_height") or config.OUTPUT_HEIGHT,
                    self._domain_tag(), "urban" if prof == "urban" else "")
                with self._lock:
                    self._by_signature.setdefault(sig, str(it.get("job_id")))
                cp = self._cache_path(sig)
                if cp.exists():
                    continue
                result = json.loads(result_file.read_text(encoding="utf-8"))
                payload = {
                    "job_id": it.get("job_id"),
                    "signature": sig,
                    "run_dir": str(rd),
                    "result": result,
                    "created_at": it.get("created_at"),
                    "started_at": it.get("created_at"),
                    "finished_at": it.get("finished_at"),
                    "reuse": 0,
                    "last_used_at": float(it.get("finished_at")
                                          or it.get("created_at") or time.time()),
                    "speed_scale": None,
                    "derived_from": None,
                    "params": {
                        "wind_speed": it.get("wind_speed"),
                        "wind_direction": it.get("wind_direction"),
                        "ref_wind_height": it.get("ref_wind_height"),
                        "horizontal_res": it.get("horizontal_res"),
                        "vertical_res": it.get("vertical_res"),
                        "height_cap": it.get("height_cap"),
                        "output_height": it.get("output_height"),
                        "profile_type": prof,
                        "profile_points": None,
                    },
                }
                cp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                              encoding="utf-8")
                n += 1
            except Exception:                                 # noqa: BLE001
                continue
        if n:
            print(f"[job] 参考档索引重建：补回 {n} 个可复用参考档", flush=True)
        return n

    def start(self) -> None:
        # Derived-tier artifacts are temporary: wipe them as soon as the service
        # starts, to avoid long-term accumulation (recomputing takes only 0.1–0.2 s).
        _purge_derived_runtime()
        # 【2026-12-04】Restore the reusable index of historical reference tiers
        # (otherwise the call count stays 0 forever)
        try:
            self.reindex_reference_cache()
        except Exception as exc:                              # noqa: BLE001
            print(f"[job] 参考档索引重建失败（不影响启动）：{exc}", flush=True)
        for i in range(self.max_concurrent):
            t = threading.Thread(target=self._worker, name=f"urock-worker-{i}",
                                 daemon=True)
            t.start()
            self._workers.append(t)

    def stop(self) -> None:
        self._stop.set()
        # Do not leave computation processes orphaned when shutting down (each holds several GB of memory)
        with self._lock:
            procs = list(self._procs.items())
        for job_id, proc in procs:
            self._kill_tree(proc)

    # --------------------------------------------------------------- cancel
    @staticmethod
    def _kill_tree(proc: subprocess.Popen) -> None:
        """Terminate the subprocess **and all of its descendants**.

        Why the tree must be killed: the URock runner starts a JVM through JPype,
        and QGIS/GDAL may spawn further subprocesses; killing only the parent
        leaves orphans holding several GB of memory.
        On Windows use taskkill /T; on POSIX rely on the process group created by start_new_session.
        """
        if proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=20)
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:                                     # noqa: BLE001
            try:
                proc.kill()
            except Exception:                                 # noqa: BLE001
                pass
        # 【2026-10-28】Fallback: the runner writes `_engine.pid` (the engine's own pid).
        # If the engine is not in the runner's process group (start_new_session
        # left over from an older version), kill it again by pid here, so we never
        # report "cancelled" while the engine is still running.
        try:
            for pidf in Path(proc.args[proc.args.index("--spec") + 1]).parent.glob("_engine.pid"):
                ep = int(pidf.read_text(encoding="utf-8").strip() or 0)
                if ep > 1:
                    os.killpg(os.getpgid(ep), signal.SIGKILL)
        except Exception:                                     # noqa: BLE001
            pass

    def cancel(self, job_id: str) -> tuple[bool, str]:
        """Cancel a job, returns (accepted, explanation).

        · Queued: only set the flag, the worker skips it (no process is started);
        · Running: kill the whole subprocess tree, set status to cancelled;
        · Done/failed/cancelled: not accepted (so a successful result is never corrupted).
        · Derived tier (the one waiting for a reference tier): it has no process of
          its own; cancelling it **also** stops the reference tier serving it (only
          when no other wind speed is still waiting on that reference tier) —
          explicitly requested by the user on 2026-10-29: otherwise the machine
          still burns 30–40 minutes after the user clicked cancel.
        Partial output is never cached (the cache is written only on success), so
        resubmitting after a cancel recomputes from scratch.
        """
        linked: str | None = None      # reference job_id that should be cancelled too
        others = 0                     # how many other wind speeds wait on the same reference
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None:
                return False, "任务不存在"
            if job.status == "done":
                return False, "任务已完成，无需取消"
            if job.status == "failed":
                return False, "任务已失败，无需取消"
            if job.status == "cancelled":
                return True, "任务已处于取消状态"

            self._cancel_requested.add(job_id)
            proc = self._procs.get(job_id)

            if proc is None:
                # Still in the queue: flagging is enough, the worker will skip it
                job.status = "cancelled"
                job.stage = "已取消（排队中，未开始计算）"
                job.finished_at = time.time()
                job.error = None
                self._persist(job)
                # Derived tier: remove it from the "waiting for reference" list and
                # decide whether the reference tier must be stopped as well
                linked, others = self._drop_pending(job)
                # In case it is itself a reference tier (with derived tiers waiting):
                # do not leave the waiters hanging forever
                if not job.derived_from:
                    self._fail_pending(job)
            else:
                job.status = "cancelled"
                job.stage = "正在中断计算进程…"
                self._persist(job)

        if proc is not None:
            # Killing the process happens outside the lock: taskkill can take
            # seconds and must not hold the manager lock
            self._kill_tree(proc)
            with self._lock:
                if job.finished_at is None:
                    job.finished_at = time.time()
                job.stage = "已取消（用户中断）"
                self._persist(job)
            msg = "已中断计算进程，清理了子进程树"
        else:
            msg = "排队中，未开始计算"

        if linked:
            # Nobody waits for the reference tier anymore → cancel it as well
            # (one recursion level; a reference tier has no derived_from itself)
            ref_job = self.get(linked)
            name = (f"{ref_job.wind_speed:g} m/s 参考档"
                    if ref_job is not None else "参考档")
            ok2, msg2 = self.cancel(linked)
            msg += (f"；{name}已一并中断" if ok2
                    else f"；{name}未能一并中断（{msg2}）")
        elif others and job.derived_from:
            ref_job = self.get(job.derived_from)
            name = (f"{ref_job.wind_speed:g} m/s 参考档"
                    if ref_job is not None else "参考档")
            # Other wind speeds still wait on the same reference tier → it must keep
            # computing, and that has to be stated clearly
            msg += f"；{name}仍被其他 {others} 个风速占用，继续计算"
        return True, msg

    def _drop_pending(self, job: Job) -> tuple[str | None, int]:
        """Remove a derived tier from the "waiting for reference" pending list.

        Returns ``(reference job_id that should be cancelled too | None, number of
        remaining waiters on that reference tier)``.
        The cascading cancel condition: after removal it has no waiters left and
        it is still queued/running.
        ⚠️ The caller must already hold self._lock.
        """
        if not job.derived_from:
            return None, 0
        ref = self.jobs.get(job.derived_from)
        if ref is None:
            return None, 0
        lst = self._pending.get(ref.signature)
        if not lst or all(jid != job.job_id for jid, _ in lst):
            return None, 0                 # not in the pending list (already fulfilled / reference is cached)
        rest = [(jid, sp) for jid, sp in lst if jid != job.job_id]
        if rest:
            self._pending[ref.signature] = rest
            return None, len(rest)         # other speeds still wait → the reference must keep computing
        self._pending.pop(ref.signature, None)
        if ref.status in ("queued", "running"):
            return ref.job_id, 0
        return None, 0

    # ------------------------------------------------------------------ submit
    def submit(self, wind_speed: float, wind_direction: float,
               ref_wind_height: float | None = None,
               horizontal_res: float | None = None,
               vertical_res: float | None = None,
               height_cap: float | None = None,
               output_height: float | None = None,
               force: bool = False,
               profile_type: str = "power",
               profile_points: list | None = None) -> Job:
        """Submit one wind condition.

        Wind speed no longer enters the fingerprint: the library stores only one
        **reference wind-speed tier** per direction (``config.REF_WIND_SPEED``,
        currently 10 m/s), and other speeds are derived from it by linear scaling
        (`app/server/derive_scaled.py`, result in seconds). A real computation is
        queued only when the reference tier itself is missing; the wind-speed
        requests waiting for it are suspended and fulfilled automatically once it finishes.
        """
        ref_wind_height = ref_wind_height or config.REF_WIND_HEIGHT
        horizontal_res = horizontal_res or config.HORIZONTAL_RES
        vertical_res = vertical_res or config.VERTICAL_RES
        height_cap = height_cap if height_cap is not None else config.HEIGHT_CAP
        output_height = output_height or config.OUTPUT_HEIGHT

        ref_speed = float(config.REF_WIND_SPEED)
        domain_tag = self._domain_tag()
        # Profile enters the fingerprint: power (default) omits this key ⇒ bit-compatible with historical caches
        profile_type = str(profile_type or "power").lower()
        if profile_type not in ("power", "urban", "user"):
            raise ValueError(f"profile_type 非法：{profile_type}")
        profile_key = ""
        if profile_type == "urban":
            profile_key = "urban"
        elif profile_type == "user":
            pts = [(round(float(a), 3), round(float(b), 3))
                   for a, b in (profile_points or [])]
            h = hashlib.sha256(
                ";".join(f"{z:g},{v:g}" for z, v in pts).encode()).hexdigest()[:12]
            profile_key = f"user:{h}"
        ref_sig = wind_signature(ref_speed, wind_direction, ref_wind_height,
                                 horizontal_res, vertical_res, height_cap,
                                 output_height, domain_tag, profile_key)
        params = {
            "wind_direction": wind_direction,
            "ref_wind_height": ref_wind_height,
            "horizontal_res": horizontal_res,
            "vertical_res": vertical_res,
            "height_cap": height_cap,
            "output_height": output_height,
            "profile_type": profile_type,
            "profile_points": profile_points if profile_type == "user" else None,
        }
        # A user profile gives absolute wind speeds (URock ignores V_ref) ⇒ it
        # cannot take the "10 m/s baseline + linear scaling" path and is always a
        # real-computed reference tier; urban is linear in V_ref like power, so it
        # can still be derived.
        #
        # 【2026-12-01】Storage preflight: estimate this run's size; if space is
        # short, delete reference tiers by "least reused → oldest" (together with
        # same-parameter history entries at other wind speeds); if still short,
        # raise StorageError → the HTTP layer returns 507, no computation starts.
        if config.RETENTION_ON:
            self._preflight_storage(horizontal_res, vertical_res,
                                    height_cap, profile_type)
        if profile_type == "user":
            return self._submit_reference(float(wind_speed), ref_sig, params, force)
        if abs(float(wind_speed) - ref_speed) < 1e-6:
            return self._submit_reference(ref_speed, ref_sig, params, force)
        return self._submit_derived(float(wind_speed), ref_sig, params, force)

    # ---------------------------------------------------- Reference wind tier (real compute)
    def _submit_reference(self, speed: float, sig: str, params: dict,
                          force: bool) -> Job:
        with self._lock:
            existing_id = self._by_signature.get(sig)
            if existing_id and not force:
                ex = self.jobs.get(existing_id)
                if ex and ex.status in ("queued", "running", "done"):
                    return ex

            cached = self._load_cache(sig) if not force else None
            if cached:
                return self._job_from_cache(cached, sig, speed, params,
                                            "已完成（缓存命中）")

            job_id = uuid.uuid4().hex[:12]
            job = Job(job_id=job_id, signature=sig, wind_speed=speed,
                      run_dir=str(self.runs_root / job_id), **params)
            self.jobs[job_id] = job
            self._by_signature[sig] = job_id
            Path(job.run_dir).mkdir(parents=True, exist_ok=True)
            self._queue.put(job_id)
            self._persist(job)
            return job

    def _job_from_cache(self, cached: dict, sig: str, speed: float,
                        params: dict, stage: str) -> Job:
        job = Job(
            job_id=cached["job_id"], signature=sig, wind_speed=speed,
            status="done", progress=100.0, stage=stage,
            created_at=cached.get("created_at", time.time()),
            started_at=cached.get("started_at"),
            finished_at=cached.get("finished_at"),
            run_dir=cached["run_dir"], result=cached.get("result"),
            speed_scale=float(cached.get("speed_scale") or 1.0),
            derived_from=cached.get("derived_from"),
            **params)
        self.jobs[job.job_id] = job
        self._by_signature[sig] = job.job_id
        return job

    # --------------------------------------------- Non-reference wind speed (linear-scaling derived)
    def _submit_derived(self, speed: float, ref_sig: str, params: dict,
                        force: bool) -> Job:
        dsig = derived_signature(ref_sig, speed)
        with self._lock:
            existing_id = self._by_signature.get(dsig)
            if existing_id and not force:
                ex = self.jobs.get(existing_id)
                if ex and ex.status in ("queued", "running", "done"):
                    return ex
            if not force:
                cached = self._load_cache(dsig)
                if cached:
                    return self._job_from_cache(
                        cached, dsig, speed, params,
                        f"已完成（由 {config.REF_WIND_SPEED:g} m/s 参考档线性缩放·缓存命中）")

            ref = None if force else self._load_cache(ref_sig)
            if ref is None:
                # The reference tier has not been computed yet: queue it first, then
                # suspend this request; once the reference tier finishes,
                # _fulfil_pending scales and fulfils it automatically.
                ref_job = self._submit_reference(
                    float(config.REF_WIND_SPEED), ref_sig, params, force)
                # Flag: this 10 m/s tier is only an intermediate artifact, no history on completion
                ref_job.serves_derived = True
                if ref_job.status == "done" and ref_job.result:
                    # Edge case: the reference tier is already done but the on-disk
                    # cache is missing (cache write failed / artifacts cleaned);
                    # _fulfil_pending has long since run —— suspending now would
                    # never be fulfilled and shows up as "progress stuck at 0%".
                    # Derive directly from its artifacts, no queueing.
                    ref = {"job_id": ref_job.job_id, "run_dir": ref_job.run_dir,
                           "result": ref_job.result}
                else:
                    job_id = uuid.uuid4().hex[:12]
                    now = time.time()
                    job = Job(job_id=job_id, signature=dsig, wind_speed=speed,
                              speed_scale=round(speed / float(config.REF_WIND_SPEED), 6),
                              derived_from=ref_job.job_id,
                              # status is still queued (this job has not started computing),
                              # but created_at/started_at count from the **moment of submission**:
                              # waiting for the reference tier is still waiting, otherwise
                              # "elapsed" would keep showing 0:00.
                              status="queued", progress=0.0,
                              created_at=now, started_at=now,
                              stage=(f"排队中（等 {config.REF_WIND_SPEED:g} m/s 参考档"
                                     f"算完后按风速线性缩放）"),
                              run_dir=str(DERIVED_DIR / job_id),
                              persist_artifacts=True, **params)
                    self.jobs[job_id] = job
                    self._by_signature[dsig] = job_id
                    Path(job.run_dir).mkdir(parents=True, exist_ok=True)
                    self._pending.setdefault(ref_sig, []).append((job_id, speed))
                    return job
        # Reference artifacts are ready (disk cache, or the done edge case above) → derive directly (seconds)
        return self._derive_new_job(ref, speed, dsig, params)

    def _derive_new_job(self, ref: dict, speed: float, dsig: str,
                        params: dict) -> Job:
        job_id = uuid.uuid4().hex[:12]
        # ⚠️ Derived-tier artifacts are written to a temp dir outside the library,
        # **never into the precompute library runs/**.
        run_dir = DERIVED_DIR / job_id
        run_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        job = Job(job_id=job_id, signature=dsig, wind_speed=speed,
                  status="running", progress=50.0, stage="按风速线性缩放中…",
                  created_at=now, started_at=now,
                  run_dir=str(run_dir), persist_artifacts=True, **params)
        with self._lock:
            self.jobs[job_id] = job
            self._by_signature[dsig] = job_id
        try:
            self._apply_derivation(job, ref, speed)
        except Exception as exc:                                  # noqa: BLE001
            # Do not leave the job stuck in running when scaling fails (the front
            # end would spin at 50% forever); mark it failed and return
            traceback.print_exc()
            with self._lock:
                job.status = "failed"
                job.progress = 0.0
                job.stage = "线性缩放派生失败"
                job.error = f"{type(exc).__name__}: {exc}"
                job.finished_at = time.time()
            self._persist(job)
        return job

    def _derive_artifacts(self, ref: dict, out_dir: Path, speed: float) -> dict:
        """Linearly scale the reference-tier artifacts into out_dir (touches artifacts only, not job state)."""
        art = (ref.get("result") or {}).get("artifacts") or {}
        hws = art.get("hws_tif")
        if not hws or not Path(hws).exists():
            raise RuntimeError("参考档缺少 hws_tif，无法线性缩放派生")
        return derive_scaled.derive_scaled_run(
            ref_hws_tif=Path(hws), out_dir=Path(out_dir), speed=speed,
            ref_speed=float(config.REF_WIND_SPEED),
            buildings_fgb=self.domain_dir / "domain_buildings.fgb",
            gust_factor=config.GUST_FACTOR)

    def _apply_derivation(self, job: Job, ref: dict, speed: float) -> None:
        """Generate the scaled artifacts → write result.json → mark the job done (including cache and history)."""
        info = self._derive_artifacts(ref, Path(job.run_dir), speed)
        scale = info["scale"]
        ref_res = ref.get("result") or {}
        result = {
            "ok": True,
            "spec": {
                "derived": True,
                "wind_speed": speed,
                "wind_direction": job.wind_direction,
                "ref_wind_height": job.ref_wind_height,
                "horizontal_res": job.horizontal_res,
                "vertical_res": job.vertical_res,
                "height_cap": job.height_cap,
                "output_height": job.output_height,
                "profile_type": job.profile_type,
            },
            "n_buildings": ref_res.get("n_buildings"),
            "estimate": ref_res.get("estimate"),
            "elapsed_s": info["elapsed_s"],
            "artifacts": info["artifacts"],
            "derived": info["record"],
        }
        (Path(job.run_dir) / "result.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        now = time.time()
        with self._lock:
            if job.job_id in self._cancel_requested:
                # The user hit cancel during the final 0.2 s of scaling → cancel
                # wins, do not overwrite the result with "done"
                job.status = "cancelled"
                job.stage = "已取消（用户中断）"
                job.progress = min(job.progress, 99.0)
                job.finished_at = job.finished_at or now
                return
            job.status = "done"
            job.progress = 100.0
            job.stage = (f"已完成（由 {config.REF_WIND_SPEED:g} m/s 参考档"
                         f"线性缩放 ×{scale:g}，用时 {info['elapsed_s']:.1f} s）")
            job.result = result
            job.speed_scale = round(scale, 6)
            job.derived_from = ref.get("job_id")
            job.started_at = job.started_at or now
            job.finished_at = now
        # A derived tier is not written into the main library runs/, but it is
        # **the tier the user actually requested**: it must be persisted (history
        # entries must reopen) + cached (same parameters resubmit instantly) +
        # **written to history**.
        self._persist(job)
        self._write_cache(job)
        try:
            get_history().add(job)
            print(f"[job] 派生档 {job.job_id}（{job.wind_direction:g}° @ "
                  f"{job.wind_speed:g} m/s）已入历史，产物在 {job.run_dir}",
                  flush=True)
        except Exception as exc:                                  # noqa: BLE001
            print(f"[job] 写入历史记录失败：{exc}", flush=True)
        # 【2026-12-01】The reference tier was reused once (a derived tier was scaled from it) + size/space fallback
        # 【2026-12-04】Add a "count each derived job only once" gate: the same
        #   derivation can be reached repeatedly (retry/compensation paths);
        #   measured +2 per run, making the admin call count inflated.
        with self._lock:
            _first_bump = job.job_id not in self._bump_done
            self._bump_done.add(job.job_id)
        if _first_bump:
            self._bump_reuse(ref.get("signature"), job.job_id)
        if config.RETENTION_ON:
            self._post_run_storage(job)

    def _fail_pending(self, ref_job: Job) -> None:
        """Reference tier failed/cancelled → fail the derived requests waiting on it, so they do not hang."""
        with self._lock:
            pending = self._pending.pop(ref_job.signature, [])
        for job_id, _speed in pending:
            with self._lock:
                job = self.jobs.get(job_id)
            if job is None or job.status in ("done", "cancelled"):
                continue
            with self._lock:
                job.status = "failed"
                job.stage = "线性缩放派生失败"
                job.error = (f"参考档（{config.REF_WIND_SPEED:g} m/s）"
                             f"{'被取消' if ref_job.status == 'cancelled' else '计算失败'}"
                             f"，无法按风速线性缩放")
                job.finished_at = time.time()
            self._persist(job)

    def _fulfil_pending(self, ref_job: Job) -> None:
        """After the reference tier finishes, fulfil the wind-speed derived requests attached to it."""
        with self._lock:
            pending = self._pending.pop(ref_job.signature, [])
        if not pending:
            return
        ref = {"job_id": ref_job.job_id, "run_dir": ref_job.run_dir,
               "result": ref_job.result}
        for job_id, speed in pending:
            with self._lock:
                job = self.jobs.get(job_id)
            if job is None or job.status == "cancelled":
                continue
            try:
                self._apply_derivation(job, ref, speed)
            except Exception as exc:                              # noqa: BLE001
                traceback.print_exc()
                with self._lock:
                    job.status = "failed"
                    job.stage = "线性缩放派生失败"
                    job.error = f"{type(exc).__name__}: {exc}"
                    job.finished_at = time.time()
                self._persist(job)

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    # ------------------------------------------------------------ progress view
    def _reference_of(self, job: Job) -> Job | None:
        """While a derived tier is "waiting for the reference tier", return the reference job it waits on (else None).

        ⚠️ Returns only while the derived tier is still queued/running: a
        done/cancelled/failed derived tier must display **its own** status; the
        reference tier's 100% must not masquerade as its own progress.
        """
        if not job.derived_from or job.status not in ("queued", "running"):
            return None
        ref = self.jobs.get(job.derived_from)
        if ref is None or ref.job_id == job.job_id:
            return None
        if ref.status in ("cancelled", "failed"):
            return None
        return ref

    def view(self, job: Job) -> dict:
        """Job view (the JSON returned to the front end). **Do not return to_dict() directly.**

        Why this layer is needed: when a non-reference wind speed (say 15 m/s) is
        submitted, the system first queues a real 10 m/s reference computation;
        the derived tier itself is just "suspended waiting + 0.2 s of scaling at
        the end". Using to_dict() directly, the front end gets a derived-tier
        progress of **always 0** (nobody reports the reference tier's progress), so
        the progress bar sits still for 30–40 minutes — that is exactly what the
        user reported from measurement.

        Here the reference tier's progress/stage is attached to the derived tier,
        so the front end shows progress without changing a single line.
        """
        d = job.to_dict()
        # Not a job owned by this manager (restored from disk after a restart) → return as is
        if self.jobs.get(job.job_id) is not job:
            return d
        ref = self._reference_of(job)
        if ref is None:
            return d
        rp = max(0.0, min(100.0, float(ref.progress or 0.0)))
        scale = float(job.speed_scale or 1.0)
        verb = {"running": "计算中", "queued": "排队中",
                "done": "已完成"}.get(ref.status, "处理中")
        # When the reference tier is still queued the progress is necessarily 0%;
        # writing "0%" would just make it look stuck
        head = f"{ref.wind_speed:g} m/s 参考档{verb}"
        if ref.status != "queued":
            head += f" {rp:.0f}%"
        detail = (ref.stage or "").strip()
        suffix = f"（{detail}）" if detail and detail != verb else ""
        d.update({
            "phase": "reference",       # reference = the reference tier is computing; scaling comes later
            "ref_job_id": ref.job_id,
            "ref_status": ref.status,
            "ref_progress": round(rp, 1),
            "ref_stage": ref.stage,
            "ref_wind_speed": ref.wind_speed,
            "ref_elapsed_s": ref.elapsed_s,
            # The progress bar uses this value: it follows the reference tier, capped
            # at 99% (the last 1% is reserved for the scaling to land)
            "progress": round(min(DERIVED_REF_PROGRESS_MAX, rp), 1),
            "stage": f"{head}{suffix} · 算完后按风速 ×{scale:g} 线性缩放",
        })
        if ref.status == "done":
            # The reference tier just finished and _fulfil_pending has not run yet:
            # do not show "computing 100%"
            d["stage"] = (f"{ref.wind_speed:g} m/s 参考档已完成，"
                          f"正在按风速 ×{scale:g} 线性缩放…")
            d["progress"] = DERIVED_REF_PROGRESS_MAX
        return d

    def list_recent(self, limit: int = 50) -> list[Job]:
        with self._lock:
            jobs = sorted(self.jobs.values(), key=lambda j: j.created_at,
                          reverse=True)
        return jobs[:limit]

    # --------------------------------------------------------------- internal
    def _domain_tag(self) -> str:
        """Use a content fingerprint of domain.json as part of the cache key.

        When the building data or the cap parameter changes, the fingerprint
        changes and old caches are invalidated automatically — so old results are
        never passed off as results for new data.
        """
        dj = self.domain_dir / "domain.json"
        if not dj.exists():
            return "unknown"
        try:
            info = json.loads(dj.read_text(encoding="utf-8"))
        except Exception:                                     # noqa: BLE001
            return "unknown"
        keys = ("n_buildings_domain", "max_height_capped", "height_cap",
                "xmin", "ymin", "xmax", "ymax")
        return hashlib.sha256(
            json.dumps({k: info.get(k) for k in keys},
                       sort_keys=True).encode()).hexdigest()[:10]

    def _cache_path(self, sig: str) -> Path:
        return self.cache_root / f"{sig}.json"

    def _load_cache(self, sig: str) -> dict | None:
        p = self._cache_path(sig)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:                                     # noqa: BLE001
            return None
        # The artifacts must really exist, otherwise treat as invalid
        art = (data.get("result") or {}).get("artifacts") or {}
        hws = art.get("hws_tif")
        if not hws or not Path(hws).exists():
            return None
        # 【2026-12-01】Reuse counter: storage cleanup relies on it to "delete the
        # least-reused results first"; last_used_at is updated as well — on a tie,
        # delete by "longest unused" (LRU), otherwise newly computed results with
        # reuse count 0 would be hit by mistake.
        try:
            p.write_text(json.dumps({**data,
                                     "reuse": int(data.get("reuse") or 0) + 1,
                                     "last_used_at": time.time()},
                                    indent=2, ensure_ascii=False),
                         encoding="utf-8")
        except Exception:                                     # noqa: BLE001
            pass
        return data

    def _persist(self, job: Job) -> None:
        try:
            (Path(job.run_dir) / "job.json").write_text(
                json.dumps(job.to_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8")
        except Exception:                                     # noqa: BLE001
            pass

    def _write_cache(self, job: Job) -> None:
        if job.status != "done":
            return
        # Overwriting must preserve the old reuse counter (recomputing the same signature should not reset the stats)
        old = {}
        try:
            old = json.loads(self._cache_path(job.signature)
                             .read_text(encoding="utf-8"))
        except Exception:                                     # noqa: BLE001
            old = {}
        payload = {
            "job_id": job.job_id,
            "signature": job.signature,
            "run_dir": job.run_dir,
            "result": job.result,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            # For storage cleanup: reuse count and "last time used" (LRU basis)
            "reuse": int(old.get("reuse") or 0),
            "last_used_at": float(old.get("last_used_at")
                                  or job.finished_at or time.time()),
            # Provenance info for a derived tier (linear scaling)
            "speed_scale": job.speed_scale,
            "derived_from": job.derived_from,
            "params": {
                "wind_speed": job.wind_speed,
                "wind_direction": job.wind_direction,
                "ref_wind_height": job.ref_wind_height,
                "horizontal_res": job.horizontal_res,
                "vertical_res": job.vertical_res,
                "height_cap": job.height_cap,
                "output_height": job.output_height,
                "profile_type": job.profile_type,
                "profile_points": job.profile_points,
            },
        }
        try:
            self._cache_path(job.signature).write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8")
        except Exception as exc:                              # noqa: BLE001
            # Do not swallow silently: a failed cache write causes "recompute every
            # time" and is a fault that must be visible
            print(f"[job] ⚠️ 写缓存失败（{job.signature}）：{exc}", flush=True)

    # ------------------------------------------------ Storage budget (2026-12-01)
    def _active_run_dirs(self, exclude_job_id=None) -> list:
        """Artifact dirs of queued/running jobs —— must be skipped during cleanup."""
        with self._lock:
            return [j.run_dir for j in self.jobs.values()
                    if j.status in ("queued", "running")
                    and j.job_id != exclude_job_id]

    def _bump_reuse(self, sig, job_id=None) -> None:
        """The reference tier was reused once (a derived tier was scaled from it): count +1 and record the usage time.

        【2026-12-04】Deduplicate by derived job id (recorded in the cache file's
        bumped_jobs): the same derivation is reached repeatedly by several paths;
        measured +2 per submission, making the "call count" inflated.
        """
        if not sig:
            return
        p = self._cache_path(str(sig))
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if job_id:
                seen = list(d.get("bumped_jobs") or [])
                if job_id in seen:
                    return
                seen.append(job_id)
                d["bumped_jobs"] = seen[-200:]
            d["reuse"] = int(d.get("reuse") or 0) + 1
            d["last_used_at"] = time.time()
            p.write_text(json.dumps(d, indent=2, ensure_ascii=False),
                         encoding="utf-8")
        except Exception:                                     # noqa: BLE001
            pass

    def _preflight_storage(self, res, dz, cap, profile) -> dict:
        """Pre-submit preflight: if space is short, delete reference tiers by "least reused → oldest" first; if still short, reject the submission."""
        r = get_reclaimer()
        est = r.estimate(res, dz, cap, profile)
        hist = get_history()
        summary = r.make_room(est, hist.list(),
                              protect_run_dirs=self._active_run_dirs(),
                              reason="preflight")
        if summary["deleted"]:
            n = hist.drop(summary["removed_job_ids"])
            for d in summary["deleted"]:
                print(f"[storage] 预检删除参考档 dir={d['key'][0]:g}° "
                      f"res={d['key'][1]:g} dz={d['key'][2]:g} cap={d['key'][3]:g} "
                      f"风速{d['speeds']} → 释放 {d['bytes']/1048576:.0f} MB，"
                      f"历史 -{len(d['job_ids'])} 条", flush=True)
            print(f"[storage] 预检：本次估算 {est/1048576:.0f} MB，释放 "
                  f"{summary['freed']/1048576:.0f} MB，历史共 -{n} 条", flush=True)
        if not summary["ok"]:
            short = max(0, summary["need_bytes"] - summary["freed"])
            raise storage.StorageError(
                "磁盘空间不足：本次预计需要 %.2f GB，另有 %.1f GB 保底；"
                "已清理 %d 个历史参考档，仍缺 %.2f GB"
                % (est / 1024 ** 3, summary["floor_gb"],
                   len(summary["deleted"]), short / 1024 ** 3),
                {"estimate_bytes": est,
                 "free_before": summary["free_before"],
                 "free_after": summary["free_after"],
                 "freed_bytes": summary["freed"],
                 "deleted_count": len(summary["deleted"]),
                 "floor_bytes": int(summary["floor_gb"] * 1024 ** 3)})
        return summary

    def _post_run_storage(self, job: Job) -> None:
        """After results land on disk: record the measured size; if free < floor, keep deleting the longest-unreused reference tiers."""
        r = get_reclaimer()
        try:
            est = r.estimate(job.horizontal_res, job.vertical_res,
                             job.height_cap, job.profile_type)
            actual = storage.dir_bytes(job.run_dir)
            if actual > 0:
                storage.record_actual(r.stats_path, job.horizontal_res,
                                      job.vertical_res, job.height_cap,
                                      actual, est)
                print(f"[storage] {job.job_id} 实测 {actual/1048576:.0f} MB / "
                      f"估算 {est/1048576:.0f} MB", flush=True)
        except Exception as exc:                              # noqa: BLE001
            print(f"[storage] 记录体积失败：{exc}", flush=True)
        try:
            hist = get_history()
            s = r.make_room(0, hist.list(),
                            protect_run_dirs=self._active_run_dirs(job.job_id),
                            reason="post")
            if s["deleted"]:
                hist.drop(s["removed_job_ids"])
                for d in s["deleted"]:
                    print(f"[storage] 兜底删除参考档 dir={d['key'][0]:g}° "
                          f"res={d['key'][1]:g} dz={d['key'][2]:g} cap={d['key'][3]:g} "
                          f"风速{d['speeds']} → 释放 {d['bytes']/1048576:.0f} MB",
                          flush=True)
                print(f"[storage] 兜底：释放 {s['freed']/1048576:.0f} MB，"
                      f"当前可用 {s['free_after']/1024**3:.2f} GB", flush=True)
        except Exception as exc:                              # noqa: BLE001
            print(f"[storage] 兜底清理失败：{exc}", flush=True)

    # -------------------------------------------------------------- worker
    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                job_id = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            job = self.jobs.get(job_id)
            if job is None:
                continue
            try:
                self._run_job(job)
            except Exception as exc:                          # noqa: BLE001
                with self._lock:
                    job.status = "failed"
                    job.error = f"{type(exc).__name__}: {exc}"
                    job.stage = "失败"
                    job.finished_at = time.time()
                self._persist(job)
            finally:
                self._queue.task_done()

    def _build_spec(self, job: Job) -> dict:
        return {
            "buildings": str(self.domain_dir / "domain_buildings.fgb"),
            "height_field": "height",
            "out_dir": job.run_dir,
            "wind_speed": job.wind_speed,
            "wind_direction": job.wind_direction,
            "ref_wind_height": job.ref_wind_height,
            "horizontal_res": job.horizontal_res,
            "vertical_res": job.vertical_res,
            "output_heights": f"{job.output_height:g}",
            "output_filename": "urock_output",
            "profile_type": job.profile_type,
            # The user-profile CSV is written into the job dir by _run_job; only the path goes here
            "profile_file": (str(Path(job.run_dir) / "profile.csv")
                             if job.profile_type == "user" else ""),
            "save_vector": True,
            "qgis_prefix": self.qgis_prefix,
            "plugin_dirs": self.plugin_dirs,
            # The **domain dir** this job belongs to: the runner reads domain.json
            # from it for the memory preflight. Without it the default domain's
            # domain.json is read and the cell count is estimated wrong (measured).
            "domain_dir": str(self.domain_dir),
            # The height cap actually used by this job (the front end may customize
            # it; the preflight must count layers from it)
            "height_cap": float(job.height_cap),
        }

    def _run_job(self, job: Job) -> None:
        with self._lock:
            # Cancelled while queued: skip it, no process is started
            if job.job_id in self._cancel_requested or job.status == "cancelled":
                job.status = "cancelled"
                job.stage = "已取消（排队中，未开始计算）"
                if job.finished_at is None:
                    job.finished_at = time.time()
                self._persist(job)
                return
            job.status = "running"
            job.started_at = time.time()
            job.stage = "启动计算进程"
            job.progress = 1.0
        self._persist(job)

        spec = self._build_spec(job)
        # 【2026-11-18】Custom profile: write the point list as the two-column CSV URock expects (no header)
        if job.profile_type == "user" and job.profile_points:
            try:
                prof_path = Path(job.run_dir) / "profile.csv"
                prof_path.write_text(
                    "\n".join(f"{float(z):g},{float(v):g}"
                              for z, v in job.profile_points) + "\n",
                    encoding="utf-8")
                spec["profile_file"] = str(prof_path)
            except Exception as exc:                          # noqa: BLE001
                print(f"[job] ⚠️ 写自定义廓线失败：{exc}", flush=True)
        spec_path = Path(job.run_dir) / "spec.json"
        spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False),
                             encoding="utf-8")

        env = dict(os.environ)
        env["JAVA_TOOL_OPTIONS"] = config.JAVA_TOOL_OPTIONS
        env.setdefault("QT_QPA_PLATFORM", "offscreen")

        # 【S2 · 2026-10-27】The compute kernel is switchable:
        #   LW_RUNNER=engine (default) → engine_runner.py (this project's own engine run_prod.sh)
        #   LW_RUNNER=qgis            → urock_runner.py (old QGIS/UMEP path, kept for comparison)
        _runner_name = os.environ.get("LW_RUNNER", "engine").strip().lower()
        _runner_file = ("urock_runner.py" if _runner_name == "qgis"
                        else "engine_runner.py")
        runner = Path(__file__).resolve().parent / _runner_file
        cmd = [sys.executable, str(runner), "--spec", str(spec_path)]

        # Note: stdout must be read through a pipe to parse progress; stderr is merged into stdout.
        # start_new_session (POSIX) makes the subprocess its own process group, so cancel can kill the whole group.
        proc = subprocess.Popen(
            cmd, env=env, cwd=str(Path(__file__).resolve().parent.parent),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            start_new_session=(os.name != "nt"),
        )
        with self._lock:
            self._procs[job.job_id] = proc

        last_persist = 0.0
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                m = STAGE_RE.match(line)
                with self._lock:
                    job.log_tail.append(line[:400])
                    if len(job.log_tail) > 200:
                        del job.log_tail[:-200]
                    if m:
                        kind, msg = m.group(1), m.group(2)
                        if kind == "PCT":
                            try:
                                job.progress = max(job.progress, float(msg))
                            except ValueError:
                                pass
                        elif kind == "STAGE" and msg:
                            job.stage = msg[:300]
                        elif kind == "ERROR":
                            job.error = msg[:500]
                    now = time.time()
                    if now - last_persist > 5:
                        last_persist = now
                        self._persist(job)
        finally:
            rc = proc.wait()
            with self._lock:
                self._procs.pop(job.job_id, None)
        with self._lock:
            job.finished_at = time.time()

        result_file = Path(job.run_dir) / "result.json"
        result = None
        if result_file.exists():
            try:
                result = json.loads(result_file.read_text(encoding="utf-8"))
            except Exception:                                 # noqa: BLE001
                result = None

        cancelled = job.job_id in self._cancel_requested
        with self._lock:
            if cancelled:
                # Cancel wins: rc is necessarily non-zero after the process is
                # killed, so it cannot be used to report "failed"
                job.status = "cancelled"
                job.stage = "已取消（用户中断）"
                job.progress = min(job.progress, 99.0)
                job.error = None
            elif rc == 0 and result and result.get("ok"):
                job.status = "done"
                job.progress = 100.0
                job.stage = "计算完成"
                job.result = result
                job.error = None
            else:
                job.status = "failed"
                job.stage = "失败"
                job.error = (result or {}).get("error") or \
                    f"计算进程退出码 {rc}"

        # Export visualization data after a successful computation (cell binary + building 3D model).
        # It lives here rather than in the subprocess because it only needs GDAL,
        # not QGIS; and a failure here must not fail the whole job.
        if job.status == "done":
            self._export_viz(job)

        self._persist(job)
        if job.status == "done":
            self._write_cache(job)
            if job.serves_derived:
                # It is only an intermediate artifact serving derived requests: history keeps only the tier the user requested
                print(f"[job] 参考档 {job.job_id} 仅为派生请求服务，不写历史",
                      flush=True)
            else:
                try:
                    get_history().add(job)
                except Exception as exc:                      # noqa: BLE001
                    print(f"[job] 写入历史记录失败：{exc}", flush=True)
            # The reference tier just finished → fulfil the linear-scaling derived requests waiting on it
            self._fulfil_pending(job)
            # 【2026-12-01】Record the measured size + the free-space fallback
            if config.RETENTION_ON:
                self._post_run_storage(job)
        else:
            # The reference tier did not succeed (failed/cancelled) → derived requests waiting on it must not hang
            self._fail_pending(job)

    def _export_viz(self, job: Job) -> None:
        """Export the artifacts the front-end 3D visualization needs. Failure is not fatal."""
        art = (job.result or {}).get("artifacts") or {}
        hws = art.get("hws_tif")
        if not hws or not Path(hws).exists():
            return
        try:
            with self._lock:
                job.stage = "导出可视化数据"

            out_prefix = Path(job.run_dir) / "viz" / "grid"
            meta = gdal_ops.export_cell_grid(
                Path(hws), self.domain_dir / "domain_buildings.fgb",
                out_prefix, gust_factor=config.GUST_FACTOR,
            )
            art["grid_grd"] = str(out_prefix.with_suffix(".grd"))
            art["grid_meta"] = str(out_prefix.with_suffix(".grd.json"))
            art["grid_stats"] = meta.get("stats")
            job.result["artifacts"] = art

            # The building 3D model needs to be exported only once (independent of
            # wind conditions); cache it in the config dir
            bld = self.domain_dir / "buildings_3d"
            bmeta = bld.with_suffix(".bld.json")
            if not bmeta.exists():
                gdal_ops.export_buildings_3d(
                    self.domain_dir / "domain_buildings.fgb", bld,
                    simplify_tol_m=1.5)
            art["buildings_3d"] = str(bmeta)
            job.result["artifacts"] = art
        except Exception as exc:                              # noqa: BLE001
            print(f"[job] 可视化导出失败（不影响计算）：{exc}", flush=True)
            job.error = None


# ===========================================================================
# History index
#
# Design tradeoff: history entries **do not store the full wind field**.
# Wind forces scale linearly in URock (source InitWindField.py:2821,
# speedAtCanopyHeight = V_ref × log(...)), so reproducing any historical result
# only needs "the field from the precompute library for that direction ×
# (wind_speed / reference_wind_speed)".
# Each history entry therefore records only parameters and a stats summary;
# 100 entries total a few tens of KB instead of 10.5 GB.
# ===========================================================================

HISTORY_MAX = 100


class HistoryStore:
    """History: persisted in work/history.json, rebuilt automatically after a service restart."""

    def __init__(self, path: Path, runs_dir: Path):
        self.path = Path(path)
        self.runs_dir = Path(runs_dir)
        self.items: list[dict] = []
        self._lock = threading.RLock()
        self._load()

    # ------------------------------------------------------------- read/write
    def _load(self) -> None:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self.items = data
                    return
            except Exception:                                 # noqa: BLE001
                pass
        self.items = []
        self._rebuild()

    def _rebuild(self) -> None:
        """Rebuild the index by scanning the runs/ dir after a service restart (in case the index is lost)."""
        found = []
        if not self.runs_dir.exists():
            return
        for d in self.runs_dir.iterdir():
            if not d.is_dir() or d.name.startswith("_"):
                continue
            jf = d / "job.json"
            if not jf.exists():
                continue
            try:
                j = json.loads(jf.read_text(encoding="utf-8"))
            except Exception:                                 # noqa: BLE001
                continue
            if j.get("status") != "done":
                continue
            found.append(self._entry_from_job(j))
        found.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        self.items = found[:HISTORY_MAX]
        self._flush()

    @staticmethod
    def _entry_from_job(j: dict) -> dict:
        res = j.get("result") or {}
        art = res.get("artifacts") or {}
        gs = art.get("grid_stats") or {}
        ratio = {}
        return {
            "job_id": j.get("job_id"),
            "wind_speed": j.get("wind_speed"),
            "wind_direction": j.get("wind_direction"),
            "ref_wind_height": j.get("ref_wind_height"),
            "horizontal_res": j.get("horizontal_res"),
            "vertical_res": j.get("vertical_res"),
            "height_cap": j.get("height_cap"),
            "output_height": j.get("output_height"),
            # 【2026-11-18】Wind profile type: the history list/restore must show it (user point lists are not stored in history)
            "profile_type": j.get("profile_type") or "power",
            "created_at": j.get("created_at"),
            "finished_at": j.get("finished_at"),
            "elapsed_s": j.get("elapsed_s"),
            "run_dir": j.get("run_dir"),
            # Provenance of a wind-speed linearly scaled derived tier (the front-end history list labels it "scaled from 10 m/s")
            "speed_scale": j.get("speed_scale"),
            "derived_from": j.get("derived_from"),
            "stats": {
                "hws_max": gs.get("hws_max"),
                "hws_mean": gs.get("hws_mean"),
                "gust_max": gs.get("gust_max"),
                "n_cells_valid": gs.get("n_cells_valid"),
                "high_ratio": ratio.get("high"),
            },
        }

    def _flush(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.items, indent=2, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self.path)
        except Exception:                                     # noqa: BLE001
            pass

    # ------------------------------------------------------------- operations
    def add(self, job: "Job") -> None:
        with self._lock:
            entry = self._entry_from_job({
                "job_id": job.job_id,
                "wind_speed": job.wind_speed,
                "wind_direction": job.wind_direction,
                "ref_wind_height": job.ref_wind_height,
                "horizontal_res": job.horizontal_res,
                "vertical_res": job.vertical_res,
                "height_cap": job.height_cap,
                "output_height": job.output_height,
                "profile_type": job.profile_type,
                "created_at": job.created_at,
                "finished_at": job.finished_at,
                "elapsed_s": job.elapsed_s,
                "run_dir": job.run_dir,
                "status": "done",
                "result": job.result,
                "speed_scale": job.speed_scale,
                "derived_from": job.derived_from,
            })
            # Deduplicate by signature (recomputing the same wind condition does not create two history entries)
            self.items = [x for x in self.items
                          if x.get("job_id") != entry["job_id"]]
            self.items.insert(0, entry)
            # 【2026-12-01】No longer truncated by entry count: how many are kept is decided by the storage budget
            # (when storage.Reclaimer deletes a reference tier it deletes the whole group of history entries).
            self._flush()

    def list(self) -> list[dict]:
        with self._lock:
            return list(self.items)

    def clear(self) -> None:
        with self._lock:
            self.items = []
            self._flush()

    def drop(self, job_ids) -> int:
        """Delete history entries by job_id (for storage cleanup); returns the number actually removed."""
        s = {str(j) for j in (job_ids or ()) if j}
        if not s:
            return 0
        with self._lock:
            before = len(self.items)
            self.items = [x for x in self.items if x.get("job_id") not in s]
            removed = before - len(self.items)
            if removed:
                self._flush()
            return removed


_history: HistoryStore | None = None


def get_history() -> HistoryStore:
    global _history
    if _history is None:
        _history = HistoryStore(config.WORK_DIR / "history.json",
                                config.RUNS_DIR)
    return _history


_reclaimer: storage.Reclaimer | None = None


def get_reclaimer() -> storage.Reclaimer:
    global _reclaimer
    if _reclaimer is None:
        _reclaimer = storage.Reclaimer(
            config.RUNS_DIR, config.CACHE_DIR, config.WORK_DIR,
            config.CONFIG_DIR,
            min_free_bytes=config.MIN_FREE_BYTES,
            safety=config.SIZE_SAFETY)
    return _reclaimer


# ===========================================================================
# Singleton
# ===========================================================================

_manager: JobManager | None = None


def get_manager() -> JobManager:
    global _manager
    if _manager is None:
        # Plugin dirs are detected centrally by qgis_env (it handles redirected %APPDATA% etc.)
        try:
            from .qgis_env import find_plugin_dirs
            plugin_dirs = find_plugin_dirs()
        except Exception:                                     # noqa: BLE001
            plugin_dirs = []
        _manager = JobManager(
            domain_dir=config.CONFIG_DIR,
            buildings_path=config.BUILDINGS_SHP,
            qgis_prefix=config.QGIS_PREFIX,
            plugin_dirs=plugin_dirs,
            max_concurrent=config.MAX_CONCURRENT_JOBS,
        )
        _manager.start()
    return _manager
