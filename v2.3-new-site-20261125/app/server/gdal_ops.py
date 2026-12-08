"""栅格/矢量处理工具（依赖 QGIS 自带的 GDAL，无第三方依赖）。

职责
----
1. 准备计算域：从建筑矢量做凸包、裁边、**高度封顶**，输出 URock 能直接用的
   建筑图层（GeoPackage / FlatGeobuf）。
2. 把 URock 输出的 GeoTIFF 渲染成带地理范围的 PNG（供前端叠加）。
3. 读取栅格统计与单点取值（供点选查询）。

设计取舍
--------
* 只用 GDAL/OGR（+ numpy/PIL，QGIS 附带），**不引入 geopandas/shapely/rasterio**。
  原因：现场部署最常见的失败是依赖冲突，而 URock 本身只在 QGIS 环境里跑，
  索性把整条链路都锚定在 QGIS 自带的 GDAL 上。
* 凸包用 OGR 的 `ConvexHull()`，不需要 shapely。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, asdict
from pathlib import Path

from osgeo import gdal, ogr, osr
try:
    from .gdal_np import read_band          # 无 _gdal_array 兼容（S2）
except ImportError:
    from gdal_np import read_band

try:                                    # 作为包导入（app.server / server）
    from . import config
except ImportError:                     # 作为顶层模块导入（server 目录在 sys.path 上）
    import config                       # type: ignore

gdal.UseExceptions()
ogr.UseExceptions()


# ===========================================================================
# 1. 计算域准备
# ===========================================================================

@dataclass
class DomainInfo:
    """计算域的元信息，落盘为 domain.json 供后续复用与前端使用。"""

    crs: str
    xmin: float
    ymin: float
    xmax: float
    ymax: float
    area_km2: float
    hull_area_km2: float
    n_buildings_total: int
    n_buildings_domain: int
    max_height_original: float
    max_height_capped: float
    height_cap: float
    n_capped: int
    domain_mode: str
    horizontal_res: float
    vertical_res: float
    vertical_layers: int
    plan_cells: float
    total_3d_cells: float
    feasible: bool

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, ensure_ascii=False)

    @property
    def bounds_wgs84(self) -> list[list[float]]:
        """返回 [[south, west], [north, east]]，供 Leaflet 使用。"""
        src = osr.SpatialReference()
        src.ImportFromEPSG(int(self.crs.split(":")[1]))
        dst = osr.SpatialReference()
        dst.ImportFromEPSG(4326)
        dst.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        ct = osr.CoordinateTransformation(src, dst)
        x0, y0, _ = ct.TransformPoint(self.xmin, self.ymin)
        x1, y1, _ = ct.TransformPoint(self.xmax, self.ymax)
        return [[y0, x0], [y1, x1]]


def _reset_datasource(path: Path) -> None:
    """安全地清掉已存在的矢量数据源。

    OGR 的 ``DeleteDataSource`` 在某些情况下（文件被占用、驱动不支持删除）
    会**静默失败或抛异常**。如果不检查就继续 ``CreateDataSource``，
    会得到 ``"file system object ... already exists"`` —— 一个与真实原因
    无关的误导性报错。这里显式删除并验证。
    """
    if not path.exists():
        return
    try:
        drv = ogr.GetDriverByName("FlatGeobuf")
        if drv is not None:
            drv.DeleteDataSource(str(path))
    except Exception as exc:                                  # noqa: BLE001
        print(f"[domain] 删除旧文件失败（{exc}），改用文件系统删除", flush=True)
    if path.exists():
        try:
            path.unlink()
        except OSError as exc:
            raise RuntimeError(
                f"无法删除已存在的 {path}（{exc}）。"
                f"该文件可能被其他进程占用（例如正在运行的服务或 QGIS）。"
                f"请先停止占用它的程序后重试。") from exc


def _open_vector(path: Path):
    ds = ogr.Open(str(path))
    if ds is None:
        raise RuntimeError(f"无法打开矢量图层：{path}")
    layer = ds.GetLayer(0)
    if layer is None:
        raise RuntimeError(f"图层为空：{path}")
    return ds, layer


def compute_hull(buildings: Path, crs_epsg: int = 4526) -> ogr.Geometry:
    """计算所有建筑足迹的凸包（投影坐标系下）。

    实现方式：把所有几何的**顶点**收进一个 MultiPoint，再求凸包。
    这样做比先 Union 再 ConvexHull 快几个数量级，而且绕开了一个坑：
    不同来源的 Shapefile 会返回 Polygon 或 MultiPolygon 混合类型，
    用 ``AddGeometry[Directly]`` 塞进统一类型的容器会抛
    "Unsupported geometry type"。只取点就没有类型问题。
    """
    ds, layer = _open_vector(buildings)

    mp = ogr.Geometry(ogr.wkbMultiPoint)
    n_pts = 0
    for feat in layer:
        g = feat.GetGeometryRef()
        if g is None or g.IsEmpty():
            continue
        # 统一升格成 MultiPolygon，便于用统一接口取顶点
        if ogr.GT_Flatten(g.GetGeometryType()) == ogr.wkbPolygon:
            gg = g.Clone()
        elif ogr.GT_Flatten(g.GetGeometryType()) == ogr.wkbMultiPolygon:
            gg = g.Clone()
        else:
            continue
        try:
            n_geom = gg.GetGeometryCount()
        except Exception:                                     # noqa: BLE001
            continue
        if n_geom == 0:                       # 单环 Polygon
            rings = [gg]
        else:
            rings = [gg.GetGeometryRef(i) for i in range(n_geom)]
        for poly in rings:
            if poly is None:
                continue
            try:
                nr = poly.GetGeometryCount()
            except Exception:                                 # noqa: BLE001
                continue
            outer = poly.GetGeometryRef(0) if nr > 0 else poly
            if outer is None:
                continue
            for x, y, *_ in outer.GetPoints():
                pt = ogr.Geometry(ogr.wkbPoint)
                pt.AddPoint_2D(float(x), float(y))
                mp.AddGeometryDirectly(pt)
                n_pts += 1
    ds = None

    if n_pts == 0:
        raise RuntimeError("建筑图层里没有任何有效顶点")

    hull = mp.ConvexHull()
    if hull is None or hull.IsEmpty():
        raise RuntimeError("凸包计算失败")
    return hull


def prepare_domain(buildings: Path, out_dir: Path, *,
                   height_field: str = "height",
                   height_cap: float = 100.0,
                   hull_pad_m: float = 150.0,
                   horizontal_res: float = 15.0,
                   vertical_res: float = 2.0,
                   crs_epsg: int = 4526,
                   verbose: bool = True) -> DomainInfo:
    """准备计算域：凸包 + 外扩 + 裁建筑 + 高度封顶，输出可直接喂给 URock 的图层。

    为什么必须封顶高度
    ------------------
    URock 的垂直计算域 = 最高建筑高度 + 20 m（VERTICAL_EXTEND）。荔湾有
    270 m 超高层（9 栋），不封顶就需要 (270+20)/2+1 = 146 个垂直层，
    15 m 网格下 3D 单元数直接超限 2.8 倍。

    封顶到 100 m 后垂直层数降到 61，单元数 2300 万，落在 3000 万上限内。
    代价：超过 100 m 的建筑其周边高层风环境被低估，但**人行高度（1.5 m）**
    的尾流与下洗影响远小于高层区域，这是本项目的工程折中，必须写进报告。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    domain_fgb = out_dir / "domain_buildings.fgb"
    hull_fgb = out_dir / "domain_hull.fgb"
    domain_json = out_dir / "domain.json"

    if verbose:
        print("[domain] 计算建筑凸包 ...", flush=True)
    hull = compute_hull(buildings, crs_epsg)
    hull_area = hull.GetArea() / 1e6

    if hull_pad_m:
        hull_padded = hull.Buffer(float(hull_pad_m))
    else:
        hull_padded = hull.Clone()

    # --- 写出凸包（供前端画范围、供裁剪复用）---
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(crs_epsg)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    drv = ogr.GetDriverByName("FlatGeobuf")
    if drv is None:
        raise RuntimeError("GDAL 缺少 FlatGeobuf 驱动，无法写出计算域图层")
    _reset_datasource(hull_fgb)

    hds = drv.CreateDataSource(str(hull_fgb))
    hlyr = hds.CreateLayer("hull", srs, ogr.wkbPolygon)
    hlyr.CreateField(ogr.FieldDefn("area_km2", ogr.OFTReal))
    hfeat = ogr.Feature(hlyr.GetLayerDefn())
    hfeat.SetGeometry(hull_padded)
    hfeat.SetField("area_km2", hull_area)
    hlyr.CreateFeature(hfeat)
    hds = None

    # --- 裁剪建筑并封顶高度 ---
    if verbose:
        print("[domain] 裁剪建筑并封顶高度 ...", flush=True)
    src_ds, src_layer = _open_vector(buildings)
    if src_layer.GetSpatialRef() is None:
        src_ds = None
        raise RuntimeError("建筑图层缺少坐标系定义（.prj）")

    if domain_fgb.exists():
        _reset_datasource(domain_fgb)
    dds = drv.CreateDataSource(str(domain_fgb))
    # 用 wkbUnknown：Shapefile 读出来的几何可能是 Polygon 或 MultiPolygon
    # 混合，写进固定为 Polygon 的图层会抛 "Mismatched geometry type"。
    dlyr = dds.CreateLayer("buildings", srs, ogr.wkbUnknown)
    dlyr.CreateField(ogr.FieldDefn("height", ogr.OFTReal))       # 封顶后的高度
    dlyr.CreateField(ogr.FieldDefn("height_orig", ogr.OFTReal))  # 原始高度

    hull_geom = hull_padded
    n_total = n_domain = n_capped = n_invalid = 0
    hmax_orig = 0.0
    hmax_capped = 0.0

    for feat in src_layer:
        n_total += 1
        g = feat.GetGeometryRef()
        if g is None or g.IsEmpty():
            continue
        if not g.Intersects(hull_geom):
            continue
        if not g.IsValid():
            # 无效几何会让 URock 的 H2GIS 运算出错，这里静默跳过并计数
            n_invalid += 1
            continue

        h = feat.GetField(height_field)
        if h is None:
            h = 0.0
        h = float(h)
        hmax_orig = max(hmax_orig, h)

        h_capped = min(h, height_cap) if height_cap and height_cap > 0 else h
        if h_capped < h:
            n_capped += 1
        hmax_capped = max(hmax_capped, h_capped)

        ofeat = ogr.Feature(dlyr.GetLayerDefn())
        ofeat.SetGeometry(g)
        ofeat.SetField("height", h_capped)
        ofeat.SetField("height_orig", h)
        dlyr.CreateFeature(ofeat)
        n_domain += 1

    src_ds = None
    dds = None
    if n_invalid:
        print(f"[domain] ⚠️ 跳过 {n_invalid} 个无效几何（URock 的 H2GIS 无法处理）",
              flush=True)

    # --- 规模核算（与 urock_call.estimate_grid 同一套公式）---
    #
    # ⚠️ 关键：URock 的平面网格数由**计算域的外包矩形**决定，而不是域面积。
    #    荔湾建筑凸包是个斜向拉长的形状（约 13.3 km × 10.0 km 的 bbox，
    #    但凸包本身只有 83 km²），所以按“面积开方当作正方形”会**严重低估**。
    #    早期版本的 domain_sizing.py 就踩了这个坑（估 23M，实际 36M）。
    env = hull_padded.GetEnvelope()          # (minX, maxX, minY, maxY)
    width_m = env[1] - env[0]
    height_m = env[3] - env[2]
    n_cols = width_m / horizontal_res
    n_rows = height_m / horizontal_res
    plan_cells = n_cols * n_rows
    # ★ 垂直层数按 URock 的**真实**规则估算（见 config.estimate_urock_shape 的
    #   说明与证据）：nz = trunc((max(封顶, 尾流区顶高) + 20) / dz) + 1。
    #   旧代码用 (封顶+20)/dz+1，漏掉了 Röckle 尾流区的高度，实测低估约 35%
    #   （45 层 vs 实际 69 层），进而低估内存、在求解器阶段 OOM。
    # 【2026-10-28】height_cap <= 0 表示"不封顶"（真实高度原样写入）。
    #   但**域快照里的层数/单元数**仍按"默认请求封顶"（config.HEIGHT_CAP，现 150 m）算，
    #   否则会把默认 15 m 的规模报成 270 m 的（124 层 vs 实际 72 层），前端"计算域"面板与
    #   可行性判断都会失真。真实运行时按请求的 `--cap` 重算。
    cap_for_shape = height_cap if height_cap and height_cap > 0 else config.HEIGHT_CAP
    est = config.estimate_urock_shape(plan_cells,
                                      height_cap=cap_for_shape,
                                      dz=vertical_res)
    vertical_layers = est["vertical_layers"]
    total_cells = est["total_3d_cells"]

    info = DomainInfo(
        crs=f"EPSG:{crs_epsg}",
        xmin=env[0], ymin=env[2], xmax=env[1], ymax=env[3],
        area_km2=(width_m * height_m) / 1e6,
        hull_area_km2=hull_area,
        n_buildings_total=n_total,
        n_buildings_domain=n_domain,
        max_height_original=hmax_orig,
        max_height_capped=hmax_capped,
        # 0 = 不封顶（域里保留真实高度）；前端据此把"封顶"当作每次请求的参数
        height_cap=height_cap if height_cap and height_cap > 0 else 0.0,
        n_capped=n_capped,
        domain_mode="hull",
        horizontal_res=horizontal_res,
        vertical_res=vertical_res,
        vertical_layers=vertical_layers,
        plan_cells=plan_cells,
        total_3d_cells=total_cells,
        # 口径与 urock_runner 的内存预检一致：峰值 + 1 GiB 余量。
        # 注意这是**准备时刻**的快照；/api/domain 会用当前可用内存实时重算。
        feasible=(config.available_ram_gb() >= est["peak_gib"] + 1.0),
    )
    domain_json.write_text(info.to_json(), encoding="utf-8")

    if verbose:
        print(f"[domain] 建筑 {n_total:,} → 域内 {n_domain:,}，"
              f"封顶 {n_capped:,} 栋（>{height_cap:.0f} m）", flush=True)
        print(f"[domain] 最高 {hmax_orig:.0f} m → 封顶后 {hmax_capped:.0f} m", flush=True)
        print(f"[domain] 计算域外包矩形 {width_m / 1000:.2f} km × "
              f"{height_m / 1000:.2f} km = {info.area_km2:.2f} km²"
              f"（凸包本体 {hull_area:.2f} km²）", flush=True)
        print(f"[domain] 平面网格 {n_cols:.0f} × {n_rows:.0f} = {plan_cells:,.0f}"
              f"，垂直 {vertical_layers} 层（有效 dz={est['dz_effective']} m）", flush=True)
        print(f"[domain] 3D 单元 {total_cells:,.0f}"
              f"；预计峰值内存 {est['peak_gib']:.1f} GiB"
              f"（单数组 {est['per_array_mib']:.0f} MiB × {config.SOLVER_ARRAYS}）"
              f"；当前可用 {config.available_ram_gb():.1f} GiB → "
              f"{'✅ 可行' if info.feasible else '❌ 内存可能不足'}", flush=True)
        print(f"[domain] 参考：UMEP 官方建议上限 30,000,000 单元"
              f"（实测 3,988 万仍可跑通，故不作硬性拒绝）", flush=True)
        print(f"[domain] 输出：{domain_fgb}", flush=True)
    return info


