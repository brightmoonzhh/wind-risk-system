"""Raster/vector processing utilities (built on the GDAL bundled with QGIS, no third-party dependencies).

Responsibilities
----------------
1. Prepare the computational domain: build a convex hull from the building vectors, clip the
   edges, **cap heights**, and output building layers URock can consume directly
   (GeoPackage / FlatGeobuf).
2. Render the GeoTIFF written by URock into a georeferenced PNG (for frontend overlay).
3. Read raster statistics and single-point values (for click queries).

Design trade-offs
-----------------
* Use only GDAL/OGR (+ numpy/PIL, shipped with QGIS), **no geopandas/shapely/rasterio**.
  Reason: the most common field-deployment failure is dependency conflicts, and URock itself
  only runs in a QGIS environment, so the whole pipeline is anchored on the GDAL bundled
  with QGIS.
* The convex hull uses OGR's `ConvexHull()`, no shapely needed.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, asdict
from pathlib import Path

from osgeo import gdal, ogr, osr
try:
    from .gdal_np import read_band          # no _gdal_array compatibility (S2)
except ImportError:
    from gdal_np import read_band

try:                                    # imported as a package (app.server / server)
    from . import config
except ImportError:                     # imported as a top-level module (server dir is on sys.path)
    import config                       # type: ignore

gdal.UseExceptions()
ogr.UseExceptions()


# ===========================================================================
# 1. Domain preparation
# ===========================================================================

@dataclass
class DomainInfo:
    """Metadata for the computational domain, written to domain.json for later reuse and for the frontend."""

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
        """Return [[south, west], [north, east]] for Leaflet."""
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
    """Safely clear an existing vector data source.

    OGR's ``DeleteDataSource`` **silently fails or raises** in some cases (file in use,
    driver does not support deletion). Continuing to ``CreateDataSource`` without checking
    yields ``"file system object ... already exists"`` — a misleading error unrelated to
    the real cause. Delete explicitly and verify here.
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
    """Compute the convex hull of all building footprints (in a projected CRS).

    Approach: collect the **vertices** of every geometry into one MultiPoint, then take
    the hull. This is orders of magnitude faster than Union followed by ConvexHull, and it
    avoids a pitfall: Shapefiles from different sources return a mix of Polygon and
    MultiPolygon types, and stuffing them into a uniform-type container via
    ``AddGeometry[Directly]`` raises "Unsupported geometry type". Points alone have no type
    problem.
    """
    ds, layer = _open_vector(buildings)

    mp = ogr.Geometry(ogr.wkbMultiPoint)
    n_pts = 0
    for feat in layer:
        g = feat.GetGeometryRef()
        if g is None or g.IsEmpty():
            continue
        # normalize to MultiPolygon so vertices can be read through one interface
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
        if n_geom == 0:                       # single-ring Polygon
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
    """Prepare the computational domain: hull + padding + building clip + height cap, outputting
    a layer that can be fed straight into URock.

    Why heights must be capped
    --------------------------
    URock's vertical domain = tallest building height + 20 m (VERTICAL_EXTEND). Liwan has
    9 super-tall towers of 270 m; without capping that needs (270+20)/2+1 = 146 vertical
    layers, and with a 15 m grid the 3D cell count exceeds the limit 2.8 times over.

    Capping at 100 m drops the vertical layers to 61 and the cell count to 23 million,
    inside the 30 million cap. Cost: the high-rise wind environment around buildings over
    100 m is underestimated, but **pedestrian level (1.5 m)** wake and downwash effects are
    far smaller than in the high-rise region — this is the project's engineering trade-off
    and must be written into the report.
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

    # --- write out the convex hull (for frontend extent drawing, reused by clipping) ---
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

    # --- clip buildings and cap heights ---
    if verbose:
        print("[domain] 裁剪建筑并封顶高度 ...", flush=True)
    src_ds, src_layer = _open_vector(buildings)
    if src_layer.GetSpatialRef() is None:
        src_ds = None
        raise RuntimeError("建筑图层缺少坐标系定义（.prj）")

    if domain_fgb.exists():
        _reset_datasource(domain_fgb)
    dds = drv.CreateDataSource(str(domain_fgb))
    # use wkbUnknown: geometries read from a Shapefile may be Polygon or MultiPolygon
    # mixed, and writing them into a layer fixed to Polygon raises "Mismatched geometry type".
    dlyr = dds.CreateLayer("buildings", srs, ogr.wkbUnknown)
    dlyr.CreateField(ogr.FieldDefn("height", ogr.OFTReal))       # capped height
    dlyr.CreateField(ogr.FieldDefn("height_orig", ogr.OFTReal))  # original height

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
            # invalid geometries break URock's H2GIS operations; skip silently and count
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

    # --- sizing (same formulas as urock_call.estimate_grid) ---
    #
    # ⚠️ Key: URock's plan grid count is determined by the domain's **bounding box**, not by
    #    the domain area. The Liwan building hull is a diagonally elongated shape (bbox about
    #    13.3 km × 10.0 km, but the hull itself is only 83 km²), so treating sqrt(area) as a
    #    square **severely underestimates** it. The early domain_sizing.py hit this pitfall
    #    (estimated 23M, actual 36M).
    env = hull_padded.GetEnvelope()          # (minX, maxX, minY, maxY)
    width_m = env[1] - env[0]
    height_m = env[3] - env[2]
    n_cols = width_m / horizontal_res
    n_rows = height_m / horizontal_res
    plan_cells = n_cols * n_rows
    # ★ Vertical layer count estimated by URock's **real** rule (see the notes and evidence
    #   in config.estimate_urock_shape): nz = trunc((max(cap, wake-zone top) + 20) / dz) + 1.
    #   The old code used (cap+20)/dz+1, missing the Röckle wake-zone height, which measured
    #   ~35% low (45 layers vs. 69 actual) and then underestimated memory, causing OOM in the
    #   solver stage.
    # 【2026-10-28】height_cap <= 0 means "no cap" (real heights written as-is).
    #   But the **layer/cell counts in the domain snapshot** are still computed with the
    #   "default requested cap" (config.HEIGHT_CAP, currently 150 m), otherwise the default
    #   15 m sizing would be reported as the 270 m one (124 layers vs. 72 actual), and both
    #   the frontend "domain" panel and the feasibility verdict would be distorted. Real runs
    #   recompute with the requested `--cap`.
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
        # 0 = no cap (the domain keeps real heights); the frontend then treats the cap as a per-request parameter
        height_cap=height_cap if height_cap and height_cap > 0 else 0.0,
        n_capped=n_capped,
        domain_mode="hull",
        horizontal_res=horizontal_res,
        vertical_res=vertical_res,
        vertical_layers=vertical_layers,
        plan_cells=plan_cells,
        total_3d_cells=total_cells,
        # same basis as urock_runner's memory precheck: peak + 1 GiB margin.
        # Note this is a snapshot **at preparation time**; /api/domain recomputes live from current free memory.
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
# 2. Raster → PNG rendering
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
    """Return the boolean mask for level ``lv`` (``gust`` is already gust wind speed, ``valid`` is the validity mask).

    The leveling scheme is **defined only here**: both ``render_risk_png`` (PNG coloring) and
    ``export_cell_grid`` (per-cell data + per-level area ratio) call it, so the thresholds and
    boundary handling cannot drift between two copies (which would make the map and the ratios
    contradict each other).
    """
    import numpy as np

    lo = dict((e[0], e[2]) for e in levels)[lv]
    if lv == 1:                       # lowest level: below the second level's lower bound
        return valid & (gust < levels[1][2])
    if lv == len(levels):             # highest level: not below this level's lower bound
        return valid & (gust >= lo)
    return valid & (gust >= lo) & (gust < levels[lv][2])


def level_area_ratio(gust, valid, levels: list[tuple]) -> dict:
    """Area ratio of each level (normalized by valid cell count), keyed by level name.

    When ``total`` is 0 everything returns 0.0 (callers should not have to handle division by zero).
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
    """Render URock's horizontal wind speed raster as a level-colored PNG.

    Leveling is applied to **gust** wind speed: ``v_gust = HWS × gust_factor``.
    Output is RGBA PNG; nodata and building interiors are fully transparent.
    """
    import numpy as np
    from PIL import Image

    ds, arr, gt, nodata, _ = load_raster(tif_path)
    a = arr.astype("float32")

    valid = np.isfinite(a)
    if nodata is not None:
        # ⚠️ nodata must be removed before multiplying by the gust factor.
        # URock's nodata is 3.4e38 (float32 max); multiplying by 1.5 overflows and triggers
        # "overflow encountered in multiply" warnings (the result is masked later anyway, but noisy).
        valid &= (a != nodata)
        a = np.where(valid, a, np.float32(0.0))
    valid &= (a > 0)          # 0 inside URock building bodies; must not be rendered

    gust = a * np.float32(gust_factor)

    rgba = np.zeros((*a.shape, 4), dtype="uint8")
    for (lv, _name, _lo, color) in levels:
        hexc = color.lstrip("#")
        r, g, b = (int(hexc[i:i + 2], 16) for i in (0, 2, 4))
        m = level_mask(gust, valid, levels, lv)
        rgba[m] = (r, g, b, 210)

    img = Image.fromarray(rgba, "RGBA")

    # downsample (keep aspect ratio) so the frontend does not load an oversized image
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
    # pixel share per level (computed at full resolution, more accurate; same scheme as the coloring above)
    summary["level_ratio"] = level_area_ratio(gust, valid, levels)
    ds = None
    return summary


