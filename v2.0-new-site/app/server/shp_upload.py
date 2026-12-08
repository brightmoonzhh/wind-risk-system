# -*- coding: utf-8 -*-
"""用户上传的矢量文件（SHP）解析：解压 → 读要素 → 统一到 WGS84 供前端显示。

为什么要有它
------------
用户手上有自己的小区/地块边界（SHP），希望直接贴到网站地图上、并且能拿它
当精算选区。这里的活儿就是把它变成前端能画的东西。

几个必须处理的现实问题
----------------------
1. **SHP 是一个"文件包"**：`.shp`（几何）+ `.dbf`（属性）+ `.shx`（索引）
   + `.prj`（坐标系）。少一个就白给，所以前端传的是**zip 包**。
2. **坐标系必须按 `.prj` 自动识别**：用户的文件多半是 CGCS2000 3 度带
   （EPSG:4526 之类）或者西安80，直接当经纬度画会跑到地球另一边。
   有 `.prj` 就用它；没有就**猜**（见 `_guess_srs`）。
3. **要素名**：用来在界面上显示"输入了什么"。候选字段名见 `_NAME_KEYS`，
   都没有就退回第一个字符串字段，再没有就用序号。
4. **zip 解压必须防目录穿越**：`../` 或绝对路径的成员一律拒绝，
   否则恶意 zip 能写到工作目录外面。
"""
from __future__ import annotations

import re
import shutil
import zipfile
from pathlib import Path

from osgeo import ogr, osr

#: 上传体积上限（这是个本机单用户工具，50 MB 足够放下一个街区的边界）
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
#: 解压后总大小上限（防 zip 炸弹）
MAX_EXTRACT_BYTES = 200 * 1024 * 1024
#: 最多回传多少要素（前端画得动的量；超了就截断并在提示里说明）
MAX_FEATURES = 2000
#: 单个要素最多保留多少个顶点（超过就抽稀，避免一屏几十万点）
MAX_VERTICES_PER_FEATURE = 400

#: 优先当作"要素名称"的字段名（大小写不敏感）
_NAME_KEYS = (
    "name", "名称", "名称_", "小区", "小区名", "地块", "地块名", "地名",
    "mc", "xmmc", "xqmc", "title", "label", "id", "fid", "objectid",
)


def _safe_extract(zip_path: Path, out_dir: Path) -> Path:
    """把 zip 解到 out_dir，返回找到的 .shp 路径。带目录穿越与体积防护。"""
    if not zipfile.is_zipfile(zip_path):
        raise ValueError("这不是一个有效的 zip 文件")
    out_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    shp_files: list[Path] = []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.endswith("/"):
                continue
            # 目录穿越防护：绝对路径、盘符、.. 一律拒绝
            if (name.startswith("/") or re.match(r"^[A-Za-z]:", name)
                    or ".." in name.split("/")):
                raise ValueError(f"zip 内含非法路径：{info.filename}")
            total += info.file_size
            if total > MAX_EXTRACT_BYTES:
                raise ValueError("解压后体积过大，已中止")
            target = out_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            if name.lower().endswith(".shp"):
                shp_files.append(target)
    if not shp_files:
        raise ValueError("zip 里没有找到 .shp 文件")
    # 有多个 shp 时取最大的那个（通常才是主数据）
    shp_files.sort(key=lambda p: p.stat().st_size, reverse=True)
    return shp_files[0]


def _guess_srs(lyr, shp_path: Path, wgs84: osr.SpatialReference):
    """确定源坐标系。有 .prj 就用它；否则按坐标数值猜。

    为什么要猜：用户经常只发 `.shp`（丢了 .prj），此时 GDAL 会把坐标当
    未知投影。若数值明显是"米"（比如 3.8e7），就该按 CGCS2000 3 度带来解释；
    若已经在 ±180/±90 里，就当已经是经纬度。
    """
    src = lyr.GetSpatialRef()
    if src is not None:
        src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        return src, "prj"

    ext = lyr.GetExtent()          # (minx, maxx, miny, maxy)
    ax = max(abs(ext[0]), abs(ext[1]))
    ay = max(abs(ext[2]), abs(ext[3]))
    if ax <= 180.0 and ay <= 90.0:
        src = osr.SpatialReference()
        src.ImportFromEPSG(4326)
        src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        return src, "guess-wgs84"

    # 数值像"米"：按 3 度带的带号猜中央经线（CGCS2000 3 度带 25..45 带
    # 对应 EPSG 4513..4533，荔湾在 38 带 ⇒ 4526）
    zone = int(round(ax / 1e6))
    if 25 <= zone <= 45:
        epsg = 4513 + (zone - 25)
        src = osr.SpatialReference()
        try:
            src.ImportFromEPSG(epsg)
            src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            return src, f"guess-epsg:{epsg}"
        except Exception:                                     # noqa: BLE001
            pass
    # 兜底：荔湾用的那个 3 度带
    src = osr.SpatialReference()
    src.ImportFromEPSG(4526)
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return src, "guess-epsg:4526(兜底)"


