#!/usr/bin/env python3
"""P1: bake buildings_3d.bld.json into building tiles for WebGL (.lwgeo, v2).

**v2 vs v1**: geometry is no longer stored once per LOD. Each tile stores a single mesh,
buildings are sorted by "mass score" descending, and LOD = **index prefix length**:
    score = max(area/50, height/8)
    L0 = all; L1 = score >= 1; L2 = score >= 4
To draw LOD k the client only needs drawElements(count = lodIdx[k]).
Size thus drops from 78.5 MB to about 1/3, and file count from 3337 to 233.

Usage:
    python3 bake_buildings.py --input <buildings_3d.bld.json> --out <dir> [--zoom 16]

Header (little endian):
    magic 4s "LWG2" | ver u16=2 | lodN u8 | flags u8
    nVert u32 | nIdx u32
    originX f64 | originY f64                       mercator meters, tile lower-left corner
    bboxLonMin f32 | bboxLatMin f32 | bboxLonMax f32 | bboxLatMax f32   (actual geometry extent)
    lodN × (nBuildings u32, nIdx u32)
Vertices (stride 10B): int16 x, int16 y, int16 z (0.1 m, relative to origin), uint8 r,g,b
Indices: uint32
"""

import argparse
import hashlib
import json
import math
import struct
import time
from pathlib import Path

R = 6378137.0
MAGIC = b"LWG2"
VER = 2
STRIDE = 10
Q = 10.0
SUN_AZ = math.radians(200.0)
SUN_X, SUN_Y = math.sin(SUN_AZ), math.cos(SUN_AZ)
LOD_RULES = [(1.0, "score>=1  (area>=600m2 or h>=15m)"),
             (3.3, "score>=3.3 (area>=2000m2 or h>=50m)")]


def merc(lon, lat):
    return (R * math.radians(lon),
            R * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)))


def tile_of(lon, lat, z):
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    r = math.radians(max(min(lat, 85.05), -85.05))
    y = int((1.0 - math.log(math.tan(r) + 1.0 / math.cos(r)) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def tile_merc_bounds(x, y, z):
    n = 2 ** z
    size = 2 * math.pi * R / n
    x0 = -math.pi * R + x * size
    y1 = math.pi * R - y * size
    return x0, y1 - size, x0 + size, y1


def ring_area_m2(ring):
    if len(ring) < 3:
        return 0.0
    lat0 = math.radians(sum(p[1] for p in ring) / len(ring))
    kx = 111320.0 * math.cos(lat0)
    s = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i][0] * kx, ring[i][1] * 110540.0
        x2, y2 = ring[(i + 1) % n][0] * kx, ring[(i + 1) % n][1] * 110540.0
        s += x1 * y2 - x2 * y1
    return abs(s) * 0.5


def wall_rgb(h):
    t = min(1.0, h / 140.0)
    return 150 + 46 * t, 160 + 44 * t, 176 + 42 * t


def roof_rgb(h):
    t = min(1.0, h / 140.0)
    return (150 + 46 * t) * 1.10 + 16, (160 + 44 * t) * 1.10 + 16, (176 + 42 * t) * 1.10 + 16


def ear_clip(pts):
    n = len(pts)
    if n < 3:
        return []
    idx = list(range(n))

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    area = sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1]
               for i in range(n))
    if area < 0:
        idx.reverse()
    out, guard = [], 0
    while len(idx) > 3 and guard < 4 * n:
        guard += 1
        ear = False
        for k in range(len(idx)):
            i0, i1, i2 = idx[k - 1], idx[k], idx[(k + 1) % len(idx)]
            a, b, c = pts[i0], pts[i1], pts[i2]
            if cross(a, b, c) <= 0:
                continue
            inside = False
            for m in idx:
                if m in (i0, i1, i2):
                    continue
                p = pts[m]
                if cross(a, b, p) >= 0 and cross(b, c, p) >= 0 and cross(c, a, p) >= 0:
                    inside = True
                    break
            if inside:
                continue
            out.append((i0, i1, i2))
            idx.pop(k)
            ear = True
            break
        if not ear:
            break
    if len(idx) == 3:
        out.append((idx[0], idx[1], idx[2]))
    elif len(idx) > 3:
        # ear clipping failed to consume the whole polygon (self-intersection/degenerate ring) — do **not**
        # force it with a triangle fan, that would generate large triangles spanning the whole building.
        # Drop the roof and keep the walls only.
        return None
    return out


