"""任务管理：提交、排队、执行、状态查询、结果缓存。

设计要点
--------
* **一任务一子进程**：每个 URock 计算都在独立子进程里跑，崩溃隔离 + JVM 内存回收。
* **签名缓存**：同一组参数（风向/风速/网格/封顶/建筑数据）只算一次，之后秒回。
  这是网站体验的关键 —— URock 单次计算是分钟级，不可能每次请求都重算。
* **单并发**：默认同时只跑 1 个计算（内存约束）。可配置。
* **实时进度**：采集子进程 stdout 里的 `[STAGE]` / `[PCT]` 标记。
* **可取消**：URock 单次计算 30–40 分钟且没有中间检查点，所以"取消"必然是
  丢弃式中断——杀掉整棵子进程树（runner 内部还有 JVM），半成品不进缓存。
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

STAGE_RE = re.compile(r"^\[(STAGE|PCT|ERROR|WARN|INFO|DONE)\]\s*(.*)$")

# 派生档（非参考风速）的临时产物目录：**不进预计算库**，服务重启即可清空。
# 放在预计算库之外，避免 runs/ 被风速组合撑大，也避免被历史索引扫到。
DERIVED_TMP_DIR = config.WORK_DIR.parent / "_derived_runtime"


# ===========================================================================
# 任务模型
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

    # 线性缩放派生档（见 app/server/derive_scaled.py）：
    # 由参考风速档（config.REF_WIND_SPEED）缩放得到，没有跑过 URock。
    speed_scale: float = 1.0
    derived_from: str | None = None

    # 派生档是否把产物落进预计算库（runs//cache//history）。
    # ⚠️ 必须是 False：预计算库里**只允许有 12 个参考档**（用户 2026-09-28 要求的
    #    数据隔离）。派生是"现算现用"，0.1–0.2 s 就能重算，没有任何保留价值；
    #    一旦落库，库/历史就会被风速组合撑爆，还会让"库里有什么"变得不可知。
    persist_artifacts: bool = True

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
                   output_height: float, domain_tag: str) -> str:
    """参数指纹。风向按 1° 取整（URock 的输入本身就是整度级）。

    ⚠️ **风速故意不参与指纹**（2026-09-24 接入线性缩放时改的）：

    * 依据：URock 的风场对参考风速严格线性（§5.4 实测，见 derive_scaled.py 注释）；
    * 结果：库里每个风向只存一份 ``config.REF_WIND_SPEED``（10 m/s）参考档，
      其它风速由 ``derive_scaled.py`` 秒级缩放派生，不必重算 30 分钟；
    * **不会让既有缓存失效**：库里 12 档都是在 10 m/s 下算的，指纹里的 v 本来
      就是 10.0，所以新旧键逐位相同（12 档缓存照常命中，实测确认）。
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
    }, sort_keys=True)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def derived_signature(ref_sig: str, wind_speed: float) -> str:
    """派生档（参考档 + 具体风速）的缓存键。"""
    return hashlib.sha256(
        f"{ref_sig}|v{round(float(wind_speed), 1):.1f}".encode()).hexdigest()[:16]


def _purge_derived_runtime() -> None:
    """清空派生档的临时产物目录（服务启动时调用；失败不影响服务）。"""
    import shutil

    try:
        if DERIVED_TMP_DIR.exists():
            shutil.rmtree(DERIVED_TMP_DIR, ignore_errors=True)
            print(f"[job] 已清空派生档临时目录：{DERIVED_TMP_DIR}", flush=True)
    except Exception:                                         # noqa: BLE001
        pass


# ===========================================================================
# 任务管理器
# ===========================================================================

