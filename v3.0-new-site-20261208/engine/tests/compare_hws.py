#!/usr/bin/env python3
"""Compare two HWS result sets (new/old site, or two runs) and print error statistics that can go straight into a report.

Supported inputs
----------------
1) Two GeoTIFFs (same 15 m grid, best): cell-by-cell comparison, masked by nodata/extremes.
2) Two fgb files (URock point tables, field HWS): paired by coordinates rounded to 0.01 m.

Usage
-----
    python compare_hws.py --a 新站.tif --b 旧站.tif
    python compare_hws.py --a 新站/z1_5/urock_output.fgb --b 旧站/z1_5/urock_output.fgb --csv out.csv

Output
------
    · Console summary: max/mean/p50/p90/p99 |Δ|, cells over threshold (0.01 / 0.1 / 0.5 / 1.0)
    · Worst 10 cells (coordinates + both values + Δ)
    · --csv: per-point detail (x, y, a, b, delta, abs_delta)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np


def _read_tif(path: Path):
    from osgeo import gdal
    ds = gdal.Open(str(path))
    if ds is None:
        raise RuntimeError(f"打不开：{path}")
    band = ds.GetRasterBand(1)
    nx, ny = band.XSize, band.YSize
    dtype = {1: "u1", 2: "u2", 3: "i2", 4: "u4", 5: "i4", 6: "f4", 7: "f8"}.get(
        int(band.DataType), "f8")
    buf = band.ReadRaster(0, 0, nx, ny, nx, ny, band.DataType)
    arr = np.frombuffer(buf, dtype=dtype).reshape(ny, nx).astype("float64")
    gt = ds.GetGeoTransform()
    nd = band.GetNoDataValue()
    if nd is not None:
        arr[np.isclose(arr, nd)] = np.nan
    arr[arr > 1e30] = np.nan
    ds = None
    return arr, gt


def _read_fgb(path: Path):
    import pyogrio
    df = pyogrio.read_dataframe(str(path), columns=["HWS"],
                                read_geometry=True)
    geom = df.geometry
    xs = geom.x.to_numpy()
    ys = geom.y.to_numpy()
    hws = df["HWS"].to_numpy(dtype="float64")
    return xs, ys, hws


def _stats(name: str, a: np.ndarray, b: np.ndarray) -> dict:
    ok = np.isfinite(a) & np.isfinite(b)
    d = np.abs(a[ok] - b[ok])
    if d.size == 0:
        return {"n": 0}
    out = {
        "n": int(d.size),
        "max": float(d.max()),
        "mean": float(d.mean()),
    }
    for q in (50, 90, 99, 99.9):
        out[f"p{q}"] = float(np.percentile(d, q))
    for th in (0.01, 0.1, 0.5, 1.0):
        out[f"gt_{th}"] = int((d > th).sum())
        out[f"gt_{th}_pct"] = round(100.0 * (d > th).sum() / d.size, 3)
    print(f"[{name}] 可比格点 {out['n']:,} · max|Δ| = {out['max']:.4f} · "
          f"mean = {out['mean']:.4f} · p50 = {out['p50']:.4f} · p90 = {out['p90']:.4f} "
          f"· p99 = {out['p99']:.4f}")
    print(f"[{name}] 超阈值：>0.01 {out['gt_0.01']:,}（{out['gt_0.01_pct']}%）· "
          f">0.1 {out['gt_0.1']:,}（{out['gt_0.1_pct']}%）· "
          f">0.5 {out['gt_0.5']:,}（{out['gt_0.5_pct']}%）· "
          f">1.0 {out['gt_1.0']:,}（{out['gt_1.0_pct']}%）")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="对比两套 HWS 结果")
    ap.add_argument("--a", required=True, help="新结果（.tif 或 .fgb）")
    ap.add_argument("--b", required=True, help="参照结果（.tif 或 .fgb）")
    ap.add_argument("--csv", default=None, help="可选的逐点明细 CSV")
    ap.add_argument("--top", type=int, default=10, help="列出最差 N 格")
    a = ap.parse_args(argv)
    pa, pb = Path(a.a), Path(a.b)
    for p in (pa, pb):
        if not p.exists():
            print(f"文件不存在：{p}", file=sys.stderr)
            return 2

    if pa.suffix.lower() in (".tif", ".tiff") and pb.suffix.lower() in (".tif", ".tiff"):
        aa, gta = _read_tif(pa)
        bb, gtb = _read_tif(pb)
        if abs(gta[0] - gtb[0]) > 1e-3 or abs(gta[3] - gtb[3]) > 1e-3 \
                or abs(gta[1] - gtb[1]) > 1e-6 or abs(gta[5] - gtb[5]) > 1e-6:
            print("[warn] 两个栅格的 geotransform 不一致，按左上角对齐裁剪后比较")
            ny = min(aa.shape[0], bb.shape[0])
            nx = min(aa.shape[1], bb.shape[1])
            aa, bb = aa[:ny, :nx], bb[:ny, :nx]
        st = _stats("tif", aa, bb)
        if a.csv:
            ok = np.isfinite(aa) & np.isfinite(bb)
            yy, xx = np.nonzero(ok)
            xs = gta[0] + (xx + 0.5) * gta[1]
            ys = gta[3] + (yy + 0.5) * gta[5]
            d = aa[ok] - bb[ok]
            np.savetxt(a.csv, np.column_stack([xs, ys, aa[ok], bb[ok], d,
                                               np.abs(d)]),
                       delimiter=",", header="x,y,a,b,delta,abs_delta",
                       comments="", fmt="%.4f")
            print(f"[csv] 已写 {a.csv}")
        if a.top:
            ok = np.isfinite(aa) & np.isfinite(bb)
            d = np.where(ok, np.abs(aa - bb), np.nan)
            flat = np.argsort(np.nan_to_num(d, nan=-1).ravel())[::-1][:a.top]
            print(f"\n最差 {a.top} 格：")
            print("  y_px  x_px        x            y            a        b        |Δ|")
            for k in flat:
                if not np.isfinite(d.ravel()[k]) or d.ravel()[k] <= 0:
                    continue
                yy, xx = divmod(int(k), d.shape[1])
                xw = gta[0] + (xx + 0.5) * gta[1]
                yw = gta[3] + (yy + 0.5) * gta[5]
                print(f"  {yy:5d} {xx:5d} {xw:12.1f} {yw:12.1f} "
                      f"{aa[yy, xx]:8.3f} {bb[yy, xx]:8.3f} {d[yy, xx]:8.3f}")
        return 0

    if pa.suffix.lower() == ".fgb" and pb.suffix.lower() == ".fgb":
        xa, ya, ha = _read_fgb(pa)
        xb, yb, hb = _read_fgb(pb)
        ka = {(round(x, 2), round(y, 2)): h for x, y, h in zip(xa, ya, ha)}
        kb = {(round(x, 2), round(y, 2)): h for x, y, h in zip(xb, yb, hb)}
        keys = sorted(set(ka) & set(kb))
        print(f"[fgb] A {len(ka):,} 点 · B {len(kb):,} 点 · 匹配 {len(keys):,} 点")
        if not keys:
            return 3
        aa = np.array([ka[k] for k in keys])
        bb = np.array([kb[k] for k in keys])
        _stats("fgb", aa, bb)
        if a.csv:
            d = aa - bb
            np.savetxt(a.csv, np.column_stack(
                [[k[0] for k in keys], [k[1] for k in keys], aa, bb, d, np.abs(d)]),
                delimiter=",", header="x,y,a,b,delta,abs_delta", comments="",
                fmt="%.4f")
            print(f"[csv] 已写 {a.csv}")
        return 0

    print("两边的格式必须同为 .tif 或同为 .fgb", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
