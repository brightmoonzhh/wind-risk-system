"""GDAL 波段 → numpy 的**无 `_gdal_array` 依赖**读取层（S2 · 2026-10-27）。

背景
----
服务器 venv 里的 `osgeo` 是 GDAL **3.4.1** 的 pip 绑定，但**没有带 `_gdal_array`**
（`from osgeo import gdal_array` → `ModuleNotFoundError: No module named '_gdal_array'`）。
于是 `band.ReadAsArray()` 全部不可用，而旧站的 `raster_from_fgb` / `gdal_ops`
一共 6 处用到它。

做法
----
`band.ReadRaster()` 是纯 SWIG 接口（不需要 numpy 桥），返回 `bytes`；
用 `np.frombuffer` 还原成 2D 数组 —— **数值逐位等价**，只是少了 C 层转换。

用法：`from gdal_np import read_band; arr = read_band(band)`
  或 `read_band(band, col, row, 1, 1)`（等价 `ReadAsArray(col,row,1,1)`）
"""

from __future__ import annotations

import numpy as np

# GDALDataType → numpy dtype（只列实际用到的）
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
    """读波段为 2D numpy 数组（`ReadAsArray` 的等价替身）。"""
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
    """把 2D numpy 数组写进波段（`WriteArray` 的等价替身，同样不需要 `_gdal_array`）。"""
    dt = _DTYPE.get(int(band.DataType), "f8")
    a = np.ascontiguousarray(np.asarray(arr).astype(dt, copy=False))
    ny, nx = a.shape[:2]
    band.WriteRaster(int(xoff), int(yoff), int(nx), int(ny), a.tobytes(),
                     buf_xsize=int(nx), buf_ysize=int(ny),
                     buf_type=band.DataType)
