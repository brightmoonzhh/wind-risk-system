"""由参考风速档派生任意风速档 —— URock 风场对参考风速严格线性（`DEV_GUIDE` §5.4）。

为什么可以这么做
----------------
URock 的初始风场是按**参考风速**线性铺进去的（插件源码里就是
``speedAtCanopyHeight = V_ref × log(...)``），求解器做的是质量守恒迭代，
对参考风速没有非线性项。实测（2 m/s vs 10 m/s，逐格比值）：

* 比值均值 **0.20001**（期望 0.2），CV **1.62%**，最小二乘斜率 **0.9997**，
  截距 0.00021 m/s，空间分块 CV 0.03% —— **线性精确成立**。

因此库里每个风向只存一份 10 m/s 的参考档，其它风速用本模块缩放派生：
几秒钟出结果，不必再跑 30 分钟的 URock。

怎么派生
--------
1. 把参考档的 ``z1_5/urock_outputHWS.tif`` 逐像元乘 ``speed / ref_speed``
   （nodata 哨兵 3.4e38 与非有限值原样保留）；
2. 用**生产代码** ``gdal_ops.export_cell_grid`` 从缩放后的栅格重新导出前端产物
   （``viz/grid.grd`` + 元信息 + 统计，建筑掩膜、缺隙填补、阵风因子口径完全一致）。

这样所有既有接口（``/grid``、``/gridmeta``、``/legend``、``/meta``、``/gridpng``、
``/sample`` …）与前端渲染逻辑都不需要改一行 —— 派生档的产物在物理上就是缩放好的。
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
    from .gdal_np import read_band, write_band   # 无 _gdal_array 兼容（S4）
except ImportError:
    from gdal_np import read_band, write_band

gdal.UseExceptions()

#: 与插件/生产管线一致的 nodata（float32 极大值）
FLT_MAX = 3.4028234663852886e+38


def scale_hws_tif(ref_hws_tif: Path, dst_tif: Path, scale: float) -> dict:
    """把参考档的 HWS 栅格逐像元乘 ``scale``，写成同网格同投影的新 GeoTIFF。"""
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
    """在 ``out_dir`` 里生成一份"风速 = speed"的档位产物。

    返回 ``{"scale", "elapsed_s", "artifacts", "record"}``；``artifacts`` 的字段与
    真实 URock 任务的 ``result["artifacts"]`` 保持同构（hws_tif / grid_grd /
    grid_meta / grid_stats / z_dir …），前端与接口无需区分两者。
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
