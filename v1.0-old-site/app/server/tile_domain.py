# -*- coding: utf-8 -*-
"""小区级精算（Tier-2）：按用户画的区域建**局部计算域**，跑 4 m 网格的 URock。

为什么需要它
------------
主库是"全区一次算完"：15 m 水平网格、建筑封顶 150 m，覆盖 130 km²。
它回答"全区哪里风大"，但**看不到建筑之间的空隙（巷子）**——15 m 一个格子
比巷子还宽。用户要的是"画一小块，用 4 m 网格精算"。

设计要点（都是实测/踩坑换来的）
------------------------------
1. **域必须隔离**：局部域有自己的 `config/ runs/ cache/ history.json`，
   与主库 `app/work/library/` 完全分开。主库的 12 档缓存与历史不受任何影响。
2. **水平分辨率固定 4 m**（用户 2026-09-28 定）：标定实测 1 km 方块 @ 4 m
   总用时 182 s；@ 3 m 则要 396 s，超出 3 分钟预算。
   垂直分辨率固定 **3 m**（与主库一致，1.5 m 行人高度正好是网格层）。
3. **高度封顶**：上限 = 块内最高建筑；用户可在 [下限, 上限] 之间滑动。
4. **耗时/规模预估必须算"旋转膨胀"**：URock 会把计算域旋转到风向再取外接矩形。
   等效角 = |风向 mod 90| 折叠到 [0°,45°]。
   实测核对：1 km 方块在 330° 下膨胀 1.77 倍（1118.5×1071.9 → 456×519 @3 m），
   按等效 30° 算**完全吻合**；按 60° 算会偏大 1.5 倍。

时间/内存公式（用两次真实运行标定，偏差 ±13%）：
    秒数 ≈ 13 + 单元数 × 45 µs     （报给用户用 48 µs，向上取整）
    峰值内存 ≈ 2.3 GB + 单元数 × 0.16 GB/百万单元
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
from dataclasses import dataclass, asdict
from pathlib import Path

from osgeo import ogr, osr

from . import config
from . import gdal_ops

# ---------------------------------------------------------------- 常量

#: 精算固定的水平分辨率（用户拍定 4 m；标定依据见模块 docstring）
TILE_RES = 4.0
#: 垂直分辨率：**必须与主库一致 = 3 m**（1.5 m 行人高度正好落在网格层上）。
#: ⚠️ 写死 3.0，不要用 config.VERTICAL_RES —— 它的默认值是 2.0，
#:    只有 start.bat/params.bat 设了 LW_DZ=3 才会变 3；
#:    实测踩过：在服务里拿到 2.0，算出 48 层而不是 32 层。
TILE_DZ = 3.0
#: URock 在最高建筑之上预留的高度（与主库同一物理规则）
VERTICAL_EXTEND = 20.0
#: 凸包外扩：小域里 150 m 会显著放大计算量，降到 50 m
TILE_HULL_PAD_M = 50.0
#: 3D 单元上限（UMEP 建议值）
MAX_3D_CELLS = 30_000_000
#: 单块最大边长（用户要求 1 km）
MAX_SIDE_M = 1000.0
#: 最小边长（再小就没有统计意义）
MIN_SIDE_M = 60.0
#: 多边形选区时，建筑至少要有这么大比例的面积落在选区内才算"属于这块地"。
#: 目的：别把只压到一个角的邻栋楼拉进来 —— 它们对区域内的风场没意义，
#: 却会明显抬高建筑数、进而抬高预估层数与耗时。
MIN_INSIDE_RATIO = 0.35
#: 时间公式：秒 = T_FIXED_S + 单元数 × K（给用户看的用保守 K）
T_FIXED_S = 13.0
K_PER_CELL_S = 45e-6
K_PER_CELL_S_CONSERVATIVE = 48e-6
#: 界面上的软预算：超过就提示
TIME_BUDGET_S = 180.0

def _tile_root() -> Path:
    """精算数据根目录：``app/work/tiles``（**绝不在主库 library/ 里面**）。

    `config.WORK_DIR` 默认是 ``app/work``，只有 start.bat 设了 ``LW_WORK_DIR``
    才是 ``app/work/library``。为了不依赖启动方式，这里按名字判断：
    如果 WORK_DIR 的名字是 library（主库），就用它的父目录再拼 tiles。
    """
    wd = Path(config.WORK_DIR)
    base = wd.parent if wd.name.lower() == "library" else wd
    # ⚠️ 必须 resolve 成绝对路径：config.WORK_DIR 可能来自相对配置，
    #    相对路径会让下游（HistoryStore / cache 目录）落到进程工作目录去，
    #    实测踩过：精算的 history.json 被写成了相对路径文件、cache 目录没建。
    return (base / "tiles").resolve()


TILE_ROOT = _tile_root()


# ---------------------------------------------------------------- 数据结构

@dataclass
class TileEstimate:
    """一次精算的规模与耗时预估（preflight 用，不建域、不计算）。

    ⚠️ 注意两组尺寸的区别（多边形选区时它们不同，别混用）：
      · `side_x_m/side_y_m` + `area_ha` = **用户地块的真实尺寸/占地面积**
        （最小外接矩形 + 真实面积），用于"区域太大/太小"的判定与界面显示。
      · `grid_side_x_m/grid_side_y_m` = **实际要算的矩形网格范围**
        （轴对齐外接矩形）。URock 只能铺规则矩形网格，多边形凹进去的空洞
        照样要算格子，所以耗时由它决定。
    """
    ok: bool
    reason: str
    side_x_m: float
    side_y_m: float
    area_ha: float
    n_buildings: int
    max_building_height_m: float
    height_cap_m: float
    vertical_layers: int
    cols: int
    rows: int
    cells: int
    seconds: int
    peak_gib: float
    over_cell_limit: bool
    over_time_budget: bool
    max_side_suggest_m: float
    #: 实际要算的矩形网格范围（轴对齐外接矩形，米）
    grid_side_x_m: float = 0.0
    grid_side_y_m: float = 0.0
    #: 是否为多边形选区（前端据此切换"面积"的文案）
    is_polygon: bool = False
    #: 网格面积 / 真实占地面积。>1.2 时说明"多边形形状浪费了不少网格"，
    #: 界面会提示原因（不然用户会困惑：为什么我画得很小却算得很久）。
    grid_over_area: float = 1.0

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- 几何工具

def _work_srs() -> osr.SpatialReference:
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(int(config.WORK_CRS.split(":")[1]))
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def bbox_in_work_crs(ring_wgs84: list[list[float]]) -> tuple[float, float, float, float]:
    """把用户画的框（WGS84 经纬度 [[lon,lat],...]）换算成工作坐标系 bbox。

    前端给的是经纬度（画在底图上），URock 需要 EPSG:4526 米制坐标。
    ⚠️ 必须用 osr 做真实投影，不能拿 111320·cos(lat) 近似 ——
    那正是 HANDOVER 里"经度用赤道因子造成 735 m 误差"那个坑。
    """
    if len(ring_wgs84) < 2:
        raise ValueError("区域至少需要两个点")
    src = osr.SpatialReference()
    src.ImportFromEPSG(4326)
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    dst = _work_srs()
    ct = osr.CoordinateTransformation(src, dst)
    xs, ys = [], []
    for pt in ring_wgs84:
        lon, lat = float(pt[0]), float(pt[1])
        x, y, _ = ct.TransformPoint(lon, lat)
        xs.append(x)
        ys.append(y)
    return min(xs), min(ys), max(xs), max(ys)


def _rect_geom(xmin: float, ymin: float, xmax: float, ymax: float,
               srs: osr.SpatialReference) -> ogr.Geometry:
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for px, py in ((xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax),
                   (xmin, ymin)):
        ring.AddPoint_2D(px, py)
    poly = ogr.Geometry(ogr.wkbPolygon)
    poly.AddGeometry(ring)
    poly.AssignSpatialReference(srs)
    return poly


def polygon_in_work_crs(ring_wgs84: list[list[float]]) -> ogr.Geometry:
    """把用户画的**任意多边形**（WGS84）换算成工作坐标系的 OGR 多边形。

    为什么要真的建多边形、而不只用外接矩形：
      用户框出的形状决定"哪些建筑参与计算"。用外接矩形会把区域外的建筑
      也拉进来（比如画了个 L 形，却把中间那块空地/别的小区也算进去了），
      预估的建筑数与实际算的对不上。所以裁剪要用真多边形。
    自相交的多边形先 `MakeValid()`（OGR 能自动修复蝴蝶结形状），
    仍然无效时退回外接矩形，保证不因用户画得随意就整个失败。
    """
    if len(ring_wgs84) < 3:
        raise ValueError("多边形至少需要三个点")
    src = osr.SpatialReference()
    src.ImportFromEPSG(4326)
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    dst = _work_srs()
    ct = osr.CoordinateTransformation(src, dst)

    lr = ogr.Geometry(ogr.wkbLinearRing)
    for pt in ring_wgs84:
        x, y, _ = ct.TransformPoint(float(pt[0]), float(pt[1]))
        lr.AddPoint_2D(x, y)
    first = ring_wgs84[0]
    last = ring_wgs84[-1]
    if abs(float(first[0]) - float(last[0])) > 1e-12 or \
       abs(float(first[1]) - float(last[1])) > 1e-12:
        x, y, _ = ct.TransformPoint(float(first[0]), float(first[1]))
        lr.AddPoint_2D(x, y)                      # 自动闭合

    poly = ogr.Geometry(ogr.wkbPolygon)
    poly.AddGeometry(lr)
    poly.AssignSpatialReference(dst)
    if not poly.IsValid():
        fixed = poly.MakeValid()
        if fixed is not None and not fixed.IsEmpty():
            poly = fixed
    if poly.IsEmpty():
        raise ValueError("多边形无效（面积为 0？）")
    return poly


# ---------------------------------------------------------------- 建筑裁剪

def clip_buildings(xmin: float, ymin: float, xmax: float, ymax: float,
                   height_cap: float, clip_geom: ogr.Geometry | None = None,
                   min_inside: float = 0.0) -> dict:
    """把主库建筑图层裁到指定区域，并按 height_cap 封顶。

    `clip_geom` 给定时用**真多边形**做裁剪（用户画的多边形选区），
    否则用 bbox 矩形（矩形选区 / 主库一贯行为）。
    `min_inside` > 0 时要求建筑至少有这么大比例的面积落在多边形内 ——
    避免把"只压到一个角"的邻栋建筑拉进来（它们对区域内的风场没有意义，
    却会显著抬高建筑数与层数）。实测取 0.35 比较符合直觉。

    返回 {geoms, n, n_capped, hmax_orig, hmax_cap}。不写盘。
    """
    src_path = config.BUILDINGS_SHP
    src = ogr.Open(str(src_path))
    if src is None:
        raise RuntimeError(f"打不开建筑图层：{src_path}")
    lyr = src.GetLayer(0)
    srs = _work_srs()
    clip = clip_geom if clip_geom is not None else \
        _rect_geom(xmin, ymin, xmax, ymax, srs)

    geoms = []
    n = n_capped = 0
    hmax_orig = hmax_cap = 0.0
    for feat in lyr:
        g = feat.GetGeometryRef()
        if g is None or g.IsEmpty():
            continue
        if not g.Intersects(clip):
            continue
        if not g.IsValid():
            continue
        if min_inside > 0.0:
            try:
                inter = g.Intersection(clip)
                ga = g.GetArea()
                if ga > 0 and (inter is None or inter.IsEmpty()
                               or inter.GetArea() / ga < min_inside):
                    continue
            except Exception:                                 # noqa: BLE001
                pass
        h = feat.GetField("height")
        if h is None:
            continue
        h = float(h)
        if h <= 0:
            continue
        hc = min(h, height_cap)
        if hc < h:
            n_capped += 1
        hmax_orig = max(hmax_orig, h)
        hmax_cap = max(hmax_cap, hc)
        geoms.append((g.Clone(), hc, h))
        n += 1
    src = None

    return {"geoms": geoms, "n": n, "n_capped": n_capped,
            "hmax_orig": hmax_orig, "hmax_cap": hmax_cap}


def _write_buildings_fgb(geoms: list, out_fgb: Path) -> None:
    """把 (几何, 封顶高, 原始高) 写成 FlatGeobuf（URock 的建筑输入）。"""
    srs = _work_srs()
    drv = ogr.GetDriverByName("FlatGeobuf")
    if drv is None:
        raise RuntimeError("GDAL 缺少 FlatGeobuf 驱动")
    gdal_ops._reset_datasource(out_fgb)
    dds = drv.CreateDataSource(str(out_fgb))
    dlyr = dds.CreateLayer("buildings", srs, ogr.wkbUnknown)
    dlyr.CreateField(ogr.FieldDefn("height", ogr.OFTReal))
    dlyr.CreateField(ogr.FieldDefn("height_orig", ogr.OFTReal))
    for g, hc, ho in geoms:
        f = ogr.Feature(dlyr.GetLayerDefn())
        f.SetGeometry(g)
        f.SetField("height", float(hc))
        f.SetField("height_orig", float(ho))
        dlyr.CreateFeature(f)
    dds = None


# ---------------------------------------------------------------- 规模与耗时

def _effective_angle_deg(direction: float) -> float:
    """旋转膨胀的**等效角度**：|风向 mod 90| 折叠到 [0°, 45°]。

    对方形域，转 θ 与转 90°−θ 得到同一外接矩形，所以有效角只在 [0°,45°]。
    实测核对：330° 的实测膨胀对应等效 30°（见模块 docstring）。
    """
    m = abs(float(direction)) % 90.0
    return 90.0 - m if m > 45.0 else m


def vertical_layers_for(height_cap: float) -> int:
    """按**实测标定**算垂直层数（纯比例模型）。

    为什么不用 config.estimate_urock_shape 的 ×1.3：
      在 cap=60 时它会算出 50 层，而两次标定实测只有 **32–33 层**，高估 56%。

    实测标定点（全部真实 URock 运行）：
      · cap=60 m ：4 m 网格 32 层、3 m 网格 33 层
      · cap=150 m：主库 12 档实测 64/65/66/68/69 层（均值 66.5）

    解方程（纯比例，两端各偏 ≤2 层）：
        cap=60  → H_eff ≈ 78.5 ⇒ k = 1.308
        cap=150 → H_eff ≈ 173.5 ⇒ k = 1.157
      取 **k = 1.24**：cap=60 → 32 层；cap=150 → 69 层（正好等于 lib210 实测）。
    ⚠️ 不要加常数项：`H_eff = a·cap + b (b>0)` 在 cap=60 处会算出 50 层。

    物理来源：插件的 maxHeight = max(各区 Z_UP_THRESH)（InitWindField.py:1536），
    屋顶角部区是 `Hccp + 建筑高`（Zones.py）；Hccp 取决于具体几何，
    所以只能标定，不能从 cap 精确推导。
    """
    h_eff = 1.24 * float(height_cap)
    sketch = h_eff + VERTICAL_EXTEND
    return int(sketch // TILE_DZ) + 1


def polygon_obb_sides(poly: ogr.Geometry) -> tuple[float, float]:
    """多边形**最小面积外接矩形**的两条边长（米）。

    为什么要这个、而不用 bbox：
      bbox 是"轴对齐"的，对斜着的细长多边形会严重偏大。实测一个对角走向的
      细条（真实 200 × 500 m），它的轴对齐 bbox 可以到 700 × 700 m ——
      按 bbox 判"区域大小"会把本来完全合理的小区域判成"太大"。
      最小面积外接矩形才是"这块地实际有多大"的合理度量。

    做法：取凸包，**枚举凸包每条边的方向**作为外接矩形的一条边方向，取面积最小者
    （旋转卡壳的简化版）。凸包顶点通常个位数，开销可忽略。
    """
    g = poly
    if g.GetGeometryType() == ogr.wkbMultiPolygon and g.GetGeometryCount() == 1:
        g = g.GetGeometryRef(0)
    hull = g.ConvexHull()
    if hull is None or hull.IsEmpty():
        ext = poly.GetEnvelope()      # (minx, maxx, miny, maxy)
        return ext[1] - ext[0], ext[3] - ext[2]
    if hull.GetGeometryType() == ogr.wkbPolygon:
        ring = hull.GetGeometryRef(0)
        n = ring.GetPointCount()
    else:
        ring = hull
        n = hull.GetPointCount()
    if n < 3:
        ext = poly.GetEnvelope()
        return ext[1] - ext[0], ext[3] - ext[2]

    pts = [(ring.GetX(i), ring.GetY(i)) for i in range(n)]
    best = None
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        ex, ey = x1 - x0, y1 - y0
        L = math.hypot(ex, ey)
        if L < 1e-9:
            continue
        ux, uy = ex / L, ey / L          # 矩形的一条边方向
        vx, vy = -uy, ux                 # 垂直方向
        us = [px * ux + py * uy for px, py in pts]
        vs = [px * vx + py * vy for px, py in pts]
        du, dv = max(us) - min(us), max(vs) - min(vs)
        area = du * dv
        if best is None or area < best[0]:
            best = (area, du, dv)
    if best is None:
        ext = poly.GetEnvelope()
        return ext[1] - ext[0], ext[3] - ext[2]
    return best[1], best[2]


def estimate(side_x: float, side_y: float, height_cap: float,
             direction: float, n_buildings: int,
             max_height_m: float,
             area_m2: float | None = None,
             grid_x: float | None = None,
             grid_y: float | None = None) -> TileEstimate:
    """按 URock 真实规则预估网格规模与耗时（preflight 的核心）。

    ⚠️ 这里必须区分两组尺寸，别混用（实测踩过"按外接矩形判大小"的坑）：

    · **判定"区域多大"** → 用 `side_x/side_y`（多边形的最小外接矩形边长）
      与 `area_m2`（多边形**真实占地面积**）。用户画一个 L 形，被挖掉那块
      不该算进"他的地块"里。

    · **算"要跑多久"** → 只能用**规则矩形网格**：URock 把计算域旋转到风向、
      在外接矩形上铺方形网格，多边形凹进去的空洞**照样要算格子**（网格不能
      是任意形状）。所以网格规模取自 `grid_x/grid_y`（轴对齐外接矩形）。
      这一点改不了 —— 它是插件机制，不是我们的实现选择。

    兜底：尺寸这一关放过后，`over_cells` 与 `over_time` 仍然会拦住真正
    算不动的区域（例如斜向细条：真实占地面积小，但外接矩形铺满网格会超预算）。
    """
    # 网格尺寸（决定耗时）
    gx = side_x if grid_x is None else grid_x
    gy = side_y if grid_y is None else grid_y
    a = math.radians(_effective_angle_deg(direction))
    ca, sa = abs(math.cos(a)), abs(math.sin(a))
    w_rot = gx * ca + gy * sa
    h_rot = gx * sa + gy * ca
    cols = int(w_rot / TILE_RES) + 1
    rows = int(h_rot / TILE_RES) + 1
    plan = cols * rows

    nz = vertical_layers_for(height_cap)
    cells = int(plan) * nz
    secs = T_FIXED_S + cells * K_PER_CELL_S_CONSERVATIVE
    peak_gib = 2.3 + cells * 0.16 / 1e6

    over_cells = cells > MAX_3D_CELLS
    over_time = secs > TIME_BUDGET_S

    def _ok(side: float) -> bool:
        aa = math.radians(_effective_angle_deg(direction))
        w = side * abs(math.cos(aa)) + side * abs(math.sin(aa))
        c = int(w / TILE_RES) + 1
        cc = c * c * vertical_layers_for(height_cap)
        return (cc <= MAX_3D_CELLS) and (
            T_FIXED_S + cc * K_PER_CELL_S_CONSERVATIVE <= TIME_BUDGET_S)

    lo, hi = MIN_SIDE_M, 4000.0
    if _ok(hi):
        max_side = hi
    else:
        for _ in range(30):
            mid = (lo + hi) / 2
            if _ok(mid):
                lo = mid
            else:
                hi = mid
        max_side = lo

    # 判定用的"实际尺寸"：按最小外接矩形 / 真实占地面积
    real_area = float(area_m2) if area_m2 else side_x * side_y
    eff_side = math.sqrt(max(real_area, 1.0))     # 等效正方形边长

    reason = ""
    ok = True
    if n_buildings <= 0:
        ok, reason = False, "这块区域里没有建筑，无法建模"
    elif side_x < MIN_SIDE_M or side_y < MIN_SIDE_M:
        ok, reason = False, f"区域太小（至少 {MIN_SIDE_M:.0f} m）"
    elif side_x > MAX_SIDE_M * 1.01 or side_y > MAX_SIDE_M * 1.01:
        # ⚠️ 判据是**多边形的最小外接矩形**边长，不是轴对齐 bbox，
        #    也不是"等效正方形"。斜向的窄长地块不会被误判成"太大"。
        #    容差 1%：前端按屏幕点选/拖框，经纬度往返有几米误差，
        #    卡在 1000 m 边缘时不该因为 1005 m 就拒绝。
        ok, reason = False, (f"区域太大（边长上限 {MAX_SIDE_M:.0f} m，"
                             f"实测 {side_x:.0f}×{side_y:.0f} m）")
    elif over_cells:
        ok, reason = False, (f"3D 单元 {cells:,} 超过 UMEP 上限 "
                             f"{MAX_3D_CELLS:,}")
    elif over_time:
        ok, reason = False, (f"预计 {secs:.0f} 秒，超过 {TIME_BUDGET_S:.0f} 秒预算；"
                             f"当前风向下建议缩到约 {max_side:.0f} m")

    return TileEstimate(
        ok=ok, reason=reason,
        side_x_m=round(side_x, 1), side_y_m=round(side_y, 1),
        area_ha=round(real_area / 1e4, 2),
        n_buildings=int(n_buildings),
        max_building_height_m=round(float(max_height_m), 1),
        height_cap_m=round(float(height_cap), 1),
        vertical_layers=nz, cols=cols, rows=rows, cells=cells,
        seconds=int(round(secs)),
        peak_gib=round(float(peak_gib), 2),
        over_cell_limit=over_cells, over_time_budget=over_time,
        max_side_suggest_m=round(max_side, 0),
        grid_side_x_m=round(gx, 1), grid_side_y_m=round(gy, 1),
        is_polygon=bool(area_m2 is not None and grid_x is not None),
        grid_over_area=round((gx * gy) / max(real_area, 1.0), 2),
    )


def preflight(ring_wgs84: list[list[float]], direction: float,
              height_cap: float | None = None) -> TileEstimate:
    """只做体检：换算坐标 → 裁剪建筑 → 预估。不建域、不写盘、秒回。

    `ring_wgs84` 既可以是矩形（≥2 点），也可以是任意多边形（≥3 点）。
    多边形时：
      · 用**真多边形**裁剪建筑，且只收"至少 MIN_INSIDE_RATIO 面积落在其中"的建筑；
      · **尺寸与面积按多边形真实值**（最小外接矩形边长 + 真实占地面积）判定，
        不再拿外接矩形近似；
      · **网格/耗时仍按轴对齐外接矩形**算 —— URock 铺的是规则矩形网格，
        多边形凹进去的空洞照样要算格子。这一条是插件机制，改不了。
    """
    poly = polygon_in_work_crs(ring_wgs84) if len(ring_wgs84) >= 3 else None
    xmin, ymin, xmax, ymax = bbox_in_work_crs(ring_wgs84)
    kw = {"clip_geom": poly, "min_inside": MIN_INSIDE_RATIO if poly else 0.0}
    info = clip_buildings(xmin, ymin, xmax, ymax, height_cap=1e9, **kw)
    hmax = info["hmax_cap"]
    cap = float(hmax if height_cap is None else min(height_cap, hmax))
    info2 = clip_buildings(xmin, ymin, xmax, ymax, height_cap=cap, **kw)

    if poly is not None:
        sx, sy = polygon_obb_sides(poly)        # 实际尺寸（最小外接矩形）
        area = poly.GetArea()                   # 实际占地面积
        return estimate(sx, sy, cap, direction, info2["n"], hmax,
                        area_m2=area,
                        grid_x=xmax - xmin, grid_y=ymax - ymin)
    return estimate(xmax - xmin, ymax - ymin, cap, direction,
                    info2["n"], hmax)


# ---------------------------------------------------------------- 域的建立

def tile_key(xmin: float, ymin: float, xmax: float, ymax: float,
             height_cap: float, ring: list[list[float]] | None = None) -> str:
    """域的唯一键：**含选区的真实形状**，不能只用外接矩形。

    只用 bbox 会出问题：同一个 bbox 下画 L 形和画整块矩形是两个不同的域
    （建筑集合不同），但 key 会撞在一起 ⇒ 第二次用别人算好的结果。
    """
    payload = {"bbox": [round(xmin, 1), round(ymin, 1),
                        round(xmax, 1), round(ymax, 1)],
               "res": TILE_RES, "dz": TILE_DZ,
               "cap": round(height_cap, 1)}
    if ring and len(ring) >= 3:
        payload["poly"] = [[round(float(p[0]), 6), round(float(p[1]), 6)]
                           for p in ring]
    raw = json.dumps(payload, sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


@dataclass
class TileDomain:
    key: str
    dir: Path
    buildings: Path
    info: gdal_ops.DomainInfo

    @property
    def config_dir(self) -> Path:
        return self.dir / "config"

    @property
    def runs_dir(self) -> Path:
        return self.dir / "runs"

    @property
    def cache_dir(self) -> Path:
        return self.dir / "cache"


def build_tile_domain(ring_wgs84: list[list[float]], height_cap: float,
                      pad_m: float = 0.0) -> TileDomain:
    """建（或复用）一个局部计算域。

    目录结构 ``app/work/tiles/<key>/{config,runs,cache,history.json}``：
    与主库完全隔离，主库的 12 档缓存/历史不受影响。
    """
    xmin, ymin, xmax, ymax = bbox_in_work_crs(ring_wgs84)
    if pad_m:
        xmin -= pad_m
        ymin -= pad_m
        xmax += pad_m
        ymax += pad_m
    # 多边形（≥3 点）时用真多边形裁剪；矩形（2 点）沿用 bbox
    poly = polygon_in_work_crs(ring_wgs84) if len(ring_wgs84) >= 3 else None
    key = tile_key(xmin, ymin, xmax, ymax, height_cap, ring=ring_wgs84)
    tdir = TILE_ROOT / key
    cfg = tdir / "config"
    cfg.mkdir(parents=True, exist_ok=True)

    info_path = cfg / "domain.json"
    bpath = cfg / "domain_buildings.fgb"
    if info_path.exists() and bpath.exists():
        d = json.loads(info_path.read_text(encoding="utf-8"))
        info = gdal_ops.DomainInfo(**{
            k: d[k] for k in gdal_ops.DomainInfo.__dataclass_fields__ if k in d})
        return TileDomain(key=key, dir=tdir, buildings=bpath, info=info)

    info = clip_buildings(xmin, ymin, xmax, ymax, height_cap=height_cap,
                          clip_geom=poly,
                          min_inside=MIN_INSIDE_RATIO if poly else 0.0)
    if info["n"] <= 0:
        raise RuntimeError("这块区域里没有建筑，无法建模")
    _write_buildings_fgb(info["geoms"], bpath)

    side_x, side_y = xmax - xmin, ymax - ymin
    a = math.radians(30.0)
    cols = int((side_x * abs(math.cos(a)) + side_y * abs(math.sin(a)))
               / TILE_RES) + 1
    rows = int((side_x * abs(math.sin(a)) + side_y * abs(math.cos(a)))
               / TILE_RES) + 1
    nz = vertical_layers_for(height_cap)
    dinfo = gdal_ops.DomainInfo(
        crs=config.WORK_CRS,
        xmin=xmin, ymin=ymin, xmax=xmax, ymax=ymax,
        area_km2=round(side_x * side_y / 1e6, 6),
        hull_area_km2=round(side_x * side_y / 1e6, 6),
        n_buildings_total=info["n"],
        n_buildings_domain=info["n"],
        max_height_original=round(info["hmax_orig"], 1),
        max_height_capped=round(info["hmax_cap"], 1),
        height_cap=float(height_cap),
        n_capped=info["n_capped"],
        domain_mode="tile",
        horizontal_res=TILE_RES,
        vertical_res=TILE_DZ,
        vertical_layers=nz,
        plan_cells=float(cols * rows),
        total_3d_cells=float(int(cols * rows) * nz),
        feasible=True,
    )
    info_path.write_text(dinfo.to_json(), encoding="utf-8")
    (cfg / "tile_meta.json").write_text(json.dumps({
        "ring_wgs84": ring_wgs84, "height_cap": height_cap,
        "res": TILE_RES, "dz": TILE_DZ,
        # 选区形状信息：多边形选区与矩形选区在界面上要分别显示
        "is_polygon": bool(poly),
        "n_vertices": len(ring_wgs84),
        # 多边形时把"真实覆盖面积"也存下来（外接矩形面积会明显偏大）
        "poly_area_m2": (round(poly.GetArea(), 1) if poly else None),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return TileDomain(key=key, dir=tdir, buildings=bpath, info=dinfo)


def list_tiles() -> list[dict]:
    """列出已有的精算域（供"精算记录"列表）。"""
    out = []
    if not TILE_ROOT.exists():
        return out
    for d in sorted(TILE_ROOT.iterdir()):
        if not d.is_dir() or d.name.startswith("_"):
            continue
        info_p = d / "config" / "domain.json"
        meta_p = d / "config" / "tile_meta.json"
        if not info_p.exists():
            continue
        try:
            info = json.loads(info_p.read_text(encoding="utf-8"))
            meta = (json.loads(meta_p.read_text(encoding="utf-8"))
                    if meta_p.exists() else {})
        except Exception:                                     # noqa: BLE001
            continue
        hist_p = d / "history.json"
        n_runs = 0
        if hist_p.exists():
            try:
                n_runs = len(json.loads(hist_p.read_text(encoding="utf-8")))
            except Exception:                                 # noqa: BLE001
                n_runs = 0
        out.append({
            "key": d.name,
            "dir": str(d),
            "n_buildings": info.get("n_buildings_domain"),
            "height_cap_m": info.get("height_cap"),
            "max_height_m": info.get("max_height_original"),
            "xmin": info.get("xmin"), "ymin": info.get("ymin"),
            "xmax": info.get("xmax"), "ymax": info.get("ymax"),
            "ring_wgs84": meta.get("ring_wgs84"),
            "n_results": n_runs,
        })
    return out


def list_public() -> list[dict]:
    """给前端的精算记录列表（附 WGS84 范围，便于在地图上标出来）。"""
    out = []
    for t in list_tiles():
        d = dict(t)
        try:
            srs = _work_srs()
            dst = osr.SpatialReference()
            dst.ImportFromEPSG(4326)
            dst.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            ct = osr.CoordinateTransformation(srs, dst)
            corners = []
            for (px, py) in ((t["xmin"], t["ymin"]), (t["xmax"], t["ymin"]),
                             (t["xmax"], t["ymax"]), (t["xmin"], t["ymax"])):
                lon, lat, _ = ct.TransformPoint(px, py)
                corners.append([round(lon, 6), round(lat, 6)])
            d["ring_wgs84"] = corners
        except Exception:                                     # noqa: BLE001
            pass
        out.append(d)
    # 最近建的排前面
    out.sort(key=lambda x: -(x.get("n_results") or 0))
    return out


def get_public(key: str) -> dict | None:
    for t in list_public():
        if t["key"] == key:
            return t
    return None


def purge_tile(key: str) -> bool:
    """删掉一个精算域（含产物）。仅允许删 tiles/ 下的目录。"""
    d = (TILE_ROOT / key).resolve()
    root = TILE_ROOT.resolve()
    if root not in d.parents:
        return False
    if not d.exists():
        return False
    shutil.rmtree(d, ignore_errors=True)
    return not d.exists()
