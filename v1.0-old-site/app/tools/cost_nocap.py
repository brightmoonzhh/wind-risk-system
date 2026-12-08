"""不封顶（保留完整 270 m 建筑高度）时的网格规模与耗时估算。

基准：已实测的一次运行
    15 m 水平网格 / dz=2 m / 封顶 90 m → 56 层 / 3240 万单元 / 36.4 分钟
    峰值内存约 5.5 GB（Python 进程工作集）
"""

from __future__ import annotations

import struct
from pathlib import Path

# ---------------------------------------------------------------- 实测基准
BASE = {
    "cells": 578_602 * 56,          # 输出栅格 659×878 × 56 层
    "minutes": 36.4,
    "mem_gb": 5.5,
    "dz": 2,
    "cap": 90,
}

MAX_CELLS = 30_000_000
VERTICAL_EXTEND = 20.0
OUTPUT_HEIGHT = 1.5


def read_max_height() -> float:
    """从 dbf 读真实最高建筑高度。"""
    shp = Path(__file__).resolve().parent.parent.parent / "data" / \
        "LIWANbuilding" / "LIWANbuilding.dbf"
    raw = shp.read_bytes()
    n_records = struct.unpack_from("<I", raw, 4)[0]
    header_len = struct.unpack_from("<H", raw, 8)[0]
    record_len = struct.unpack_from("<H", raw, 10)[0]
    fields, off = [], 32
    while off < header_len - 1 and raw[off] != 0x0D:
        name = raw[off:off + 11].split(b"\x00")[0].decode("latin-1").strip()
        fields.append((name, chr(raw[off + 11]), raw[off + 16]))
        off += 32
    hi = next(i for i, f in enumerate(fields) if f[0].lower() == "height")
    hs, pos = [], header_len
    for _ in range(n_records):
        if raw[pos:pos + 1] == b"*":
            pos += record_len
            continue
        p = pos + 1
        for i, (_n, _t, flen) in enumerate(fields):
            chunk = raw[p:p + flen].decode("latin-1").strip()
            p += flen
            if i == hi:
                try:
                    hs.append(float(chunk))
                except ValueError:
                    pass
        pos += record_len
    return max(hs)


def layers(hmax: float, dz: int) -> int:
    """URock 的层数：nz = trunc(sketchHeight/dz) + 1，sketchHeight = Hmax + 20。"""
    return int((hmax + VERTICAL_EXTEND) / dz) + 1


def main() -> int:
    hmax = read_max_height()
    plan = 578_602                     # 实测输出栅格像元数（= 平面网格近似）
    base_layers = layers(BASE["cap"], BASE["dz"])

    print("=" * 84)
    print("不封顶时的网格规模（荔湾真实数据）")
    print("=" * 84)
    print(f"  最高建筑        : {hmax:.0f} m")
    print(f"  垂直计算域高度  : {hmax + VERTICAL_EXTEND:.0f} m  (最高建筑 + 20 m 预留)")
    print(f"  平面网格数      : {plan:,}  （15 m 网格，固定，不随垂直方向变化）")
    print()
    print(f"  实测基准（封顶 90 m / dz=2 m）：{base_layers} 层，"
          f"{plan * base_layers:,} 单元，{BASE['minutes']} 分钟，"
          f"内存 {BASE['mem_gb']} GB")
    print()

    print("=" * 84)
    print("不同垂直分辨率下的成本（不封顶，Hmax = 270 m）")
    print("=" * 84)
    print(f"{'dz':>4} {'层数':>5} {'3D 单元':>14} {'超限倍数':>9} "
          f"{'预估耗时':>10} {'预估内存':>10} {'1.5m 可否':>10}")
    print("-" * 84)

    for dz in (2, 3, 4, 5, 6, 8, 10, 15, 20):
        nz = layers(hmax, dz)
        cells = plan * nz
        ratio = cells / MAX_CELLS
        minutes = BASE["minutes"] * cells / BASE["cells"]
        mem = BASE["mem_gb"] * cells / BASE["cells"]
        # 1.5 m 是否在最低层中心之上（层中心在 dz/2, 3dz/2, ...）
        first_center = dz / 2.0
        ok = "✅ 插值" if first_center <= OUTPUT_HEIGHT else f"❌ 外推"
        t = f"{minutes:.0f} 分" if minutes < 120 else f"{minutes / 60:.1f} 小时"
        print(f"{dz:>4} {nz:>5} {cells:>14,} {ratio:>8.1f}× "
              f"{t:>10} {mem:>9.1f}G {ok:>10}")

    print()
    print("=" * 84)
    print("关键结论")
    print("=" * 84)

    # 1) 硬约束：1.5 m 输出要求最低层中心 <= 1.5 m
    print("① 【硬约束】要输出 1.5 m，dz 必须 ≤ 3 m")
    print("   URock 的 z 层中心在 dz/2, 3dz/2, 5dz/2 ...")
    for dz in (2, 3, 4):
        print(f"     dz={dz} m → 最低层中心 {dz/2:.1f} m "
              f"{'✅ 1.5 m 落在第 1、2 层之间，可插值' if dz/2 <= 1.5 else '❌ 1.5 m 低于最低层，只能外推（不可靠）'}")
    print("   → 所以「放宽垂直分辨率」的可用范围只有 2 m 或 3 m，不是 10 m、20 m。")

    # 2) 30M 上限
    print()
    print("② 【硬上限】不封顶时，即使 dz=3 m 也远超 3000 万单元上限")
    for dz in (2, 3):
        nz = layers(hmax, dz)
        print(f"     dz={dz} m → {plan * nz:,} 单元 = 上限的 {plan * nz / MAX_CELLS:.1f} 倍")

    # 3) 哪个 dz 能进 30M
    print()
    print("③ 只有把 dz 放大到这儿才能进 3000 万上限：")
    for dz in range(2, 30):
        nz = layers(hmax, dz)
        if plan * nz <= MAX_CELLS:
            print(f"     dz = {dz} m → {nz} 层，{plan * nz:,} 单元"
                  f"（但 1.5 m {'可插值 ✅' if dz / 2 <= OUTPUT_HEIGHT else '只能外推 ❌'}）")
            break
    print("   → 结论：不封顶 与 「1.5 m 可插值」 + 「3000 万单元以内」三者**不可兼得**。")

    # 4) 与封顶方案的对比
    print()
    print("④ 与当前封顶方案的实际对比")
    print(f"{'方案':<34}{'层数':>5}{'3D 单元':>14}{'耗时':>11}{'内存':>9}")
    print("-" * 74)
    for name, cap, dz in (("封顶 90 m + dz=2 m（当前实测）", 90, 2),
                          ("封顶 90 m + dz=3 m（推荐）", 90, 3),
                          ("不封顶 270 m + dz=2 m", 270, 2),
                          ("不封顶 270 m + dz=3 m", 270, 3)):
        nz = layers(cap, dz)
        cells = plan * nz
        minutes = BASE["minutes"] * cells / BASE["cells"]
        mem = BASE["mem_gb"] * cells / BASE["cells"]
        t = f"{minutes:.0f} 分" if minutes < 120 else f"{minutes / 60:.1f} 小时"
        print(f"{name:<34}{nz:>5}{cells:>14,}{t:>11}{mem:>8.1f}G")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
