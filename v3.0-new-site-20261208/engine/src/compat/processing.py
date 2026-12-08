# -*- coding: utf-8 -*-
"""Minimal stand-in for `processing` — lets the URock engine run without QGIS.

Why this is needed
------------------
`saveData.py` has a module-level `import processing` (QGIS's Processing framework),
so even though the function bodies never execute, **the import itself fails**: there is
no such module without QGIS.

What this stand-in does
------------------------
It only provides a module of the same name so the import succeeds. The only real consumer
of `processing.run()` is `saveData.interp_vec_to_rast()`, and that is **called only when
`saveRaster=True`** (see saveData.py:160 `if saveRaster:`). The LIWANwind pipeline always
sets `SAVE_RASTER=False` (the plugin's rasterization is turned off and replaced by our own
`raster_from_fgb.py` using gdal.Grid), so these calls never happen.

So the algorithms are **deliberately not implemented** here; any call raises an explicit
error — thus if someone ever turns saveRaster on, they immediately see a clear message
instead of getting a silent stand-in that "looks usable but gives wrong results".

If the plugin's rasterization ever really has to be kept in a standalone environment, then
implement the 5 algorithms in `interp_vec_to_rast()` one by one with GDAL/numpy (effort
already assessed: 4 are direct mappings, only `qgis:tininterpolation` needs to be
replicated with gdal.Grid linear).
"""
from __future__ import annotations

__all__ = ["run", "Processing"]

#: unimplemented algorithms (raise as soon as they are called, with an alternative suggested)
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
    """Placeholder implementation: this project's pipeline never gets here."""
    hint = _UNSUPPORTED.get(algorithm, "未评估替代方案")
    raise NotImplementedError(
        f"LIWANwind 独立引擎未实现 QGIS 算法 {algorithm!r}。\n"
        f"  原因：本管线固定 SAVE_RASTER=False，插件的栅格化路径不会执行。\n"
        f"  若确实需要，替代思路：{hint}")


class Processing:                                        # noqa: N801
    """Placeholder class: same-name replacement for QGIS's `processing.core.Processing`."""

    @staticmethod
    def initialize(*args, **kwargs):
        raise NotImplementedError(
            "LIWANwind 独立引擎不需要 QGIS Processing 框架。")