# ===========================================================================
# 2. 栅格 → PNG 渲染
# ===========================================================================

def load_raster(path: Path):
    ds = gdal.Open(str(path))
    if ds is None:
        raise RuntimeError(f"无法打开栅格：{path}")
    band = ds.GetRasterBand(1)
    arr = read_band(band)
    gt = ds.GetGeoTransform()
    nodata = band.GetNoDataValue()
    stats = band.GetStatistics(True, True) if band.GetStatistics(True, True) else None
    return ds, arr, gt, nodata, stats


def raster_bounds_wgs84(ds) -> list[list[float]]:
    gt = ds.GetGeoTransform()
    nx, ny = ds.RasterXSize, ds.RasterYSize
    xs = [gt[0], gt[0] + nx * gt[1]]
    ys = [gt[3], gt[3] + ny * gt[5]]
    src_wkt = ds.GetProjection()
    src = osr.SpatialReference()
    src.ImportFromWkt(src_wkt)
    dst = osr.SpatialReference()
    dst.ImportFromEPSG(4326)
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    dst.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    ct = osr.CoordinateTransformation(src, dst)
    x0, y0, _ = ct.TransformPoint(min(xs), min(ys))
    x1, y1, _ = ct.TransformPoint(max(xs), max(ys))
    return [[y0, x0], [y1, x1]]


