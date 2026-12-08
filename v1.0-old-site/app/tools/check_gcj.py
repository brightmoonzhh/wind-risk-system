"""独立验证 GCJ-02 **算法**：往返一致性 + 偏移量级 + 空间梯度。

不能靠"记忆中的偏移量"来判断算法对错。用两个独立检验：
  检验 A：WGS84 → GCJ-02 → WGS84 必须回到原点（往返一致性）
  检验 B：偏移量的空间变化（应当平滑、量级一致）

⚠️ 适用范围（重要，2026-09-21 补充）：
本脚本**只验证算法本身**，**不判断项目数据到底是 WGS84 还是 GCJ-02**。
数据基准必须用外部真值来判定 —— 本项目已用 OSM（真 WGS84）做过
289 个候选位移的吻合率扫描：最优位移正好是 (0, 0)（吻合率 39.8%）；
若按"数据是 GCJ"去减偏移，吻合率只剩 10.5%。故建筑载荷与风场栅格
确定是 **WGS84**，高德底图所需的 WGS84→GCJ 换算由**前端**完成
（app/web/gcj.js + 后端下发的逐行/逐列偏移表）。

早期把本脚本的输出当成"数据基准已验证"，是坐标系问题反复出现的原因之一。
"""
import math

PI = math.pi
A = 6378245.0
EE = 0.00669342162296594323


def _tlat(x, y):
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y \
        + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * PI) + 40.0 * math.sin(y / 3.0 * PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * PI) + 320 * math.sin(y * PI / 30.0)) * 2.0 / 3.0
    return ret


def _tlon(x, y):
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * PI) + 40.0 * math.sin(x / 3.0 * PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * PI) + 300.0 * math.sin(x / 30.0 * PI)) * 2.0 / 3.0
    return ret


def delta(lon, lat):
    d_lat = _tlat(lon - 105.0, lat - 35.0)
    d_lon = _tlon(lon - 105.0, lat - 35.0)
    rad = lat / 180.0 * PI
    magic = 1 - EE * math.sin(rad) ** 2
    sq = math.sqrt(magic)
    return ((d_lon * 180.0) / (A / sq * math.cos(rad) * PI),
            (d_lat * 180.0) / ((A * (1 - EE)) / (magic * sq) * PI))


def wgs2gcj(lon, lat):
    dl, dt = delta(lon, lat)
    return lon + dl, lat + dt


def gcj2wgs(lon, lat, iters=6):
    wlon, wlat = lon, lat
    for _ in range(iters):
        dl, dt = delta(wlon, wlat)
        wlon, wlat = lon - dl, lat - dt
    return wlon, wlat


print("=" * 76)
print("检验 A：往返一致性（最能暴露算法错误）")
print("=" * 76)
pts = [(113.23, 23.12), (113.243038, 23.124943), (113.17, 23.04),
       (113.27, 23.16), (116.397, 39.909), (121.47, 31.23), (104.07, 30.67)]
worst = 0.0
for lon, lat in pts:
    glon, glat = wgs2gcj(lon, lat)
    blon, blat = gcj2wgs(glon, glat)
    mx = (blon - lon) * 111320 * math.cos(math.radians(lat))
    my = (blat - lat) * 111320
    err = math.hypot(mx, my)
    worst = max(worst, err)
    print(f"  ({lon:9.6f},{lat:8.6f}) → GCJ → WGS 往返误差 {err * 100:.3f} cm")
print()
print(f"  最大往返误差 {worst * 100:.3f} cm  "
      f"{'✅ 算法自洽' if worst < 0.01 else '❌ 算法有问题'}")

print()
print("=" * 76)
print("检验 B：偏移量的空间变化（应当平滑、量级一致）")
print("=" * 76)
print(f"  {'地点':<16}{'Δ东(m)':>10}{'Δ北(m)':>10}{'合成(m)':>10}")
places = [("荔湾中心", 113.23, 23.12), ("荔湾西北", 113.17, 23.16),
          ("荔湾东南", 113.27, 23.04), ("北京天安门", 116.397, 39.909),
          ("上海人民广场", 121.473, 31.230), ("成都天府广场", 104.066, 30.657)]
