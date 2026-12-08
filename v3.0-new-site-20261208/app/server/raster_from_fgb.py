"""Build the HWS raster ourselves from URock's vector output — replaces the plugin's TIN rasterization.

Why it is needed
----------------
In ``saveData.saveBasicOutputs`` the URock plugin writes 3 rasters (WS/HWS/VWS)
for every output height, by:

1. ``native:orderbyexpression`` with the expression ``randf(0,1)`` — **shuffling
   580k grid points at random** (the plugin author's comment says it makes the TIN
   'faster and always convergent');
2. ``qgis:tininterpolation`` — QGIS's built-in TIN interpolation;
3. ``gdal:rasterize`` ×2 + ``gdal:rastercalculator`` — building mask.

Two consequences, both measured:

* **Runtime is unpredictable**: the random shuffle turns this step's runtime into a
  lottery. The three rasters at 180° took 4 min 47 s in total; the single HWS one at
  150° ran **2 h 25 min without any output** (that tier was finally salvaged by this
  module).
* **Oblique tiers are bound to hit trouble**: URock rotates the computation domain to
  align with the wind direction, so for oblique tiers (e.g. 150°) the point cloud is a
  **diamond** in world coordinates, while the raster is an axis-aligned 15 m grid — the
  'empty cells' outside the diamond account for ~46%, and the TIN has to interpolate in
  places with no data at all. For axis-aligned tiers (0/90/180/270) the point cloud
  fills the rectangle exactly, so the problem never shows up.

This module does the same mathematical job with GDAL's own Delaunay linear
interpolation (``gdal.Grid``, C++ implementation, finishes in seconds), and uses a
**convex-hull mask** to guarantee that 'where there is no data there is nodata'.

Equivalence (measured on the 180° tier, script ``app/work/crop_test/grid_equiv.py``)
-----------------------------------------------------------------------------------
Cell-by-cell comparison against the production artifact ``viz/grid.grd`` produced from
the plugin raster:

* Cells with values in both **449,221**: max difference **9.5e-07 m/s**, p99 = 0,
  0 cells with difference > 1e-6;
* Mask difference **51 cells (0.0088%)**: holes in the plugin raster itself get filled;
* hws_max / max gust exactly identical, hws_mean 3.71579 → 3.71582.

180° is an axis-aligned tier where cell centres coincide with the point locations
(raster = per-point value), so that one validates the equivalence of the whole
'read/write/mask/export' chain; for oblique tiers the interpolation is done by GDAL's
Delaunay linear interpolation, which is mathematically the same piecewise linear
surface as QGIS's TIN linear interpolation.

Pitfalls hit (must keep)
------------------------
The extent convention of the plugin's ``saveData.saveRasterFile`` gives, in the y
direction, the range of ``height+1`` rows (so the plugin raster has one row more than
the data, and that row is entirely nodata). Copying that set of bounds while supplying
only ``height`` rows makes ``gdal.Grid`` stretch the pixels to 13260/883 ≈ 15.017 m,
**shifting the entire raster row by row** — measured to fabricate false deviations of up
to 13 m/s. So here it was changed to 'fix the top-left corner and the 15 m step first,
then multiply by the row/column counts', with assertions on the result.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from osgeo import gdal, ogr
try:
    from .gdal_np import read_band, write_band   # in-package import
except ImportError:                        # run directly as a script (cwd=app/server)
    from gdal_np import read_band, write_band

#: nodata value identical to the plugin raster (float32 maximum); downstream code tests against it
FLT_MAX = 3.4028234663852886e+38


def _read_points(fgb: Path) -> tuple[np.ndarray, np.ndarray, tuple, str]:
    ds = ogr.Open(str(fgb))
    if ds is None:
        raise RuntimeError(f"打不开矢量输出：{fgb}")
    lyr = ds.GetLayer(0)
    n = lyr.GetFeatureCount()
    xs = np.empty(n, dtype="float64")
    ys = np.empty(n, dtype="float64")
    for k, feat in enumerate(lyr):
        g = feat.GetGeometryRef()
        xs[k], ys[k] = g.GetX(), g.GetY()
    extent = lyr.GetExtent()
    wkt = lyr.GetSpatialRef().ExportToWkt()
    return xs, ys, extent, wkt


def _convex_hull_ring(xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Convex hull of the point cloud (counter-clockwise); returns the vertex array.

    Performance note (measured 2026-09-28, 591,744 points):
      building `ogr.Geometry(wkbPoint)` + `AddGeometry` per point took **1.52 s**
      (590k Python objects); after switching to **assembling one MultiPoint WKB and
      constructing it in a single call** it takes only **0.35 s**, with bit-identical
      vertices (27 vertices).
    """
    n = xs.size
    # WKB MultiPoint：byteOrder(1) + type(4, =4) + numPoints(4, =n) + n × PointWKB(21)
    header = (np.array([1], dtype="<u1").tobytes()
              + np.array([4], dtype="<u4").tobytes()
              + np.array([n], dtype="<u4").tobytes())
    pts = np.empty((n, 21), dtype="u1")
    pts[:, 0] = 1                                     # per point: little endian
    pts[:, 1:5] = np.frombuffer(np.array([1], dtype="<u4").tobytes(), dtype="u1")
    pts[:, 5:13] = np.ascontiguousarray(xs, dtype="<f8").view("u1").reshape(n, 8)
    pts[:, 13:21] = np.ascontiguousarray(ys, dtype="<f8").view("u1").reshape(n, 8)
    multi = ogr.CreateGeometryFromWkb(header + pts.tobytes())
    if multi is None:                     # WKB assembly failed → fall back to per-point construction (keeps it usable)
        multi = ogr.Geometry(ogr.wkbMultiPoint)
        for x, y in zip(xs, ys):
            pt = ogr.Geometry(ogr.wkbPoint)
            pt.AddPoint_2D(float(x), float(y))
            multi.AddGeometry(pt)
    hull = multi.ConvexHull()
    ring = hull.GetGeometryRef(0) if hull.GetGeometryCount() else hull
    verts = np.array([(p[0], p[1]) for p in ring.GetPoints()[:-1]],
                     dtype="float64")
    # Normalize to counter-clockwise so the later 'cross product >= 0 means inside' test works (area via numpy, avoiding a per-vertex loop)
    area = float(np.sum(verts[:, 0] * np.roll(verts[:, 1], -1)
                        - np.roll(verts[:, 0], -1) * verts[:, 1]))
    return verts if area >= 0 else verts[::-1]


