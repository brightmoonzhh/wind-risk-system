"""后端可视化接口测试：格子二进制、元信息、建筑 3D 模型。

不启动完整服务，直接调用处理函数，验证数据链路。
"""
import json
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
from app.server import jobs        # noqa: E402
from app.server import http_server as hs    # noqa: E402

print("=" * 74)
print("1) 模块导入与访问控制仍然正常")
print("=" * 74)
print(f"  config.basemaps()      : "
      f"{[b['id'] for b in config.basemaps()]}")
print(f"  AMAP_KEY 已配置         : {bool(config.AMAP_KEY)}")
print(f"  LOOPBACK_ONLY          : {config.LOOPBACK_ONLY}")
assert config.LOOPBACK_ONLY is True, "访问控制被意外关闭"
assert hs._host_header_ok("evil.com") is False, "Host 校验失效"
print("  ✅ 访问控制逻辑仍然生效")

print()
print("=" * 74)
print("2) 格子数据生成（按需）")
print("=" * 74)
RUN = ROOT / "app" / "work" / "runs" / "_realtest"
HWS = RUN / "z1_5" / "urock_outputHWS.tif"
BLD = config.CONFIG_DIR / "domain_buildings.fgb"
if not BLD.exists():
    print(f"  ⚠️ 缺少 {BLD}，跳过")
    raise SystemExit(0)
if not HWS.exists():
    print(f"  ⚠️ 缺少 {HWS}，跳过")
    raise SystemExit(0)

out = ROOT / "app" / "work" / "viz2" / "grid"
t0 = time.time()
meta = gdal_ops.export_cell_grid(HWS, BLD, out, gust_factor=config.GUST_FACTOR)
el = time.time() - t0
st = meta["stats"]
print(f"  格子 {meta['width']}×{meta['height']} @ {meta['cell_size_m']} m")
print(f"  有效 {st['n_cells_valid']:,} / 总 {st['n_cells_total']:,}")
print(f"  压掉建筑格子 {st['n_cells_building_masked']:,}，补空隙 {st['n_cells_filled']}")
print(f"  HWS {st['hws_min']:.2f}–{st['hws_max']:.2f} m/s "
      f"(均值 {st['hws_mean']:.2f})")
grd = out.with_suffix(".grd")
print(f"  二进制 {grd.stat().st_size / 1024 / 1024:.2f} MB，耗时 {el:.2f} s")

arr = np.fromfile(str(grd), dtype="<f4").reshape(meta["height"], meta["width"])
print(f"  读回 shape={arr.shape}，NaN={int(np.isnan(arr).sum()):,}")
assert arr.shape == (meta["height"], meta["width"])
assert int(np.isfinite(arr).sum()) == st["n_cells_valid"]
# 关键：hws_min 不应为 0（0 值格已被排除）
assert st["hws_min"] > 0, "统计里仍混入了 0 值格"
print("  ✅ 统计口径正确（最小风速 > 0，0 值格已排除）")

print()
print("=" * 74)
print("3) 建筑 3D 模型")
print("=" * 74)
bld = config.CONFIG_DIR / "buildings_3d"
t0 = time.time()
info = gdal_ops.export_buildings_3d(BLD, bld, simplify_tol_m=1.5)
print(f"  导出 {info['n_exported']:,} 栋，"
      f"{info['bytes'] / 1024 / 1024:.2f} MB，耗时 {time.time() - t0:.1f} s")
payload = json.loads(bld.with_suffix(".bld.json").read_text(encoding="utf-8"))
print(f"  坐标系 {payload['crs']}（应为 EPSG:4326 / WGS84，与风场栅格同基准）")
# ⚠️ 这里曾经断言 "GCJ-02" —— 那是错的：载荷实际是 WGS84，
#    高德底图需要的 GCJ-02 换算由前端做（app/web/gcj.js）。
#    用 OSM 真值做 289 个候选位移扫描已确认：最优位移是 (0,0)。
assert payload["crs"] in ("EPSG:4326", "WGS84"), \
    "建筑载荷必须是 WGS84；若改成 GCJ-02，前端会再转一次，整体错 540 m"

