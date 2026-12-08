# -*- coding: utf-8 -*-
"""【R1 · Acceptance gate A】One-command guard for the local 4 m run.

Two things, one command:
  1. Run the full 4 m pipeline (`halo_run.py`, same parameters as the local historical baseline);
  2. Compare the 14 artifacts byte by byte against `runs/r4_DEFAULT` (gate T1).

Usage:
  python refactor_guard.py                      # default: run once + compare
  python refactor_guard.py --no-run             # compare existing runs/r4_guard only
  python refactor_guard.py --out runs/r4_xxx    # specify the output directory
  python refactor_guard.py --tag change-note    # only affects the log header

Exit code: 0 = 14/14 all pass; 1 = differences found (prints which ones).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Local baseline (4 m run with all 14 artifacts present)
BASE = HERE / "runs" / "r4_DEFAULT"
# Inputs and parameters used by the 4 m baseline (identical to historical runs, do not change)
BUILDINGS = HERE / "runs" / "pilot_1km_r4" / "config" / "domain_buildings.fgb"
RUN_ARGS = ["--res", "4", "--dz", "3", "--cap", "60", "--dir", "330",
            "--speed", "10", "--zout", "1.5", "--max-iter", "500",
            "--threshold", "1e-4", "--keep"]

ZONES = ["CAVITY", "CAVITY_BACKWARD", "DISPLACEMENT", "DISPLACEMENT_VORTEX",
         "ROOFTOP_CORNER", "ROOFTOP_PERPENDICULAR", "STREET_CANYON",
         "VEGETATION_BUILT", "VEGETATION_OPEN", "WAKE", "WAKE_BACKWARD"]

ARTIFACTS = (["z1_5/urock_output.fgb"]
             + ["Rockle_zones/%s.geojson" % z for z in ZONES]
             + ["grid_meta.json", "solver_fields.npz"])


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def compare(new_dir: Path) -> tuple[int, int, list[str]]:
    same = 0
    miss = 0
    bad: list[str] = []
    for rel in ARTIFACTS:
        a = BASE / rel
        b = new_dir / rel
        if not a.exists() or not b.exists():
            miss += 1
            bad.append(rel)
            print("  %-42s 缺文件（base=%s new=%s）"
                  % (rel, a.exists(), b.exists()))
            continue
        ha, hb = sha256(a), sha256(b)
        if ha == hb:
            same += 1
            print("  %-42s %s  OK" % (rel, ha[:16]))
        else:
            bad.append(rel)
            print("  %-42s BASE=%s NEW=%s  DIFF" % (rel, ha[:16], hb[:16]))
    return same, miss, bad


def run_4m(out_dir: Path, log_path: Path) -> None:
    cmd = [sys.executable, "-X", "utf8", str(HERE / "halo_run.py"),
           "--buildings", str(BUILDINGS), "--out", str(out_dir)] + RUN_ARGS
    print("[guard] 运行：%s" % " ".join(cmd), flush=True)
    t0 = time.perf_counter()
    with open(log_path, "wb") as f:
        rc = subprocess.call(cmd, stdout=f, stderr=subprocess.STDOUT, cwd=str(HERE))
    dt = time.perf_counter() - t0
    print("[guard] 4 m 完成：rc=%d，耗时 %.1f s，日志 %s" % (rc, dt, log_path),
          flush=True)
    if rc != 0:
        print("[guard] ❌ 运行失败，看日志尾巴：")
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
        for ln in tail:
            print("    " + ln)
        raise SystemExit(1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="runs/r4_guard")
    ap.add_argument("--tag", default="")
    ap.add_argument("--no-run", action="store_true")
    a = ap.parse_args()

    out_dir = (HERE / a.out).resolve() if not os.path.isabs(a.out) else Path(a.out)
    log_path = HERE / "runs" / ("_guard%s.log"
                               % ("_" + a.tag if a.tag else ""))

    print("=" * 78)
    print("R1 守卫：4 m 全流程 + 14 产物逐字节（T1）")
    if a.tag:
        print("说明：%s" % a.tag)
    print("基准：%s" % BASE)
    print("=" * 78, flush=True)

    if not a.no_run:
        run_4m(out_dir, log_path)

    print("\n[guard] 逐字节比对：", flush=True)
    same, miss, bad = compare(out_dir)

    ok = (same == len(ARTIFACTS))
    print("\n⇒ 逐字节相同 %d / %d（缺 %d）%s"
          % (same, len(ARTIFACTS), miss, "  ✅ PASS" if ok else "  ❌ FAIL"))
    if not ok:
        print("   不一致的产物：")
        for rel in bad:
            print("     - %s" % rel)

    # Bonus: extract the key stage timings of this 4 m run (for comparison only, does not affect the verdict)
    if log_path.exists():
        marks = []
        for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "[9.2计时" in ln and "完成" in ln:
                marks.append(ln.strip())
        if marks:
            print("\n[guard] 本轮阶段耗时：")
            for m in marks:
                print("   " + m)

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