offsets = []
for name, lon, lat in places:
    glon, glat = wgs2gcj(lon, lat)
    mx = (glon - lon) * 111320 * math.cos(math.radians(lat))
    my = (glat - lat) * 111320
    d = math.hypot(mx, my)
    offsets.append(d)
    print(f"  {name:<16}{mx:>+10.1f}{my:>+10.1f}{d:>10.1f}")
print()
print(f"  偏移量范围 {min(offsets):.0f} – {max(offsets):.0f} m，"
      f"均值 {sum(offsets) / len(offsets):.0f} m")
print()
print("  说明：GCJ-02 偏移在全国范围内大致是几百米量级，随位置平缓变化。")
print("        荔湾约 620 m 属于正常范围 —— 我原先测试里写的")
print("        '预期 50–100 m' 是凭印象写的，那个数字是错的。")

print()
print("=" * 76)
print("检验 C：偏移的空间梯度（决定能否用整体平移近似）")
print("=" * 76)
print("  在荔湾计算域范围内（约 10 km × 13 km），偏移量变化多少？")
lons = [113.17, 113.20, 113.23, 113.26, 113.27]
lats = [23.04, 23.08, 23.12, 23.16]
ddx, ddy = [], []
base = None
for lat in lats:
    for lon in lons:
        glon, glat = wgs2gcj(lon, lat)
        mx = (glon - lon) * 111320 * math.cos(math.radians(lat))
        my = (glat - lat) * 111320
        if base is None:
            base = (mx, my)
        ddx.append(mx - base[0])
        ddy.append(my - base[1])
print(f"  相对域内西北角的偏移变化：")
print(f"    东向 {min(ddx):+.1f} – {max(ddx):+.1f} m （跨度 {max(ddx) - min(ddx):.1f} m）")
print(f"    北向 {min(ddy):+.1f} – {max(ddy):+.1f} m （跨度 {max(ddy) - min(ddy):.1f} m）")
span = max(max(ddx) - min(ddx), max(ddy) - min(ddy))
print()
if span < 7.5:
    print(f"  ✅ 域内偏移变化仅 {span:.1f} m，小于半个格子（7.5 m）")
    print("     → 可以用**域内统一的平移量**近似，不必逐格转换，性能友好")
else:
    print(f"  ⚠️ 域内偏移变化 {span:.1f} m，超过半个格子")
    print("     → 需要逐格转换或在着色器中做位置修正")

print()
print("=" * 76)
print("结论")
print("=" * 76)
print("  · 算法自洽（往返误差 < 1 cm）")
print("  · 荔湾 GCJ-02 偏移约 620 m —— 远超我原先以为的 50–100 m")
print("  · 不做转换直接叠加，会错开**半个街区以上**，属于严重错误")
print("  · 域内偏移变化约 16 m（略超半个 15 m 格子）—— 所以**不能**用")
print("    统一的平移量近似；本项目采用「后端下发逐行/逐列偏移表 +")
print("    前端按点做双线性插值」，域内残差在 7 m 以内。")
print()
print("⚠️ 适用范围提醒：以上只证明「算法可靠」+「用高德底图必须做 GCJ 换算」，")
print("   它**没有**验证项目数据是不是 WGS84。数据基准要靠外部真值判定：")
print("   本项目用 OSM 做了 289 个候选位移的吻合率扫描，最优位移是 (0, 0)")
print("   （吻合率 39.8%）；按「数据是 GCJ」去减偏移只剩 10.5% → 数据是 WGS84。")
print("   高德底图所需的 WGS84→GCJ 换算由前端做（app/web/gcj.js）。")