class JobManager:
    def __init__(self, domain_dir: Path, buildings_path: Path,
                 qgis_prefix: str | None, plugin_dirs: list[str],
                 max_concurrent: int = 1,
                 runs_root: Path | None = None,
                 cache_root: Path | None = None,
                 history_path: Path | None = None):
        self.domain_dir = Path(domain_dir)
        self.buildings_path = Path(buildings_path)
        self.qgis_prefix = qgis_prefix
        self.plugin_dirs = plugin_dirs
        self.max_concurrent = max(1, int(max_concurrent))
        # ⚠️ 产物落盘位置必须可覆盖：
        #    config.RUNS_DIR / CACHE_DIR 是**全局常量**（指向主库 app/work/library），
        #    小区级精算必须写到自己的域目录，否则会污染主库的 runs/cache/history。
        #    实测踩过：精算第一个 job 直接落进了主库（cache/runs/history 12→13）。
        self.runs_root = Path(runs_root) if runs_root else Path(config.RUNS_DIR)
        self.cache_root = Path(cache_root) if cache_root else Path(config.CACHE_DIR)
        # ⚠️ 必须自己建目录：默认路径在主库启动时已被建好，但精算域是新目录，
        #    不建的话 `_write_cache` 会因父目录不存在而抛异常（原来只是静默吞掉），
        #    表现成"精算永远不命中缓存、每次都重算"。实测踩过。
        for _d in (self.runs_root, self.cache_root):
            try:
                _d.mkdir(parents=True, exist_ok=True)
            except Exception:                                 # noqa: BLE001
                pass
        # 历史文件：None = 主库；精算域传自己的 history.json。
        # ⚠️ 必须绑在 manager 上，不能用"提交时临时 set_history_override"——
        #    job 是**异步**跑的，提交线程返回时就把重定向清掉了，
        #    结果历史仍然写进主库（实测踩过：主库历史 12→13）。
        self.history_path = Path(history_path) if history_path else None

        self.jobs: dict[str, Job] = {}
        self._by_signature: dict[str, str] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._lock = threading.RLock()
        self._workers: list[threading.Thread] = []
        self._stop = threading.Event()
        # 正在运行的子进程（job_id → Popen），取消时用来杀进程树
        self._procs: dict[str, subprocess.Popen] = {}
        # 已请求取消的 job_id：worker 取到队列里的任务时先看这里，避免白启动
        self._cancel_requested: set[str] = set()
        # 等参考档的派生请求（参考档签名 → [(派生 job_id, 风速), ...]）：
        # 参考档算完后由 _fulfil_pending 统一兑现，不必让用户重提
        self._pending: dict[str, list[tuple[str, float]]] = {}

    # ------------------------------------------------------------- 生命周期
    def start(self) -> None:
        # 派生档产物是临时的：服务一起来就清掉，避免长期堆积（重算只要 0.1–0.2 s）。
        _purge_derived_runtime()
        for i in range(self.max_concurrent):
            t = threading.Thread(target=self._worker, name=f"urock-worker-{i}",
                                 daemon=True)
            t.start()
            self._workers.append(t)

    def stop(self) -> None:
        self._stop.set()
        # 关服务时别把计算进程留成孤儿（它们各占几个 GB 内存）
        with self._lock:
            procs = list(self._procs.items())
        for job_id, proc in procs:
            self._kill_tree(proc)

    # --------------------------------------------------------------- 取消
    @staticmethod
    def _kill_tree(proc: subprocess.Popen) -> None:
        """结束子进程**及其全部后代**。

        为什么必须杀树：URock runner 内部会通过 JPype 起一个 JVM，QGIS/GDAL
        也可能再派生子进程；只杀父进程会留下占着几 GB 内存的孤儿进程。
        Windows 用 taskkill /T，POSIX 靠 start_new_session 建的进程组。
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
        # 【2026-10-28】兜底：runner 里写过 `_engine.pid`（引擎自己的 pid）。
        # 万一引擎不在 runner 的进程组里（历史版本留下的 start_new_session），
        # 这里按 pid 再补一刀，避免"显示已取消、引擎还在跑"。
        try:
            for pidf in Path(proc.args[proc.args.index("--spec") + 1]).parent.glob("_engine.pid"):
                ep = int(pidf.read_text(encoding="utf-8").strip() or 0)
                if ep > 1:
                    os.killpg(os.getpgid(ep), signal.SIGKILL)
        except Exception:                                     # noqa: BLE001
            pass

    def cancel(self, job_id: str) -> tuple[bool, str]:
        """取消任务，返回 (是否受理, 说明)。

        · 排队中：只打标记，worker 取到时直接跳过（不启动任何进程）；
        · 运行中：杀掉整棵子进程树，状态置 cancelled；
        · 已完成/已失败/已取消：不受理（避免把成功结果改坏）。
        半成品不进缓存（缓存只在成功时写），所以取消后重新提交会重新算。
        """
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
                # 还在队列里：标记即可，worker 会跳过
                job.status = "cancelled"
                job.stage = "已取消（排队中，未开始计算）"
                job.finished_at = time.time()
                job.error = None
                self._persist(job)
                return True, "已取消排队中的任务"

            job.status = "cancelled"
            job.stage = "正在中断计算进程…"
            self._persist(job)

        # 杀进程放在锁外：taskkill 可能要几秒，不能占着管理器锁
        self._kill_tree(proc)

        with self._lock:
            if job.finished_at is None:
                job.finished_at = time.time()
            job.stage = "已取消（用户中断）"
            self._persist(job)
        return True, "已中断计算进程，清理了子进程树"

    # ----------------------------------------------------------------- 提交
    def submit(self, wind_speed: float, wind_direction: float,
               ref_wind_height: float | None = None,
               horizontal_res: float | None = None,
               vertical_res: float | None = None,
               height_cap: float | None = None,
               output_height: float | None = None,
               force: bool = False) -> Job:
        """提交一次风况。

        风速维度不再进指纹：库里每个风向只存一份**参考风速档**
        （``config.REF_WIND_SPEED``，当前 10 m/s），其它风速由它线性缩放派生
        （`app/server/derive_scaled.py`，几秒出结果）。参考档本身不在时才排一次
        真实计算，并把等待它的各个风速请求挂起，算完自动兑现。
        """
        ref_wind_height = ref_wind_height or config.REF_WIND_HEIGHT
        horizontal_res = horizontal_res or config.HORIZONTAL_RES
        vertical_res = vertical_res or config.VERTICAL_RES
        height_cap = height_cap if height_cap is not None else config.HEIGHT_CAP
        output_height = output_height or config.OUTPUT_HEIGHT

        ref_speed = float(config.REF_WIND_SPEED)
        domain_tag = self._domain_tag()
        ref_sig = wind_signature(ref_speed, wind_direction, ref_wind_height,
                                 horizontal_res, vertical_res, height_cap,
                                 output_height, domain_tag)
        params = {
            "wind_direction": wind_direction,
            "ref_wind_height": ref_wind_height,
            "horizontal_res": horizontal_res,
            "vertical_res": vertical_res,
            "height_cap": height_cap,
            "output_height": output_height,
        }
        if abs(float(wind_speed) - ref_speed) < 1e-6:
            return self._submit_reference(ref_speed, ref_sig, params, force)
        return self._submit_derived(float(wind_speed), ref_sig, params, force)

    # ---------------------------------------------------- 参考风速档（真算）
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

    # --------------------------------------------- 非参考风速（线性缩放派生）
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
                # 参考档还没算过：先让它排上队，再把本请求挂起；
                # 参考档算完会在 _fulfil_pending 里自动缩放兑现。
                ref_job = self._submit_reference(
                    float(config.REF_WIND_SPEED), ref_sig, params, force)
                job_id = uuid.uuid4().hex[:12]
                job = Job(job_id=job_id, signature=dsig, wind_speed=speed,
                          speed_scale=round(speed / float(config.REF_WIND_SPEED), 6),
                          derived_from=ref_job.job_id,
                          status="queued", progress=0.0,
                          stage=(f"排队中（等 {config.REF_WIND_SPEED:g} m/s 参考档"
                                 f"算完后按风速线性缩放）"),
                          run_dir=str(DERIVED_TMP_DIR / job_id),
                          persist_artifacts=False, **params)
                self.jobs[job_id] = job
                self._by_signature[dsig] = job_id
                Path(job.run_dir).mkdir(parents=True, exist_ok=True)
                self._pending.setdefault(ref_sig, []).append((job_id, speed))
                return job
        # 参考档在磁盘缓存里 → 直接派生（几秒）
        return self._derive_new_job(ref, speed, dsig, params)

    def _derive_new_job(self, ref: dict, speed: float, dsig: str,
                        params: dict) -> Job:
        job_id = uuid.uuid4().hex[:12]
        # ⚠️ 派生档的产物写到库外的临时目录，**不写进预计算库的 runs/**。
        run_dir = DERIVED_TMP_DIR / job_id
        run_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        job = Job(job_id=job_id, signature=dsig, wind_speed=speed,
                  status="running", progress=50.0, stage="按风速线性缩放中…",
                  created_at=now, started_at=now,
                  run_dir=str(run_dir), persist_artifacts=False, **params)
        with self._lock:
            self.jobs[job_id] = job
            self._by_signature[dsig] = job_id
        self._apply_derivation(job, ref, speed)
        return job

    def _derive_artifacts(self, ref: dict, out_dir: Path, speed: float) -> dict:
        """把参考档产物线性缩放写进 out_dir（只碰产物，不改任务状态）。"""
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
        """生成缩放产物 → 写 result.json → 把 job 置 done（含缓存与历史）。"""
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
            job.status = "done"
            job.progress = 100.0
            job.stage = (f"已完成（由 {config.REF_WIND_SPEED:g} m/s 参考档"
                         f"线性缩放 ×{scale:g}，用时 {info['elapsed_s']:.1f} s）")
            job.result = result
            job.speed_scale = round(scale, 6)
            job.derived_from = ref.get("job_id")
            job.started_at = job.started_at or now
            job.finished_at = now
        if not job.persist_artifacts:
            # 派生档：不落库、不写缓存、不进历史（数据隔离，见 Job.persist_artifacts）。
            # 产物留在库外临时目录，供本次会话的 /api/results/... 取用。
            print(f"[job] 派生档 {job.job_id}（{job.wind_direction:g}° @ "
                  f"{job.wind_speed:g} m/s）不落库/不进历史，产物在 {job.run_dir}",
                  flush=True)
            return
        self._persist(job)
        self._write_cache(job)
        try:
            _job_history(self).add(job)
        except Exception as exc:                                  # noqa: BLE001
            print(f"[job] 写入历史记录失败：{exc}", flush=True)

    def _fail_pending(self, ref_job: Job) -> None:
        """参考档失败/被取消 → 把等它的派生请求也置为失败，别让它们一直挂着。"""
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
        """参考档算完后，兑现挂在它上面的各个风速派生请求。"""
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

    def list_recent(self, limit: int = 50) -> list[Job]:
        with self._lock:
            jobs = sorted(self.jobs.values(), key=lambda j: j.created_at,
                          reverse=True)
        return jobs[:limit]

    # --------------------------------------------------------------- 内部
    def _domain_tag(self) -> str:
        """用 domain.json 的内容指纹作为缓存键的一部分。

        建筑数据或封顶参数一变，指纹就变，旧缓存自动失效 —— 避免用旧结果
        冒充新数据的结果。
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
        # 产物必须真实存在，否则视为失效
        art = (data.get("result") or {}).get("artifacts") or {}
        hws = art.get("hws_tif")
        if not hws or not Path(hws).exists():
            return None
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
        payload = {
            "job_id": job.job_id,
            "signature": job.signature,
            "run_dir": job.run_dir,
            "result": job.result,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            # 派生档（线性缩放）的溯源信息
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
            },
        }
        try:
            self._cache_path(job.signature).write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8")
        except Exception as exc:                              # noqa: BLE001
            # 不要静默吞：缓存写失败会导致"每次重算"，是必须能被看见的故障
            print(f"[job] ⚠️ 写缓存失败（{job.signature}）：{exc}", flush=True)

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
            "profile_type": config.PROFILE_TYPE,
            "save_vector": True,
            "qgis_prefix": self.qgis_prefix,
            "plugin_dirs": self.plugin_dirs,
            # 本任务所属的**域目录**：runner 用它读 domain.json 做内存预检。
            # 不传就会读主库的 domain.json（精算小域会被按全区的 41.7M 单元
            # 误判成内存不足 —— 实测踩过）。
            "domain_dir": str(self.domain_dir),
            # 本任务实际使用的高度封顶（精算可自定义；预检要按它算层数）
            "height_cap": float(job.height_cap),
        }

    def _run_job(self, job: Job) -> None:
        with self._lock:
            # 排队期间被取消：直接跳过，不启动任何进程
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
        spec_path = Path(job.run_dir) / "spec.json"
        spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False),
                             encoding="utf-8")

        env = dict(os.environ)
        env["JAVA_TOOL_OPTIONS"] = config.JAVA_TOOL_OPTIONS
        env.setdefault("QT_QPA_PLATFORM", "offscreen")

        # 【S2 · 2026-10-27】计算内核可切换：
        #   LW_RUNNER=engine（默认）→ engine_runner.py（本项目自有引擎 run_prod.sh）
        #   LW_RUNNER=qgis          → urock_runner.py（旧的 QGIS/UMEP 路径，留作对照）
        _runner_name = os.environ.get("LW_RUNNER", "engine").strip().lower()
        _runner_file = ("urock_runner.py" if _runner_name == "qgis"
                        else "engine_runner.py")
        runner = Path(__file__).resolve().parent / _runner_file
        cmd = [sys.executable, str(runner), "--spec", str(spec_path)]

        # 说明：stdout 必须管道读取以解析进度；stderr 合并进 stdout。
        # start_new_session（POSIX）让子进程自成进程组，取消时能整组杀干净。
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
                # 取消优先：进程被杀后 rc 必然非 0，不能据此报"失败"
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

        # 计算成功后导出可视化数据（格子二进制 + 建筑 3D 模型）。
        # 放在这里而不是子进程里，是因为它只需要 GDAL，不需要 QGIS；
        # 而且失败时不应该让整个任务算作失败。
        if job.status == "done":
            self._export_viz(job)

        self._persist(job)
        if job.status == "done":
            self._write_cache(job)
            try:
                _job_history(self).add(job)
            except Exception as exc:                          # noqa: BLE001
                print(f"[job] 写入历史记录失败：{exc}", flush=True)
            # 参考档刚算完 → 兑现等它的那些线性缩放派生请求
            self._fulfil_pending(job)
        else:
            # 参考档没算成（失败/取消）→ 等它的派生请求不能一直挂着
            self._fail_pending(job)

    def _export_viz(self, job: Job) -> None:
        """导出前端 3D 可视化所需的产物。失败不致命。"""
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

            # 建筑 3D 模型只需导出一次（与风况无关），缓存到 config 目录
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
# 历史记录索引
#
# 设计取舍：历史条目**不保存完整风场**。
# 风力对 URock 是线性缩放的（源码 InitWindField.py:2821 里
# speedAtCanopyHeight = V_ref × log(...)），所以重现任意历史结果只需
# 「按风向取预计算库中的场 × (风速/参考风速)」。
# 因此每条历史只记录参数与统计摘要，100 条合计约几十 KB 而不是 10.5 GB。
# ===========================================================================

