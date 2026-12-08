# -*- coding: utf-8 -*-
"""`processing` 的最小替身 —— 让 URock 引擎脱离 QGIS 运行。

为什么需要
----------
`saveData.py` 模块级写了 `import processing`（QGIS 的 Processing 框架），
所以哪怕函数体永远不执行，**import 本身就会失败**：没有 QGIS 就没有这个模块。

本替身做什么
------------
只提供一个同名模块，使 import 通过。真正用到 `processing.run()` 的只有
`saveData.interp_vec_to_rast()`，而它**只在 `saveRaster=True` 时被调用**
（见 saveData.py:160 `if saveRaster:`）。LIWANwind 的管线一律设
`SAVE_RASTER=False`（插件栅格化被关闭，改由我们自己的
`raster_from_fgb.py` 用 gdal.Grid 自建），因此这些调用不会发生。

所以这里**故意不实现**那些算法，一旦被调用就抛出明确错误 ——
这样如果将来有人打开了 saveRaster，会立刻看到清晰提示，
而不是拿到一个"看起来能用但结果不对"的静默替身。

将来如果确实需要在独立环境里保留插件的栅格化，再把
`interp_vec_to_rast()` 里的 5 个算法逐个用 GDAL/numpy 实现（工作量已评估：
4 个是直接映射，只有 `qgis:tininterpolation` 需要用 gdal.Grid linear 复刻）。
"""
from __future__ import annotations

__all__ = ["run", "Processing"]

#: 未实现的算法（一旦被调用就报错，附带替代方案）
_UNSUPPORTED = {
    "native:orderbyexpression":
        "打乱点序。对 LINEAR 的 Delaunay 插值结果无影响，可用 numpy 随机排列替代。",
    "qgis:tininterpolation":
        "TIN（Delaunay）线性插值。可用 gdal.Grid(algorithm='linear') 复刻；"
        "本项目已有 app/server/raster_from_fgb.py 的同类实现可参考。",
    "gdal:rasterize":
        "矢量栅格化。可用 gdal.Rasterize / gdal.RasterizeLayer 直接替代。",
    "gdal:rastercalculator":
        "栅格计算器。公式 ((A==-9999)+(A<z))*((B==-9999)+(B<z))*C 是纯逐像元运算，"
        "用 numpy 数组运算可精确复刻。",
}


def run(algorithm: str, parameters: dict | None = None, *args, **kwargs):
    """占位实现：本项目管线不会走到这里。"""
    hint = _UNSUPPORTED.get(algorithm, "未评估替代方案")
    raise NotImplementedError(
        f"LIWANwind 独立引擎未实现 QGIS 算法 {algorithm!r}。\n"
        f"  原因：本管线固定 SAVE_RASTER=False，插件的栅格化路径不会执行。\n"
        f"  若确实需要，替代思路：{hint}")


class Processing:                                        # noqa: N801
    """占位类：QGIS 的 `processing.core.Processing` 同名替代。"""

    @staticmethod
    def initialize(*args, **kwargs):
        raise NotImplementedError(
            "LIWANwind 独立引擎不需要 QGIS Processing 框架。")