# 抽查若干建筑，确认坐标在荔湾的 **WGS84** 范围内
lons, lats = [], []
for b in payload["buildings"][:500]:
    for lon, lat in b["ring"]:
        lons.append(lon)
        lats.append(lat)
print(f"  抽样 500 栋坐标范围: lon {min(lons):.5f}–{max(lons):.5f}, "
      f"lat {min(lats):.5f}–{max(lats):.5f}")
# 边界取紧一些：松边界会让"整体错 540 m（GCJ/WGS84 混用）"悄悄通过
assert 113.15 < min(lons) and max(lons) < 113.30, "经度超范围"
assert 23.02 < min(lats) and max(lats) < 23.19, "纬度超范围"
print("  ✅ 坐标范围正确（荔湾 WGS84 范围）")

print()
print("=" * 74)
print("4) 前端 GCJ-02 转换模块的自测（用 Python 复核同一算法）")
print("=" * 74)
# 与 app/web/gcj.js 相同的算法，独立实现一遍做交叉验证
import math


def _delta(lon, lat):
    a, ee = 6378245.0, 0.00669342162296594323

    def tlat(x, y):
        r = (-100 + 2 * x + 3 * y + 0.2 * y * y + 0.1 * x * y
             + 0.2 * math.sqrt(abs(x)))
        r += (20 * math.sin(6 * x * math.pi) + 20 * math.sin(2 * x * math.pi)) * 2 / 3
        r += (20 * math.sin(y * math.pi) + 40 * math.sin(y / 3 * math.pi)) * 2 / 3
        r += (160 * math.sin(y / 12 * math.pi) + 320 * math.sin(y * math.pi / 30)) * 2 / 3
        return r

    def tlon(x, y):
        r = 300 + x + 2 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
        r += (20 * math.sin(6 * x * math.pi) + 20 * math.sin(2 * x * math.pi)) * 2 / 3
        r += (20 * math.sin(x * math.pi) + 40 * math.sin(x / 3 * math.pi)) * 2 / 3
        r += (150 * math.sin(x / 12 * math.pi) + 300 * math.sin(x / 30 * math.pi)) * 2 / 3
        return r

    dlat = tlat(lon - 105, lat - 35)
    dlon = tlon(lon - 105, lat - 35)
    rad = lat / 180 * math.pi
    magic = 1 - ee * math.sin(rad) ** 2
    sq = math.sqrt(magic)
    dlat = dlat * 180 / ((a * (1 - ee)) / (magic * sq) * math.pi)
    dlon = dlon * 180 / (a / sq * math.cos(rad) * math.pi)
    return dlon, dlat


for (lon, lat) in ((113.23, 23.12), (113.243038, 23.124943)):
    dlon, dlat = _delta(lon, lat)
    mx = dlon * 111320 * math.cos(lat * math.pi / 180)
    my = dlat * 111320
    print(f"  ({lon}, {lat})  WGS84→GCJ-02 偏移 "
          f"{mx:+.1f} m(东) {my:+.1f} m(北)  "
          f"合 {math.hypot(mx, my):.1f} m")
    # ⚠️ 上界曾写成 200 m，并配文字"荔湾约 50–100 m" —— 那是错的认知。
    #    实测荔湾的 WGS84→GCJ-02 偏移是 **约 622 m**
    #    （东 +545.6 m / 北 −298.0 m，与 app/tools/check_gcj.py 的 ~620 m 一致）。
    #    这里改成全国 GCJ-02 偏移的合理量级band，避免把错误认知写进断言。
    assert 300 < math.hypot(mx, my) < 900, "偏移量异常，算法可能有误"
print("  ✅ 偏移量在预期范围（全国量级 300–900 m；荔湾实测约 622 m）")

print()
print("=" * 74)
print("全部后端可视化测试通过 ✅")
print("=" * 74)