def level_mask(gust, valid, levels: list[tuple], lv: int):
    """返回第 ``lv`` 级的布尔掩膜（``gust`` 已是阵风风速，``valid`` 是有效掩膜）。

    分档口径**唯一定义在这里**：``render_risk_png``（PNG 着色）与
    ``export_cell_grid``（逐格数据 + 分级面积占比）都调它，
    避免两处各写一遍后阈值/边界处理漂移（那就等于图面与占比自相矛盾）。
    """
    import numpy as np

    lo = dict((e[0], e[2]) for e in levels)[lv]
    if lv == 1:                       # 最低级：低于第二级下限
        return valid & (gust < levels[1][2])
    if lv == len(levels):             # 最高级：不低于本级下限
        return valid & (gust >= lo)
    return valid & (gust >= lo) & (gust < levels[lv][2])


def level_area_ratio(gust, valid, levels: list[tuple]) -> dict:
    """各级面积占比（按有效格数归一），键为等级名。

    ``total`` 为 0 时全部返回 0.0（不要让调用方去处理除零）。
    """
    total = int(valid.sum())
    out = {}
    for (lv, name, _lo, _c) in levels:
        n = 0 if total == 0 else int(level_mask(gust, valid, levels, lv).sum())
        out[name] = round(n / total, 4) if total else 0.0
    return out


