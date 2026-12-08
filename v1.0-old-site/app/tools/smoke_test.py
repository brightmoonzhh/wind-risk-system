"""端到端冒烟测试：一次跑完所有接口与静态资源，确认可视化链路完整。

在服务运行时执行。
"""
import json
import sys
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8077"
ROOT = Path(__file__).resolve().parent.parent.parent
while not (ROOT / "app" / "server").is_dir() and ROOT.parent != ROOT:
    ROOT = ROOT.parent

results = []


def check(ok, label, detail=""):
    results.append((ok, label))
    print(f"  {'✅' if ok else '❌'} {label}" + (f"   [{detail}]" if detail else ""))


def get(path, timeout=30):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return r.status, r.read()


def get_json(path, timeout=30):
    st, body = get(path, timeout)
    return st, json.loads(body.decode("utf-8"))


print("=" * 72)
print("静态资源")
print("=" * 72)
for p in ("/", "/static/gcj.js", "/static/map3d.js", "/static/history.js",
          "/static/app.js", "/static/style.css"):
    try:
        st, body = get(p, 10)
        check(st == 200 and len(body) > 200, f"{p}", f"{st}, {len(body)} 字节")
    except Exception as e:                                    # noqa: BLE001
        check(False, p, str(e))

print()
print("=" * 72)
print("基础接口")
print("=" * 72)
try:
    st, h = get_json("/api/health", 15)
    check(h.get("ok") is True, "健康检查")
    check(h.get("access_mode") == "loopback-only",
          "访问模式仅本机", h.get("access_mode"))
    check(h.get("amap_configured") is True, "高德 Key 已配置")
    check(len(h.get("basemaps") or []) >= 2,
          f"底图源 {len(h.get('basemaps') or [])} 个")
    check(h.get("horizontal_res") == 15.0,
          "水平网格 15 m", str(h.get("horizontal_res")))
except Exception as e:                                        # noqa: BLE001
    check(False, "健康检查", str(e))

try:
    st, d = get_json("/api/domain", 20)
    if d.get("ready"):
        dom = d["domain"]
        check(True, "计算域已就绪",
              f"{dom['area_km2']:.1f} km²，{dom['n_buildings_domain']} 栋")
    else:
        check(False, "计算域未就绪")
except Exception as e:                                        # noqa: BLE001
    check(False, "计算域", str(e))

try:
    st, hist = get_json("/api/history", 15)
    check("items" in hist and hist.get("max") == 100,
          "历史记录接口", f"{len(hist.get('items', []))} 条 / 上限 {hist.get('max')}")
except Exception as e:                                        # noqa: BLE001
    check(False, "历史记录", str(e))

try:
    st, b = get_json("/api/domain/buildings", 60)
    # 载荷必须是 WGS84（EPSG:4326）：高德底图的 GCJ-02 换算在前端做，
    # 后端提前转会整体错 540 m。这里曾误断言 "GCJ-02"。
    check(b.get("crs") in ("EPSG:4326", "WGS84") and b.get("n_exported", 0) > 1000,
          "建筑 3D 模型",
          f"{b.get('n_exported')} 栋，坐标系 {b.get('crs')}")
except Exception as e:                                        # noqa: BLE001
    check(False, "建筑 3D 模型", str(e))

print()
print("=" * 72)
print("结果与格子数据（历史记录里第一条）")
print("=" * 72)
job_id = None
try:
    st, hist = get_json("/api/history", 15)
    if hist.get("items"):
        job_id = hist["items"][0]["job_id"]
except Exception:                                             # noqa: BLE001
    pass

if not job_id:
    # 退而求其次：直接找磁盘上任意一个完成的任务
    for d in sorted((ROOT / "app" / "work" / "runs").iterdir(), reverse=True):
        if d.is_dir() and (d / "result.json").exists():
            job_id = d.name
            break

if job_id:
    print(f"  使用任务 {job_id}")
    try:
        st, m = get_json(f"/api/results/{job_id}/gridmeta", 120)
        s = m["stats"]
        check(m["cell_size_m"] == 15.0, "格子尺寸 15 m", str(m["cell_size_m"]))
        check(len(m["gcj_dlon"]) == m["width"] and len(m["gcj_dlat"]) == m["height"],
              "GCJ 偏移表与网格对齐",
              f"dlon {len(m['gcj_dlon'])} / dlat {len(m['gcj_dlat'])}")
        check(s["n_cells_building_masked"] > 0,
              "建筑遮蔽生效（防穿模）", f"压掉 {s['n_cells_building_masked']} 格")
        check((s["n_cells_valid"] + s["n_cells_total"] - s["n_cells_valid"]
               - s["n_cells_building"]) >= 0, "格子计数自洽")
        check(s["hws_min"] > 0, "统计排除 0 值格", f"最小 {s['hws_min']:.3f}")
    except Exception as e:                                    # noqa: BLE001
        check(False, "格子元信息", str(e))

    try:
        st, blob = get(f"/api/results/{job_id}/grid", 180)
        expect = m["width"] * m["height"] * 4
        check(len(blob) == expect, "格子二进制大小正确",
              f"{len(blob) / 1048576:.2f} MB")
    except Exception as e:                                    # noqa: BLE001
        check(False, "格子二进制", str(e))

    try:
        st, j = get_json(f"/api/jobs/{job_id}", 20)
        check(j.get("status") == "done", "按 id 查任务（重启后可恢复）",
              j.get("stage", ""))
    except Exception as e:                                    # noqa: BLE001
        check(False, "按 id 查任务", str(e))
else:
    check(False, "未找到可用于测试的已完成任务")

print()
print("=" * 72)
passed = sum(1 for ok, _ in results if ok)
print(f"结果：{passed}/{len(results)} 通过")
failed = [l for ok, l in results if not ok]
if failed:
    print("未通过：")
    for f in failed:
        print(f"  ❌ {f}")
    print("=" * 72)
    sys.exit(1)
print("端到端冒烟测试通过 ✅")
print("=" * 72)