def _hull_mask(verts: np.ndarray, xs: np.ndarray, ys: np.ndarray,
               xmin: float, ymax: float, width: int, height: int,
               mesh: float) -> tuple[np.ndarray, int]:
    """Returns (raster mask, number of points falling inside the mask)."""
    gx, gy = np.meshgrid(xmin + mesh * np.arange(width, dtype="float64"),
                         ymax - mesh * np.arange(height, dtype="float64"))
    eps = 1e-6
    inside = np.ones(gx.shape, dtype=bool)
    for i in range(len(verts)):
        x1, y1 = verts[i]
        x2, y2 = verts[(i + 1) % len(verts)]
        inside &= (x2 - x1) * (gy - y1) - (y2 - y1) * (gx - x1) >= -eps
    p_in = np.ones(xs.shape, dtype=bool)
    for i in range(len(verts)):
        x1, y1 = verts[i]
        x2, y2 = verts[(i + 1) % len(verts)]
        p_in &= (x2 - x1) * (ys - y1) - (y2 - y1) * (xs - x1) >= -eps
    return inside, int(p_in.sum())


def build_hws_raster(fgb_path: Path, out_tif: Path,
                     mesh: float = 15.0) -> dict:
    """Interpolate the HWS field of ``<fgb>`` into a 15 m raster and write it to ``out_tif``.

    Returns a summary that can be written into result.json (point count / dimensions /
    cells inside the convex hull, etc.).
    """
    fgb_path = Path(fgb_path)
    out_tif = Path(out_tif)
    xs, ys, (xmin, xmax, ymin, ymax), wkt = _read_points(fgb_path)
    if xs.size == 0:
        raise RuntimeError(f"矢量输出里没有要素：{fgb_path}")

    width = int(round((xmax - xmin) / mesh)) + 1
    height = int(round((ymax - ymin) / mesh)) + 1
    bxmin = xmin - mesh / 2.0            # expand the top-left corner by half a cell → cell centres land exactly on the points
    bymax = ymax + mesh / 2.0
    bxmax = bxmin + mesh * width         # key: range = step × pixel count
    bymin = bymax - mesh * height

    gdal.Grid(str(out_tif), str(fgb_path), zfield="HWS", algorithm="linear",
              width=width, height=height,
              outputBounds=[bxmin, bymin, bxmax, bymax], outputSRS=wkt)

    ds = gdal.Open(str(out_tif), gdal.GA_Update)
    if ds is None:
        raise RuntimeError(f"gdal.Grid 未产出栅格：{out_tif}")
    gt = ds.GetGeoTransform()

    # 【S2 · 2026-10-27】GDAL version difference: gdal.Grid on the Linux server may output
    #   **south-up** (gt[5] > 0), while Windows/older GDAL is north-up (gt[5] < 0).
    #   Normalized to north-up here uniformly: reverse row order + rewrite geotransform.
    #   ⚠️ Only triggers when gt[5] > 0 ⇒ old site (Windows) behaviour unchanged.
    if gt[5] > 0:
        _band = ds.GetRasterBand(1)
        _arr = read_band(_band)                      # works without _gdal_array
        write_band(_band, _arr[::-1, :])
        _band.FlushCache()
        ds.SetGeoTransform((bxmin, float(mesh), 0.0, bymax, 0.0, -float(mesh)))
        gt = ds.GetGeoTransform()
        print(f"[raster] 已把南向上栅格归一化为北向上：origin=({gt[0]}, {gt[3]})",
              flush=True)

    if (abs(gt[1] - mesh) > 1e-6 or abs(-gt[5] - mesh) > 1e-6
            or abs(gt[0] - bxmin) > 1e-6 or abs(gt[3] - bymax) > 1e-6):
        ds = None
        raise RuntimeError(
            f"自建栅格网格不符：origin=({gt[0]}, {gt[3]}) px=({gt[1]}, {gt[5]})，"
            f"期望 origin=({bxmin}, {bymax}) px=({mesh}, {-mesh})")

    verts = _convex_hull_ring(xs, ys)
    mask, n_inside = _hull_mask(verts, xs, ys, xmin, ymax, width, height, mesh)
    if n_inside < xs.size:                # a point outside the hull = the mask is wrong
        ds = None
        raise RuntimeError(f"凸包掩膜自检失败：{xs.size - n_inside} 个点在包外")

    band = ds.GetRasterBand(1)
    arr = read_band(band)                     # works without _gdal_array
    if arr.shape != mask.shape:
        ds = None
        raise RuntimeError(f"掩膜形状 {mask.shape} 与栅格 {arr.shape} 不一致")
    arr[~mask] = FLT_MAX                  # outside the hull = nodata (consistent with the plugin semantics)
    write_band(band, arr)
    band.SetNoDataValue(FLT_MAX)
    band.FlushCache()
    ds = None

    return {
        "source": "fgb via gdal.Grid(linear) + convex-hull mask",
        "n_points": int(xs.size),
        "width": int(width),
        "height": int(height),
        "cell_size_m": float(mesh),
        "hull_cells": int(mask.sum()),
        "hull_ratio": round(float(mask.sum()) / float(mask.size), 4),
        "hull_vertices": int(len(verts)),
    }