def render_risk_png(tif_path: Path, png_path: Path,
                    levels: list[tuple], gust_factor: float = 1.5,
                    max_png_px: int = 2600) -> dict:
    """把 URock 的水平风速栅格渲染为分级着色 PNG。

    分级作用在**阵风**上：``v_gust = HWS × gust_factor``。
    输出 RGBA PNG，nodata 与建筑内部为全透明。
    """
    import numpy as np
    from PIL import Image

    ds, arr, gt, nodata, _ = load_raster(tif_path)
    a = arr.astype("float32")

    valid = np.isfinite(a)
    if nodata is not None:
        # ⚠️ 必须先剔除 nodata 再乘阵风因子。
        # URock 的 nodata 是 3.4e38（float32 极大值），乘 1.5 会溢出并触发
        # "overflow encountered in multiply" 警告（结果虽被后续掩蔽，但噪声大）。
        valid &= (a != nodata)
        a = np.where(valid, a, np.float32(0.0))
    valid &= (a > 0)          # URock 建筑体内为 0，不应参与渲染

    gust = a * np.float32(gust_factor)

    rgba = np.zeros((*a.shape, 4), dtype="uint8")
    for (lv, _name, _lo, color) in levels:
        hexc = color.lstrip("#")
        r, g, b = (int(hexc[i:i + 2], 16) for i in (0, 2, 4))
        m = level_mask(gust, valid, levels, lv)
        rgba[m] = (r, g, b, 210)

    img = Image.fromarray(rgba, "RGBA")

    # 降采样（保持长宽比），避免前端加载过大的图
    w, h = img.size
    if max(w, h) > max_png_px:
        scale = max_png_px / max(w, h)
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                         Image.NEAREST)

    png_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(png_path, "PNG", optimize=True)

    vals = gust[valid]
    summary = {
        "n_valid_px": int(valid.sum()),
        "hws_min": float(vals.min()) if vals.size else None,
        "hws_max": float(a[valid].max()) if vals.size else None,
        "hws_mean": float(a[valid].mean()) if vals.size else None,
        "gust_max": float(vals.max()) if vals.size else None,
        "gust_mean": float(vals.mean()) if vals.size else None,
        "png_size": list(img.size),
        "raster_size": [ds.RasterXSize, ds.RasterYSize],
    }
    # 各等级像元占比（用原始分辨率算，更准确；口径与上面着色完全一致）
    summary["level_ratio"] = level_area_ratio(gust, valid, levels)
    ds = None
    return summary


def sample_raster(tif_path: Path, x: float, y: float) -> float | None:
    """在栅格上按投影坐标取单点值。"""
    ds = gdal.Open(str(tif_path))
    if ds is None:
        return None
    gt = ds.GetGeoTransform()
    col = int((x - gt[0]) / gt[1])
    row = int((y - gt[3]) / gt[5])
    if not (0 <= col < ds.RasterXSize and 0 <= row < ds.RasterYSize):
        ds = None
        return None
    band = ds.GetRasterBand(1)
    v = read_band(band, col, row, 1, 1)
    nodata = band.GetNoDataValue()
    ds = None
    if v is None:
        return None
    val = float(v[0][0])
    if nodata is not None and math.isclose(val, nodata):
        return None
    return val


def build_overview_geojson(fgb_path: Path, tolerance_m: float = 25.0,
                           max_features: int = 3000) -> dict:
    """把 URock 的矢量风场点转成精简 GeoJSON（供前端点选/悬浮查询）。

    只在点数量可控时使用；否则依赖栅格点选。
    """
    ds, layer = _open_vector(fgb_path)
    feats = []
    n = layer.GetFeatureCount()
    step = max(1, n // max_features)
    for i, feat in enumerate(layer):
        if i % step:
            continue
        g = feat.GetGeometryRef()
        if g is None:
            continue
        feats.append({
            "type": "Feature",
            "geometry": {"type": "Point",
                         "coordinates": [round(g.GetX(), 2), round(g.GetY(), 2)]},
            "properties": {
                "hws": round(float(feat.GetField("HWS") or 0), 3),
                "hwd": round(float(feat.GetField("HWD") or 0), 1),
                "vws": round(float(feat.GetField("VWS") or 0), 3),
            },
        })
    ds = None
    return {"type": "FeatureCollection", "crs": "work-crs", "features": feats}


# ===========================================================================
# 3. 建筑掩膜与格子数据导出（供 3D 可视化）
#
# 为什么需要建筑掩膜
# ------------------
# 实测（见 app/tools/check_mask.py）：15 m 网格与建筑足迹本来就不可能对齐，
# 有效像元中有 **10.9%（54,413 个）压在建筑占地上**。直接渲染成方块就会出现
# "风场格子插在建筑里"的穿模效果。
#
# 解决办法：把建筑足迹在栅格分辨率上栅格化，凡是与建筑相交的格子
# **不给数值**（前端悬停也不显示），建筑 3D 模型自然占据那些位置。
# 这才是"不穿模"的正确做法 —— 不是调渲染顺序，而是承认建筑占地上
# 本来就不存在"行人高度风速"这个物理量。
# ===========================================================================

# 格子数据的格式版本。结构或字段有变化时必须 +1，让旧缓存自动失效。
#   1 → 初版（Float32 网格 + 统计）
#   2 → 加入逐行/逐列 GCJ-02 偏移表（供高德底图对齐）
#   3 → 分离 n_cells_building_masked（被压掉的穿模格子数）
GRID_FORMAT_VERSION = 15     # 15：外扩默认 3→5 格（2026-11-05）


def _dilate_once(m):
    import numpy as np
    p = np.pad(m, 1, mode="constant", constant_values=False)
    return (p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1]
            | p[1:-1, :-2] | p[1:-1, 2:]
            | p[:-2, :-2] | p[:-2, 2:] | p[2:, :-2] | p[2:, 2:])


def _grow(mask, n: int):
    m = mask
    for _ in range(max(0, int(n))):
        m = _dilate_once(m)
    return m


def dilate_mask(mask, cells: float):
    """把布尔掩膜向外膨胀 N 个格子（8 邻域）。"""
    return _grow(mask, max(0, int(round(float(cells)))))


def _shrink(mask, n: int):
    """腐蚀 = 对补集膨胀再取反（8 邻域，边界按外部处理）。"""
    return ~_grow(~mask, int(n))

def envelope_mask(mask, close_m: float, buffer_cells: float, cell_m: float):
    """建筑整体外轮廓掩膜：闭运算（按米）填内部空隙 + 外扩 N 格。

    为什么不用矢量并集（2026-11-05 实测）：建筑是 1.8 万个互不相连的多边形，
    UnionCascaded 后仍有 1.7 万个部件，Buffer 要 2 分钟以上，不可用。

    闭运算 = 先膨胀 R 格再腐蚀 R 格：
      · 宽度 < 2R 的内部空隙被填平（街道/院子/操场/水面）；
      · 外轮廓回到建筑真实边界，不会像凸包那样在角上多出大片空白。
    R 由 `close_m / cell_m` 换算，保证不同网格下填掉的**实际宽度**一致。
    """
    import numpy as np
    r = int(round(max(0.0, float(close_m)) / max(1e-6, float(cell_m))))
    keep = mask if r <= 0 else _shrink(_grow(mask, r), r)
    keep = keep | mask
    b = max(0, int(round(float(buffer_cells))))
    if b > 0:
        keep = _grow(keep, b)
    print(f"[grid] 建筑外轮廓：闭运算 {r} 格（≈{close_m:g} m）+ 外扩 {b} 格", flush=True)
    return keep


