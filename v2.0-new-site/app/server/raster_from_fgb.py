"""由 URock 的矢量输出自建 HWS 栅格 —— 替代插件的 TIN 栅格化。

为什么需要它
------------
URock 插件在 ``saveData.saveBasicOutputs`` 里为每个输出高度写 3 张栅格
（WS/HWS/VWS），做法是：

1. ``native:orderbyexpression``，表达式 ``randf(0,1)`` —— 把 58 万个格点
   **随机洗牌**（插件作者注释说是为了让 TIN "更快、总能收敛"）；
2. ``qgis:tininterpolation`` —— QGIS 自带 TIN 插值；
3. ``gdal:rasterize`` ×2 + ``gdal:rastercalculator`` —— 建筑掩膜。

两个后果，都实测过：

* **耗时不可预测**：随机洗牌让这一步的运行时间变成抽签。180° 三张栅格共
  4 min 47 s；150° 的 HWS 那一张跑了 **2 h 25 min 仍无任何产出**（该档最后
  靠本模块抢回）。
* **斜向档必然踩坑**：URock 把计算域旋转到风向对齐，所以斜向档（如 150°）
  的点云在世界坐标里是**菱形**，而栅格是轴对齐 15 m 格网 —— 菱形外的
  "空白格"占 ~46%，TIN 要在这些没有任何数据的地方插值。
  轴向档（0/90/180/270）点云正好铺满矩形，所以从不暴露这个问题。

本模块用 GDAL 自己的 Delaunay 线性插值（``gdal.Grid``，C++ 实现，几秒完成）
做同一件数学上的事，并用**凸包掩膜**保证"没有数据的地方就是 nodata"。

等效性（180° 档实测，脚本 ``app/work/crop_test/grid_equiv.py``）
--------------------------------------------------------------
与插件栅格推出的生产产物 ``viz/grid.grd`` 逐格比较：

* 共同有值格 **449,221**：最大差 **9.5e-07 m/s**，p99 = 0，差 > 1e-6 的 0 格；
* 掩膜差异 **51 格（0.0088%）**：插件栅格自身的空洞被补上值；
* hws_max / 阵风最大完全一致，hws_mean 3.71579 → 3.71582。

180° 是轴向档，格心与格点重合（栅格 = 逐点取值），所以那一条验证的是
"读写/掩膜/导出"整条链路的等效性；斜向档的插值由 GDAL 的 Delaunay 线性
插值完成，与 QGIS 的 TIN 线性插值在数学上是同一个分段线性曲面。

踩过的坑（务必保留）
--------------------
插件 ``saveData.saveRasterFile`` 的 extent 约定在 y 方向给出的是 ``height+1``
行的范围（所以插件栅格比数据多一行，且那一行全是 nodata）。若照抄那组 bounds
却只给 ``height`` 行，``gdal.Grid`` 会把像元拉成 13260/883 ≈ 15.017 m，
**整张栅格逐行错位** —— 实测会伪造出最大 13 m/s 的假偏差。
因此这里改成"先定左上角与 15 m 步长，再乘行列数"，并对结果做断言。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from osgeo import gdal, ogr
try:
    from .gdal_np import read_band, write_band   # 包内导入
except ImportError:                        # 直接以脚本方式运行（cwd=app/server）
    from gdal_np import read_band, write_band

#: 与插件栅格完全相同的 nodata 取值（float32 极大值），下游代码按它判无效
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
    """点云凸包（逆时针），返回顶点数组。

    性能说明（2026-09-28 实测，591,744 点）：
      逐点 `ogr.Geometry(wkbPoint)` + `AddGeometry` 要 **1.52 s**（59 万个 Python
      对象）；改成**自己拼一个 MultiPoint 的 WKB 一次构造**后只要 **0.35 s**，
      顶点结果逐位一致（27 个顶点）。
    """
    n = xs.size
    # WKB MultiPoint：byteOrder(1) + type(4, =4) + numPoints(4, =n) + n × PointWKB(21)
    header = (np.array([1], dtype="<u1").tobytes()
              + np.array([4], dtype="<u4").tobytes()
              + np.array([n], dtype="<u4").tobytes())
    pts = np.empty((n, 21), dtype="u1")
    pts[:, 0] = 1                                     # 每个点：little endian
    pts[:, 1:5] = np.frombuffer(np.array([1], dtype="<u4").tobytes(), dtype="u1")
    pts[:, 5:13] = np.ascontiguousarray(xs, dtype="<f8").view("u1").reshape(n, 8)
    pts[:, 13:21] = np.ascontiguousarray(ys, dtype="<f8").view("u1").reshape(n, 8)
    multi = ogr.CreateGeometryFromWkb(header + pts.tobytes())
    if multi is None:                     # WKB 组装失败 → 退回逐点构造（保证可用）
        multi = ogr.Geometry(ogr.wkbMultiPoint)
        for x, y in zip(xs, ys):
            pt = ogr.Geometry(ogr.wkbPoint)
            pt.AddPoint_2D(float(x), float(y))
            multi.AddGeometry(pt)
    hull = multi.ConvexHull()
    ring = hull.GetGeometryRef(0) if hull.GetGeometryCount() else hull
    verts = np.array([(p[0], p[1]) for p in ring.GetPoints()[:-1]],
                     dtype="float64")
    # 统一成逆时针，后面才能用"叉积 >= 0 即在内部"（用 numpy 求面积，避免逐顶点循环）
    area = float(np.sum(verts[:, 0] * np.roll(verts[:, 1], -1)
                        - np.roll(verts[:, 0], -1) * verts[:, 1]))
    return verts if area >= 0 else verts[::-1]


def _hull_mask(verts: np.ndarray, xs: np.ndarray, ys: np.ndarray,
               xmin: float, ymax: float, width: int, height: int,
               mesh: float) -> tuple[np.ndarray, int]:
    """返回（栅格掩膜, 落在掩膜内的点数）。"""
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
    """把 ``<fgb>`` 的 HWS 字段插值成 15 m 栅格，写到 ``out_tif``。

    返回一份可写进 result.json 的摘要（点数 / 尺寸 / 凸包内格数等）。
    """
    fgb_path = Path(fgb_path)
    out_tif = Path(out_tif)
    xs, ys, (xmin, xmax, ymin, ymax), wkt = _read_points(fgb_path)
    if xs.size == 0:
        raise RuntimeError(f"矢量输出里没有要素：{fgb_path}")

    width = int(round((xmax - xmin) / mesh)) + 1
    height = int(round((ymax - ymin) / mesh)) + 1
    bxmin = xmin - mesh / 2.0            # 左上角外扩半格 → 格心正好落在格点上
    bymax = ymax + mesh / 2.0
    bxmax = bxmin + mesh * width         # 关键：range = 步长 × 像元数
    bymin = bymax - mesh * height

    gdal.Grid(str(out_tif), str(fgb_path), zfield="HWS", algorithm="linear",
              width=width, height=height,
              outputBounds=[bxmin, bymin, bxmax, bymax], outputSRS=wkt)

    ds = gdal.Open(str(out_tif), gdal.GA_Update)
    if ds is None:
        raise RuntimeError(f"gdal.Grid 未产出栅格：{out_tif}")
    gt = ds.GetGeoTransform()

    # 【S2 · 2026-10-27】GDAL 版本差异：Linux 服务器上的 gdal.Grid 可能输出
    #   **南向上**（gt[5] > 0），而 Windows/旧 GDAL 是北向上（gt[5] < 0）。
    #   这里统一归一化成北向上：翻转行序 + 重写 geotransform。
    #   ⚠️ 只在 gt[5] > 0 时触发 ⇒ 旧站（Windows）行为不变。
    if gt[5] > 0:
        _band = ds.GetRasterBand(1)
        _arr = read_band(_band)                      # 无 _gdal_array 兼容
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
    if n_inside < xs.size:                # 有点落在凸包外 = 掩膜算错了
        ds = None
        raise RuntimeError(f"凸包掩膜自检失败：{xs.size - n_inside} 个点在包外")

    band = ds.GetRasterBand(1)
    arr = read_band(band)                     # 无 _gdal_array 兼容
    if arr.shape != mask.shape:
        ds = None
        raise RuntimeError(f"掩膜形状 {mask.shape} 与栅格 {arr.shape} 不一致")
    arr[~mask] = FLT_MAX                  # 凸包外 = nodata（与插件语义一致）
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