def sample_raster(tif_path: Path, x: float, y: float) -> float | None:
    """Sample a single value from the raster at projected coordinates."""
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
    """Convert URock's vector wind field points into a compact GeoJSON (for frontend click/hover queries).

    Only used when the point count is manageable; otherwise rely on raster click queries.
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
# 3. Building mask and cell data export (for 3D visualization)
#
# Why a building mask is needed
# -----------------------------
# Measured (see app/tools/check_mask.py): a 15 m grid can never align with building footprints,
# and **10.9% (54,413) of the valid pixels sit on building footprints**. Rendering them
# directly as blocks makes the wind-field cells poke through buildings.
#
# Fix: rasterize the building footprints at the raster resolution and **give no value** to any
# cell intersecting a building (hover in the frontend shows nothing there either), so the 3D
# building models naturally occupy those positions. That is the correct way to avoid
# clipping —— not by fiddling with render order, but by admitting that "pedestrian-level wind
# speed" simply does not exist over building footprints.
# ===========================================================================

# Format version of the cell data. Must be +1 whenever the structure or fields change, so old
# caches invalidate automatically.
#   1 → initial version (Float32 grid + stats)
#   2 → added per-row/per-column GCJ-02 offset tables (for AMap basemap alignment)
#   3 → split out n_cells_building_masked (clipped-through cells that were suppressed)
GRID_FORMAT_VERSION = 15     # 15: default buffer 3→5 cells (2026-11-05)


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
    """Dilate a boolean mask outward by N cells (8-neighborhood)."""
    return _grow(mask, max(0, int(round(float(cells)))))


def _shrink(mask, n: int):
    """Erosion = dilate the complement and invert (8-neighborhood, outside treated as background)."""
    return ~_grow(~mask, int(n))

def envelope_mask(mask, close_m: float, buffer_cells: float, cell_m: float):
    """Overall building outline mask: closing (in meters) fills internal gaps + dilate by N cells.

    Why not a vector union (measured 2026-11-05): the buildings are 18k mutually disconnected
    polygons, and after UnionCascaded there are still 17k parts; Buffer takes over 2 minutes,
    so it is unusable.

    Closing = dilate R cells then erode R cells:
      · internal gaps narrower than 2R are filled in (streets/courtyards/playgrounds/water);
      · the outline returns to the real building boundary, with no large blank patches at the
        corners as a convex hull would produce.
    R is derived from `close_m / cell_m`, so the **actual width** filled stays the same across grids.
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
    """Rasterize building footprints onto a grid **perfectly aligned** with the URock result raster.

    Returns a bool array; True means the cell intersects a building.
    Uses ALL_TOUCHED=TRUE: any overlap counts, matching "is it visually hidden by a building".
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
    """Export the URock result raster as \"per-cell\" binary data for frontend 3D rendering.

    Outputs
    -------
    ``<out_prefix>.grd``       : Float32 little-endian binary, row-major (north→south),
                                 one value per cell; NaN means no data (building / outside domain)
    ``<out_prefix>.grd.json``  : metadata (size, origin, cell width, value range, stats, extent)

    Design notes
    ------------
    * **Binary instead of JSON**: 578k cells as JSON would be 10 MB+, binary is only 2.3 MB.
    * **NaN over building footprints**: fixes clipping-through (see the comment above).
    * **Gap filling only fills 0-value points**: measured, of the no-data pixels outside
      buildings, 727 are nodata (outside the domain, must not be filled) and only 98 are
      0 values (stray points URock did not solve; filling them is cleaner).
    * Coordinate extent is output as WGS84; the frontend does the GCJ-02 conversion.
    """
    import numpy as np

    if clip_buffer_cells is None:
        try:
            from . import config as _cfg           # in-package import
        except ImportError:
            import config as _cfg                  # run directly from the same directory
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

    # --- validity mask ---
    valid = np.isfinite(arr)
    if nodata is not None:
        valid &= (arr != nodata)
    # 0 inside URock building bodies; record these first to distinguish "0-value gaps" from "real nodata"
    zeros = valid & (arr == 0)
    valid = valid & (arr > 0)

    # --- building mask: explicitly invalidate these cells ---
    mask = build_building_mask(hws_tif, buildings_path)
    n_on_building_valid = int((mask & valid).sum())

    # --- gap filling: only 0-value points outside buildings (nearest neighbor) ---
    filled = 0
    if fill_gaps:
        gap = (~mask) & zeros
        if gap.any():
            filled = _fill_nearest(arr, valid, gap)
            valid = valid | gap

    # finally: building footprints are unconditionally invalidated (after gap filling, so they cannot be filled)
    valid = valid & (~mask)

    out = np.where(valid, arr, np.nan).astype("float32")

    # --- 【2026-11-05】mask: keep only cells within "building footprints dilated by N cells" ---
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

    # ⚠️ exclude 0-value cells from statistics: 0 means "inside a building / not solved by URock", not real calm air.
    #    Without this, hws_min would show 0.00 and suggest there are windless areas.
    stat_ok = valid & (arr > 0)

    # --- write binary ---
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    grd = out_prefix.with_suffix(".grd")
    out.tofile(str(grd))

    # --- coordinate extent (WGS84) ---
    #
    # ⚠️ fixed 2026-10-28: **all 4 corners must be used**; converting only 2 corners is wrong.
    #
    # The raster is axis-aligned in EPSG:4526 (3° Gauss-Krüger); Liwan is about 0.83° from the
    # 114° central meridian, so the **meridian convergence** γ ≈ 0.83°×sin(23.1°) ≈ **0.33°**.
    # That means projected "true north" differs from WGS84 "true north" by 0.33°, and across a
    # 10 km wide raster the two ends are off by ~57 m — which is exactly why users measured that
    # "the wind field has to be shifted tens of meters and rotated slightly clockwise to line up
    # with the buildings" (very obvious at the 6 m setting, zoomed to block level).
    #
    # The old code converted only (min x, min y) and (max x, max y) corners, then took min/max:
    # that is a fake origin **mixing different corners**, and it also drops the rotation.
    # Now all 4 corners are converted, min/max are kept for the compatibility fields, and the 4
    # corners are written into `corners`; the frontend uses **bilinear** interpolation to map
    # (row, col) to lon/lat (exact for an affine grid).
    src_srs = osr.SpatialReference()
    src_srs.ImportFromWkt(wkt)
    dst_srs = osr.SpatialReference()
    dst_srs.ImportFromEPSG(4326)
    src_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    dst_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    ct = osr.CoordinateTransformation(src_srs, dst_srs)

    x0, x1 = gt[0], gt[0] + nx * gt[1]
    y0, y1 = gt[3], gt[3] + ny * gt[5]      # gt[5] < 0 ⇒ y1 is the south edge

    def _corner(x, y):
        lon, lat, _ = ct.TransformPoint(x, y)
        return [round(float(lon), 9), round(float(lat), 9)]

    nw = _corner(x0, y0)
    ne = _corner(x1, y0)
    se = _corner(x1, y1)
    sw = _corner(x0, y1)
    lons = [nw[0], ne[0], se[0], sw[0]]
    lats = [nw[1], ne[1], se[1], sw[1]]

    # 4-corner bilinear still leaves a ~4 m residual (the GK→lon/lat curve over a 13 km span).
    # So also provide a 5×5 **control-point grid**; piecewise bilinear in the frontend → sub-meter residual.
    # 17×17: piecewise bilinear squeezes the "projection→lon/lat→GCJ" chain down to **millimeter level** (measured max 77 mm@9×9 → see validation)
    CTRL_N = 65
    ctrl = []
    for vj in range(CTRL_N):
        yy = y0 + (y1 - y0) * vj / (CTRL_N - 1)
        for ui in range(CTRL_N):
            xx = x0 + (x1 - x0) * ui / (CTRL_N - 1)
            ctrl.append(_corner(xx, yy))

    # ★ **final GCJ-02 coordinates** of the same control points: the frontend maps (i,j) to GCJ
    #   directly instead of "WGS84 first, then table lookup for the offset", eliminating the
    #   table approximation error entirely (measured up to 8.3 m).
    ctrl_gcj = []
    for p in ctrl:
        glon, glat = _wgs84_to_gcj02(p[0], p[1])
        ctrl_gcj.append([round(glon, 9), round(glat, 9)])

    # Legacy basis (**only for fallback comparison**): convert only 2 corners, take min/max of each.
    # This is exactly the "mixed corners" origin that §11.12 fixed — kept so it can be compared at any time.
    lon0, lat0, _ = ct.TransformPoint(x0, y1)      # southwest corner
    lon1, lat1, _ = ct.TransformPoint(x1, y0)      # northeast corner

    gust = out * float(gust_factor)
    finite = np.isfinite(gust) & stat_ok
    gv = gust[finite]
    hv = out[finite]

    # --- GCJ-02 offset correction (for AMap basemap alignment) ---
    #
    # ⚠️ Measured (app/tools/check_gcj.py): Liwan's WGS84→GCJ-02 offset is about **622 m**
    #   (east +546 m, north −298 m), not the "tens of meters" many people assume. Without the
    #   correction it is off by more than half a block.
    #
    # The offset also varies by **up to 16 m across the domain** (more than one 15 m cell), so
    # the whole layer cannot simply be shifted by a constant.
    #
    # Approach: the backend precomputes
    #   · gcj_dlon[i]  = GCJ-02 longitude offset of column i
    #   · gcj_dlat[j]  = GCJ-02 latitude offset of row j
    # The frontend then places each cell at (lon + gcj_dlon[i], lat + gcj_dlat[j]).
    # This "row/column separation" exploits the near-separability of the offset; residual is far below 1 m.
    gcj_dlon, gcj_dlat = _gcj_offset_tables(gt, nx, ny, ct)

    meta = {
        # ⚠️ Format version number: both the frontend and cache invalidation depend on it.
        #    Any structural or field change to the cell data (e.g. new GCJ offset tables,
        #    new statistics fields) must +1 this number, otherwise stale caches are read.
        "grid_format_version": GRID_FORMAT_VERSION,
        "clip": clip_info,
        "format": "float32-le-rowmajor",
        "width": nx,
        "height": ny,
        "cell_size_m": float(gt[1]),
        # WGS84 coordinate of the raster's top-left (northwest) corner; the frontend lays out cells row-major
        "north": max(lats),
        "west": min(lons),
        "south": min(lats),
        "east": max(lons),
        # ★ WGS84 coordinates of the 4 corners (see the convergence-angle note above).
        #   The frontend must use **bilinear** interpolation to map (i,j) to lon/lat, otherwise
        #   the whole wind field shifts tens of meters relative to the buildings and loses the 0.33° rotation.
        "corners": {"nw": nw, "ne": ne, "se": se, "sw": sw},
        # ★ For the fallback switch: legacy origin from "convert only 2 corners then take min/max" (identical to before §11.12)
        "legacy": {"west": float(min(lon0, lon1)), "north": float(max(lat0, lat1)),
                   "south": float(min(lat0, lat1)), "east": float(max(lon0, lon1))},
        # 5×5 control points (row-major: north→south, west→east), used by the frontend for piecewise bilinear
        "ctrl": {"n": CTRL_N, "lonlat": ctrl},
        # ★ GCJ-02 coordinates of the control points (row-major). If the frontend has this, it uses it directly → 0 offset
        "ctrl_gcj": {"n": CTRL_N, "lonlat": ctrl_gcj},
        "crs": "EPSG:4326",
        "gust_factor": float(gust_factor),
        "nodata": None,          # represented as NaN
        # per-column/per-row GCJ-02 offsets (degrees), used by the frontend to align with the AMap basemap
        "gcj_dlon": gcj_dlon,
        "gcj_dlat": gcj_dlat,
        "stats": {
            "n_cells_total": int(nx * ny),
            "n_cells_valid": int(valid.sum()),
            "n_cells_building": int(mask.sum()),
            "n_cells_filled": int(filled),
            # names unified as n_cells_* to avoid confusion with n_cells_building
            "n_cells_building_masked": n_on_building_valid,
            "hws_min": float(hv.min()) if hv.size else None,
            "hws_max": float(hv.max()) if hv.size else None,
            "hws_mean": float(hv.mean()) if hv.size else None,
            "gust_max": float(gv.max()) if gv.size else None,
            "gust_mean": float(gv.mean()) if gv.size else None,
            # ⚠️ Must live inside stats and use the same scheme as render_risk_png.
            #    Past incident (diagnosed 2026-09-28): the frontend /meta rendered the ratios
            #    first, then /gridmeta overwrote the stats without level_ratio here, so the
            #    bottom-left "level area ratio / high-risk area ratio" always showed 0.0%.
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
    """Render cell data to a PNG — **one pixel per cell, with true colors**.

    Pitfall hit before (keep this comment)
    --------------------------------------
    The first version used ``convert("P", palette=ADAPTIVE)`` for palette compression, and in
    the browser the whole image **showed up black and white**: index 0 of the adaptive palette
    was registered as transparent, and the "low wind speed" band happened to map to a low
    index too, scrambling the colors.

    It now writes **RGBA directly**, with no palette conversion at all. The cost is a bigger
    file (measured ~200 KB for 445k pixels), but the colors are guaranteed correct.
    **Correctness over size.**

    PNG contents
    ------------
    · each pixel = one 15 m cell
    · color = level of that cell's gust wind speed (identical to the frontend legend)
    · no data (building footprint / outside domain) → fully transparent, revealing the basemap and buildings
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

    rgba = np.zeros((H, W, 4), dtype="uint8")     # fully transparent by default
    lv_sorted = sorted(levels, key=lambda x: x[2])   # ascending by min_gust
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
    """WGS84 → GCJ-02 (Mars coordinates). Pure Python, consistent with app/web/gcj.js.

    No offset outside China.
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
    """Generate per-column longitude offsets and per-row latitude offsets (unit: degrees).

    Exploits the fact that the GCJ-02 offset is approximately separable within a local area
    (depends only on longitude or only on latitude), reducing a 2D lookup to two 1D arrays:
    less space and easier for the frontend to use directly.
    Within this project's 10 km × 13 km domain the residual of this approximation is far below 1 m.
    """
    src_srs = osr.SpatialReference()
    dst_srs = osr.SpatialReference()
    dst_srs.ImportFromEPSG(4326)
    # reuse a separate transformer (the caller's ct has already been used; create a new one to avoid state interference)
    src_wkt = None
    dlon = [0.0] * nx
    dlat = [0.0] * ny

    # per column: use the column center at the domain's middle latitude as representative
    mid_row = ny // 2
    for i in range(nx):
        x, y = gdal.ApplyGeoTransform(gt, i + 0.5, mid_row + 0.5)
        lon, lat, _ = ct.TransformPoint(x, y)
        glon, glat = _wgs84_to_gcj02(lon, lat)
        dlon[i] = glon - lon

    # per row: use the row center at the domain's middle longitude as representative
    mid_col = nx // 2
    for j in range(ny):
        x, y = gdal.ApplyGeoTransform(gt, mid_col + 0.5, j + 0.5)
        lon, lat, _ = ct.TransformPoint(x, y)
        glon, glat = _wgs84_to_gcj02(lon, lat)
        dlat[j] = glat - lat

    return ([round(v, 9) for v in dlon], [round(v, 9) for v in dlat])


def _fill_nearest(arr, valid, gap) -> int:
    """Nearest-neighbor fill for the positions in gap (modifies arr in place). Returns the number filled.

    Implemented as "repeated dilation": each round spreads already-filled values one cell to the
    4 neighbors, until no new cells appear. Fast enough for scattered small gaps; measured, Liwan
    only has 98 points needing fill.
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
            break                       # the rest are disconnected from known area; give up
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
# 4. Building 3D model export
# ===========================================================================

