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
from . import storage

STAGE_RE = re.compile(r"^\[(STAGE|PCT|ERROR|WARN|INFO|DONE)\]\s*(.*)$")

# 派生档（非参考风速）的临时产物目录：**不进预计算库**，服务重启即可清空。
# 放在预计算库之外，避免 runs/ 被风速组合撑大，也避免被历史索引扫到。
DERIVED_TMP_DIR = config.WORK_DIR.parent / "_derived_runtime"
# 派生档产物的**持久**目录（2026-11-04）：派生结果要进历史记录，历史条目在服务
# 重启后还得能打开，所以不能放在开机就清空的 _derived_runtime 里。
# 仍然与预计算库 runs/ 分开放，避免"派生档污染主库"。
DERIVED_DIR = config.WORK_DIR / "derived"

# 派生档"等参考档"期间把参考档进度当自己的进度上报，但**封顶 99**：
# 参考档真算占整条链路 ~99.5%（30–40 min），最后按风速缩放只要 0.1–0.2 s。
# 封顶是为了不出现"进度 100% 但结果还没出来"（假完成比慢更伤信任）。
DERIVED_REF_PROGRESS_MAX = 99.0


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

    # 【2026-11-18】风廓线：power（默认）/ urban / user。
    #   user 的廓线是**绝对风速**，与输入风速无关 ⇒ 这类任务不进派生缩放路径，
    #   每次都是"参考档"；profile_points 只对 user 有意义（[[z, v], ...]）。
    profile_type: str = "power"
    profile_points: list | None = None

    # 派生档是否把产物落进预计算库（runs//cache//history）。
    # ⚠️ 必须是 False：预计算库里**只允许有 12 个参考档**（用户 2026-09-28 要求的
    #    数据隔离）。派生是"现算现用"，0.1–0.2 s 就能重算，没有任何保留价值；
    #    一旦落库，库/历史就会被风速组合撑爆，还会让"库里有什么"变得不可知。
    persist_artifacts: bool = True
    # 这条参考档是"为了兑现某个非参考风速请求"才跑的（中间产物）：
    # 它不写历史，历史只记用户真正请求的那条派生档。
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
        # 【2026-11-18】风廓线：**只有非默认（power）时才进指纹**，
        # 保证原有 12 档 power 缓存逐位命中（键完全不变）。
        **({"profile": profile_key} if profile_key else {}),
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
                 cache_root: Path | None = None):
        self.domain_dir = Path(domain_dir)
        self.buildings_path = Path(buildings_path)
        self.qgis_prefix = qgis_prefix
        self.plugin_dirs = plugin_dirs
        self.max_concurrent = max(1, int(max_concurrent))
        # 产物落盘位置可覆盖（默认 = 全局常量，即主库 app/work/library）。
        # 留这个口子是给测试/隔离用的：测试绝不能往主库 runs/cache 里写垃圾。
        self.runs_root = Path(runs_root) if runs_root else Path(config.RUNS_DIR)
        self.cache_root = Path(cache_root) if cache_root else Path(config.CACHE_DIR)
        # ⚠️ 必须自己建目录：`_write_cache` 在父目录不存在时会抛异常
        #    （原来只是静默吞掉，表现成"永远不命中缓存、每次都重算"）。实测踩过。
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
        # 正在运行的子进程（job_id → Popen），取消时用来杀进程树
        self._procs: dict[str, subprocess.Popen] = {}
        # 已请求取消的 job_id：worker 取到队列里的任务时先看这里，避免白启动
        self._cancel_requested: set[str] = set()
        # 等参考档的派生请求（参考档签名 → [(派生 job_id, 风速), ...]）：
        # 参考档算完后由 _fulfil_pending 统一兑现，不必让用户重提
        self._pending: dict[str, list[tuple[str, float]]] = {}
        # 已经计过"复用次数"的派生任务（保证一次派生只 +1，见 _apply_derivation）
        self._bump_done: set[str] = set()

    # ------------------------------------------------------------- 生命周期
    def reindex_reference_cache(self) -> int:
        """把历史里已有的"参考风速档"重新登记成可复用参考档。

        【2026-12-04】背景：可复用索引只来自 `work/cache/*.json`。历史上有些目录
        只有结果、没有缓存文件（旧版本写的、或缓存被清理过），结果就是——
        明明库里有 10 m/s 参考档，提交 12 m/s 时仍会**重新排一次真算**，
        `_bump_reuse` 也就永远不触发，管理端的"调用次数"一直显示 0。

        这里在服务启动时扫一遍历史，把缺的参考档补回索引与缓存文件；
        指纹仍用 `wind_signature`（含 domain_tag），所以域变了自然不会被误认。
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
                    continue          # user 廓线不参与线性缩放，不进参考档索引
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
        # 派生档产物是临时的：服务一起来就清掉，避免长期堆积（重算只要 0.1–0.2 s）。
        _purge_derived_runtime()
        # 【2026-12-04】补回历史参考档的可复用索引（否则调用次数永远为 0）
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
        · 派生档（等参考档的那条）：它自己没有进程，取消它时**顺带**把为它服务的
          参考档也停掉（仅当参考档已经没有任何别的风速在等）——
          用户 2026-10-29 明确要求：否则点了取消，机器还要白算 30–40 分钟。
        半成品不进缓存（缓存只在成功时写），所以取消后重新提交会重新算。
        """
        linked: str | None = None      # 应当连带取消的参考档 job_id
        others = 0                     # 同一参考档上还有几个别的风速在等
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
                # 派生档：从"等参考档"名单里摘掉，并判断要不要连参考档一起停
                linked, others = self._drop_pending(job)
                # 万一它自己是参考档（有派生档在等）：别让等待者一直挂着
                if not job.derived_from:
                    self._fail_pending(job)
            else:
                job.status = "cancelled"
                job.stage = "正在中断计算进程…"
                self._persist(job)

        if proc is not None:
            # 杀进程放在锁外：taskkill 可能要几秒，不能占着管理器锁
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
            # 参考档没人再等了 → 一并取消（递归一层；参考档自己没有 derived_from）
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
            # 还有别的风速在等同一份参考档 → 它必须继续算，要说清楚
            msg += f"；{name}仍被其他 {others} 个风速占用，继续计算"
        return True, msg

    def _drop_pending(self, job: Job) -> tuple[str | None, int]:
        """把派生档从"等参考档"的挂起名单里摘掉。

        返回 ``(应当连带取消的参考档 job_id | None, 该参考档上剩余的等待者数)``。
        连带取消的条件：摘掉后它已经没有任何等待者，且它自己还在排队/运行。
        ⚠️ 调用者必须已持有 self._lock。
        """
        if not job.derived_from:
            return None, 0
        ref = self.jobs.get(job.derived_from)
        if ref is None:
            return None, 0
        lst = self._pending.get(ref.signature)
        if not lst or all(jid != job.job_id for jid, _ in lst):
            return None, 0                 # 不在挂起名单里（已兑现 / 参考档在缓存里）
        rest = [(jid, sp) for jid, sp in lst if jid != job.job_id]
        if rest:
            self._pending[ref.signature] = rest
            return None, len(rest)         # 还有别的风速在等 → 参考档必须继续算
        self._pending.pop(ref.signature, None)
        if ref.status in ("queued", "running"):
            return ref.job_id, 0
        return None, 0

    # ----------------------------------------------------------------- 提交
    def submit(self, wind_speed: float, wind_direction: float,
               ref_wind_height: float | None = None,
               horizontal_res: float | None = None,
               vertical_res: float | None = None,
               height_cap: float | None = None,
               output_height: float | None = None,
               force: bool = False,
               profile_type: str = "power",
               profile_points: list | None = None) -> Job:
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
        # 廓线进指纹：power（默认）不带这个键 ⇒ 与历史缓存逐位兼容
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
        # user 廓线是绝对风速（URock 忽略 V_ref）⇒ 不能走"10 m/s 基准 + 线性缩放"，
        # 一律当真算的参考档；urban 与 power 一样对 V_ref 线性，仍可派生。
        #
        # 【2026-12-01】存储预检：估算本次体积，空间不够先按"复用最少→最旧"
        # 删参考档（连带同参数不同风速的历史条目）；仍不够则抛 StorageError →
        # HTTP 层转 507，不启动计算。
        if config.RETENTION_ON:
            self._preflight_storage(horizontal_res, vertical_res,
                                    height_cap, profile_type)
        if profile_type == "user":
            return self._submit_reference(float(wind_speed), ref_sig, params, force)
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
                # 标记：这条 10 m/s 档只是中间产物，算完不写历史
                ref_job.serves_derived = True
                if ref_job.status == "done" and ref_job.result:
                    # 边界：参考档已经完成、但磁盘缓存缺失（写缓存失败 / 产物被清），
                    # 此刻 _fulfil_pending 早就跑过了 —— 再挂起就永远没人兑现，
                    # 表现成"进度 0% 一直不动"。直接拿它的产物派生，不排队。
                    ref = {"job_id": ref_job.job_id, "run_dir": ref_job.run_dir,
                           "result": ref_job.result}
                else:
                    job_id = uuid.uuid4().hex[:12]
                    now = time.time()
                    job = Job(job_id=job_id, signature=dsig, wind_speed=speed,
                              speed_scale=round(speed / float(config.REF_WIND_SPEED), 6),
                              derived_from=ref_job.job_id,
                              # status 仍是 queued（本任务确实还没开始算），
                              # 但 created_at/started_at 从**提交那一刻**起算：
                              # 等参考档也是等，否则"已用时"会一直显示 0:00。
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
        # 参考档产物已就绪（磁盘缓存，或上面的 done 边界）→ 直接派生（几秒）
        return self._derive_new_job(ref, speed, dsig, params)

    def _derive_new_job(self, ref: dict, speed: float, dsig: str,
                        params: dict) -> Job:
        job_id = uuid.uuid4().hex[:12]
        # ⚠️ 派生档的产物写到库外的临时目录，**不写进预计算库的 runs/**。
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
            # 缩放失败别把 job 卡在 running（前端会一直转圈 50%），标记失败并返回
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
                # 用户在最后 0.2 s 的缩放里点了取消 → 取消优先，别把结果盖回"完成"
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
        # 派生档虽然不写进主库 runs/，但它是**用户真正请求的那一档**：
        # 必须持久化（历史条目要能重开）+ 写缓存（同参数再提交秒回）+ **写历史**。
        self._persist(job)
        self._write_cache(job)
        try:
            get_history().add(job)
            print(f"[job] 派生档 {job.job_id}（{job.wind_direction:g}° @ "
                  f"{job.wind_speed:g} m/s）已入历史，产物在 {job.run_dir}",
                  flush=True)
        except Exception as exc:                                  # noqa: BLE001
            print(f"[job] 写入历史记录失败：{exc}", flush=True)
        # 【2026-12-01】参考档被复用一次（派生档从它缩放出来）+ 体积/空间兜底
        # 【2026-12-04】加"每个派生任务只计一次"的闸：同一次派生可能被重复走到
        #   （重试/补偿路径），实测会出现一次 +2，导致管理端的调用次数虚高。
        with self._lock:
            _first_bump = job.job_id not in self._bump_done
            self._bump_done.add(job.job_id)
        if _first_bump:
            self._bump_reuse(ref.get("signature"), job.job_id)
        if config.RETENTION_ON:
            self._post_run_storage(job)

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

    # ------------------------------------------------------------ 进度视图
    def _reference_of(self, job: Job) -> Job | None:
        """派生档正在"等参考档"时，返回它等的那条参考档任务（否则 None）。

        ⚠️ 只在派生档还是 queued/running 时返回：已完成/已取消/已失败的派生档
        必须按**自己的**状态显示，不能拿参考档的 100% 冒充自己的进度。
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
        """任务视图（返回给前端的 JSON）。**不要用 to_dict() 直接回前端。**

        为什么需要这一层：提交非参考风速（比如 15 m/s）时，系统先自动排一条
        10 m/s 参考档真算，派生档自己只是"挂起等 + 最后缩 0.2 s"。直接用
        to_dict()，前端拿到的派生档进度**永远是 0**（参考档的进度没人上报），
        所以进度条 30–40 分钟一动不动 —— 用户实测反馈的就是这个。

        这里把参考档的进度/阶段接到派生档上，前端一行都不用改就能看到进度。
        """
        d = job.to_dict()
        # 不是本管理器管的 job（服务重启后从磁盘恢复的）→ 原样返回
        if self.jobs.get(job.job_id) is not job:
            return d
        ref = self._reference_of(job)
        if ref is None:
            return d
        rp = max(0.0, min(100.0, float(ref.progress or 0.0)))
        scale = float(job.speed_scale or 1.0)
        verb = {"running": "计算中", "queued": "排队中",
                "done": "已完成"}.get(ref.status, "处理中")
        # 参考档还在排队时进度必然是 0%，写"0%"只会让人以为卡住
        head = f"{ref.wind_speed:g} m/s 参考档{verb}"
        if ref.status != "queued":
            head += f" {rp:.0f}%"
        detail = (ref.stage or "").strip()
        suffix = f"（{detail}）" if detail and detail != verb else ""
        d.update({
            "phase": "reference",       # reference = 正在算参考档，之后才轮到缩放
            "ref_job_id": ref.job_id,
            "ref_status": ref.status,
            "ref_progress": round(rp, 1),
            "ref_stage": ref.stage,
            "ref_wind_speed": ref.wind_speed,
            "ref_elapsed_s": ref.elapsed_s,
            # 进度条用这个值：跟参考档走，封顶 99%（最后 1% 留给缩放落地）
            "progress": round(min(DERIVED_REF_PROGRESS_MAX, rp), 1),
            "stage": f"{head}{suffix} · 算完后按风速 ×{scale:g} 线性缩放",
        })
        if ref.status == "done":
            # 参考档刚完成、_fulfil_pending 还没跑到：别显示"计算中 100%"
            d["stage"] = (f"{ref.wind_speed:g} m/s 参考档已完成，"
                          f"正在按风速 ×{scale:g} 线性缩放…")
            d["progress"] = DERIVED_REF_PROGRESS_MAX
        return d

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
        # 【2026-12-01】复用计数：存储清理时"优先删最少被复用的结果"靠它
        # last_used_at 同时更新 —— 并列时按"最久没被用过"删（LRU），
        # 否则新算出、复用次数 0 的结果会被误伤。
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
        # 覆盖写时要保住旧的复用计数（重算同一签名不应把统计清零）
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
            # 存储清理用：复用次数与"最后一次被使用的时间"（LRU 依据）
            "reuse": int(old.get("reuse") or 0),
            "last_used_at": float(old.get("last_used_at")
                                  or job.finished_at or time.time()),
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
                "profile_type": job.profile_type,
                "profile_points": job.profile_points,
            },
        }
        try:
            self._cache_path(job.signature).write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8")
        except Exception as exc:                              # noqa: BLE001
            # 不要静默吞：缓存写失败会导致"每次重算"，是必须能被看见的故障
            print(f"[job] ⚠️ 写缓存失败（{job.signature}）：{exc}", flush=True)

    # ------------------------------------------------ 存储预算（2026-12-01）
    def _active_run_dirs(self, exclude_job_id=None) -> list:
        """排队中/运行中任务的产物目录 —— 清理时必须跳过。"""
        with self._lock:
            return [j.run_dir for j in self.jobs.values()
                    if j.status in ("queued", "running")
                    and j.job_id != exclude_job_id]

    def _bump_reuse(self, sig, job_id=None) -> None:
        """参考档被复用一次（派生档从它缩放出来）计数 +1，并记录使用时间。

        【2026-12-04】按派生任务 id 去重（记进缓存文件的 bumped_jobs）：
        同一次派生会被多条路径重复走到，实测一次提交 +2，导致"调用次数"虚高。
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
        """提交前预检：空间不够先按"复用最少→最旧"删参考档；仍不够则拒绝提交。"""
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
        """结果落盘后：记录实测体积；可用 < 保底 则继续删最久未复用的参考档。"""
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
            # user 廓线的 CSV 由 _run_job 落在任务目录里，这里只给路径
            "profile_file": (str(Path(job.run_dir) / "profile.csv")
                             if job.profile_type == "user" else ""),
            "save_vector": True,
            "qgis_prefix": self.qgis_prefix,
            "plugin_dirs": self.plugin_dirs,
            # 本任务所属的**域目录**：runner 用它读 domain.json 做内存预检。
            # 不传就会读默认域的 domain.json，把单元数估错（实测踩过）。
            "domain_dir": str(self.domain_dir),
            # 本任务实际使用的高度封顶（前端可自定义；预检要按它算层数）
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
        # 【2026-11-18】自定义廓线：把点列写成 URock 认的两列 CSV（无表头）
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
            if job.serves_derived:
                # 它只是为派生请求服务的中间产物：历史里只留用户请求的那一档
                print(f"[job] 参考档 {job.job_id} 仅为派生请求服务，不写历史",
                      flush=True)
            else:
                try:
                    get_history().add(job)
                except Exception as exc:                      # noqa: BLE001
                    print(f"[job] 写入历史记录失败：{exc}", flush=True)
            # 参考档刚算完 → 兑现等它的那些线性缩放派生请求
            self._fulfil_pending(job)
            # 【2026-12-01】记录实测体积 + 可用空间兜底
            if config.RETENTION_ON:
                self._post_run_storage(job)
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
            # 【2026-11-18】风廓线类型：历史列表/恢复要显示（user 的点表不入历史）
            "profile_type": j.get("profile_type") or "power",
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
            # 同签名去重（重算同一个风况不产生两条历史）
            self.items = [x for x in self.items
                          if x.get("job_id") != entry["job_id"]]
            self.items.insert(0, entry)
            # 【2026-12-01】不再按条数截断：能留多少条由存储预算决定
            # （storage.Reclaimer 删参考档时整组连带删历史条目）。
            self._flush()

    def list(self) -> list[dict]:
        with self._lock:
            return list(self.items)

    def clear(self) -> None:
        with self._lock:
            self.items = []
            self._flush()

    def drop(self, job_ids) -> int:
        """按 job_id 删除历史条目（存储清理用）；返回实际删除条数。"""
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
