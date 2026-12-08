"""荔湾区大风风险网站 · 全局配置

所有可调参数集中在这里，便于现场标定与交付审计。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 路径
#
# 目录层级：<仓库根>/app/server/config.py
#   SERVER_DIR   = <仓库根>/app/server
#   APP_DIR      = <仓库根>/app
#   PROJECT_ROOT = <仓库根>
# 建筑数据默认放在 <仓库根>/data/LIWANbuilding/ —— 与本项目既有的
# data/LIWANbuilding/LIWANbuilding.shp 保持一致（非放在 app/ 下）。
# ---------------------------------------------------------------------------
SERVER_DIR = Path(__file__).resolve().parent
APP_DIR = SERVER_DIR.parent
PROJECT_ROOT = APP_DIR.parent

DATA_DIR = Path(os.environ.get("LW_DATA_DIR", PROJECT_ROOT / "data"))
WORK_DIR = Path(os.environ.get("LW_WORK_DIR", APP_DIR / "work"))
BUILDINGS_SHP = Path(os.environ.get(
    "LW_BUILDINGS", DATA_DIR / "LIWANbuilding" / "LIWANbuilding.shp"))

RUNS_DIR = WORK_DIR / "runs"          # 每次计算的产物
CACHE_DIR = WORK_DIR / "cache"        # 单值缓存（按签名索引）
CONFIG_DIR = WORK_DIR / "config"      # 派生的建筑图层等

for _d in (WORK_DIR, RUNS_DIR, CACHE_DIR, CONFIG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# 存储预算（2026-12-01）
#
# 结果目录按**空间**保留，不按条数：可用空间不够时按"复用次数最少 → 最旧"
# 删参考档，并连带删除同风向同参数（分辨率/dz/封顶/风廓线）的不同风速条目。
# 逻辑见 app/server/storage.py。三个开关：
#   LW_MIN_FREE_GB   保底可用空间，默认 5（GB）
#   LW_SIZE_SAFETY   提交前体积估算的余量，默认 1.15
#   LW_RETENTION     0/false/off 关闭自动清理，默认开
# ---------------------------------------------------------------------------
MIN_FREE_BYTES = int(float(os.environ.get("LW_MIN_FREE_GB", "5") or 5) * 1024 ** 3)
SIZE_SAFETY = float(os.environ.get("LW_SIZE_SAFETY", "1.15") or 1.15)
RETENTION_ON = str(os.environ.get("LW_RETENTION", "1")).lower() \
    not in ("0", "false", "off", "no")

# ---------------------------------------------------------------------------
# 登录（2026-10-29 新增：登录页 + 内存令牌）
#
# 账号密码走环境变量，默认值只用于"忘了配也能进去"：
#   LW_LOGIN_USER / LW_LOGIN_PASSWORD
#   LW_SESSION_TTL_S     令牌有效期（秒），默认 12 小时。
#                        ⚠️ token 只存在浏览器内存里：刷新/关页必掉登录，
#                        这个 TTL 只约束"同一个页面开很久"的情况。
#   LW_SESSION_SECRET    签名密钥；不配则自动生成并落盘 work/.session_key
#                        （落盘 → 服务重启后旧令牌不会突然全失效）
# ---------------------------------------------------------------------------
LOGIN_USER = (os.environ.get("LW_LOGIN_USER") or "admin").strip()
LOGIN_PASSWORD = os.environ.get("LW_LOGIN_PASSWORD") or "CHANGE_ME_LOGIN_PASSWORD"

# 【2026-11-25】多账号：work/users.json（0600，只存 scrypt 哈希）。
#   ⚠️ 一旦这个文件里有账号，上面的 LW_LOGIN_USER/LW_LOGIN_PASSWORD 立即失效
#   （避免"强密码账号上线了，.env 里的旧弱口令还能进"这种后门）。
USERS_FILE = WORK_DIR / "users.json"

# 免密登录（2026-10-29 用户要求：点一下「登录」就进，不校验密码）
# ⚠️ 打开后，**任何能访问这个站的人**点一下登录就能用整站（含提交计算）。
#    想恢复校验：把 .env 里的 LW_AUTH_BYPASS 删掉或设为 0，再重启服务。
LOGIN_BYPASS = (os.environ.get("LW_AUTH_BYPASS") or "0").strip().lower() in (
    "1", "true", "yes", "on")

try:
    SESSION_TTL_S = int(os.environ.get("LW_SESSION_TTL_S") or 12 * 3600)
except ValueError:
    SESSION_TTL_S = 12 * 3600

try:                                  # 正常包内导入；极端情况（当顶层模块跑）兜底
    from . import auth as _auth       # noqa: E402
except ImportError:                   # pragma: no cover
    import auth as _auth              # noqa: E402

SESSION_SECRET = _auth.load_secret(WORK_DIR,
                                   os.environ.get("LW_SESSION_SECRET") or None)

# ---------------------------------------------------------------------------
# QGIS / URock 环境
# ---------------------------------------------------------------------------
QGIS_PREFIX = os.environ.get("QGIS_PREFIX_PATH")

# 必须与建筑图层坐标系一致（CGCS2000 / 3° 高斯-克吕格 38 带）
WORK_CRS = os.environ.get("LW_WORK_CRS", "EPSG:4526")
WEB_CRS = "EPSG:4326"

# ---------------------------------------------------------------------------
# URock 实际网格口径（2026-09-22 用真实运行反算确认）
#
# ⚠️ 旧注释里的公式「层数 = (封顶高度+20)/dz + 1」**是错的**：它漏掉了
#    Röckle 尾流区的高度 —— 屋顶角部/垂直再循环区的顶高可以明显超过建筑本身。
#    按旧公式估 45 层 / 2,607 万单元，实际却是 69 层 / 3,988 万，偏高 **53%**，
#    并直接导致第一次 2 m/s 任务在求解器阶段 OOM 失败（白跑 18 分钟）。
#
# 插件里的权威规则（processing_umep/functions/URock/InitWindField.py:1537-1560
# 与 MainCalculation.py:556-560）：
#     maxBuildZoneHeight = max(各区顶高)
#         多数区（位移/位移涡/空腔/尾流/街谷/空腔背风/尾流背风）：Z_UP_THRESH
#         屋顶垂直再循环：Hr   + 建筑高度
#         屋顶角部再循环：Hccp + 建筑高度
#     maxHeight    = max(建筑最高, maxBuildZoneHeight)
#     sketchHeight = maxHeight + VERTICAL_EXTEND(=20)
#     nz           = trunc(sketchHeight / dz) + 1     ← +1 是 Z=0 的那一行地面
#
# ⚠️ 另一个坑：插件的 VERTICAL_RESOLUTION 是**整数**参数
#    （processor/urock_processing_algorithm.py:345 parameterAsInt），
#    所以这里配 2.5 实际会被取整成 2 —— 比预期更细、内存更多。
#
# 本域实测反算（平面网格 659×877，建筑封顶 90 m）：
#     maxBuildZoneHeight = 116.648 m（屋顶角部再循环区，逐点求和）
#     sketchHeight       = 136.648 m
#     dz = 2  →  nz = trunc(136.648/2) + 1 = 69 层
#     单元数 = 659 × 877 × 69 = 39,878,067（与求解器报错信息里的数组形状一致）
#     单个数组 = 659·877·69·8 B = 304 MiB（float64）
#
#    | 封顶 | 有效 dz | 层数 | 3D 单元   | 预计峰值内存 |
#    |------|---------|------|-----------|--------------|
#    |  90  |    2    |  69  | 39.9 M    | ≈5.1 GiB     | ← 实际跑的就是这一行
#    |  90  |    3    |  46  | 26.6 M    | ≈3.4 GiB     |
#    |  90  |    4    |  35  | 20.2 M    | ≈2.6 GiB     |
#    |  60  |    2    |  50  | 28.9 M    | ≈3.7 GiB     |（封顶 60 m 时尾流区也变矮）
#
# 选 15 m 水平网格 + 90 m 封顶：>90 m 的建筑（约 540 栋）在高层区域的风场被
# 低估，但**人行高度 1.5 m** 的结果主要受建筑密度、街谷与近地面尾流控制，
# 对超高层的绝对高度不敏感。这一取舍必须写进结果报告。
# ---------------------------------------------------------------------------
HORIZONTAL_RES = float(os.environ.get("LW_RES", 15.0))      # 水平网格（米）
VERTICAL_RES = float(os.environ.get("LW_DZ", 2.0))          # 垂直网格（米，插件只接受整数）
HEIGHT_CAP = float(os.environ.get("LW_HEIGHT_CAP", 90.0))   # 单次请求的默认建筑高度封顶（米）
# 【2026-10-28】计算域构建时的封顶：**0 = 不封顶**（保留原始高度，本区最高 270 m）。
#   这样"封顶"就变成**每次请求**的参数（引擎 --cap），而不是建域时一次性写死；
#   旧行为（域里先削到 150 m）会让 >150 m 的请求完全无效。
DOMAIN_CAP = float(os.environ.get("LW_DOMAIN_CAP", 0) or 0)
OUTPUT_HEIGHT = float(os.environ.get("LW_OUT_HEIGHT", 1.5))  # 关注的行人高度（米）

# URock/UMEP 官方声明的 3D 单元上限。注意：实测 3,988 万单元仍能跑通，
# 所以这个数字应当理解为"官方建议上限"，而不是硬性拒绝阈值。
MAX_3D_CELLS = 30_000_000
VERTICAL_EXTEND = 20.0             # URock 在最高建筑之上预留的高度
ZONE_HEIGHT_FACTOR = 1.3           # 尾流区顶高/建筑高度（本域实测 1.296，保守取 1.3）
SOLVER_ARRAYS = 16                 # 求解器同时持有的同尺寸 float64 数组个数
                                   # （WindSolver.solver 内 11 个 + 传入的 u0/v0/w0 = 14，留余量）


def estimate_urock_shape(plan_cells: float,
                         height_cap: float | None = None,
                         dz: float | None = None) -> dict:
    """按 URock 的**真实**规则估算垂直层数、单元数与峰值内存。

    规则与证据见本文件上方注释块（2026-09-22 用真实运行反算确认）。
    参数 dz 会按插件要求取整（插件参数是整数）。
    """
    cap = float(HEIGHT_CAP if height_cap is None else height_cap)
    dz_eff = max(1, int(round(float(VERTICAL_RES if dz is None else dz))))
    max_height = max(cap, cap * ZONE_HEIGHT_FACTOR)      # 尾流区顶高通常高于建筑本身
    sketch = max_height + VERTICAL_EXTEND
    nz = int(sketch // dz_eff) + 1                       # +1 是 Z=0 的地面行
    cells = int(plan_cells) * nz
    per_array_mib = cells * 8 / 1024 / 1024               # float64
    peak_gib = per_array_mib * SOLVER_ARRAYS / 1024
    return {
        "dz_effective": dz_eff,
        "height_cap": cap,
        "max_height_m": round(max_height, 3),
        "sketch_height_m": round(sketch, 3),
        "vertical_layers": nz,
        "total_3d_cells": cells,
        "per_array_mib": round(per_array_mib, 1),
        "peak_gib": round(peak_gib, 2),
    }

# 研究区口径：hull = 建筑外接凸包（比 bbox 省 37% 的凸包面积）
DOMAIN_MODE = os.environ.get("LW_DOMAIN", "hull")
# 凸包外扩量。注意外扩会同时放大外包矩形，直接增加网格数，不宜过大。
HULL_PAD_M = float(os.environ.get("LW_HULL_PAD", 100.0))

# ---------------------------------------------------------------------------
# 风参数
# ---------------------------------------------------------------------------
REF_WIND_HEIGHT = float(os.environ.get("LW_REF_HEIGHT", 10.0))  # 输入风速的高度
PROFILE_TYPE = os.environ.get("LW_PROFILE", "power")            # power/urban/user
DEFAULT_WIND_SPEED = 10.0
DEFAULT_WIND_DIRECTION = 180.0     # 来向，0=北，顺时针

# ---------------------------------------------------------------------------
# 预计算库的参考风速
#
# URock 的风场对参考风速**严格线性**（DEV_GUIDE §5.4 实测：2 vs 10 m/s 逐格比值
# 0.20001、CV 1.62%、最小二乘斜率 0.9997、截距 0.00021 m/s）。所以库里每个风向
# 只存一份参考风速档，其它风速由 app/server/derive_scaled.py 秒级缩放派生，
# 不必再花 30 分钟重算。
#
# ⚠️ 这个值必须等于库里各档位计算时用的风速（当前 12 档全部在 10 m/s 下算的）；
#    改它会让参数指纹变化、既有缓存全部失效（等于要重建整个库）。
# ---------------------------------------------------------------------------
REF_WIND_SPEED = float(os.environ.get("LW_REF_WIND_SPEED", 10.0))

# ---------------------------------------------------------------------------
# 风险分级阈值（作用在 1.5 m 行人高度的阵风风速上）
#
# 依据：行人风环境舒适度与安全准则的常见量级，结合荔湾老城区特征
# （老人比例高、骑楼/雨棚/广告牌密集、行道树多）做保守裁剪。
# ⚠️ 上线前必须用本地实测数据标定，并把最终值写入 model_params.json。
# ---------------------------------------------------------------------------
GUST_FACTOR = float(os.environ.get("LW_GUST_FACTOR", 1.5))   # 阵风因子
# 计算结果按"建筑足迹外扩 N 个格子"裁剪（2026-11-05 用户要求）：
# 计算域是建筑凸包，角上有大片无建筑空白，裁掉后图面干净；
# 用建筑而不是区界，是因为数据里有区界之外的建筑，那些建筑也要有数据。
# 设 0 或负数 = 关闭裁剪。
MASK_BUFFER_CELLS = float(os.environ.get("LW_MASK_CELLS", 5))   # 2026-11-05：3 → 5 格
# 闭运算半径（**米**）：把宽度小于 2×半径的内部空隙填平（街道/院子/操场/水面），
# 图面才不会像蜂窝；外轮廓仍贴着建筑真实边界。设 0 = 只做外扩不做填充。
# 换算成格子数 = 半径 / 格宽，所以 10 m 与 20 m 网格填掉的实际宽度一致。
MASK_CLOSE_M = float(os.environ.get("LW_MASK_CLOSE_M", 300))

RISK_LEVELS = [
    # (等级编号, 名称, 阵风风速下限 m/s, 颜色)
    (1, "低",   0.0,  "#2c7bb6"),
    (2, "中",   8.0,  "#abd9e9"),
    (3, "高",   13.0, "#ffffbf"),
    (4, "很高", 17.0, "#fdae61"),
    (5, "极高", 24.0, "#d7191c"),
]

# ---------------------------------------------------------------------------
# 服务
#
# 【默认：仅本机可访问】
#
# 绑定策略的演进过程（都是实测踩出来的，记下来避免重犯）：
#   ① 最初绑 127.0.0.1 → 但本机 localhost 优先解析到 IPv6 的 ::1，
#      IPv4-only 监听导致 ::1 连不上，浏览器打不开网站。
#   ② 改成绑 0.0.0.0 → localhost 能用了，但**所有网卡都被监听**，
#      整个局域网都能访问（实测 http://<SERVER_IP>:8077 返回 200）。
#   ③ 当前方案：**同时绑 IPv4 回环 127.0.0.1 与 IPv6 回环 ::1**。
#      只监听回环接口，局域网网卡根本不监听；同时 localhost 与 127.0.0.1 都通。
#
# LOOPBACK_ONLY = True 时的安全保证：
#   · 只绑定回环地址（127.0.0.1 / ::1），局域网无法连接
#   · 拒绝非回环来源的连接（双保险）
#   · 校验 Host 头，拒绝非本机主机名（防 DNS 重绑定）
#
# 如需临时让局域网内其他设备访问（例如给同事演示），显式设置：
#     set LW_HOST=0.0.0.0
# 此时会打印醒目警告。**默认必须是安全的。**
# ---------------------------------------------------------------------------
LOOPBACK_ONLY = os.environ.get("LW_LOOPBACK_ONLY", "1").lower() not in (
    "0", "false", "no", "off")
HOST = os.environ.get("LW_HOST", "127.0.0.1")
PORT = int(os.environ.get("LW_PORT", 8077))

# ---------------------------------------------------------------------------
# 底图 / 地图服务
#
# ⚠️ 高德 Key 与安全密钥**必须走环境变量**，不要硬编码进代码或提交进版本库。
#    当前版本的服务仅本机可访问，密钥只在 localhost 页面出现，风险较低；
#    但**正式对外服务前必须重新申请 Key 并填写域名白名单**
#    （见 data_license.md 的合规说明）。
#
# ⚠️ 接入高德后要注意其服务条款的排他性：
#    "使用高德地图Web服务API期间，您及您的关联方不再使用任何第三方
#     以任何形式提供的所有地图服务" —— 因此不能同时提供天地图等第三方底图。
#    底图列表由 BASEMAP_ENABLED 控制，默认只启用高德。
#
# 坐标系：高德为 GCJ-02，计算结果为 WGS84，前端会做转换（app/web/gcj.js）
# ---------------------------------------------------------------------------
AMAP_KEY = os.environ.get("LW_AMAP_KEY", os.environ.get("AMAP_KEY", ""))
AMAP_SECURITY_CODE = os.environ.get(
    "LW_AMAP_SECURITY", os.environ.get("AMAP_SECURITY_CODE", ""))

# 可用的底图源（前端据此渲染切换按钮）
# 只要配了 AMAP_KEY，就默认用高德；未配则退回无底图模式，保证离线可用。
def basemaps() -> list[dict]:
    out: list[dict] = []
    if AMAP_KEY:
        out.append({
            "id": "amap",
            "name": "高德地图",
            "type": "amap",
            "crs": "GCJ-02",
        })
        # 高德卫星图（同样是 GCJ-02，属于高德自有服务，不违反排他条款）
        out.append({
            "id": "amap-satellite",
            "name": "高德影像",
            "type": "amap",
            "crs": "GCJ-02",
            "satellite": True,      # ★ 影像图必须用 TileLayer.Satellite（mapStyle 不认 satellite）
        })
    out.append({
        "id": "none",
        "name": "无底图",
        "type": "none",
        "crs": "WGS84",
    })
    return out


def available_ram_gb() -> float:
    """可用物理内存（GB）。取不到时返回 0。"""
    try:
        if sys.platform == "win32":
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            st = _MS()
            st.dwLength = ctypes.sizeof(_MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return st.ullAvailPhys / 1024 ** 3
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024 ** 2
    except Exception:                                         # noqa: BLE001
        pass
    return 0.0


def default_java_opts() -> str:
    """按可用内存自适应 JVM 参数。

    为什么必须自适应：在本机试跑时，JVM 因可用内存不足**直接崩溃**
    （留下 hs_err_pid*.log），而不是优雅报错。堆开得比可用内存还大是最常见的
    现场故障，所以这里按实测可用内存的 55% 取堆上限，并夹在 1–8 GB 之间。

    ⚠️ **堆值必须用整数兆字节，不能用小数 GB。**
    实测教训：写成 ``-Xmx4.5g`` 会让 JVM 启动失败，且错误信息出现在
    stdout 而不被 jpype 捕获，最终只看到一句无细节的
    ``RuntimeError: Unable to start JVM``，极难定位。真实报错是：

        Invalid maximum heap size: -Xmx4.5g

    HotSpot 的 ``-Xmx`` 不接受小数（``4g``、``4500m`` 合法，``4.5g`` 非法）。
    """
    avail = available_ram_gb()
    if avail <= 0:
        heap_mb = 4096
    else:
        heap_mb = int(min(8192, max(1024, avail * 1024 * 0.55)) // 64 * 64)
    return (
        f"-Xmx{heap_mb}m -Xms256m -XX:+UseSerialGC "
        "-XX:MaxMetaspaceSize=256m -XX:ReservedCodeCacheSize=64m "
        "-XX:MaxDirectMemorySize=128m"
    )


JAVA_TOOL_OPTIONS = os.environ.get("JAVA_TOOL_OPTIONS") or default_java_opts()

# 并发计算进程数。每个 URock 进程峰值内存约 4–6 GB，必须按内存而非 CPU 核数设。
# 经验值：可用内存每 6 GB 允许 1 个并发，最多 4 个。
MAX_CONCURRENT_JOBS = int(os.environ.get(
    "LW_MAX_JOBS",
    max(1, min(4, int(available_ram_gb() // 6) or 1))))


def risk_level(v_gust: float) -> tuple[int, str, str]:
    """按阵风风速返回 (等级, 名称, 颜色)。"""
    level, name, color = RISK_LEVELS[0][0], RISK_LEVELS[0][1], RISK_LEVELS[0][3]
    for (lv, nm, lo, col) in RISK_LEVELS:
        if v_gust >= lo:
            level, name, color = lv, nm, col
    return level, name, color
