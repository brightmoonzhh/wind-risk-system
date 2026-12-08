"""读取 URock NetCDF 输出，确认实际的垂直网格层数。

为什么需要这个：`VERTICAL_RESOLUTION` 是 `parameterAsInt`，传 2.5 会被
**静默截断为 2**，所以"我以为的网格数"和"实际算的网格数"不一致。
必须从产物反推真实值。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
while not (ROOT / "app" / "server").is_dir() and ROOT.parent != ROOT:
    ROOT = ROOT.parent

RUN = ROOT / "app" / "work" / "runs" / "_realtest"

print("=" * 70)
print("URock 实际垂直网格层数（从 RunInfo 与产物反推）")
print("=" * 70)

info = (RUN / "RunInfoURock.txt").read_text(encoding="utf-8")
for line in info.splitlines():
    if "resolution" in line.lower() or "out" in line.lower():
        print("  RunInfo:", line.strip())

# 从栅格反推平面网格
from osgeo import gdal                      # noqa: E402
gdal.UseExceptions()

tif = RUN / "z1_5" / "urock_outputHWS.tif"
ds = gdal.Open(str(tif))
gt = ds.GetGeoTransform()
nx_r, ny_r = ds.RasterXSize, ds.RasterYSize
print()
print(f"  输出栅格      : {nx_r} × {ny_r}")
print(f"  栅格分辨率    : {gt[1]:.3f} m")
print(f"  栅格范围      : {nx_r * gt[1]:.0f} m × {ny_r * abs(gt[5]):.0f} m")

# 计算域含义：URock 内部网格 = 栅格范围 + 沿风向/垂直风向外扩
print()
print("  已知常量（源码）: VERTICAL_EXTEND = 20 m, ALONG_WIND = 60 m, CROSS_WIND = 40 m")

import numpy as np                          # noqa: E402
band = ds.GetRasterBand(1)
arr = band.ReadAsArray()
nodata = band.GetNoDataValue()
valid = np.isfinite(arr) & (arr > 0)
if nodata is not None:
    valid &= (arr != nodata)
print(f"  有效像元      : {int(valid.sum()):,} / {arr.size:,} "
      f"({valid.sum() / arr.size * 100:.1f}%)")
print(f"  无效像元      : {int((~valid).sum()):,} "
      f"({(~valid).sum() / arr.size * 100:.1f}%)  ← 建筑占地 + 边界")
ds = None

# 遍历候选层数，找出与"实际耗时 36 分钟"最自洽的组合
print()
print("=" * 70)
print("候选垂直层数下的单元数（用于反推实际配置）")
print("=" * 70)
print(f"{'dz':>4} {'封顶':>6} {'层数':>5} {'平面网格':>12} {'3D 单元':>14}")
for dz in (2, 3):
    for cap in (60, 70, 80, 90):
        nz = int((cap + 20) / dz) + 1
        plan = nx_r * ny_r          # 用输出栅格近似平面网格
        print(f"{dz:>4} {cap:>6} {nz:>5} {plan:>12,} {plan * nz:>14,}")

print()
print("说明：平面网格用输出栅格 {0}×{1}={2:,} 近似（URock 内部还会加上"
      "沿风向 60 m / 垂直风向 40 m 的外扩，实际略大）。".format(
          nx_r, ny_r, nx_r * ny_r))

# 检查是否有 NetCDF（本次运行没开 SAVE_NETCDF）
nc = list(RUN.rglob("*.nc"))
print()
print(f"NetCDF 文件: {[str(p.name) for p in nc] or '（本次运行未开启 SAVE_NETCDF）'}")
if nc:
    try:
        import xarray as xr
        with xr.open_dataset(nc[0], group="3D_wind") as d3:
            z = d3["Z"].values if "Z" in d3 else None
            if z is not None:
                print(f"  真实垂直层数: {len(z)}")
                print(f"  Z 范围      : {z.min():.2f} – {z.max():.2f} m")
                print(f"  层间距      : {np.diff(z)[:5]}")
    except Exception as exc:                # noqa: BLE001
        print(f"  读取失败: {exc}")
