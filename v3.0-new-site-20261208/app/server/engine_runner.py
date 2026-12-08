#!/usr/bin/env python3
"""S2 · engine compute subprocess (replaces the QGIS/UMEP path of `urock_runner.py`).

Computes the 15 m wind field with **this project's own engine**
(`engine/tests/run_prod.sh` → `halo_run.py`), then shapes the results into
artifacts the legacy-site Web layer understands:

    <out_dir>/z1_5/<output_filename>.fgb           engine output (HWS/HWD/VWS/WS + geometry)
    <out_dir>/z1_5/<output_filename>HWS.tif        built from the fgb (raster_from_fgb)
    <out_dir>/Rockle_zones/*.geojson               engine output (zones, frontend visualization)
    <out_dir>/halo_run.json / grid_meta.json       engine run info (for _api/results/meta)
    <out_dir>/result.json                          the Web layer reads this (ok/artifacts/...)

**Contract identical** to the old runner:
    · same `--spec <spec.json>` input (fields see `jobs.py::_build_spec`)
    · same stdout protocol: `[STAGE] text` / `[PCT] 0-100` / `[ERROR] reason` / final line `[DONE]`
    · same `result.json`: `{ok, artifacts:{hws_tif, vector_fgb, run_info, z_dir}, ...}`

Why switch: the old path needs QGIS + the UMEP plugin (Windows-only, ~29 min per case);
the new engine is pure Python + JVM, whole 15 m area in **640~715 s**, and its output is bit-for-bit reproducible.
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

# Engine entry point (overridable via env var, to move machine/directory)
ENGINE_RUNNER = os.environ.get(
    "LW_ENGINE_RUNNER",
    # Guess "site root/../engine" by default; on deploy .env's LW_ENGINE_RUNNER specifies it (install.sh writes it)
    str(Path(__file__).resolve().parents[2] / "engine" / "tests" / "run_prod.sh"),
)
MAX_ITER = os.environ.get("LW_MAX_ITER", "2000")

#: Solver "typical rounds" (measured 642~921; 900 used as progress denominator, affects progress-bar feel only)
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
    """**Real progress**: watch the engine log (run_prod redirects halo_run output to `<out>.log`).

    Why needed: run_prod's stdout only has the last line `[run_prod] EXIT=...`;
    while the engine runs for 11 minutes the Web side sees 3% frozen — the progress bar is fake.
    Progress is derived in two phases:
      · **initialization**: before `Time spent for wind speed initialization` appears in
        the log, advance linearly with "elapsed time / expected init time" (3% → 40%);
      · **solver**: after that, count `eps = ...` lines (one per round, the real iteration
        count) and advance as `iterations / 900` (40% → 68%).
    Concurrency-safe: only reads the log file, never touches the child process.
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
            # Solver finished, engine is writing metrics/vector: crawl slowly to 71%, main flow gives 72% after it exits
            pct(min(71.0, 68.0 + 0.05 * max(0.0, now - t_export)))
            stage("导出指标与矢量…")
        elif phase == "init":
            frac = el / max(60.0, expected_init)
            if frac <= 1.0:
                # Within the estimate: linear 3% → 39.5%
                pct(3.0 + 36.5 * frac)
                stage(f"初始化中 {int(el)} s（预计 {int(expected_init)} s）")
            else:
                # Past the estimate (geometry chain length depends on the data): **keep crawling**
                # (0.05%/s ≈ 3%/min), capped at 45%, to avoid the "stuck" dead-lock feel
                pct(min(45.0, 39.5 + (el - expected_init) * 0.05))
                stage(f"初始化中 {int(el)} s（比预计慢，仍在算）")
        else:
            frac = min(1.0, iters / EXPECTED_ROUNDS)
            pct(45.0 + 23.0 * frac)
            stage(f"求解器迭代 {iters} 轮（约 {int(EXPECTED_ROUNDS)} 轮）")


def _expected_init_seconds(res: float, dz: float, cap: float) -> float:
    """Roughly how long "initialization" takes (progress-bar denominator). Uses 60% of engine total (measured 54~66%)."""
    try:
        try:
            from . import estimate as _est          # as server.engine_runner
        except ImportError:
            import estimate as _est                 # run as a plain script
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
    # 【2026-11-12】Reference wind height comes from the frontend (default 10 m); engine side uses z_ref.
    ref_h = float(spec.get("ref_wind_height") or 10.0)
    # 【2026-11-18】Wind profile: power (default) / urban / user (user requires profile_file)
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
        "-f",                     # spec.json already present in out_dir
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
        # ⚠️ 2026-10-28: the engine must **not** get its own session. On job cancel,
        #   jobs.cancel kills the "runner's process group", and start_new_session would put
        #   run_prod/halo_run into another session — measured: job shows cancelled but the engine
        #   keeps running (5 leftover halo_run, one of them a 5 m/96 GB case). Now the engine stays
        #   in the runner's process group, so one killpg sweeps run_prod, halo_run and java together.
        start_new_session=False,
    )
    # Belt and braces: persist the engine pid, so if the runner itself is killed the pid can still be reaped
    try:
        (out_dir / "_engine.pid").write_text(str(proc.pid), encoding="utf-8")
    except Exception:                                     # noqa: BLE001
        pass
    # 【2026-10-28】Real progress: watch the engine log (run_prod writes halo_run output into <out>.log)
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
        # pass only key lines through to the Web log, to avoid the noise of 591,744 lines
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

    # ---------------------------------------------------------------- locate artifacts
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

    # ------------------------------------------------------- build HWS raster from fgb
    stage(f"由 fgb 自建 {res:g} m HWS 栅格")
    pct(80)
    try:
        try:
            from raster_from_fgb import build_hws_raster          # run straight from same dir
        except ImportError:                                       # pragma: no cover
            from .raster_from_fgb import build_hws_raster         # intra-package import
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

    # ------------------------------------------------------- engine meta (for meta API)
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
        "run_info": None,          # new engine has no RunInfoURock.txt (info is in halo_run.json)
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
