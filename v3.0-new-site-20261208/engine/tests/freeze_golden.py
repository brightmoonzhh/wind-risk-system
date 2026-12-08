# -*- coding: utf-8 -*-
"""Freeze/verify the "golden hash manifest" (R1).

Usage:
  python freeze_golden.py dump  <run_dir> <out_name>     # generate golden/<out_name>.sha256
  python freeze_golden.py check <run_dir> <out_name>     # verify a directory with the manifest
  python freeze_golden.py list                           # list existing manifests

Manifest format (text, one per line):
  <sha256>  <relative path>
Only the 14 acceptance artifacts are collected (same list as accept15.py).
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
GOLD = HERE / "golden"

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


def dump(run: Path, name: str) -> int:
    GOLD.mkdir(parents=True, exist_ok=True)
    out = GOLD / ("%s.sha256" % name)
    lines, miss = [], 0
    for rel in ARTIFACTS:
        p = run / rel
        if not p.exists():
            miss += 1
            print("  [跳过] 缺文件 %s" % rel)
            continue
        lines.append("%s  %s" % (sha256(p), rel))
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("已写 %s（%d 条，缺 %d）" % (out, len(lines), miss))
    return 0 if miss == 0 else 1


def check(run: Path, name: str) -> int:
    f = GOLD / ("%s.sha256" % name)
    if not f.exists():
        print("清单不存在：%s" % f)
        return 1
    exp = {}
    for ln in f.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        h, rel = ln.split("  ", 1)
        exp[rel] = h
    same = bad = miss = 0
    for rel, h in exp.items():
        p = run / rel
        if not p.exists():
            miss += 1
            print("  %-42s 缺文件" % rel)
            continue
        if sha256(p) == h:
            same += 1
        else:
            bad += 1
            print("  %-42s DIFF" % rel)
    print("⇒ %s：相同 %d / %d（差 %d，缺 %d）"
          % (name, same, len(exp), bad, miss))
    return 0 if (bad == 0 and miss == 0) else 1


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    cmd = sys.argv[1]
    if cmd == "dump":
        return dump(Path(sys.argv[2]).resolve(), sys.argv[3])
    if cmd == "check":
        return check(Path(sys.argv[2]).resolve(), sys.argv[3])
    if cmd == "list":
        for p in sorted(GOLD.glob("*.sha256")):
            print("%-28s %d 条" % (p.name, len([x for x in
                  p.read_text(encoding="utf-8").splitlines() if x.strip()])))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
