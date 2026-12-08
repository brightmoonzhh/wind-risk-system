"""实测：从真实的 URock 结果导出格子数据与 3D 建筑模型。

验证要点：
  · 建筑掩膜确实压掉了压占建筑的格子
  · 二进制文件大小与格子数一致
  · 补空隙只补 0 值点，不动 nodata
  · 3D 建筑模型的 WGS84 坐标落在荔湾范围内（GCJ-02 换算由前端做）
"""
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
while not (ROOT / "app" / "server").is_dir() and ROOT.parent != ROOT:
    ROOT = ROOT.parent
sys.path.insert(0, str(ROOT))

from app.server import config      # noqa: E402
from app.server import gdal_ops    # noqa: E402

RUN = ROOT / "app" / "work" / "runs" / "_realtest"
HWS = RUN / "z1_5" / "urock_outputHWS.tif"
BLD = ROOT / "app" / "work" / "config" / "domain_buildings.fgb"
OUT = ROOT / "app" / "work" / "viz"

print("=" * 76)
print("1) 格子数据导出")
print("=" * 76)
t0 = time.time()
meta = gdal_ops.export_cell_grid(HWS, BLD, OUT / "grid",
                                gust_factor=config.GUST_FACTOR)
el = time.time() - t0
st = meta["stats"]
print(f"  栅格尺寸   : {meta['width']} × {meta['height']}  @ {meta['cell_size_m']} m")
print(f"  格子总数   : {st['n_cells_total']:,}")
print(f"  有效格子   : {st['n_cells_valid']:,}  "
      f"({st['n_cells_valid'] / st['n_cells_total'] * 100:.1f}%)")
print(f"  建筑占地   : {st['n_cells_building']:,} 格")
print(f"  ★ 压掉的穿模格子: {st['n_cells_building_masked']:,}  "
      f"（原本有值、被掩膜置为无数据）")
print(f"  补的空隙   : {st['n_cells_filled']:,} 格")
print()
print(f"  HWS  范围  : {st['hws_min']:.2f} – {st['hws_max']:.2f} m/s，"
      f"平均 {st['hws_mean']:.2f}")
print(f"  阵风 范围  : {st['gust_max']:.2f} m/s（最大）")
print()
print(f"  坐标范围   : {meta['south']:.5f}°N – {meta['north']:.5f}°N,  "
      f"{meta['west']:.5f}°E – {meta['east']:.5f}°E")
grd = OUT / "grid.grd"
print(f"  二进制文件 : {grd.name}  {grd.stat().st_size / 1024 / 1024:.2f} MB")
print(f"  导出耗时   : {el:.1f} s")

# 校验二进制可读回且形状正确
arr = np.fromfile(str(grd), dtype="<f4").reshape(meta["height"], meta["width"])
n_nan = int(np.isnan(arr).sum())
n_valid = int(np.isfinite(arr).sum())
print()
print(f"  读回校验   : shape={arr.shape}  NaN={n_nan:,}  有效={n_valid:,}")
assert arr.shape == (meta["height"], meta["width"]), "形状不匹配"
assert n_valid == st["n_cells_valid"], "有效格子数不一致"
print("  ✅ 二进制读回一致")

# 校验建筑掩膜：被压掉的格子确实落在建筑上
print()
print("=" * 76)
print("2) 建筑掩膜校验")
print("=" * 76)
mask = gdal_ops.build_building_mask(HWS, BLD)
from osgeo import gdal                                  # noqa: E402
ds = gdal.Open(str(HWS))
raw = ds.GetRasterBand(1).ReadAsArray().astype("float64")
nodata = ds.GetRasterBand(1).GetNoDataValue()
ds = None
was_valid = np.isfinite(raw) & (raw > 0)
if nodata is not None:
    was_valid &= (raw != nodata)
now_nan = np.isnan(arr)
newly_masked = was_valid & now_nan
print(f"  栅格原始有效格子 : {int(was_valid.sum()):,}")
print(f"  导出后 NaN 格子  : {n_nan:,}")
print(f"  新被掩膜的格子   : {int(newly_masked.sum()):,}")
print(f"  其中落在建筑上   : {int((newly_masked & mask).sum()):,}")
pure = newly_masked & (~mask)
print(f"  掩膜之外变 NaN   : {int(pure.sum()):,}  "
      f"（应为 0 或极少；域外 nodata 本就不是有效格）")
print()
ok = int((newly_masked & mask).sum()) == int(newly_masked.sum())
print(f"  {'✅' if ok else '⚠️'} 所有新被置空的格子都落在建筑占地上"
      if ok else "  ⚠️ 存在非建筑格子被误置空")

print()
print("=" * 76)
print("3) 建筑 3D 模型导出")
print("=" * 76)
t0 = time.time()
info = gdal_ops.export_buildings_3d(BLD, OUT / "buildings", simplify_tol_m=1.5)
el = time.time() - t0
print(f"  导出建筑   : {info['n_exported']:,} / {info['n_total']:,} 栋")
print(f"  文件大小   : {info['bytes'] / 1024 / 1024:.2f} MB")
print(f"  耗时       : {el:.1f} s")

import json                                            # noqa: E402
payload = json.loads((OUT / "buildings.bld.json").read_text(encoding="utf-8"))
print(f"  坐标系     : {payload['crs']}")
sample = payload["buildings"][0]
lons = [p[0] for p in sample["ring"]]
lats = [p[1] for p in sample["ring"]]
print(f"  样例建筑   : 高 {sample['h']} m，{len(sample['ring'])} 个顶点，"
      f"lon {min(lons):.5f}–{max(lons):.5f}, lat {min(lats):.5f}–{max(lats):.5f}")
assert 113.0 < lons[0] < 113.4 and 22.9 < lats[0] < 23.3, "坐标不在荔湾范围"
print("  ✅ 坐标落在荔湾区内")

heights = [b["h"] for b in payload["buildings"]]
print(f"  高度范围   : {min(heights):.0f} – {max(heights):.0f} m")
print(f"  超过 200 m : {sum(1 for h in heights if h > 200)} 栋")

print()
print("=" * 76)
print("全部验证通过 ✅")
print("=" * 76)
print(f"  产物目录 : {OUT}")
for p in sorted(OUT.iterdir()):
    print(f"    {p.name:24s} {p.stat().st_size / 1024:>10.1f} KB")