HISTORY_MAX = 100


class HistoryStore:
    """历史记录：持久化在 work/history.json，服务重启后可自动重建。"""

    def __init__(self, path: Path, runs_dir: Path):
        self.path = Path(path)
        self.runs_dir = Path(runs_dir)
        self.items: list[dict] = []
        self._lock = threading.RLock()
        self._load()

    # ------------------------------------------------------------- 读写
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
        """服务重启后扫描 runs/ 目录重建索引（防止索引丢失）。"""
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
            "created_at": j.get("created_at"),
            "finished_at": j.get("finished_at"),
            "elapsed_s": j.get("elapsed_s"),
            "run_dir": j.get("run_dir"),
            # 风速线性缩放派生档的溯源（前端历史列表据此标注"由 10 m/s 缩放"）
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

    # ------------------------------------------------------------- 操作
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
                "created_at": job.created_at,
                "finished_at": job.finished_at,
                "elapsed_s": job.elapsed_s,
                "run_dir": job.run_dir,
                "status": "done",
                "result": job.result,
                "speed_scale": job.speed_scale,
                "derived_from": job.derived_from,
            })
            # 同签名去重（重算同一个风况不产生两条历史）
            self.items = [x for x in self.items
                          if x.get("job_id") != entry["job_id"]]
            self.items.insert(0, entry)
            del self.items[HISTORY_MAX:]
            self._flush()

    def list(self) -> list[dict]:
        with self._lock:
            return list(self.items)

    def clear(self) -> None:
        with self._lock:
            self.items = []
            self._flush()