def _pick_name_field(lyr) -> str | None:
    defn = lyr.GetLayerDefn()
    names = []
    for i in range(defn.GetFieldCount()):
        fd = defn.GetFieldDefn(i)
        if fd.GetType() in (ogr.OFTString, ogr.OFTWideString):
            names.append(fd.GetName())
    if not names:
        return None
    low = {n.lower(): n for n in names}
    for key in _NAME_KEYS:
        if key in low:
            return low[key]
    return names[0]                       # 没有候选就用第一个字符串字段


def _thin(ring: list, limit: int) -> list:
    """顶点太多时等间隔抽稀（保留首尾）。"""
    n = len(ring)
    if n <= limit:
        return ring
    step = n / float(limit)
    out = [ring[int(i * step)] for i in range(limit)]
    if out[0] != ring[0]:
        out.insert(0, ring[0])
    if out[-1] != ring[-1]:
        out.append(ring[-1])
    return out


def _geom_to_rings(geom, ct, thin: int) -> list[list[list[float]]]:
    """任意几何 → WGS84 的多边形环列表（只取外环，够界面显示用）。"""
    rings: list[list[list[float]]] = []
    if geom is None or geom.IsEmpty():
        return rings
    gname = ogr.GeometryTypeToName(geom.GetGeometryType())
    polys = []
    if "Polygon" in gname:
        polys = [geom]
    elif "MultiPolygon" in gname or "GeometryCollection" in gname:
        for i in range(geom.GetGeometryCount()):
            sub = geom.GetGeometryRef(i)
            if sub is not None and "Polygon" in ogr.GeometryTypeToName(
                    sub.GetGeometryType()):
                polys.append(sub)
    elif "LineString" in gname:
        polys = [geom]                     # 线也当"环"画出来
    for poly in polys:
        raw = poly.GetGeometryRef(0) if "Polygon" in ogr.GeometryTypeToName(
            poly.GetGeometryType()) else poly
        if raw is None:
            continue
        pts = []
        for i in range(raw.GetPointCount()):
            x, y = raw.GetX(i), raw.GetY(i)
            try:
                if ct is not None:
                    x, y, _ = ct.TransformPoint(x, y)
            except Exception:                                 # noqa: BLE001
                continue
            pts.append([round(x, 7), round(y, 7)])
        if len(pts) >= 3:
            rings.append(_thin(pts, thin))
    return rings


def parse_zip(zip_path: Path, work_dir: Path) -> dict:
    """解析上传的 zip，返回 {ok, name_field, n_features, features, ...}。

    features 里每个要素是 {name, rings, bbox}；rings 为 WGS84 经纬度环。
    坐标一律用 **WGS84** 输出，前端再按底图做 GCJ 偏移（与风场同一套机制），
    这样"上传的边界"与"风场/建筑"天然对齐。
    """
    extract_dir = work_dir / "extract"
    if extract_dir.exists():
        shutil.rmtree(extract_dir, ignore_errors=True)
    shp = _safe_extract(zip_path, extract_dir)

    ds = ogr.Open(str(shp))
    if ds is None:
        raise ValueError(f"打不开 shp：{shp.name}")
    lyr = ds.GetLayer(0)

    wgs84 = osr.SpatialReference()
    wgs84.ImportFromEPSG(4326)
    wgs84.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    src, how = _guess_srs(lyr, shp, wgs84)
    ct = None
    if not src.IsSame(wgs84):
        ct = osr.CoordinateTransformation(src, wgs84)

    name_field = _pick_name_field(lyr)
    feats = []
    n_total = 0
    for feat in lyr:
        n_total += 1
        if len(feats) >= MAX_FEATURES:
            continue
        rings = _geom_to_rings(feat.GetGeometryRef(), ct,
                               MAX_VERTICES_PER_FEATURE)
        if not rings:
            continue
        if name_field:
            nm = feat.GetField(name_field)
        else:
            nm = None
        if nm is None or str(nm).strip() == "":
            nm = f"要素 {n_total}"
        xs = [p[0] for r in rings for p in r]
        ys = [p[1] for r in rings for p in r]
        feats.append({"name": str(nm), "rings": rings,
                      "bbox": [min(xs), min(ys), max(xs), max(ys)]})
    extra = ds.GetLayerCount()
    ds = None

    if not feats:
        raise ValueError("文件里没有可显示的要素（点要素无法铺到地图上）")
    return {
        "ok": True,
        "file": shp.name,
        "crs_detected": how,
        "name_field": name_field,
        "n_features_total": n_total,
        "n_features": len(feats),
        "truncated": n_total > len(feats),
        "n_layers": extra,
        "features": feats,
    }
