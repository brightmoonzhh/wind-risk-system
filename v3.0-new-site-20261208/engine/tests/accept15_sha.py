# -*- coding: utf-8 -*-
"""【T1 gate · hash version】Compare the 14 artifacts of `runs/<tag>` against `golden/<ref>.sha256`, entry by entry.

Why this is needed
------------------
`accept15.py --ref` compares a **baseline directory** (`runs/v15_cidx_off`); on the server it has
been cleared and this machine lacks it too -- only `golden/v15_cidx_off.sha256` (14 hashes) is left.
T1 in essence only needs "hash == baseline hash", so it can be judged without re-running the 27 min
baseline. (T2 per-cell comparison still needs the baseline `.fgb`; not done here -- T1 makes it moot.)

Usage:
  python accept15_sha.py v15_w7lite
  python accept15_sha.py v15_w7lite --ref v15_cidx_off --runs runs

Exit code: 0 = 14/14 identical; 1 = differences or missing files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("tag")
    ap.add_argument("--ref", default="v15_cidx_off")
    ap.add_argument("--runs", default=None)
    a = ap.parse_args()

    here = Path(__file__).resolve().parent
    runs = Path(a.runs) if a.runs else here / "runs"
    if not runs.is_absolute():
        runs = (here / runs).resolve()
    gold = here / "golden" / ("%s.sha256" % a.ref)
    new = runs / a.tag

    print("=" * 78)
    print("T1（哈希版）：%s  vs  %s" % (a.tag, a.ref))
    print("基准文件：%s" % gold)
    print("=" * 78)
    if not gold.exists():
        print("❌ 基准哈希文件不存在：%s" % gold)
        return 1
    if not new.exists():
        print("❌ 运行目录不存在：%s" % new)
        return 1

    exp = []
    for ln in gold.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        h, _, rel = ln.partition("  ")
        exp.append((h.strip(), rel.strip()))

    same, bad = 0, []
    for h, rel in exp:
        f = new / rel
        if not f.exists():
            bad.append(rel)
            print("  %-42s 缺文件" % rel)
            continue
        got = sha256(f)
        if got == h:
            same += 1
            print("  %-42s %s  OK" % (rel, got[:16]))
        else:
            bad.append(rel)
            print("  %-42s BASE=%s NEW=%s  DIFF" % (rel, h[:16], got[:16]))

    print("\n  ⇒ T1 %d / %d %s" % (same, len(exp), "PASS ✅" if not bad else "FAIL ❌"))
    if bad:
        print("     不一致：")
        for rel in bad:
            print("       - %s" % rel)

    j = new / "halo_run.json"
    if j.exists():
        try:
            rec = json.loads(j.read_text(encoding="utf-8"))
            print("\n  本轮：用时 %s s · 求解器轮数 %s · 峰值内存 %s GB · 产物 %s 个"
                  % (rec.get("elapsed_s"), rec.get("solver_iterations"),
                     rec.get("peak_mem_gb"), rec.get("n_files")))
        except Exception as e:                       # noqa: BLE001
            print("  读 halo_run.json 失败：%r" % (e,))
    print("=" * 78)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