_history: HistoryStore | None = None

# 历史文件的重定向（供**小区级精算**使用）。
# 精算域与主库是两套数据，精算的 job 绝不能写进主库的 history.json
# （用户明确要求数据隔离：主库历史固定 12 条）。
# 由 `tile_jobs.submit_tile()` 在提交线程里成对设置/清除。
_history_path_override: Path | None = None
_history_runs_override: Path | None = None


def set_history_override(path: Path | None, runs_dir: Path | None) -> None:
    """把历史写入重定向到别的文件；传 None 恢复主库。"""
    global _history_path_override, _history_runs_override
    _history_path_override = Path(path) if path is not None else None
    _history_runs_override = Path(runs_dir) if runs_dir is not None else None


def get_history() -> HistoryStore:
    # 精算（Tier-2）用独立的历史文件：见 history_path_override。
    # 必须在读 _history 之前判断 —— 否则第一次调用就把主库历史缓存住了。
    global _history
    if _history_path_override is not None:
        return HistoryStore(_history_path_override, _history_runs_override)
    if _history is None:
        _history = HistoryStore(config.WORK_DIR / "history.json",
                                config.RUNS_DIR)
    return _history


def _job_history(manager) -> "HistoryStore":
    """取"这个 manager 该往哪写历史"的 HistoryStore。

    manager.history_path 为空 = 主库（走全局单例，保持原行为）。
    """
    hp = getattr(manager, "history_path", None)
    if not hp:
        return get_history()
    return HistoryStore(Path(hp), manager.runs_root)


# ===========================================================================
# 单例
# ===========================================================================

_manager: JobManager | None = None


def get_manager() -> JobManager:
    global _manager
    if _manager is None:
        # 插件目录交给 qgis_env 统一探测（它会处理 %APPDATA% 被重定向等情况）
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