def build_building_mask(raster_path: Path, buildings_path: Path):
    """在与 URock 结果栅格**完全对齐**的网格上栅格化建筑足迹。

    返回 bool 数组，True 表示该格子与建筑相交。
    用 ALL_TOUCHED=TRUE：只要压到一点就算，与"视觉上是否被建筑遮挡"一致。
    """
    import numpy as np

    ds = gdal.Open(str(raster_path))
    if ds is None:
        raise RuntimeError(f"无法打开栅格：{raster_path}")
    nx, ny = ds.RasterXSize, ds.RasterYSize
    gt = ds.GetGeoTransform()
    wkt = ds.GetProjection()
    ds = None

    src = ogr.Open(str(buildings_path))
    if src is None:
        raise RuntimeError(f"无法打开建筑图层：{buildings_path}")
    lyr = src.GetLayer(0)

    mem = gdal.GetDriverByName("MEM").Create("", nx, ny, 1, gdal.GDT_Byte)
    mem.SetGeoTransform(gt)
    mem.SetProjection(wkt)
    band = mem.GetRasterBand(1)
    band.Fill(0)
    gdal.RasterizeLayer(mem, [1], lyr, burn_values=[1],
                        options=["ALL_TOUCHED=TRUE"])
    mask = read_band(band).astype(bool)
    src = None
    mem = None
    return mask


