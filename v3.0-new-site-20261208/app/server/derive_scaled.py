"""Derive an arbitrary wind-speed tier from a reference-speed tier — the URock wind field is strictly linear in reference wind speed (`DEV_GUIDE` §5.4).

Why this works
--------------
URock's initial wind field is laid down linearly in **reference wind speed**
(in the plugin source it is exactly ``speedAtCanopyHeight = V_ref × log(...)``);
the solver performs a mass-conservation iteration with no nonlinear term in
the reference wind speed. Measured (2 m/s vs 10 m/s, per-cell ratio):

* Mean ratio **0.20001** (expected 0.2), CV **1.62%**, least-squares slope
  **0.9997**, intercept 0.00021 m/s, spatial-block CV 0.03% — **linearity holds exactly**.

So the library stores only one 10 m/s reference tier per wind direction; other
speeds are derived by scaling in this module: results in seconds instead of
another 30-minute URock run.

How to derive
-------------
1. Multiply the reference tier's ``z1_5/urock_outputHWS.tif`` per pixel by
   ``speed / ref_speed`` (the nodata sentinel 3.4e38 and non-finite values are
   kept as-is);
2. Re-export the frontend artifacts from the scaled raster with the **production
   code** ``gdal_ops.export_cell_grid`` (``viz/grid.grd`` + metadata + stats;
   building mask, gap filling and gust-factor conventions are exactly the same).

Thus all existing endpoints (``/grid``, ``/gridmeta``, ``/legend``, ``/meta``,
``/gridpng``, ``/sample`` …) and the frontend rendering logic need no changes at
all — the derived tier's artifacts are physically already scaled.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

import gdal_ops                                              # noqa: E402
from osgeo import gdal                                       # noqa: E402
try:
    from .gdal_np import read_band, write_band   # works without _gdal_array (S4)
except ImportError:
    from gdal_np import read_band, write_band

gdal.UseExceptions()

#: nodata consistent with the plugin/production pipeline (float32 maximum value)
FLT_MAX = 3.4028234663852886e+38


def scale_hws_tif(ref_hws_tif: Path, dst_tif: Path, scale: float) -> dict:
    """Multiply the reference tier's HWS raster per pixel by ``scale`` and write a new GeoTIFF on the same grid and projection."""
    src = gdal.Open(str(ref_hws_tif))
    if src is None:
        raise RuntimeError(f"打不开参考档栅格：{ref_hws_tif}")
    band = src.GetRasterBand(1)
    arr = read_band(band).astype("float64")
    nodata = band.GetNoDataValue()
    gt = src.GetGeoTransform()
    proj = src.GetProjection()
    nx, ny = src.RasterXSize, src.RasterYSize

    valid = np.isfinite(arr)
    if nodata is not None:
        valid &= (arr != nodata)
    out = arr.copy()
    out[valid] = arr[valid] * float(scale)

    dst_tif.parent.mkdir(parents=True, exist_ok=True)
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(str(dst_tif), nx, ny, 1, gdal.GDT_Float32)
    if ds is None:
        raise RuntimeError(f"无法创建缩放后的栅格：{dst_tif}")
    ds.SetGeoTransform(gt)
    ds.SetProjection(proj)
    ob = ds.GetRasterBand(1)
    write_band(ob, out.astype("float32"))
    if nodata is not None:
        ob.SetNoDataValue(float(nodata))
    ob.FlushCache()
    ds = None
    src = None
    return {"nx": nx, "ny": ny, "n_valid_scaled": int(valid.sum()),
            "nodata": None if nodata is None else float(nodata)}


def derive_scaled_run(ref_hws_tif: Path, out_dir: Path, speed: float,
                      ref_speed: float, buildings_fgb: Path,
                      gust_factor: float = 1.5) -> dict:
    """Generate a tier of artifacts with 'wind speed = speed' in ``out_dir``.

    Returns ``{"scale", "elapsed_s", "artifacts", "record"}``; the ``artifacts``
    fields stay isomorphic to a real URock job's ``result["artifacts"]`` (hws_tif /
    grid_grd / grid_meta / grid_stats / z_dir …), so the frontend and the
    endpoints need not tell the two apart.
    """
    t0 = time.time()
    ref_speed = float(ref_speed)
    scale = float(speed) / ref_speed
    out_dir = Path(out_dir)
    zdir = out_dir / "z1_5"
    dst_tif = zdir / "urock_outputHWS.tif"

    info = scale_hws_tif(Path(ref_hws_tif), dst_tif, scale)

    out_prefix = out_dir / "viz" / "grid"
    meta = gdal_ops.export_cell_grid(dst_tif, Path(buildings_fgb), out_prefix,
                                     gust_factor=gust_factor)

    bmeta = Path(buildings_fgb).parent / "buildings_3d.bld.json"
    artifacts = {
        "hws_tif": str(dst_tif),
        "z_dir": "z1_5",
        "grid_grd": str(out_prefix.with_suffix(".grd")),
        "grid_meta": str(out_prefix.with_suffix(".grd.json")),
        "grid_stats": meta.get("stats"),
    }
    if bmeta.exists():
        artifacts["buildings_3d"] = str(bmeta)

    record = {
        "method": "linear_scale_from_reference",
        "basis": "URock 风场对参考风速严格线性（DEV_GUIDE §5.4：比值 0.20001 / CV 1.62% / 斜率 0.9997）",
        "speed": float(speed),
        "reference_speed": ref_speed,
        "scale": scale,
        "source_hws_tif": str(ref_hws_tif),
        "raster": info,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (out_dir / "derived_from.json").write_text(
        json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"scale": scale, "elapsed_s": round(time.time() - t0, 1),
            "artifacts": artifacts, "meta": meta, "record": record}