def build_mesh(bld, ox, oy):
    ring = bld.get("ring") or []
    if len(ring) < 3:
        return None
    h = float(bld.get("h") or 0.0)
    if h <= 0.5:
        return None
    pts = [merc(p[0], p[1]) for p in ring]
    clean = []
    for (mx, my) in pts:
        q = (mx - ox, my - oy)
        if not clean or abs(q[0] - clean[-1][0]) > 1e-3 or abs(q[1] - clean[-1][1]) > 1e-3:
            clean.append(q)
    if len(clean) > 2 and abs(clean[0][0] - clean[-1][0]) < 1e-3 \
            and abs(clean[0][1] - clean[-1][1]) < 1e-3:
        clean.pop()
    n = len(clean)
    if n < 3:
        return None
    wr, wg, wb = wall_rgb(h)
    rr, rg, rb = roof_rgb(h)
    verts, idx = [], []
    for i in range(n):
        j = (i + 1) % n
        ax, ay = clean[i]
        bx, by = clean[j]
        ex, ey = bx - ax, by - ay
        ln = math.hypot(ex, ey)
        if ln < 0.05:
            continue
        nx, ny = ey / ln, -ex / ln
        if (ax + bx) / 2 * nx + (ay + by) / 2 * ny < 0:
            nx, ny = -nx, -ny
        lum = 0.46 + 0.54 * max(0.0, nx * SUN_X + ny * SUN_Y)
        c = (int(min(255, wr * lum)), int(min(255, wg * lum)), int(min(255, wb * lum)))
        base = len(verts)
        for (x, y, z) in ((ax, ay, 0.0), (bx, by, 0.0), (bx, by, h), (ax, ay, h)):
            verts.append((x, y, z, c))
        idx.extend((base, base + 1, base + 2, base, base + 2, base + 3))
    base = len(verts)
    for (x, y) in clean:
        verts.append((x, y, h, (int(min(255, rr)), int(min(255, rg)), int(min(255, rb)))))
    tri = ear_clip(clean)
    if tri is None:
        return verts, idx, False          # roof failed: walls only
    for (a, b, c) in tri:
        idx.extend((base + a, base + b, base + c))
    return verts, idx, True