def export_cell_grid(hws_tif: Path, buildings_path: Path, out_prefix: Path,
                     gust_factor: float = 1.5,
                     fill_gaps: bool = True,
                     clip_buffer_cells: float | None = None,
                     clip_close_m: float | None = None) -> dict:
    """把 URock 结果栅格导出为「逐格子」二进制数据，供前端 3D 渲染。

    产物
    ----
    ``<out_prefix>.grd``       : Float32 小端二进制，行优先（北→南），
                                 每格一个值；NaN 表示无数据（建筑/域外）
    ``<out_prefix>.grd.json``  : 元信息（尺寸、原点、格宽、值域、统计、范围）

    设计要点
    --------
    * **用二进制而不是 JSON**：578k 个格子写 JSON 会有 10 MB+，二进制只有 2.3 MB。
    * **建筑占地置 NaN**：解决穿模（见上方注释）。
    * **补空隙只补 0 值点**：实测建筑外的无数据像元里，727 个是 nodata（域外，
      不该补），只有 98 个是 0 值（URock 未解算的零星点，补掉更干净）。
    * 坐标范围用 WGS84 输出，前端拿去做 GCJ-02 转换。
    """
    import numpy as np

    if clip_buffer_cells is None:
        try:
            from . import config as _cfg           # 包内导入
        except ImportError:
            import config as _cfg                  # 同目录直跑
        clip_buffer_cells = float(getattr(_cfg, "MASK_BUFFER_CELLS", 3))
        clip_close_m = float(getattr(_cfg, "MASK_CLOSE_M", 300.0))

    ds = gdal.Open(str(hws_tif))
    if ds is None:
        raise RuntimeError(f"无法打开栅格：{hws_tif}")
    gt = ds.GetGeoTransform()
    nx, ny = ds.RasterXSize, ds.RasterYSize
    band = ds.GetRasterBand(1)
    arr = read_band(band).astype("float64")
    nodata = band.GetNoDataValue()
    wkt = ds.GetProjection()
    ds = None

    # --- 有效性掩膜 ---
    valid = np.isfinite(arr)
    if nodata is not None:
        valid &= (arr != nodata)
    # URock 建筑体内为 0，先单独记下来，便于区分"0 值空隙"与"真 nodata"
    zeros = valid & (arr == 0)
    valid = valid & (arr > 0)

    # --- 建筑掩膜：把这些格子显式置为无效 ---
    mask = build_building_mask(hws_tif, buildings_path)
    n_on_building_valid = int((mask & valid).sum())

    # --- 补空隙：只补建筑外的 0 值点（最近邻） ---
    filled = 0
    if fill_gaps:
        gap = (~mask) & zeros
        if gap.any():
            filled = _fill_nearest(arr, valid, gap)
            valid = valid | gap

    # 最终：建筑占地无条件置无效（放在补空隙之后，确保不被补上）
    valid = valid & (~mask)

    out = np.where(valid, arr, np.nan).astype("float32")

    # --- 【2026-11-05】掩膜：只保留"建筑足迹外扩 N 格"内的格子 ---
    clip_info = {"applied": False, "mode": "buildings"}
    try:
        keep = envelope_mask(mask, clip_close_m, clip_buffer_cells, float(gt[1]))
        before = int(np.isfinite(out).sum())
        out[~keep] = np.nan
        valid = valid & keep
        dropped = before - int(np.isfinite(out).sum())
        clip_info = {"applied": True, "mode": "close+buffer",
                     "close_m": float(clip_close_m),
                     "buffer_cells": float(clip_buffer_cells),
                     "kept_cells": int(np.isfinite(out).sum()),
                     "dropped_cells": int(dropped)}
        print(f"[grid] 建筑外轮廓掩膜：闭运算 {clip_close_m:g} m + 外扩 {clip_buffer_cells:g} 格，保留 "
              f"{clip_info['kept_cells']} 格，裁掉 {dropped} 格", flush=True)
    except Exception as exc:                                  # noqa: BLE001
        print(f"[grid] 建筑掩膜失败，按不裁剪处理：{exc}", flush=True)

    # ⚠️ 统计时排除 0 值格：0 表示"建筑内/URock 未解算"，不是真实的静风。
    #    若不排除，hws_min 会显示 0.00，让人误以为存在无风区。
    stat_ok = valid & (arr > 0)

    # --- 写二进制 ---
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    grd = out_prefix.with_suffix(".grd")
    out.tofile(str(grd))

    # --- 坐标范围（WGS84）---
    #
    # ⚠️ 2026-10-28 修：**必须用 4 个角点**，不能只转 2 个角。
    #
    # 栅格是在 EPSG:4526（3° 高斯克吕格）里轴对齐的；荔湾离中央经线 114°
    # 约 0.83°，**子午线收敛角** γ ≈ 0.83°×sin(23.1°) ≈ **0.33°**。
    # 也就是说：投影里的"正北"和 WGS84 的"正北"差 0.33°，10 km 宽的栅格
    # 两端会错开 ~57 m —— 用户实测"风场要平移几十米并顺时针转一点才和建筑对齐"
    # 就是这个原因（6 m 档、放大到街区级时非常明显）。
    #
    # 旧代码只转 (min x, min y) 与 (max x, max y) 两个角，再取 min/max：
    # 得到的是一个**混合了不同角点**的假原点，而且丢掉了旋转。
    # 现在把 4 个角都转出来、按 min/max 给兼容字段，同时把 4 角写进
    # `corners`，前端用**双线性**把 (行,列) 映射到经纬度（对仿射格网是精确的）。
    src_srs = osr.SpatialReference()
    src_srs.ImportFromWkt(wkt)
    dst_srs = osr.SpatialReference()
    dst_srs.ImportFromEPSG(4326)
    src_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    dst_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    ct = osr.CoordinateTransformation(src_srs, dst_srs)

    x0, x1 = gt[0], gt[0] + nx * gt[1]
    y0, y1 = gt[3], gt[3] + ny * gt[5]      # gt[5] < 0 ⇒ y1 是南边

    def _corner(x, y):
        lon, lat, _ = ct.TransformPoint(x, y)
        return [round(float(lon), 9), round(float(lat), 9)]

    nw = _corner(x0, y0)
    ne = _corner(x1, y0)
    se = _corner(x1, y1)
    sw = _corner(x0, y1)
    lons = [nw[0], ne[0], se[0], sw[0]]
    lats = [nw[1], ne[1], se[1], sw[1]]

    # 4 角双线性仍有 ~4 m 残差（GK→经纬度在 13 km 跨距上有轻微弯曲）。
    # 再给一张 5×5 的**控制点网格**，前端分段双线性 → 残差降到亚米级。
    # 17×17：分段双线性把"投影→经纬度→GCJ"这条链压到**毫米级**（实测最大 77 mm@9×9 → 见验证）
    CTRL_N = 65
    ctrl = []
    for vj in range(CTRL_N):
        yy = y0 + (y1 - y0) * vj / (CTRL_N - 1)
        for ui in range(CTRL_N):
            xx = x0 + (x1 - x0) * ui / (CTRL_N - 1)
            ctrl.append(_corner(xx, yy))

    # ★ 同一批控制点的**最终 GCJ-02 坐标**：前端直接把 (i,j) 映射到 GCJ，
    #   不再做"先 WGS84 再查表加偏移"，彻底消掉表近似误差（实测曾达 8.3 m）。
    ctrl_gcj = []
    for p in ctrl:
        glon, glat = _wgs84_to_gcj02(p[0], p[1])
        ctrl_gcj.append([round(glon, 9), round(glat, 9)])

    # 旧版口径（**只用于回退对照**）：只转 2 个角，各自取 min/max。
    # 这正是 §11.12 修掉的那个"混用角点"的原点 —— 保留一份以便随时回退对比。
    lon0, lat0, _ = ct.TransformPoint(x0, y1)      # 西南角
    lon1, lat1, _ = ct.TransformPoint(x1, y0)      # 东北角

    gust = out * float(gust_factor)
    finite = np.isfinite(gust) & stat_ok
    gv = gust[finite]
    hv = out[finite]

    # --- GCJ-02 偏移修正（供高德底图对齐）---
    #
    # ⚠️ 实测（app/tools/check_gcj.py）：荔湾的 WGS84→GCJ-02 偏移约 **622 m**
    #   （东 +546 m，北 −298 m），而不是很多人以为的"几十米"。不修正会错开
    #   半个街区以上。
    #
    # 而且偏移量在计算域内还有 **16 m 的梯度变化**（超过一个 15 m 格子），
    # 所以不能简单地把整个图层平移一个固定值。
    #
    # 做法：后端预先算好
    #   · gcj_dlon[i]  = 第 i 列（经度）的 GCJ-02 经度偏移
    #   · gcj_dlat[j]  = 第 j 行（纬度）的 GCJ-02 纬度偏移
    # 前端把格子铺在 (lon + gcj_dlon[i], lat + gcj_dlat[j]) 即可。
    # 这个「行列分离」近似利用了偏移量的可分离性，残差远小于 1 m。
    gcj_dlon, gcj_dlat = _gcj_offset_tables(gt, nx, ny, ct)

    meta = {
        # ⚠️ 格式版本号：前端与缓存失效都依赖它。
        #    只要格子数据的结构或字段有变（例如新增 GCJ 偏移表、
        #    新增统计字段），就必须把这个号 +1，否则会读到旧缓存。
        "grid_format_version": GRID_FORMAT_VERSION,
        "clip": clip_info,
        "format": "float32-le-rowmajor",
        "width": nx,
        "height": ny,
        "cell_size_m": float(gt[1]),
        # 栅格左上角（西北角）的 WGS84 坐标，前端按行优先铺格子
        "north": max(lats),
        "west": min(lons),
        "south": min(lats),
        "east": max(lons),
        # ★ 4 个角点的 WGS84 坐标（见上面的收敛角说明）。
        #   前端必须用**双线性**把 (i,j) 映射到经纬度，否则整片风场会
        #   相对建筑平移几十米、并缺少 0.33° 的旋转。
        "corners": {"nw": nw, "ne": ne, "se": se, "sw": sw},
        # ★ 回退开关用：旧版"只转 2 个角再取 min/max"的原点（与 §11.12 之前完全一致）
        "legacy": {"west": float(min(lon0, lon1)), "north": float(max(lat0, lat1)),
                   "south": float(min(lat0, lat1)), "east": float(max(lon0, lon1))},
        # 5×5 控制点（行优先：北→南、西→东），前端分段双线性用
        "ctrl": {"n": CTRL_N, "lonlat": ctrl},
        # ★ 控制点的 GCJ-02 坐标（行优先）。前端若有这个，就直接用它 → 0 偏差
        "ctrl_gcj": {"n": CTRL_N, "lonlat": ctrl_gcj},
        "crs": "EPSG:4326",
        "gust_factor": float(gust_factor),
        "nodata": None,          # 用 NaN 表示
        # 逐列/逐行的 GCJ-02 偏移（度），前端用于与高德底图对齐
        "gcj_dlon": gcj_dlon,
        "gcj_dlat": gcj_dlat,
        "stats": {
            "n_cells_total": int(nx * ny),
            "n_cells_valid": int(valid.sum()),
            "n_cells_building": int(mask.sum()),
            "n_cells_filled": int(filled),
            # 命名统一为 n_cells_*，避免与 n_cells_building 混淆
            "n_cells_building_masked": n_on_building_valid,
            "hws_min": float(hv.min()) if hv.size else None,
            "hws_max": float(hv.max()) if hv.size else None,
            "hws_mean": float(hv.mean()) if hv.size else None,
            "gust_max": float(gv.max()) if gv.size else None,
            "gust_mean": float(gv.mean()) if gv.size else None,
            # ⚠️ 必须放在 stats 里、且与 render_risk_png 同口径。
            #    历史事故（2026-09-28 定位）：前端 /meta 先渲染出占比，
            #    随后 /gridmeta 覆盖统计时这里没有 level_ratio，
            #    导致左下角「分级面积占比 / 高风险面积占比」恒显示 0.0%。
            "level_ratio": level_area_ratio(gust, valid, config.RISK_LEVELS),
        },
        "bytes": int(out.nbytes),
    }
    meta_path = out_prefix.with_suffix(".grd.json")
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False),
                         encoding="utf-8")
    return meta


