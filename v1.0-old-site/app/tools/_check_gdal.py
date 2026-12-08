"""检查 GDAL 驱动与坐标转换是否可用。"""
import sys

from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()

print("GDAL", gdal.VersionInfo("RELEASE_NAME"))
print("可用矢量驱动：")
for name in ("FlatGeobuf", "GPKG", "ESRI Shapefile", "GeoJSON", "Memory"):
    drv = ogr.GetDriverByName(name)
    print(f"  {name:18s} {'✅' if drv else '❌ 不可用'}")

print("可用栅格驱动：")
for name in ("GTiff", "PNG", "MEM"):
    drv = gdal.GetDriverByName(name)
    print(f"  {name:18s} {'✅' if drv else '❌ 不可用'}")

# 坐标转换核查：EPSG:4526 <-> 4326
src = osr.SpatialReference()
src.ImportFromEPSG(4526)
dst = osr.SpatialReference()
dst.ImportFromEPSG(4326)
src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
dst.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
print("\nEPSG:4526 :", src.GetName())
ct = osr.CoordinateTransformation(src, dst)
# 荔湾建筑范围中点附近
for (x, y) in ((38420000, 2555000), (38415000, 2550000)):
    lon, lat, _ = ct.TransformPoint(x, y)
    print(f"  ({x}, {y}) -> ({lon:.6f}, {lat:.6f})")
    if not (113.0 < lon < 113.4 and 22.9 < lat < 23.3):
        print("     ⚠️ 转换结果不在荔湾附近，坐标系可能不对")

# 反向核查
ct2 = osr.CoordinateTransformation(dst, src)
x, y, _ = ct2.TransformPoint(113.243038, 23.124943)
print(f"  荔湾中心 (113.243038, 23.124943) -> ({x:.0f}, {y:.0f})")
