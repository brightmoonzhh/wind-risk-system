"""GDAL band → numpy reader that **does not depend on `_gdal_array`** (S2 · 2026-10-27).

Background
----------
The server venv's `osgeo` is the pip binding of GDAL **3.4.1**, but it **ships without `_gdal_array`**
(`from osgeo import gdal_array` → `ModuleNotFoundError: No module named '_gdal_array'`).
So `band.ReadAsArray()` is entirely unavailable, yet the legacy site's `raster_from_fgb` / `gdal_ops`
use it in 6 places in total.

Approach
--------
`band.ReadRaster()` is a pure SWIG interface (no numpy bridge) and returns `bytes`;
`np.frombuffer` restores the 2D array — **numerically bit-identical**, just without the C-layer conversion.

Usage: `from gdal_np import read_band; arr = read_band(band)`
  or `read_band(band, col, row, 1, 1)` (equivalent to `ReadAsArray(col,row,1,1)`)
"""

from __future__ import annotations

import numpy as np

# GDALDataType → numpy dtype (only the ones actually used)
_DTYPE = {
    1: "u1",    # GDT_Byte
    2: "u2",    # GDT_UInt16
    3: "i2",    # GDT_Int16
    4: "u4",    # GDT_UInt32
    5: "i4",    # GDT_Int32
    6: "f4",    # GDT_Float32
    7: "f8",    # GDT_Float64
}


def read_band(band, xoff: int = 0, yoff: int = 0,
              nx: int | None = None, ny: int | None = None):
    """Read a band as a 2D numpy array (drop-in equivalent of `ReadAsArray`)."""
    if nx is None:
        nx = band.XSize
    if ny is None:
        ny = band.YSize
    buf = band.ReadRaster(int(xoff), int(yoff), int(nx), int(ny),
                          int(nx), int(ny), band.DataType)
    if buf is None:
        raise RuntimeError("band.ReadRaster 返回空（GDAL 读失败）")
    dt = _DTYPE.get(int(band.DataType), "f8")
    return np.frombuffer(buf, dtype=dt).reshape(int(ny), int(nx))


def write_band(band, arr, xoff: int = 0, yoff: int = 0) -> None:
    """Write a 2D numpy array into a band (drop-in equivalent of `WriteArray`, also without `_gdal_array`)."""
    dt = _DTYPE.get(int(band.DataType), "f8")
    a = np.ascontiguousarray(np.asarray(arr).astype(dt, copy=False))
    ny, nx = a.shape[:2]
    band.WriteRaster(int(xoff), int(yoff), int(nx), int(ny), a.tobytes(),
                     buf_xsize=int(nx), buf_ysize=int(ny),
                     buf_type=band.DataType)
