"""精确复现 runner 的 provider 注册流程，定位 URock 算法为何进不了注册表。"""
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qgis_env import ensure_qgis_env, find_plugin_dirs   # noqa: E402

ensure_qgis_env(verbose=False)

from qgis.core import QgsApplication                     # noqa: E402

app = QgsApplication([], False)
app.initQgis()

for p in find_plugin_dirs():
    if p not in sys.path:
        sys.path.append(p)

from processing.core.Processing import Processing        # noqa: E402
Processing.initialize()

print("=" * 70)
print("A) provider 自身的 algorithms()")
print("=" * 70)
from processing_umep.processing_umep_provider import (
    ProcessingUMEPProvider)
prov = ProcessingUMEPProvider()
algs = prov.algorithms()
print(f"  数量 = {len(algs)}")
for a in algs:
    if "urock" in a.name().lower():
        print(f"   · {a.name()!r}  (id 前缀由注册表决定)")

print()
print("=" * 70)
print("B) addProvider 之后注册表里的情况")
print("=" * 70)
ok = QgsApplication.processingRegistry().addProvider(prov)
print(f"  addProvider 返回 {ok}")
reg = QgsApplication.processingRegistry()
urock = [a.id() for a in reg.algorithms() if "urock" in a.id().lower()]
print(f"  注册表中 URock 算法：{urock or '（无）'}")

print()
print("=" * 70)
print("C) provider 内部实际持有的算法 id")
print("=" * 70)
for a in prov.algorithms():
    print(f"   {a.id()!r}")

print()
print("=" * 70)
print("D) 逐个直接导入 URock 算法模块")
print("=" * 70)
mods = [
    "processing_umep.processor.urock_processing_algorithm",
    "processing_umep.preprocessor.urock_prepare_algorithm",
    "processing_umep.postprocessor.urock_analyser_algorithm",
]
for m in mods:
    try:
        __import__(m)
        print(f"  ✅ {m}")
    except Exception as e:                                # noqa: BLE001
        print(f"  ❌ {m}\n     {type(e).__name__}: {e}")
        traceback.print_exc()