def export_buildings_3d(buildings_path: Path, out_prefix: Path,
                        height_field: str = "height",
                        max_features: int = 60000,
                        simplify_tol_m: float = 1.5) -> dict:
    """Export the building vectors as 3D block data the frontend can render directly.

    Outputs
    -------
    ``<out_prefix>.bld.json`` : {meta, buildings:[{h, ring:[[lon,lat],...]}]}

    Design notes
    ------------
    * Coordinates are output as **WGS84 (EPSG:4326)**, the same datum as the wind raster and the domain.
      ⚠️ This is **not, and must not be,** GCJ-02. This function long labeled its payload
      "GCJ-02" and measurement proved that wrong: scanning 289 candidate shifts against OSM
      (true WGS84) gave the best match at exactly **(0,0)** (39.8% match rate); subtracting an
      offset on the assumption that the data was GCJ dropped the match rate to 10.5%. So the
      data is WGS84. The WGS84→GCJ conversion needed with an AMap basemap **is done by the
      frontend** (app/web/gcj.js together with the per-row/per-column offset tables sent by the
      backend, see export_cell_grid below); never convert early in the backend here — otherwise
      the frontend converts again and the result is off by 540 m overall.
    * Vertices are lightly simplified to cut transfer size (a 1.5 m deviation is invisible on a 15 m grid).
    * Only outer rings are kept: URock assumes flat roofs, and inner courtyards barely affect the 3D block appearance.
    * Above max_features, keep the largest ones by area.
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
        # take outer-ring vertices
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
            # GeoJSON requires closed rings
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
        # WGS84, same datum as the wind raster. **Not GCJ-02** — see the function docstring:
        # the GCJ-02 conversion needed for the AMap basemap is done by the frontend; converting early in the backend is off by 540 m.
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

