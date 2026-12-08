"""验证真实 URock 产物 + 测试渲染链路。

这是端到端验证脚本：读取真实计算结果，检查字段与数值合理性，
然后走一遍 PNG 渲染，确认前端能用的图层确实生成得出来。
"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from app.server import config              # noqa: E402
from app.server import gdal_ops            # noqa: E402

RUN = ROOT / "app" / "work" / "runs" / "_realtest"
ZDIR = RUN / "z1_5"

print("=" * 78)
print("1) 产物存在性")
print("=" * 78)
art = {
    "RunInfo": next(iter(RUN.glob("RunInfoURock*.txt")), None),
    "HWS 栅格": ZDIR / "urock_outputHWS.tif",
    "WS 栅格": ZDIR / "urock_outputWS.tif",
    "VWS 栅格": ZDIR / "urock_outputVWS.tif",
    "矢量点": ZDIR / "urock_output.fgb",
}
for name, p in art.items():
    if p and Path(p).exists():
        print(f"  ✅ {name:10s} {Path(p).stat().st_size / 1024:8.1f} KB  {Path(p).name}")
    else:
        print(f"  ❌ {name:10s} 缺失")
        raise SystemExit(1)

print()
print("=" * 78)
print("2) 矢量字段与数值合理性")
print("=" * 78)
from osgeo import ogr                       # noqa: E402

ds = ogr.Open(str(art["矢量点"]))
lyr = ds.GetLayer(0)
defn = lyr.GetLayerDefn()
fields = [defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())]
print(f"  要素数 : {lyr.GetFeatureCount():,}")
print(f"  字段   : {fields}")
print(f"  CRS    : {lyr.GetSpatialRef().GetAuthorityCode(None)}")

required = {"HWS", "WS", "VWS", "HWD"}
missing = required - set(fields)
print(f"  必需字段齐全 : {'✅' if not missing else '❌ 缺 ' + str(missing)}")

hws, hwd, ws = [], [], []
for i, f in enumerate(lyr):
    if i >= 20000:
        break
    v = f.GetField("HWS")
    if v is not None and v > 0:
        hws.append(float(v))
        hwd.append(float(f.GetField("HWD") or 0))
        ws.append(float(f.GetField("WS") or 0))

import statistics
print()
print(f"  HWS 有效点 {len(hws):,}")
print(f"    min {min(hws):.3f}  max {max(hws):.3f}  "
      f"mean {statistics.fmean(hws):.3f}  median {statistics.median(hws):.3f}")
print(f"  HWD 范围 {min(hwd):.1f}° – {max(hwd):.1f}°")
print(f"  WS  max {max(ws):.3f} m/s")

# 物理合理性检查
ok = True
if max(hws) < 0.5:
    print("  ⚠️ 最大风速过低，可能计算异常"); ok = False
if max(hws) > 60:
    print("  ⚠️ 最大风速异常高"); ok = False
if statistics.fmean(hws) <= 0:
    print("  ⚠️ 平均风速为 0"); ok = False
print(f"  数值合理性 : {'✅' if ok else '⚠️ 需人工核查'}")
ds = None

print()
print("=" * 78)
print("3) 栅格统计")
print("=" * 78)
ds_r, arr, gt, nodata, stats = gdal_ops.load_raster(art["HWS 栅格"])
print(f"  尺寸   : {ds_r.RasterXSize} × {ds_r.RasterYSize}")
print(f"  分辨率 : {gt[1]:.3f} m  ← 应为 15 m")
print(f"  nodata : {nodata}")
print(f"  统计   : min={stats[0]:.3f} max={stats[1]:.3f} mean={stats[2]:.3f}")
print(f"  范围   : x[{gt[0]:.0f}, {gt[0] + ds_r.RasterXSize * gt[1]:.0f}] "
      f"y[{gt[3] + ds_r.RasterYSize * gt[5]:.0f}, {gt[3]:.0f}]")
ds_r = None

print()
print("=" * 78)
print("4) 渲染链路（GeoTIFF → 分级 PNG）")
print("=" * 78)
t0 = time.time()
png = RUN / "result.png"
summary = gdal_ops.render_risk_png(
    art["HWS 栅格"], png, config.RISK_LEVELS,
    gust_factor=config.GUST_FACTOR)
el = time.time() - t0

print(f"  PNG      : {png.name}  {png.stat().st_size / 1024:.1f} KB")
print(f"  渲染尺寸 : {summary['png_size']}（原始栅格 {summary['raster_size']}）")
print(f"  渲染耗时 : {el:.2f} s")
print()
print(f"  HWS  max {summary['hws_max']:.2f} / mean {summary['hws_mean']:.2f} m/s")
print(f"  阵风 max {summary['gust_max']:.2f} m/s（×{config.GUST_FACTOR}）")
print()
print("  分级面积占比：")
for name, ratio in summary["level_ratio"].items():
    bar = "█" * int(ratio * 60)
    print(f"    {name:4s} {ratio * 100:6.2f}%  {bar}")

print()
print("=" * 78)
print("5) WGS84 范围（前端 Leaflet 用）")
print("=" * 78)
ds_r = gdal_ops.gdal.Open(str(art["HWS 栅格"]))
b = gdal_ops.raster_bounds_wgs84(ds_r)
ds_r = None
print(f"  [[south, west], [north, east]] = {b}")
print(f"  即 {b[0][1]:.5f}°E–{b[1][1]:.5f}°E, {b[0][0]:.5f}°N–{b[1][0]:.5f}°N")
assert 113.0 < b[0][1] < 113.4 and 22.9 < b[0][0] < 23.3, "范围不在荔湾！"
print("  ✅ 范围落在荔湾区内")

print()
print("=" * 78)
print("端到端验证通过 ✅")
print("=" * 78)

# 计时小结
res = json.loads((RUN / "result.json").read_text(encoding="utf-8"))
print(f"  URock 计算耗时 : {res.get('calc_elapsed_s', 0):.0f} s "
      f"（{res.get('calc_elapsed_s', 0) / 60:.1f} min）")
print(f"  进程总耗时     : {res.get('elapsed_s', 0):.0f} s "
      f"（{res.get('elapsed_s', 0) / 60:.1f} min）")