def export_cell_png(out_prefix: Path, meta: dict, levels: list,
                    gust_factor: float) -> dict:
    """把格子数据渲染成 PNG —— **一个格子一个像素，带真实颜色**。

    踩过的坑（务必保留这段注释）
    ----------------------------
    第一版用 ``convert("P", palette=ADAPTIVE)`` 做调色板压缩，结果浏览器里
    整张图**显示成黑白色**：自适应调色板的索引 0 被登记为透明，而"低风速"
    那一档恰好也被映射到低索引，导致颜色错乱。

    现在改成**直接写 RGBA**，完全不做调色板化。代价是文件更大
    （实测 445k 像素约 200 KB），但颜色一定正确。**正确性优先于体积。**

    PNG 内容
    --------
    · 每个像素 = 一个 15 m 格子
    · 颜色 = 该格阵风风速所属等级（与前端图例完全一致）
    · 无数据（建筑占地 / 域外）→ 完全透明，露出底图与建筑
    """
    import numpy as np
    from PIL import Image

    grd = out_prefix.with_suffix(".grd")
    if not grd.exists():
        raise RuntimeError(f"格子二进制不存在：{grd}")

    W = int(meta["width"])
    H = int(meta["height"])
    arr = np.fromfile(str(grd), dtype="<f4")
    if arr.size != W * H:
        raise RuntimeError(f"格子数据长度不符：{arr.size} != {W * H}")
    arr = arr.reshape(H, W)

    gust = arr * float(gust_factor)
    valid = np.isfinite(arr) & (arr > 0)

    rgba = np.zeros((H, W, 4), dtype="uint8")     # 默认全透明
    lv_sorted = sorted(levels, key=lambda x: x[2])   # 按 min_gust 升序
    n_steps = len(lv_sorted)
    per_level = {}
    for idx, (_lv, name, lo, color) in enumerate(lv_sorted):
        h = color.lstrip("#")
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
        if idx == 0:
            m = valid & (gust < lv_sorted[1][2])
        elif idx == n_steps - 1:
            m = valid & (gust >= lo)
        else:
            m = valid & (gust >= lo) & (gust < lv_sorted[idx + 1][2])
        rgba[m] = (r, g, b, 255)
        per_level[name] = int(m.sum())

    img = Image.fromarray(rgba, "RGBA")
    png = out_prefix.with_suffix(".grid.png")
    img.save(png, "PNG", optimize=True)

    result = {
        "path": str(png),
        "width": W,
        "height": H,
        "bytes": png.stat().st_size,
        "n_pixels_colored": int(valid.sum()),
        "n_pixels_total": W * H,
        "per_level": per_level,
    }
    print(f"[grid-png] {W}×{H} 上色 {int(valid.sum()):,} 像素，"
          f"{png.stat().st_size / 1024:.0f} KB；分级 {per_level}", flush=True)
    return result


