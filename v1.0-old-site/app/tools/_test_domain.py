"""独立测试：计算域准备（凸包 + 裁边 + 高度封顶）。

不启动 QGIS，只依赖 osgeo，便于在无 GUI 环境验证。
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
# 本脚本位于 app/tools/ 下；向上找到包含 app 目录的仓库根。
while not (ROOT / "app" / "server").is_dir() and ROOT.parent != ROOT:
    ROOT = ROOT.parent
sys.path.insert(0, str(ROOT))

from app.server import config          # noqa: E402
from app.server import gdal_ops        # noqa: E402

print("=" * 78)
print("计算域准备测试")
print("=" * 78)
print(f"  建筑数据 : {config.BUILDINGS_SHP}")
print(f"  水平网格 : {config.HORIZONTAL_RES:g} m")
print(f"  垂直网格 : {config.VERTICAL_RES:g} m")
print(f"  高度封顶 : {config.HEIGHT_CAP:g} m")
print(f"  凸包外扩 : {config.HULL_PAD_M:g} m")
print()

info = gdal_ops.prepare_domain(
    buildings=config.BUILDINGS_SHP,
    out_dir=config.CONFIG_DIR,
    height_field="height",
    height_cap=config.HEIGHT_CAP,
    hull_pad_m=config.HULL_PAD_M,
    horizontal_res=config.HORIZONTAL_RES,
    vertical_res=config.VERTICAL_RES,
    crs_epsg=int(config.WORK_CRS.split(":")[1]),
    verbose=True,
)

print()
print("=" * 78)
print("domain.json")
print("=" * 78)
print(info.to_json())

print()
print(f"WGS84 范围（Leaflet 用）: {info.bounds_wgs84}")
print()

# 校验产物能被重新读回
fgb = config.CONFIG_DIR / "domain_buildings.fgb"
from osgeo import ogr                              # noqa: E402
ds = ogr.Open(str(fgb))
if ds is None:
    print(f"❌ 无法重新打开 {fgb}")
    raise SystemExit(1)
lyr = ds.GetLayer(0)
print(f"✅ 产物可读：{fgb.name}，要素 {lyr.GetFeatureCount():,}，"
      f"CRS={lyr.GetSpatialRef().GetAuthorityCode(None) if lyr.GetSpatialRef() else '?'}")
f0 = next(iter(lyr))
print(f"   字段：{[lyr.GetLayerDefn().GetFieldDefn(i).GetName() for i in range(lyr.GetLayerDefn().GetFieldCount())]}")
print(f"   样例：height={f0.GetField('height')} height_orig={f0.GetField('height_orig')}")

# 高度封顶校验
hs = []
lyr.ResetReading()
for f in lyr:
    hs.append(f.GetField("height"))
print(f"   封顶后高度范围：{min(hs):.0f} – {max(hs):.0f} m")
assert max(hs) <= config.HEIGHT_CAP + 1e-6, "封顶失效！"
print("   ✅ 高度封顶生效")

# 面积口径校验
hull_km2 = info.hull_area_km2
domain_km2 = info.area_km2
print(f"   凸包面积 {hull_km2:.2f} km² → 外扩后域 {domain_km2:.2f} km²")
print(f"   平面网格数 {info.plan_cells:,.0f} × 垂直层 {info.vertical_layers} "
      f"= {info.total_3d_cells:,.0f} 单元")
# ⚠️ 这里曾断言"低于 3000 万单元上限" —— 那是错的：URock 的真实层数规则
#    （见 config.estimate_urock_shape）给出 69 层 / 3,988 万，而且实测能跑通。
#    可行与否应当按**内存**判断（口径与 urock_runner 的预检一致），
#    30,000,000 只是 UMEP 的官方建议值，不是硬性拒绝阈值。
est = config.estimate_urock_shape(info.plan_cells, dz=config.VERTICAL_RES)
avail = config.available_ram_gb()
print(f"   预计峰值内存 {est['peak_gib']:.1f} GiB"
      f"（单数组 {est['per_array_mib']:.0f} MiB × {config.SOLVER_ARRAYS}）"
      f"，当前可用 {avail:.1f} GiB")
print(f"   官方建议上限 30,000,000 单元（实测 3,988 万可跑通，故不作硬性拒绝）")
assert est["vertical_layers"] > 0 and est["total_3d_cells"] > 0, "网格口径异常！"
if avail < est["peak_gib"] + 1.0:
    print(f"   ⚠️ 当前可用内存不足以跑这个域（需要 ≈{est['peak_gib'] + 1.0:.1f} GiB），"
          f"提交任务时会被预检拦截 —— 这是预期行为，不是配置错误")
else:
    print("   ✅ 内存充足")
ds = None
print()
print("计算域准备测试通过 ✅")