def encode(ox, oy, bbox, verts, idx, lod_counts):
    nv, ni = len(verts), len(idx)
    # bbox in f64: f32 has only ~1e-5° (≈1 m) precision at 113.26°, clipping would wrongly kill edge buildings
    head = struct.pack("<4sHBBII dd dddd", MAGIC, VER, len(lod_counts), 0,
                       nv, ni, ox, oy, bbox[0], bbox[1], bbox[2], bbox[3])
    for (nb, nidx) in lod_counts:
        head += struct.pack("<II", nb, nidx)
    body = bytearray(nv * STRIDE)
    o = 0
    for (x, y, z, c) in verts:
        struct.pack_into("<hhhBBB", body, o, int(round(x * Q)), int(round(y * Q)),
                         int(round(z * Q)), c[0], c[1], c[2])
        o += STRIDE
    ind = struct.pack("<%dI" % ni, *idx) if ni else b""
    return head + bytes(body) + ind


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--zoom", type=int, default=16)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    t0 = time.time()
    src = json.loads(Path(a.input).read_text(encoding="utf-8"))
    blds = src.get("buildings") or []
    if a.limit:
        blds = blds[:a.limit]
    z = a.zoom
    out = Path(a.out)
    (out / "buildings").mkdir(parents=True, exist_ok=True)

    # bucketing (by centroid) + per-building mass score
    buckets = {}
    for b in blds:
        ring = b.get("ring") or []
        if len(ring) < 3:
            continue
        lon = sum(p[0] for p in ring) / len(ring)
        lat = sum(p[1] for p in ring) / len(ring)
        area = ring_area_m2(ring)
        h = float(b.get("h") or 0)
        score = max(area / 600.0, h / 15.0)
        if score < 0.02:
            continue
        buckets.setdefault(tile_of(lon, lat, z), []).append((score, b, area, h))

    print("[bake] buildings=%d tiles=%d zoom=%d" % (len(blds), len(buckets), z), flush=True)

    stat = {"files": 0, "bytes": 0, "buildings": 0, "nvert": 0,
            "lod": {"L0": 0, "L1": 0, "L2": 0}, "zoom": z,
            "rules": {"L0": "all", "L1": LOD_RULES[0][1], "L2": LOD_RULES[1][1]}}
    tiles = []
    for (tx, ty) in sorted(buckets):
        items = buckets[(tx, ty)]
        items.sort(key=lambda t: -t[0])          # mass score descending → LOD is just a prefix
        minx, miny, _, _ = tile_merc_bounds(tx, ty, z)
        ox, oy = minx, miny
        verts_all, idx_all = [], []
        lens = []                                    # [(score, index count of that building)], mass descending
        for (score, b, area, h) in items:
            mesh = build_mesh(b, ox, oy)
            if not mesh:
                continue
            vv, ii, roof_ok = mesh
            if not roof_ok:
                stat["roof_failed"] = stat.get("roof_failed", 0) + 1
            base = len(verts_all)
            verts_all.extend(vv)
            idx_all.extend([base + k for k in ii])
            lens.append((score, len(ii)))
        if not verts_all:
            continue
        # LOD = index prefix: accumulate in mass-descending order, stop at the first one below the threshold
        acc = 0
        n = 0
        lods = []
        for (score, ln) in lens:
            acc += ln
            n += 1
            lods.append((score, n, acc))
        lod_counts = []
        for thr in (None, LOD_RULES[0][0], LOD_RULES[1][0]):
            nn, aa = len(lens), len(idx_all)
            if thr is not None:
                pick = [x for x in lods if x[0] >= thr]
                if pick:
                    nn, aa = pick[-1][1], pick[-1][2]
            lod_counts.append((nn, aa))
        # actual geometry extent (lon/lat)
        xs = [v[0] for v in verts_all]
        ys = [v[1] for v in verts_all]

        def to_lon(x):
            return math.degrees((x + ox) / R)

        def to_lat(y):
            return math.degrees(2 * math.atan(math.exp((y + oy) / R)) - math.pi / 2)

        bbox = [to_lon(min(xs)), to_lat(min(ys)), to_lon(max(xs)), to_lat(max(ys))]
        data = encode(ox, oy, bbox, verts_all, idx_all, lod_counts)
        d = out / "buildings" / str(z) / str(tx) / str(ty)
        d.mkdir(parents=True, exist_ok=True)
        f = d / "mesh.lwgeo"
        f.write_bytes(data)
        tiles.append({"x": tx, "y": ty, "file": str(f.relative_to(out)),
                      "bytes": len(data), "nvert": len(verts_all),
                      "nidx": len(idx_all), "buildings": [c[0] for c in lod_counts],
                      "bbox": [round(v, 6) for v in bbox],
                      "sha256": hashlib.sha256(data).hexdigest()})
        stat["files"] += 1
        stat["bytes"] += len(data)
        stat["buildings"] += lod_counts[0][0]
        stat["nvert"] += len(verts_all)
        stat["lod"]["L0"] += lod_counts[0][0]
        stat["lod"]["L1"] += lod_counts[1][0]
        stat["lod"]["L2"] += lod_counts[2][0]

    manifest = {"version": 2, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source": str(a.input), "zoom": z,
                "crs": "EPSG:3857 meters, int16 x0.1m, LOD = index prefix",
                "stride": STRIDE, "quant": 0.1,
                "lod_rules": {"L0": "all", "L1": LOD_RULES[0][1], "L2": LOD_RULES[1][1]},
                "tiles": tiles}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False,
                                                  separators=(",", ":")), encoding="utf-8")
    stat["elapsed_s"] = round(time.time() - t0, 1)
    (out / "stats.json").write_text(json.dumps(stat, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    print("[bake] files=%d bytes=%.1fMB nvert=%d elapsed=%.1fs lod=%s"
          % (stat["files"], stat["bytes"] / 1048576.0, stat["nvert"],
             stat["elapsed_s"], stat["lod"]), flush=True)


if __name__ == "__main__":
    main()
