"""打印有效配置（用于交付核对）。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from app.server import config          # noqa: E402

print("=" * 74)
print("有效配置")
print("=" * 74)
print(f"  建筑数据        : {config.BUILDINGS_SHP}")
print(f"  数据存在        : {config.BUILDINGS_SHP.exists()}")
print(f"  工作目录        : {config.WORK_DIR}")
print(f"  工作坐标系      : {config.WORK_CRS}")
print()
print(f"  水平网格        : {config.HORIZONTAL_RES:g} m   ← 用户硬要求")
print(f"  垂直网格        : {config.VERTICAL_RES:g} m")
print(f"  高度封顶        : {config.HEIGHT_CAP:g} m")
print(f"  输出高度        : {config.OUTPUT_HEIGHT:g} m")
print(f"  凸包外扩        : {config.HULL_PAD_M:g} m")
print(f"  单元上限        : {config.MAX_3D_CELLS:,}")
print()
print(f"  可用物理内存    : {config.available_ram_gb():.1f} GB")
print(f"  JAVA_TOOL_OPTIONS: {config.JAVA_TOOL_OPTIONS}")
print(f"  最大并发任务数  : {config.MAX_CONCURRENT_JOBS}")
print()
print(f"  阵风因子        : {config.GUST_FACTOR}")
print("  风险分级阈值    :")
for (lv, nm, lo, col) in config.RISK_LEVELS:
    print(f"     {lv} {nm:4s} ≥ {lo:5.1f} m/s  {col}")
print()
print(f"  服务地址        : http://{config.HOST}:{config.PORT}/")
print(f"  QGIS 前缀       : {config.QGIS_PREFIX or '(未设置)'}")
print(f"  Python          : {sys.executable}")