def _wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """WGS84 → GCJ-02（火星坐标）。纯 Python 实现，与 app/web/gcj.js 一致。

    中国境外不偏移。
    """
    if not (73.66 < lon < 135.05 and 3.86 < lat < 53.55):
        return lon, lat

    def _tlat(x, y):
        ret = (-100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y
               + 0.2 * math.sqrt(abs(x)))
        ret += (20.0 * math.sin(6.0 * x * math.pi)
                + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(y * math.pi)
                + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
        ret += (160.0 * math.sin(y / 12.0 * math.pi)
                + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
        return ret

    def _tlon(x, y):
        ret = (300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y
               + 0.1 * math.sqrt(abs(x)))
        ret += (20.0 * math.sin(6.0 * x * math.pi)
                + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(x * math.pi)
                + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
        ret += (150.0 * math.sin(x / 12.0 * math.pi)
                + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
        return ret

    a = 6378245.0
    ee = 0.00669342162296594323
    d_lat = _tlat(lon - 105.0, lat - 35.0)
    d_lon = _tlon(lon - 105.0, lat - 35.0)
    rad = lat / 180.0 * math.pi
    magic = 1 - ee * math.sin(rad) ** 2
    sq = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((a * (1 - ee)) / (magic * sq) * math.pi)
    d_lon = (d_lon * 180.0) / (a / sq * math.cos(rad) * math.pi)
    return lon + d_lon, lat + d_lat


def _gcj_offset_tables(gt, nx: int, ny: int, ct) -> tuple[list, list]:
    """生成逐列经度偏移与逐行纬度偏移（单位：度）。

    利用 GCJ-02 偏移量在局部区域内近似可分离（只依赖经度或只依赖纬度）的
    特性，把二维查表降成一维两个数组，既省空间又便于前端直接用。
    在本项目 10 km × 13 km 的域内，这个近似的残差远小于 1 m。
    """
    src_srs = osr.SpatialReference()
    dst_srs = osr.SpatialReference()
    dst_srs.ImportFromEPSG(4326)
    # 复用一个独立的转换器（调用方的 ct 已经被用过，这里新建避免状态干扰）
    src_wkt = None
    dlon = [0.0] * nx
    dlat = [0.0] * ny

    # 逐列：取该列中心、域中间的纬度做代表
    mid_row = ny // 2
    for i in range(nx):
        x, y = gdal.ApplyGeoTransform(gt, i + 0.5, mid_row + 0.5)
        lon, lat, _ = ct.TransformPoint(x, y)
        glon, glat = _wgs84_to_gcj02(lon, lat)
        dlon[i] = glon - lon

    # 逐行：取该行中心、域中间的经度做代表
    mid_col = nx // 2
    for j in range(ny):
        x, y = gdal.ApplyGeoTransform(gt, mid_col + 0.5, j + 0.5)
        lon, lat, _ = ct.TransformPoint(x, y)
        glon, glat = _wgs84_to_gcj02(lon, lat)
        dlat[j] = glat - lat

    return ([round(v, 9) for v in dlon], [round(v, 9) for v in dlat])


def _fill_nearest(arr, valid, gap) -> int:
    """对 gap 中的位置做最近邻填充（就地修改 arr）。返回填充数量。

    用「多轮膨胀」实现：每轮把已填充值向四邻扩散一格，直到没有新格子。
    对零散小空隙足够快；实测荔湾只有 98 个点需要补。
    """
    import numpy as np

    todo = gap.copy()
    filled_total = 0
    known = valid.copy()
    while todo.any():
        nbr = np.zeros_like(known)
        nbr[1:, :] |= known[:-1, :]
        nbr[:-1, :] |= known[1:, :]
        nbr[:, 1:] |= known[:, :-1]
        nbr[:, :-1] |= known[:, 1:]
        take = todo & nbr
        if not take.any():
            break                       # 剩下的与已知区域不连通，放弃
        iy, ix = np.where(take)
        for y, x in zip(iy, ix):
            vals = []
            for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                yy, xx = y + dy, x + dx
                if (0 <= yy < arr.shape[0] and 0 <= xx < arr.shape[1]
                        and known[yy, xx]):
                    vals.append(arr[yy, xx])
            if vals:
                arr[y, x] = float(np.mean(vals))
                filled_total += 1
        known |= take
        todo &= ~take
    return filled_total


# ===========================================================================
# 4. 建筑 3D 模型导出
# ===========================================================================

def export_buildings_3d(buildings_path: Path, out_prefix: Path,
                        height_field: str = "height",
                        max_features: int = 60000,
                        simplify_tol_m: float = 1.5) -> dict:
    """把建筑矢量导出为前端可直接渲染的 3D 体块数据。

    产物
    ----
    ``<out_prefix>.bld.json`` : {meta, buildings:[{h, ring:[[lon,lat],...]}]}

    设计要点
    --------
    * 坐标输出为 **WGS84（EPSG:4326）**，与风场栅格、计算域同一基准。
      ⚠️ 这里**不是、也不能是** GCJ-02。本函数曾长期把载荷标成 "GCJ-02"，
      实测证明那是错的：用 OSM（真 WGS84）做 289 个候选位移的吻合率扫描，
      最优位移正好是 **(0,0)**（吻合率 39.8%）；若按"数据是 GCJ"去减偏移，
      吻合率只剩 10.5%。所以数据就是 WGS84。
      用高德底图时所需的 WGS84→GCJ 换算**由前端做**（app/web/gcj.js
      配合后端下发的逐行/逐列偏移表，见下方 export_cell_grid），
      绝不要在后端这里提前转 —— 否则前端再转一次就会整体错 540 m。
    * 顶点做轻度简化，减少传输量（15 m 网格下 1.5 m 的偏差看不出来）。
    * 只保留外环：URock 假定平屋顶，内院对 3D 体块外观影响很小。
    * 超过 max_features 时按面积保留最大的若干个。
    """
    ds, layer = _open_vector(buildings_path)
    srs = layer.GetSpatialRef()
    if srs is None:
        ds = None
        raise RuntimeError("建筑图层缺少坐标系定义")

    dst = osr.SpatialReference()
    dst.ImportFromEPSG(4326)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    dst.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    ct = osr.CoordinateTransformation(srs, dst)

    items = []
    for feat in layer:
        g = feat.GetGeometryRef()
        if g is None or g.IsEmpty():
            continue
        h = feat.GetField(height_field)
        h = float(h) if h is not None else 0.0
        if h <= 0:
            continue
        gg = g
        if simplify_tol_m:
            try:
                gg = g.SimplifyPreserveTopology(float(simplify_tol_m))
                if gg is None or gg.IsEmpty():
                    gg = g
            except Exception:                                 # noqa: BLE001
                gg = g
        area = gg.GetArea()
        # 取外环顶点
        flat = ogr.GT_Flatten(gg.GetGeometryType())
        polys = ([gg] if flat == ogr.wkbPolygon
                 else [gg.GetGeometryRef(i) for i in range(gg.GetGeometryCount())])
        for poly in polys:
            if poly is None:
                continue
            nr = poly.GetGeometryCount()
            outer = poly.GetGeometryRef(0) if nr > 0 else poly
            if outer is None:
                continue
            ring = []
            for pt in outer.GetPoints():
                lon, lat, _ = ct.TransformPoint(pt[0], pt[1])
                ring.append([round(lon, 7), round(lat, 7)])
            if len(ring) < 3:
                continue
            # GeoJSON 要求闭合环
            if ring[0] != ring[-1]:
                ring.append(ring[0])
            items.append({"h": round(h, 1), "a": area, "ring": ring})
    ds = None

    if not items:
        raise RuntimeError("建筑图层里没有可用几何")

    n_total = len(items)
    if n_total > max_features:
        items.sort(key=lambda d: d["a"], reverse=True)
        items = items[:max_features]

    for it in items:
        it.pop("a", None)

    payload = {
        # WGS84，与风场栅格同基准。**不是 GCJ-02** —— 见函数说明：
        # 高德底图所需的 GCJ-02 换算由前端做，后端提前转会错 540 m。
        "crs": "EPSG:4326",
        "height_field": height_field,
        "n_total": n_total,
        "n_exported": len(items),
        "simplify_tol_m": simplify_tol_m,
        "buildings": items,
    }
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    p = out_prefix.with_suffix(".bld.json")
    p.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                 encoding="utf-8")
    return {"path": str(p), "n_exported": len(items), "n_total": n_total,
            "bytes": p.stat().st_size}

