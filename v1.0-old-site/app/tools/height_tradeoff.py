"""建筑高度分布 + 垂直域封顶的"代价"量化。

不封顶 = 计算域高度取 270+20 = 290 m。这个脚本量化：
  · 有多少建筑超过各个候选封顶值（决定"封顶到底牺牲了什么"）
  · 但它们占的面积比例是多少（决定空间影响范围）
  · 以及"保留完整高度"与"按分区封顶"两种思路的实际差别
"""
from __future__ import annotations

import struct
from pathlib import Path

SHP = Path(__file__).resolve().parent.parent.parent / "data" / \
    "LIWANbuilding" / "LIWANbuilding.dbf"


def read_records() -> list[tuple[float, float]]:
    """返回 [(height, area), ...]。"""
    raw = SHP.read_bytes()
    n_records = struct.unpack_from("<I", raw, 4)[0]
    header_len = struct.unpack_from("<H", raw, 8)[0]
    record_len = struct.unpack_from("<H", raw, 10)[0]
    fields, off = [], 32
    while off < header_len - 1 and raw[off] != 0x0D:
        name = raw[off:off + 11].split(b"\x00")[0].decode("latin-1").strip()
        fields.append((name, chr(raw[off + 11]), raw[off + 16]))
        off += 32

    i_h = next(i for i, f in enumerate(fields) if f[0].lower() == "height")
    i_a = next((i for i, f in enumerate(fields)
                if f[0].lower() == "shape_area"), None)

    out: list[tuple[float, float]] = []
    pos = header_len
    for _ in range(n_records):
        if raw[pos:pos + 1] == b"*":
            pos += record_len
            continue
        p = pos + 1
        h = a = None
        for i, (_n, _t, flen) in enumerate(fields):
            chunk = raw[p:p + flen].decode("latin-1").strip()
            p += flen
            if i == i_h:
                try:
                    h = float(chunk)
                except ValueError:
                    h = None
            elif i_a is not None and i == i_a:
                try:
                    a = float(chunk)
                except ValueError:
                    a = None
        if h is not None:
            out.append((h, a or 0.0))
        pos += record_len
    return out


def main() -> int:
    recs = read_records()
    hs = [h for h, _ in recs]
    total_area = sum(a for _, a in recs) or 1.0

    print("=" * 88)
    print("荔湾建筑高度分布（18,833 栋）")
    print("=" * 88)
    n = len(hs)
    print(f"  最高 {max(hs):.0f} m   中位数 {sorted(hs)[n // 2]:.0f} m   "
          f"均值 {sum(hs) / n:.1f} m")
    print(f"  建筑足迹总面积 {total_area / 1e6:.2f} km²")
    print()

    print("=" * 88)
    print("封顶的“代价”：被截断的建筑数量与面积占比")
    print("=" * 88)
    print(f"{'封顶':>6} {'截断栋数':>10} {'占比':>8} {'截断面积占比':>14} "
          f"{'垂直域高':>10} {'dz=2层数':>10} {'dz=3层数':>10}")
    print("-" * 88)
    for cap in (30, 50, 60, 80, 90, 100, 120, 150, 200, 270):
        over = [(h, a) for h, a in recs if h > cap]
        cnt = len(over)
        cnt_pct = cnt / n * 100
        area_pct = sum(a for _, a in over) / total_area * 100 if cnt else 0.0
        d = cap + 20
        nz2 = int(d / 2) + 1
        nz3 = int(d / 3) + 1
        tag = "（不封顶）" if cap == 270 else ""
        print(f"{cap:>5}m {cnt:>10,} {cnt_pct:>7.1f}% {area_pct:>13.2f}% "
              f"{d:>9}m {nz2:>10} {nz3:>10} {tag}")

    print()
    print("=" * 88)
    print("三种思路的对比")
    print("=" * 88)
    plan = 578_602
    base_cells, base_min = 578_602 * 56, 36.4

    def show(title: str, cap: float, dz: int, note: str) -> None:
        nz = int((cap + 20) / dz) + 1
        cells = plan * nz
        minutes = base_min * cells / base_cells
        t = f"{minutes:.0f} 分钟" if minutes < 120 else f"{minutes / 60:.1f} 小时"
        mem = 5.5 * cells / base_cells
        print(f"\n  【{title}】{note}")
        print(f"     垂直域 {cap + 20:.0f} m / dz={dz} m → {nz} 层，"
              f"{cells:,} 单元")
        print(f"     预估 {t}，内存约 {mem:.1f} GB，"
              f"超 3000 万上限 {cells / 30_000_000:.1f} 倍")

    show("A 现状", 90, 2, "封顶 90 m，实测 36.4 分钟")
    show("B 现状 + 放宽 dz", 90, 3, "不损精度，直接省 1/3")
    show("C 不封顶", 270, 2, "保留 270 m 完整高度，dz 不能超过 3 m")
    show("D 不封顶 + dz=3", 270, 3, "不封顶下唯一还能插值 1.5 m 的配置")

    print()
    print("=" * 88)
    print("关键：为什么“不封顶”几乎必然要把 dz 放宽")
    print("=" * 88)
    print("  要输出 1.5 m，dz 必须 ≤ 3 m（层中心 dz/2 必须不高于 1.5 m）。")
    print("  不封顶时垂直域 290 m：")
    for dz in (2, 3):
        nz = int(290 / dz) + 1
        print(f"    dz={dz} m → {nz} 层 → {plan * nz:,} 单元"
              f"（{(plan * nz) / 30_000_000:.1f}× 上限）")
    print("  → dz=2 与 dz=3 都远超上限。既然都已超限，就选 dz=3（省 1/3 时间）。")
    print("  → 实测 3240 万单元可以跑通，说明上限是指导值；")
    print(f"     但 {plan * int(290 / 3) + plan:,} 单元是 1.7 倍量级，风险明显更高。")

    print()
    print("=" * 88)
    print("一个更聪明的折中（值得考虑）")
    print("=" * 88)
    print("  URock 的垂直域高度由**最高建筑**决定，只因为 9 栋超 250 m 的塔楼，")
    print("  整个 130 km² 都要背上 290 m 的垂直域。")
    over200 = [(h, a) for h, a in recs if h > 200]
    print(f"  超过 200 m 的建筑只有 {len(over200)} 栋，"
          f"占面积 {sum(a for _, a in over200) / total_area * 100:.3f}%")
    print()
    print("  → 方案 E：9 栋 250 m+ 单独做精细分析；全区按 200 m 封顶。")
    for cap in (150, 200):
        for dz in (2, 3):
            nz = int((cap + 20) / dz) + 1
            cells = plan * nz
            minutes = base_min * cells / base_cells
            cnt = sum(1 for h, _ in recs if h > cap)
            print(f"     封顶 {cap} m + dz={dz} → {nz} 层，{cells:,} 单元，"
                  f"约 {minutes:.0f} 分钟，截断 {cnt} 栋")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
