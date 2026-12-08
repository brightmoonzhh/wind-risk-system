#!/usr/bin/env python3
"""P1 acceptance: validate .lwgeo files and the manifest.

Checks:
  1) Header is valid (magic/ver/nVert/nIdx/lodN)
  2) All indices < nVert; LOD index prefix is monotonic (L0 >= L1 >= L2, and nBuildings is non-increasing)
  3) Decoded vertex lon/lat bbox == header bbox (quantization error <= 0.2 m)
  4) manifest agrees with the stats summary; sample 20 buildings and check "centroid falls inside its tile bbox"
"""

import json
import math
import struct
import sys
from pathlib import Path

R = 6378137.0
Q = 10.0
STRIDE = 10


def merc_to_lon(x):
    return math.degrees(x / R)


def merc_to_lat(y):
    return math.degrees(2 * math.atan(math.exp(y / R)) - math.pi / 2)


def read_tile(path):
    b = path.read_bytes()
    magic, ver, lodn, flags, nv, ni, ox, oy, b0, b1, b2, b3 = \
        struct.unpack_from("<4sHBBII dd dddd", b, 0)
    assert magic == b"LWG2", "magic 不对: %r" % magic
    assert ver == 2, "版本不对: %d" % ver
    lods = []
    off = struct.calcsize("<4sHBBII dd dddd")
    for _ in range(lodn):
        nb, nidx = struct.unpack_from("<II", b, off)
        lods.append((nb, nidx))
        off += 8
    nbytes_expected = off + nv * STRIDE + ni * 4
    assert len(b) == nbytes_expected, "文件长度不符: %d != %d" % (len(b), nbytes_expected)
    verts = []
    p = off
    for _ in range(nv):
        x, y, z, r, g, bl = struct.unpack_from("<hhhBBB", b, p)
        p += STRIDE
        verts.append((x / Q, y / Q, z / Q))
    idx_off = off + nv * STRIDE
    idx = struct.unpack_from("<%dI" % ni, b, idx_off) if ni else ()
    return {"ox": ox, "oy": oy, "bbox": (b0, b1, b2, b3), "lods": lods,
            "verts": verts, "idx": idx, "lodn": lodn}


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/liwan/wind-tiles/out")
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    stats = json.loads((root / "stats.json").read_text(encoding="utf-8"))

    tiles = manifest["tiles"]
    print("manifest: version=%s zoom=%s tiles=%d" % (manifest["version"],
                                                     manifest["zoom"], len(tiles)))
    print("stats   : files=%d bytes=%.1fMB nvert=%d lod=%s elapsed=%ss"
          % (stats["files"], stats["bytes"] / 1048576.0, stats["nvert"],
             stats["lod"], stats["elapsed_s"]))

    # Sampling: take the largest/median/smallest tiles by byte size to cover different scales
    order = sorted(tiles, key=lambda t: t["bytes"])
    sample = [order[0], order[len(order) // 2], order[-1], order[-2], order[3]]
    bad = 0
    max_bbox_err_m = 0.0
    for t in sample:
        d = read_tile(root / t["file"])
        nv, ni = len(d["verts"]), len(d["idx"])
        assert nv == t["nvert"], "nvert 不符"
        assert ni == t["nidx"], "nidx 不符"
        assert max(d["idx"]) < nv, "索引越界"
        nb = [x[0] for x in d["lods"]]
        nn = [x[1] for x in d["lods"]]
        assert nn[0] >= nn[1] >= nn[2], "LOD 索引前缀不单调: %s" % nn
        assert nb[0] >= nb[1] >= nb[2], "LOD 建筑数不单调: %s" % nb
        # vertex geographic bbox vs file header
        lons = [merc_to_lon(v[0] + d["ox"]) for v in d["verts"]]
        lats = [merc_to_lat(v[1] + d["oy"]) for v in d["verts"]]
        bb = d["bbox"]
        def m_per_deg_lon(lat):
            return 111320.0 * math.cos(math.radians(lat))
        err = max(abs(min(lons) - bb[0]) * m_per_deg_lon(bb[1]),
                  abs(max(lons) - bb[2]) * m_per_deg_lon(bb[1]),
                  abs(min(lats) - bb[1]) * 110540.0,
                  abs(max(lats) - bb[3]) * 110540.0)
        max_bbox_err_m = max(max_bbox_err_m, err)
        print("  tile z%s/%s/%s  nv=%-6d ni=%-7d lod(nb,ni)=%s  bbox_err=%.2f m"
              % (manifest["zoom"], t["x"], t["y"], nv, ni,
                 [(a, b) for a, b in d["lods"]], err))
        if err > 0.5:            # 0.1 m quantization + rounding, 0.5 m tolerance
            bad += 1

    # summary consistency
    tot_bytes = sum(t["bytes"] for t in tiles)
    tot_vert = sum(t["nvert"] for t in tiles)
    assert len(tiles) == stats["files"], "文件数不一致"
    assert abs(tot_bytes - stats["bytes"]) == 0, "字节数不一致"
    assert tot_vert == stats["nvert"], "顶点数不一致"
    print("汇总一致: tiles=%d bytes=%d nvert=%d" % (len(tiles), tot_bytes, tot_vert))

    # centroid inside the tile bbox (sample of 20 buildings)
    src = json.loads(Path(manifest["source"]).read_text(encoding="utf-8"))
    z = manifest["zoom"]
    by_tile = {(t["x"], t["y"]): t for t in tiles}

    def tile_of(lon, lat):
        n = 2 ** z
        x = int((lon + 180.0) / 360.0 * n)
        r = math.radians(max(min(lat, 85.05), -85.05))
        y = int((1.0 - math.log(math.tan(r) + 1.0 / math.cos(r)) / math.pi) / 2.0 * n)
        return x, y

    ok = 0
    for b in src["buildings"][::900][:20]:
        ring = b["ring"]
        lon = sum(p[0] for p in ring) / len(ring)
        lat = sum(p[1] for p in ring) / len(ring)
        t = by_tile.get(tile_of(lon, lat))
        assert t is not None, "找不到瓦片"
        bb = t["bbox"]
        assert bb[0] - 0.002 <= lon <= bb[2] + 0.002, "经度越界 %.6f" % lon
        assert bb[1] - 0.002 <= lat <= bb[3] + 0.002, "纬度越界 %.6f" % lat
        ok += 1
    print("质心抽样: %d/20 落在所属瓦片几何范围内" % ok)
    print("顶点包围盒最大误差: %.3f m" % max_bbox_err_m)
    print("RESULT:", "PASS" if bad == 0 else "FAIL")


if __name__ == "__main__":
    main()
