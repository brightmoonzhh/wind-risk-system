"""诊断 UMEP provider 为何未注册 URock 算法。

重点检查：依赖是否可导入、numpy ABI 是否匹配。
"""
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from qgis_env import ensure_qgis_env, find_plugin_dirs   # noqa: E402

info = ensure_qgis_env(verbose=False)
print(f"OSGeo4W 根目录: {info['root']}")
print()

from qgis.core import QgsApplication                      # noqa: E402

prefix = info["root"] + "/apps/qgis"
QgsApplication.setPrefixPath(prefix, True)
app = QgsApplication([], False)
app.initQgis()

for p in find_plugin_dirs():
    if p not in sys.path:
        sys.path.append(p)

from processing.core.Processing import Processing          # noqa: E402
Processing.initialize()

print("=" * 74)
print("1) 逐个尝试导入 URock 的依赖")
print("=" * 74)
deps = ["numpy", "jaydebeapi", "jpype", "numba", "xarray",
        "pandas", "geopandas", "netCDF4", "shapefile"]
for m in deps:
    try:
        mod = __import__(m)
        ver = getattr(mod, "__version__", "?")
        print(f"  ✅ {m:12s} {ver}")
    except Exception as e:                                  # noqa: BLE001
        print(f"  ❌ {m:12s} {type(e).__name__}: {e}")

print()
print("=" * 74)
print("2) 尝试导入 UMEP provider")
print("=" * 74)
try:
    from processing_umep.processing_umep_provider import (
        ProcessingUMEPProvider)
    prov = ProcessingUMEPProvider()
    print(f"  ✅ provider 导入成功，id={prov.id()}，"
          f"算法数={len(prov.algorithms())}")
    ok = QgsApplication.processingRegistry().addProvider(prov)
    print(f"  addProvider 返回 {ok}")
except SystemExit as e:
    print(f"  ❌ SystemExit({e}) —— 插件在导入期就退出了，通常是缺依赖")
except Exception as e:                                      # noqa: BLE001
    print(f"  ❌ {type(e).__name__}: {e}")
    traceback.print_exc()

print()
print("=" * 74)
print("3) 注册表里的 umep 相关算法")
print("=" * 74)
reg = QgsApplication.processingRegistry()
found = False
for a in reg.algorithms():
    low = a.id().lower()
    if "urock" in low or "wind field" in low:
        print(f"  {a.id()}")
        found = True
if not found:
    print("  （无）")

print()
print("=" * 74)
print("4) provider 列表")
print("=" * 74)
for p in reg.providers():
    print(f"  {p.id():12s} {p.name():30s} 算法数={len(p.algorithms())}")

print()
print("=" * 74)
print("5) 直接导入 URock 算法模块（定位真实报错）")
print("=" * 74)
try:
    import processing_umep.processor.urock_processing_algorithm as u
    print(f"  ✅ 模块导入成功，类={u.URockAlgorithm}")
    print(f"     name() = {u.URockAlgorithm().name()!r}")
except Exception as e:                                      # noqa: BLE001
    print(f"  ❌ {type(e).__name__}: {e}")
    traceback.print_exc()
