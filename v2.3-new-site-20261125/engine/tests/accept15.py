# -*- coding: utf-8 -*-
"""【R1 · 验收闸门 B】15 m 两级验收：T1 逐字节 + T2 逐格 ≤0.01 m/s。

用法：
  python accept15.py <new_tag>                       # 与 v15_cidx_off 比
  python accept15.py <new_tag> --ref v15_cidx_off
  python accept15.py r4_xxx --ref r4_DEFAULT --runs runs      # 本机 4 m 自检

判定（D1）：
  T1  14 个产物 SHA256 全同 → PASS；否则 FAIL（并逐条列出）
  T2  最终风场 `z1_5/urock_output.fgb` 按 ID_POINT 对齐，
      |ΔHWS| 的最大值 ≤ 0.01 → PASS；
      同时给出 >0.01 的格数、分位数、最差格，以及 HWD 环形差 / VWS / WS、全场 npz 的 max|Δ|

退出码：
  0 = T1 与 T2 全过
  2 = T1 过但 T2 有格 > 0.01（**需上报用户裁决**）
  1 = T1 不过（或文件缺失/读不了）
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

import numpy as np

ZONES = ["CAVITY", "CAVITY_BACKWARD", "DISPLACEMENT", "DISPLACEMENT_VORTEX",
         "ROOFTOP_CORNER", "ROOFTOP_PERPENDICULAR", "STREET_CANYON",
         "VEGETATION_BUILT", "VEGETATION_OPEN", "WAKE", "WAKE_BACKWARD"]
ARTIFACTS = (["z1_5/urock_output.fgb"]
             + ["Rockle_zones/%s.geojson" % z for z in ZONES]
             + ["grid_meta.json", "solver_fields.npz"])
HWS_TOL = 0.01          # m/s，D1 定的逐格闸门


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def compare_files(base: Path, new: Path) -> tuple[int, list[str]]:
    same, bad = 0, []
    for rel in ARTIFACTS:
        a, b = base / rel, new / rel
        if not a.exists() or not b.exists():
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
    return same, bad


def read_fgb(path: Path) -> dict[str, np.ndarray]:
    """读 `z1_5/urock_output.fgb` → {字段名: 数组}（按 ID_POINT 排序）。"""
    from osgeo import ogr                       # noqa: PLC0415
    ogr.UseExceptions()
    ds = ogr.Open(str(path))
    if ds is None:
        raise RuntimeError("打不开 %s" % path)
    lyr = ds.GetLayer(0)
    d = lyr.GetLayerDefn()
    names = [d.GetFieldDefn(i).GetName() for i in range(d.GetFieldCount())]
    cols = {n: [] for n in names}
    for feat in lyr:
        for n in names:
            cols[n].append(feat.GetField(n))
    ds = None
    out = {}
    for n in names:
        arr = np.array(cols[n], dtype=np.float64)
        out[n] = arr
    # 按 ID_POINT 对齐
    if "ID_POINT" in out:
        order = np.argsort(out["ID_POINT"])
        out = {k: v[order] for k, v in out.items()}
    return out


def circular_deg(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    d = np.mod(a - b + 180.0, 360.0) - 180.0
    return d


def stats(name: str, d: np.ndarray, unit: str = "") -> None:
    ad = np.abs(d)
    print("    %-6s max|Δ| = %.6g%s · p50 = %.3g · p99 = %.3g · p99.9 = %.3g · 非零 %d / %d"
          % (name, float(ad.max()), unit,
             float(np.percentile(ad, 50)), float(np.percentile(ad, 99)),
             float(np.percentile(ad, 99.9)),
             int((ad != 0).sum()), ad.size))


def compare_cells(base: Path, new: Path) -> tuple[bool, dict]:
    fb = base / "z1_5" / "urock_output.fgb"
    fn = new / "z1_5" / "urock_output.fgb"
    if not fb.exists() or not fn.exists():
        print("  [T2] 缺 z1_5/urock_output.fgb，跳过逐格比较")
        return False, {}
    print("\n[T2] 逐格比较 %s" % fb.name)
    A = read_fgb(fb)
    B = read_fgb(fn)
    print("    base %d 格 · new %d 格" % (len(A["HWS"]), len(B["HWS"])))
    if len(A["HWS"]) != len(B["HWS"]):
        print("    ❌ 格数不同，无法逐格对齐")
        return False, {}
    if "ID_POINT" in A and not np.array_equal(A["ID_POINT"], B["ID_POINT"]):
        print("    ❌ ID_POINT 序列不同，无法逐格对齐")
        return False, {}

    res = {}
    d_hws = B["HWS"] - A["HWS"]
    stats("HWS", d_hws, " m/s")
    over = int((np.abs(d_hws) > HWS_TOL).sum())
    res["hws_max"] = float(np.abs(d_hws).max())
    res["hws_over"] = over
    if over:
        idx = np.argsort(-np.abs(d_hws))[:8]
        print("    ⚠️ |ΔHWS| > %.2f 的格有 **%d** 个；最差 8 个：" % (HWS_TOL, over))
        for i in idx:
            print("        ID_POINT=%-8d base=%.6f new=%.6f Δ=%+.6f"
                  % (int(A["ID_POINT"][i]), A["HWS"][i], B["HWS"][i], d_hws[i]))

    for extra in ("HWD", "VWS", "WS"):
        if extra in A and extra in B:
            d = (circular_deg(B[extra], A[extra]) if extra == "HWD"
                 else B[extra] - A[extra])
            stats(extra, d, " °" if extra == "HWD" else " m/s")

    # 全场 npz（37.9M 格）作为附加信息
    nb, nn = base / "solver_fields.npz", new / "solver_fields.npz"
    if nb.exists() and nn.exists():
        try:
            zb = np.load(nb, allow_pickle=True)
            zn = np.load(nn, allow_pickle=True)
            keys = [k for k in zb.files if k in zn.files]
            print("\n    全场 npz（附加信息）：")
            for k in keys:
                a, b = zb[k], zn[k]
                if a.dtype == object or b.dtype == object:
                    print("      %-8s 跳过（object 数组，非数值场）" % k)
                    continue
                if a.shape != b.shape:
                    print("      %-8s 形状不同 %s vs %s" % (k, a.shape, b.shape))
                    continue
                d = b.astype(np.float64) - a.astype(np.float64)
                print("      %-8s max|Δ| = %.6g · 非零 %d / %d"
                      % (k, float(np.abs(d).max()), int((d != 0).sum()), d.size))
        except Exception as e:                    # noqa: BLE001
            print("      读 npz 失败：%r" % (e,))

    ok_t2 = (res.get("hws_over", 1) == 0)
    return ok_t2, res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("tag")
    ap.add_argument("--ref", default="v15_cidx_off")
    ap.add_argument("--runs", default=None,
                    help="运行目录的父目录（默认 engine/tests/runs）")
    a = ap.parse_args()

    here = Path(__file__).resolve().parent
    runs = Path(a.runs) if a.runs else here / "runs"
    if not runs.is_absolute():
        runs = (here / runs).resolve()
    base, new = runs / a.ref, runs / a.tag
    print("=" * 78)
    print("验收：%s  vs  %s" % (a.tag, a.ref))
    print("目录：%s" % runs)
    print("=" * 78)
    if not base.exists():
        print("❌ 基准目录不存在：%s" % base)
        return 1
    if not new.exists():
        print("❌ 新运行目录不存在：%s" % new)
        return 1

    print("\n[T1] 14 个产物逐字节：")
    same, bad = compare_files(base, new)
    t1_ok = (same == len(ARTIFACTS))
    print("  ⇒ T1 %d / %d %s" % (same, len(ARTIFACTS),
                                  "PASS" if t1_ok else "FAIL"))

    t2_ok, res = compare_cells(base, new)
    print("\n" + "=" * 78)
    print("T1（逐字节 14 产物）：%s" % ("PASS ✅" if t1_ok else "FAIL ❌"))
    if res:
        print("T2（逐格 |ΔHWS| ≤ %.2f）：%s   [max|ΔHWS| = %.6g，超限 %d 格]"
              % (HWS_TOL, "PASS ✅" if t2_ok else "FAIL ❌ → 需上报",
                 res.get("hws_max", float("nan")), res.get("hws_over", -1)))
    print("=" * 78)

    if not t1_ok:
        return 1
    return 0 if t2_ok else 2


if __name__ == "__main__":
    sys.exit(main())
