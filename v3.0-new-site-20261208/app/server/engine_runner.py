#!/usr/bin/env python3
"""S2 · 引擎计算子进程（替代 `urock_runner.py` 的 QGIS/UMEP 路径）。

用**本项目自有引擎**（`engine/tests/run_prod.sh` → `halo_run.py`）算 15 m 风场，
然后把结果整理成旧站 Web 层认识的产物：

    <out_dir>/z1_5/<output_filename>.fgb           引擎产物（HWS/HWD/VWS/WS + 几何）
    <out_dir>/z1_5/<output_filename>HWS.tif        由 fgb 自建（raster_from_fgb）
    <out_dir>/Rockle_zones/*.geojson               引擎产物（分区，前端可视化）
    <out_dir>/halo_run.json / grid_meta.json       引擎运行信息（供 _api/results/meta）
    <out_dir>/result.json                          Web 层读这个（ok/artifacts/...）

与旧 runner 的**契约完全一致**：
    · 同样的 `--spec <spec.json>` 入参（字段见 `jobs.py::_build_spec`）
    · 同样的 stdout 协议：`[STAGE] 文案` / `[PCT] 0-100` / `[ERROR] 原因` / 末行 `[DONE]`
    · 同样的 `result.json`：`{ok, artifacts:{hws_tif, vector_fgb, run_info, z_dir}, ...}`

为什么要换：旧路径要 QGIS + UMEP 插件（Windows 专属、单档 ~29 min）；
新引擎纯 Python + JVM，15 m 全区 **640~715 s**，且产物逐位可复现。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

# 引擎入口（可用环境变量覆盖，便于换机器/换目录）
ENGINE_RUNNER = os.environ.get(
    "LW_ENGINE_RUNNER",
    # 默认按"站点根/../engine"猜；部署时由 .env 的 LW_ENGINE_RUNNER 指定（install.sh 会写）
    str(Path(__file__).resolve().parents[2] / "engine" / "tests" / "run_prod.sh"),
)
MAX_ITER = os.environ.get("LW_MAX_ITER", "2000")

#: 求解器"典型轮数"（实测 642~921，取 900 做进度分母；只影响进度条观感）
EXPECTED_ROUNDS = 900.0
_EPS_RE = re.compile(r"eps\s*=")
_INIT_DONE = "Time spent for wind speed initialization"
_SOLVER_DONE = "Time spent by the wind speed solver"


def stage(msg: str) -> None:
    print(f"[STAGE] {msg}", flush=True)


def pct(v: float) -> None:
    print(f"[PCT] {float(v):.1f}", flush=True)


def _monitor_engine_log(log_path: Path, proc: "subprocess.Popen",
                        t_start: float, expected_init: float) -> None:
    """**真实进度**：盯引擎日志（run_prod 把 halo_run 输出重定向到 `<out>.log`）。

    为什么需要它：run_prod 的 stdout 只有最后一行 `[run_prod] EXIT=...`，
    引擎跑 11 分钟期间 Web 端只看到 3% 不动 —— 进度条等于假的。
    这里按两个阶段推：
      · **初始化**：日志里出现 `Time spent for wind speed initialization` 之前，
        用"已过时间 / 预计初始化时间"线性推进（3% → 40%）；
      · **求解器**：之后数 `eps = ...` 行（每轮一行，是真实迭代数），
        按 `已迭代 / 900` 推进（40% → 68%）。
    并发安全：只读日志文件，不碰子进程。
    """
    pos = 0
    iters = 0
    t_export = time.time()
    phase = "init"
    last_emit = 0.0
    while proc.poll() is None:
        time.sleep(2.0)
        chunk = ""
        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as fh:
                fh.seek(pos)
                chunk = fh.read()
                pos = fh.tell()
        except OSError:
            pass
        if _INIT_DONE in chunk:
            phase = "solver"
        if _SOLVER_DONE in chunk:
            phase = "export"
            t_export = time.time()
            pct(68.0)
            stage("求解器完成，正在导出指标与矢量…")
        iters += len(_EPS_RE.findall(chunk))
        now = time.time()
        if now - last_emit < 2.5:
            continue
        last_emit = now
        el = now - t_start
        if phase == "export":
            # 求解器已结束、引擎在写指标/矢量：缓慢爬到 71%，等引擎退出后由主流程给 72%
            pct(min(71.0, 68.0 + 0.05 * max(0.0, now - t_export)))
            stage("导出指标与矢量…")
        elif phase == "init":
            frac = el / max(60.0, expected_init)
            if frac <= 1.0:
                # 预计时间内：线性 3% → 39.5%
                pct(3.0 + 36.5 * frac)
                stage(f"初始化中 {int(el)} s（预计 {int(expected_init)} s）")
            else:
                # 超出预计（几何链长短受数据影响）：**继续缓慢爬**（0.05%/s，约 3%/min），
                # 封顶 45%，避免出现"卡住不动"的假死观感
                pct(min(45.0, 39.5 + (el - expected_init) * 0.05))
                stage(f"初始化中 {int(el)} s（比预计慢，仍在算）")
        else:
            frac = min(1.0, iters / EXPECTED_ROUNDS)
            pct(45.0 + 23.0 * frac)
            stage(f"求解器迭代 {iters} 轮（约 {int(EXPECTED_ROUNDS)} 轮）")


def _expected_init_seconds(res: float, dz: float, cap: float) -> float:
    """估一下"初始化"要多久（用于进度条分母）。取引擎总时的 60%（实测 54~66%）。"""
    try:
        try:
            from . import estimate as _est          # 作为 server.engine_runner
        except ImportError:
            import estimate as _est                 # 直接脚本运行
        info = _est.estimate(res, dz, cap)
        return max(120.0, 0.60 * float(info.get("engine_seconds") or 600.0))
    except Exception:                               # noqa: BLE001
        return 400.0


def _write_result(path: Path, summary: dict) -> None:
    try:
        path.write_text(json.dumps(summary, indent=2, ensure_ascii=False),
                        encoding="utf-8")
    except Exception as exc:                                  # noqa: BLE001
        print(f"[ERROR] 写 result.json 失败：{exc}", flush=True)


def _fail(result_path: Path, summary: dict, msg: str, t0: float) -> int:
    summary["ok"] = False
    summary["error"] = msg
    summary["elapsed_s"] = round(time.time() - t0, 1)
    _write_result(result_path, summary)
    print(f"[ERROR] {msg}", flush=True)
    return 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--spec" not in argv:
        print("[ERROR] 用法：engine_runner.py --spec <spec.json>", flush=True)
        return 2
    spec_path = Path(argv[argv.index("--spec") + 1]).resolve()
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

    out_dir = Path(spec["out_dir"]).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    result_path = out_dir / "result.json"
    t0 = time.time()

    summary: dict = {
        "ok": False,
        "engine": "run_prod.sh",
        "engine_runner": ENGINE_RUNNER,
        "spec": spec,
        "stages": [],
    }
    stage("读取任务参数")

    buildings = Path(spec["buildings"]).resolve()
    if not buildings.exists():
        return _fail(result_path, summary, f"建筑文件不存在：{buildings}", t0)

    res = float(spec.get("horizontal_res") or 15.0)
    dz = int(float(spec.get("vertical_res") or 3))
    cap = float(spec.get("height_cap") or 150.0)
    direction = float(spec["wind_direction"])
    speed = float(spec["wind_speed"])
    # 【2026-11-12】风速参考高度由前端传入（默认 10 m）；引擎侧对应 z_ref。
    ref_h = float(spec.get("ref_wind_height") or 10.0)
    # 【2026-11-18】风廓线：power（默认）/ urban / user（user 需要 profile_file）
    prof = str(spec.get("profile_type") or "power")
    prof_file = spec.get("profile_file") or ""
    out_h = str(spec.get("output_heights", "1.5")).split(",")[0].strip()
    out_name = str(spec.get("output_filename") or "urock_output")
    zdir = "z" + out_h.replace(".", "_")

    cmd = [
        "bash", ENGINE_RUNNER,
        "-b", str(buildings),
        "-o", str(out_dir),
        "--res", f"{res:g}",
        "--dz", str(dz),
        "--cap", f"{cap:g}",
        "--dir", f"{direction:g}",
        "--speed", f"{speed:g}",
        "--ref-height", f"{ref_h:g}",
        "--profile-type", prof,
    ]
    if prof == "user" and prof_file:
        cmd += ["--profile-file", str(prof_file)]
    cmd += [
        "--zout", out_h,
        "--max-iter", str(int(MAX_ITER)),
        "-f",                     # out_dir 里已有 spec.json
    ]
    stage(f"启动引擎：{res:g} m 网格 · 风向 {direction:g}° · 风速 {speed:g} m/s "
          f"@{ref_h:g} m · 廓线 {prof}")
    stage("命令：" + " ".join(cmd))
    pct(3)

    t_calc = time.time()
    proc = subprocess.Popen(
        cmd, cwd=str(Path(ENGINE_RUNNER).resolve().parent),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        # ⚠️ 2026-10-28：**不能**给引擎单独建会话。取消任务时 jobs.cancel 杀的是
        #   "runner 的进程组"，而 start_new_session 会把 run_prod/halo_run 落到
        #   另一个会话里 —— 实测任务显示 cancelled、引擎却继续跑（残留 5 个
        #   halo_run，其中一个是 5 m/96 GB 的算例）。现在让引擎留在 runner 的
        #   进程组里，killpg 一次连 run_prod、halo_run、java 一起收掉。
        start_new_session=False,
    )
    # 双保险：把引擎 pid 落盘，runner 自己被误杀时还能按 pid 收尸
    try:
        (out_dir / "_engine.pid").write_text(str(proc.pid), encoding="utf-8")
    except Exception:                                     # noqa: BLE001
        pass
    # 【2026-10-28】真进度：盯引擎日志（run_prod 把 halo_run 的输出写进 <out>.log）
    eng_log = Path(str(out_dir) + ".log")
    mon = threading.Thread(
        target=_monitor_engine_log,
        args=(eng_log, proc, t_calc, _expected_init_seconds(res, dz, cap)),
        daemon=True,
    )
    mon.start()

    tail: list[str] = []
    pct_marks = {
        "第 2~4 节": 8.0,
        "createGrid 完成": 14.0,
        "affectsPointToBuildZone 完成": 40.0,
        "manageBackwardZones 完成": 55.0,
        "calculates3dBuildWindFactor 完成": 62.0,
        "setInitialWindField 完成": 68.0,
        "Time spent by the wind speed solver": 70.0,
    }
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        tail.append(line[:400])
        if len(tail) > 120:
            del tail[:-120]
        # 只把关键行透传给 Web 日志，避免 591,744 行的噪声
        if ("[run_prod]" in line or "[9.2计时" in line or "Time spent" in line
                or "[PACK]" in line or "[C3D" in line or "EXIT=" in line):
            print(line, flush=True)
        for key, p in pct_marks.items():
            if key in line:
                pct(p)
                break
    rc = proc.wait()
    try:
        mon.join(timeout=5)
    except Exception:                                     # noqa: BLE001
        pass
    summary["calc_elapsed_s"] = round(time.time() - t_calc, 1)
    summary["exit_code"] = rc
    if rc != 0:
        return _fail(result_path, summary,
                     f"引擎退出码 {rc}；日志尾部：" + " | ".join(tail[-6:]), t0)
    pct(72)
    stage(f"引擎完成，用时 {summary['calc_elapsed_s']:.0f} s")

    # ---------------------------------------------------------------- 定位产物
    fgb = out_dir / zdir / f"{out_name}.fgb"
    if not fgb.exists():
        cands = sorted(out_dir.glob(f"{zdir}/*.fgb"))
        if not cands:
            return _fail(result_path, summary,
                         f"未找到矢量输出（{fgb}）；产物清单："
                         + json.dumps([str(p.relative_to(out_dir))
                                       for p in out_dir.rglob("*") if p.is_file()][:30],
                                      ensure_ascii=False), t0)
        fgb = cands[0]
        out_name = fgb.stem

    # ------------------------------------------------------- 由 fgb 自建 HWS 栅格
    stage(f"由 fgb 自建 {res:g} m HWS 栅格")
    pct(80)
    try:
        try:
            from raster_from_fgb import build_hws_raster          # 同目录直跑
        except ImportError:                                       # pragma: no cover
            from .raster_from_fgb import build_hws_raster         # 包内导入
        hws_tif = out_dir / zdir / f"{out_name}HWS.tif"
        rinfo = build_hws_raster(fgb, hws_tif, mesh=res)
        summary["raster_from_fgb"] = rinfo
        stage(f"栅格完成：{rinfo['width']}×{rinfo['height']}，"
              f"凸包内 {rinfo['hull_cells']:,}/{rinfo['width'] * rinfo['height']:,} 格"
              f"（{rinfo['hull_ratio'] * 100:.1f}%），{rinfo['n_points']:,} 个格点")
    except Exception as exc:                                      # noqa: BLE001
        print(traceback.format_exc(), flush=True)
        return _fail(result_path, summary,
                     f"自建栅格失败：{type(exc).__name__}: {exc}", t0)
    pct(94)

    # ------------------------------------------------------- 引擎元信息（供 meta 接口）
    for name in ("halo_run.json", "grid_meta.json"):
        p = out_dir / name
        if p.exists():
            try:
                summary.setdefault("engine_meta", {})[p.stem] = json.loads(
                    p.read_text(encoding="utf-8"))
            except Exception:                                     # noqa: BLE001
                pass

    if not hws_tif.exists():
        return _fail(result_path, summary, f"未找到预期产物 {hws_tif.name}", t0)

    summary["artifacts"] = {
        "run_info": None,          # 新引擎没有 RunInfoURock.txt（信息在 halo_run.json）
        "hws_tif": str(hws_tif),
        "vector_fgb": str(fgb),
        "z_dir": zdir,
    }
    summary["ok"] = True
    summary["elapsed_s"] = round(time.time() - t0, 1)
    _write_result(result_path, summary)
    pct(100)
    stage(f"全部完成，总用时 {summary['elapsed_s']:.0f} s")
    print("[DONE]", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
