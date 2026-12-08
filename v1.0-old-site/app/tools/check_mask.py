"""核对：无效像元中有多少是建筑占地（决定穿模与补空隙策略）。

方法：把计算域建筑足迹在 15 m 分辨率上栅格化成掩膜，与 URock 结果的
无效像元求交。
"""
import sys
from pathlib import Path

import numpy as np
from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()

ROOT = Path(__file__).resolve().parent.parent.parent
while not (ROOT / "app" / "server").is_dir() and ROOT.parent != ROOT:
    ROOT = ROOT.parent

RUN = ROOT / "app" / "work" / "runs" / "_realtest"
TIF = RUN / "z1_5" / "urock_outputHWS.tif"
FGB = ROOT / "app" / "work" / "config" / "domain_buildings.fgb"

ds = gdal.Open(str(TIF))
gt = ds.GetGeoTransform()
nx, ny = ds.RasterXSize, ds.RasterYSize
band = ds.GetRasterBand(1)
arr = band.ReadAsArray()
nodata = band.GetNoDataValue()
wkt = ds.GetProjection()
ds = None

valid = np.isfinite(arr) & (arr > 0)
if nodata is not None:
    valid &= (arr != nodata)

print("=" * 72)
print("建筑占地 vs URock 无效像元")
print("=" * 72)
print(f"栅格        : {nx} × {ny} @ {gt[1]:.0f} m")
print(f"总像元      : {arr.size:,}")
print(f"有效像元    : {int(valid.sum()):,} ({valid.sum()/arr.size*100:.2f}%)")
print(f"无效像元    : {int((~valid).sum()):,} ({(~valid).sum()/arr.size*100:.2f}%)")

# ---- 栅格化建筑掩膜（用最大占比，保证细长建筑不被漏掉）----
srs = osr.SpatialReference()
srs.ImportFromWkt(wkt)
src = ogr.Open(str(FGB))
lyr = src.GetLayer(0)

drv = gdal.GetDriverByName("MEM")
mask_ds = drv.Create("", nx, ny, 1, gdal.GDT_Byte)
mask_ds.SetGeoTransform(gt)
mask_ds.SetProjection(wkt)
mask_band = mask_ds.GetRasterBand(1)
mask_band.Fill(0)
# ALL_TOUCHED 让"只要压到一个像元就算"，比默认更接近视觉上的遮挡
gdal.RasterizeLayer(mask_ds, [1], lyr, burn_values=[1],
                    options=["ALL_TOUCHED=TRUE"])
mask = mask_band.ReadAsArray().astype(bool)
src = None
mask_ds = None

print()
print(f"建筑掩膜像元: {int(mask.sum()):,} ({mask.sum()/arr.size*100:.2f}%)")

inside = mask & (~valid)          # 无效且在建筑上 → 正确的遮蔽
outside = (~mask) & (~valid)      # 无效但不在建筑上 → 需要核查/补全
on_build_valid = mask & valid     # 建筑上却有值 → 穿模风险

print()
print("=" * 72)
print("交叉分析")
print("=" * 72)
print(f"  A 建筑上 · 无值（正确遮蔽）      : {int(inside.sum()):>9,}  "
      f"{inside.sum()/max(1,(~valid).sum())*100:5.1f}% 的无效像元")
print(f"  B 非建筑 · 无值（疑似空隙）      : {int(outside.sum()):>9,}  "
      f"{outside.sum()/max(1,(~valid).sum())*100:5.1f}% 的无效像元")
print(f"  C 建筑上 · 有值（穿模风险）      : {int(on_build_valid.sum()):>9,}  "
      f"{on_build_valid.sum()/max(1,valid.sum())*100:5.1f}% 的有效像元")

# 空隙的空间分布：是零散还是成片？
if outside.sum():
    ys, xs = np.where(outside)
    print()
    print(f"  空隙像元的边界框: x[{xs.min()},{xs.max()}] y[{ys.min()},{ys.max()}]")
    # 简单连通性：看有多少空隙像元的四邻也全是空隙
    inter = outside[1:-1, 1:-1]
    nb = (outside[:-2, 1:-1] & outside[2:, 1:-1]
          & outside[1:-1, :-2] & outside[1:-1, 2:])
    print(f"  四邻全是空隙的内部像元: {int(nb.sum()):,}"
          f"  → {'成片分布，需要补全' if nb.sum() > outside.sum()*0.3 else '多为零散边界，可忽略'}")

# 空隙像元的风速原值分布，判断是否为"0 值被误判"
if outside.sum():
    vals = arr[outside]
    print(f"  空隙像元的原始栅格值: min={np.nanmin(vals):.4g} "
          f"max={np.nanmax(vals):.4g} mean={np.nanmean(vals):.4g}")
    n_zero = int((vals == 0).sum())
    n_nodata = int((vals == nodata).sum()) if nodata is not None else 0
    print(f"    其中 值为 0 的: {n_zero:,}   值为 nodata 的: {n_nodata:,}")
    print(f"    → {'主要是 URock 输出的 0 值（建筑内/未解算），可以最近邻补全' if n_zero > n_nodata else '主要是 nodata（域外），不应补全'}")

print()
print("=" * 72)
print("结论")
print("=" * 72)
print(f"  · 无效像元中 {inside.sum()/max(1,(~valid).sum())*100:.0f}% 落在建筑占地上 —— 这部分")
print("    正是'建筑与格子穿模'的根源，应该显式遮蔽（不给数据、悬停不显示值）。")
print(f"  · 另有 {outside.sum()/max(1,(~valid).sum())*100:.0f}% 是建筑外的空隙，可以补全。")
print(f"  · 建筑占地上仍有 {int(on_build_valid.sum()):,} 个像元带值，"
      "渲染时需要按掩膜压掉。")
