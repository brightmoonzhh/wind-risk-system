#!/usr/bin/env python3
"""Render one .lwgeo tile as a top-down PNG for eyeballing geometry orientation and origin."""
import struct
import sys
from pathlib import Path

from PIL import Image, ImageDraw

Q = 10.0
STRIDE = 10


def read(path):
    b = Path(path).read_bytes()
    magic, ver, lodn, flags, nv, ni, ox, oy, b0, b1, b2, b3 = \
        struct.unpack_from("<4sHBBII dd dddd", b, 0)
    off = struct.calcsize("<4sHBBII dd dddd")
    lods = []
    for _ in range(lodn):
        nb, nidx = struct.unpack_from("<II", b, off)
        lods.append((nb, nidx))
        off += 8
    verts = []
    p = off
    for _ in range(nv):
        x, y, z, r, g, bl = struct.unpack_from("<hhhBBB", b, p)
        p += STRIDE
        verts.append((x / Q, y / Q, z / Q, r, g, bl))
    idx = struct.unpack_from("<%dI" % ni, b, off + nv * STRIDE)
    return verts, idx, lods, (ox, oy)


def main():
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else "/tmp/tile.png"
    lod = int(sys.argv[3]) if len(sys.argv) > 3 else 0
    verts, idx, lods, origin = read(src)
    nidx = lods[lod][1]
    xs = [v[0] for v in verts]
    ys = [v[1] for v in verts]
    minx, maxx = min(xs), max(xs)
    miny, maxy = min(ys), max(ys)
    span = max(maxx - minx, maxy - miny) or 1.0
    S = 900
    scale = (S - 40) / span

    def px(x, y):
        return (20 + (x - minx) * scale, S - 20 - (y - miny) * scale)   # north up

    img = Image.new("RGB", (S, S), (16, 18, 22))
    dr = ImageDraw.Draw(img)
    # draw walls first (dark), then roofs (bright), approximating a top-down view
    tris = [idx[i:i + 3] for i in range(0, nidx, 3)]
    for tri in tris:
        pts = []
        zs = []
        for k in tri:
            v = verts[k]
            pts.append(px(v[0], v[1]))
            zs.append(v[2])
        col = verts[tri[0]][3:6]
        # roof triangles (all three vertices at the same height) get the bright color
        if max(zs) - min(zs) < 0.01 and zs[0] > 1.0:
            c = (min(255, int(col[0] * 1.1 + 16)), min(255, int(col[1] * 1.1 + 16)),
                 min(255, int(col[2] * 1.1 + 16)))
        else:
            c = (int(col[0] * 0.8), int(col[1] * 0.8), int(col[2] * 0.8))
        dr.polygon(pts, fill=c)
    img.save(out)
    print("lod=%d nidx=%d buildings=%d size=%s -> %s"
          % (lod, nidx, lods[lod][0], img.size, out))


if __name__ == "__main__":
    main()
