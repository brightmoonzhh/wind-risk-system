"""URock 计算子进程（一任务一进程）。

由 `jobs.py` 以子进程方式启动，**绝不在 Web 服务进程内直接跑**：
URock 会创建 JVM（H2GIS）且不会优雅释放内存，进程退出是唯一可靠的回收方式；
同时进程隔离让一次崩溃不会带走整个网站。

用法::

    python urock_runner.py --spec work/runs/<job>/spec.json

完成后在 spec 指定的目录写出：
    RunInfoURock.txt / z1_5/*.fgb / z1_5/*HWS.tif / Rockle_zones/*
并把执行摘要写到 ``result.json``（供 Web 层读取）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

try:                                    # 以脚本方式运行：app/server 在 sys.path 上
    import config
except ImportError:                     # 作为包的一部分导入时
    from . import config                # type: ignore

# --- JVM 参数必须在导入 jaydebeapi/jpype 之前设置 -------------------------
os.environ.setdefault(
    "JAVA_TOOL_OPTIONS",
    "-Xmx6g -Xms512m -XX:+UseSerialGC -XX:MaxMetaspaceSize=256m "
    "-XX:ReservedCodeCacheSize=64m -XX:MaxDirectMemorySize=128m",
)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ALG_UROCK = "umep:Urban Wind Field: URock"
PROFILE_TYPES = ("power", "urban", "user")

# UMEP 的算法是"按需惰性加载"的：provider 的 algorithms() 里列了名字，
# 但每个算法模块真正被 import 时如果缺依赖，会**静默失败**，结果是
# 「provider 注册成功、算法列表却为空」。实测就是这样：缺 pyshp(shapefile)
# 时 provider 报 26 个算法，注册进注册表的却是 0 个。
#
# 所以在启动前显式检查这些依赖，把静默失败变成明确报错。
REQUIRED_PY_DEPS = [
    ("osgeo",        "GDAL（QGIS 自带）"),
    ("numpy",        "numpy（QGIS 自带）"),
    ("jaydebeapi",   "URock 访问 H2GIS 必需；缺失会让整个 provider 静默失效"),
    ("jpype",        "JVM 桥（jaydebeapi 的后端）"),
    ("numba",        "URock 数值加速"),
    ("shapefile",    "pyshp；URock 算法模块导入期依赖它"),
    ("xarray",       "仅 NetCDF 输出需要"),
]

# 每个 URock 算法的模块路径，用于在算法缺失时精确定位报错
UROCK_MODULES = [
    "processing_umep.processor.urock_processing_algorithm",
    "processing_umep.preprocessor.urock_prepare_algorithm",
]


def check_dependencies() -> list[str]:
    """返回缺失依赖的描述列表（空表示齐全）。"""
    missing = []
    for mod, why in REQUIRED_PY_DEPS:
        try:
            __import__(mod)
        except Exception as exc:                              # noqa: BLE001
            missing.append(f"{mod} —— {why}（{type(exc).__name__}: {exc}）")
    return missing


def jvm_diagnostics() -> None:
    """打印 JVM 相关诊断。

    为什么需要：URock 通过 jaydebeapi → jpype 启动 JVM 访问 H2GIS，
    失败时 jpype 只抛一句无细节的 ``RuntimeError: Unable to start JVM``，
    真实原因（找不到 jvm.dll / 堆参数非法 / 已存在 JVM）被吞掉了。
    这里把 jpype 的实际报错抛出来，并检查 JAVA_HOME。
    """
    print("[JVM] ---- JVM 诊断 ----", flush=True)
    java_home = os.environ.get("JAVA_HOME")
    print(f"[JVM] JAVA_HOME = {java_home!r}", flush=True)
    print(f"[JVM] JAVA_TOOL_OPTIONS = {os.environ.get('JAVA_TOOL_OPTIONS')!r}",
          flush=True)

    if java_home:
        jvm_dll = Path(java_home) / "bin" / "server" / "jvm.dll"
        java_exe = Path(java_home) / "bin" / "java.exe"
        print(f"[JVM] jvm.dll 存在 = {jvm_dll.exists()}  ({jvm_dll})", flush=True)
        print(f"[JVM] java.exe 存在 = {java_exe.exists()}", flush=True)
    else:
        print("[JVM] ⚠️ JAVA_HOME 未设置 —— jpype 将依赖注册表/默认路径探测，"
              "在服务进程里经常失败", flush=True)

    try:
        import jpype
        print(f"[JVM] jpype 版本 = {getattr(jpype, '__version__', '?')}", flush=True)
        try:
            jpype.startJVM()
            print("[JVM] ✅ 测试启动 JVM 成功", flush=True)
            jpype.shutdownJVM()
        except Exception as exc:                              # noqa: BLE001
            print(f"[JVM] ❌ 测试启动 JVM 失败：{type(exc).__name__}: {exc}",
                  flush=True)
            print("[JVM] 完整回溯：", flush=True)
            traceback.print_exc()
    except Exception as exc:                                  # noqa: BLE001
        print(f"[JVM] 无法导入 jpype：{exc}", flush=True)
    print("[JVM] ---- 诊断结束 ----", flush=True)


def probe_urock_modules() -> list[str]:
    """逐个尝试导入 URock 算法模块，返回失败原因列表。"""
    problems = []
    for path in UROCK_MODULES:
        try:
            __import__(path)
        except Exception as exc:                              # noqa: BLE001
            problems.append(f"{path}: {type(exc).__name__}: {exc}")
    return problems


def stage(msg: str) -> None:
    """向 stdout 打印带标记的阶段信息，父进程会实时采集。"""
    print(f"[STAGE] {msg}", flush=True)


def progress_sink(kind: str, message, elapsed: float) -> None:
    """把 QgsProcessingFeedback 的回调转成可解析的 stdout 行。"""
    if kind == "pct":
        print(f"[PCT] {float(message):.1f}", flush=True)
    elif kind == "stage":
        print(f"[STAGE] {message}", flush=True)
    elif kind == "error":
        print(f"[ERROR] {message}", flush=True)
    elif kind == "warn":
        print(f"[WARN] {message}", flush=True)


def build_feedback():
    from qgis.core import QgsProcessingFeedback

    class _FB(QgsProcessingFeedback):
        def setProgressText(self, txt):
            progress_sink("stage", txt, 0.0)

        def setProgress(self, pct):
            progress_sink("pct", pct, 0.0)

        def pushInfo(self, info):
            print(f"[INFO] {info}", flush=True)

        def pushWarning(self, warning):
            print(f"[WARN] {warning}", flush=True)

        def pushDebugInfo(self, debug):
            if os.environ.get("LW_DEBUG"):
                print(f"[DEBUG] {debug}", flush=True)

        def reportError(self, error, fatalError=False):
            print(f"[ERROR] {error}", flush=True)

    return _FB()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="URock 计算子进程")
    ap.add_argument("--spec", required=True, help="任务定义 JSON 路径")
    args = ap.parse_args(argv)

    spec_path = Path(args.spec).resolve()
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    out_dir = Path(spec["out_dir"]).resolve()
    result_path = out_dir / "result.json"
    out_dir.mkdir(parents=True, exist_ok=True)

    t_start = time.time()
    summary: dict = {"ok": False, "spec": spec, "stages": []}

    def fail(reason: str) -> int:
        summary["error"] = reason
        summary["elapsed_s"] = round(time.time() - t_start, 1)
        result_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False),
                               encoding="utf-8")
        print(f"[ERROR] {reason}", flush=True)
        return 1

    try:
        # ------------------------------------------------------ 环境补全
        # 必须放在 import qgis.core 之前。
        # 这一步解决两类现场故障：
        #   · "DLL load failed while importing QtCore" —— QT_PLUGIN_PATH 缺失
        #   · "No module named 'processing'" —— QGIS 的 Python 插件目录不在 sys.path
        stage("补全 QGIS 运行环境")
        try:
            from qgis_env import ensure_qgis_env, find_plugin_dirs
        except ImportError:                     # 作为脚本直接运行时
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from qgis_env import ensure_qgis_env, find_plugin_dirs

        env_info = ensure_qgis_env(verbose=True)
        for prob in env_info.get("problems", []):
            print(f"[WARN] {prob}", flush=True)

        # ---------------------------------------------------------- QGIS 启动
        stage("启动 QGIS（无 GUI）")
        from qgis.core import QgsApplication, QgsVectorLayer

        prefix = spec.get("qgis_prefix") or os.environ.get("QGIS_PREFIX_PATH")
        if prefix:
            QgsApplication.setPrefixPath(prefix, True)
        app = QgsApplication([], False)
        app.initQgis()

        # ---- sys.path：Processing 框架 + UMEP 插件 ----
        # `processing` 框架随 QGIS 装在 <root>/apps/qgis/python/plugins/ 下，
        # 而 `processing_umep` 在用户 profile 的 python/plugins 下，两者都要加。
        search_dirs: list[str] = []
        if prefix:
            search_dirs.append(str(Path(prefix) / "python" / "plugins"))
            search_dirs.append(str(Path(prefix) / "python"))
        search_dirs += find_plugin_dirs()
        search_dirs += [str(p) for p in (spec.get("plugin_dirs") or [])]

        for p in search_dirs:
            if p and Path(p).is_dir() and p not in sys.path:
                sys.path.append(p)
        print(f"[INFO] sys.path 追加的 QGIS 目录：", flush=True)
        for p in search_dirs:
            if p and Path(p).is_dir():
                print(f"        {p}", flush=True)

        from processing.core.Processing import Processing
        Processing.initialize()

        stage("注册 UMEP provider")

        # 先把"静默失败"变成"明确报错"：缺依赖时算法模块会在导入期
        # 被吞掉，表现为「provider 注册成功、算法列表为空」。
        missing = check_dependencies()
        if missing:
            for m in missing:
                print(f"[WARN] 缺失依赖：{m}", flush=True)

        # JVM 诊断（只在需要时输出，避免刷屏）
        if os.environ.get("LW_JVM_DIAG") or missing:
            jvm_diagnostics()

        from processing_umep.processing_umep_provider import (
            ProcessingUMEPProvider)
        provider = ProcessingUMEPProvider()
        app.processingRegistry().addProvider(provider)

        import processing

        # 注意：provider 的算法是**惰性加载**的 —— 刚实例化时
        # provider.algorithms() 可能返回 0，但 addProvider 之后注册表里会有。
        # 因此必须查**注册表**，不要查 provider.algorithms()。
        ids = [a.id() for a in app.processingRegistry().algorithms()]
        if ALG_UROCK not in ids:
            urock_like = [i for i in ids if "urock" in i.lower()]
            module_problems = probe_urock_modules()
            detail = "; ".join(module_problems) if module_problems else "模块可导入但未注册"
            return fail(
                f"注册表中找不到 {ALG_UROCK}。"
                f"发现的 URock 算法：{urock_like or '（无）'}。"
                f"缺失依赖：{missing or '（已检查，无缺失）'}。"
                f"算法模块导入情况：{detail}")

        # ---------------------------------------------------------- 建筑图层
        buildings_path = spec["buildings"]
        stage(f"加载建筑图层 {buildings_path}")
        layer = QgsVectorLayer(buildings_path, "buildings", "ogr")
        if not layer.isValid():
            return fail(f"无法加载建筑图层：{buildings_path}")
        n_feat = layer.featureCount()
        print(f"[INFO] 建筑要素 {n_feat:,}，CRS={layer.crs().authid()}", flush=True)
        summary["n_buildings"] = n_feat

        # ------------------------------------------------------ 内存预检
        # 实测教训：第一次 2 m/s 任务按旧估算（45 层 / 2,607 万单元）提交，
        # 而 URock 的真实规则给出 69 层 / 3,988 万单元 —— 跑到求解器阶段
        # （约 18 分钟处）才以 ArrayMemoryError 失败，白等一场。
        # 这里按 config.estimate_urock_shape（真实规则）预估峰值内存，
        # 不足就**当场拒绝**，并把数字说清楚。
        hres = float(spec["horizontal_res"])
        dz_req = float(spec["vertical_res"])
        try:
            ext = layer.extent()
            if layer.crs().isGeographic():
                est = None                       # 地理坐标无法直接算米制网格
            else:
                plan_cells = (ext.width() / hres) * (ext.height() / hres)
                # ⚠️ 用建筑图层范围估会偏小约 3%：URock 的网格是按**旋转后的
                #    外包矩形 + 网格对齐**铺的，比数据本身的范围大一点。
                #    护栏必须偏保守，所以再和 domain.json 的规划值取较大者。
                # ⚠️ domain.json 必须取**与本次 spec 同一个域**的那份：
                #    主库是 app/work/library、精算是 app/work/tiles/<key>。
                #    spec 里带 domain_dir 时以它为准，否则退回主库。
                #    实测踩过：精算任务读了主库的 41.7M 单元，被内存预检
                #    按 5 GiB 需求拦下（其实只需 0.5 GiB）。
                try:
                    _dd = spec.get("domain_dir")
                    dj = (Path(_dd) / "domain.json") if _dd else (
                        config.CONFIG_DIR / "domain.json")
                    if dj.exists():
                        pc2 = float(json.loads(
                            dj.read_text(encoding="utf-8")).get("plan_cells") or 0)
                        plan_cells = max(plan_cells, pc2)
                except Exception:                            # noqa: BLE001
                    pass
                # 本域是按自定义封顶算的，预检也要用同一个封顶值
                est = config.estimate_urock_shape(
                    plan_cells, height_cap=spec.get("height_cap"), dz=dz_req)
        except Exception as e:                   # noqa: BLE001
            print(f"[WARN] 内存预检跳过：{e}", flush=True)
            est = None

        if est:
            summary["vertical_res_effective"] = est["dz_effective"]
            summary["estimate"] = est
            stage(f"内存预检：{est['vertical_layers']} 层 × "
                  f"{est['total_3d_cells']:,} 单元，"
                  f"单数组 {est['per_array_mib']:.0f} MiB × {config.SOLVER_ARRAYS}，"
                  f"预计峰值 ≈{est['peak_gib']:.1f} GiB")
            if abs(est["dz_effective"] - dz_req) > 1e-6:
                stage(f"注意：URock 的垂直分辨率是**整数**参数，配置的 {dz_req} m "
                      f"会被取整为 {est['dz_effective']} m（层数因此更多）")
            avail = config.available_ram_gb()
            need = est["peak_gib"] + 1.0         # 留 1 GiB 余量给 JVM / 系统
            if avail < need and not os.environ.get("LW_FORCE_RUN"):
                return fail(
                    f"内存不足，已在启动前拦截：本域按 URock 真实规则需要约 "
                    f"{est['peak_gib']:.1f} GiB 峰值（{est['vertical_layers']} 层 × "
                    f"{est['total_3d_cells']:,} 单元；单数组 "
                    f"{est['per_array_mib']:.0f} MiB × {config.SOLVER_ARRAYS} 个），"
                    f"当前可用仅 {avail:.1f} GiB。请关闭占内存的程序"
                    f"（浏览器最占内存）后重试；"
                    f"或把 LW_HEIGHT_CAP 调低、把垂直分辨率调粗（整数米）以减少层数。"
                    f"确实想试也可以设 LW_FORCE_RUN=1 跳过本检查。")
            if avail < need:
                print(f"[WARN] 内存预检未通过（可用 {avail:.1f} GiB < 需要 "
                      f"{need:.1f} GiB），但设置了 LW_FORCE_RUN，继续执行", flush=True)
            print(f"[INFO] 内存预检通过：预计峰值 {est['peak_gib']:.1f} GiB，"
                  f"可用 {avail:.1f} GiB", flush=True)

        # ---------------------------------------------------------- 参数
        profile = spec.get("profile_type", "power")
        if profile not in PROFILE_TYPES:
            return fail(f"profile_type 非法：{profile}")
        profile_idx = PROFILE_TYPES.index(profile)

        params = {
            "BUILDINGS": layer,
            "HEIGHT_FIELD_BUILD": spec.get("height_field", "height"),

            "VEGETATION": None,
            "VEGETATION_CROWN_TOP_HEIGHT": None,
            "VEGETATION_CROWN_BASE_HEIGHT": None,
            "ATTENUATION_FIELD": None,

            "INPUT_PROFILE_TYPE": profile_idx,
            "INPUT_PROFILE_FILE": spec.get("profile_file", ""),
            "INPUT_WIND_HEIGHT": float(spec["ref_wind_height"]),
            "INPUT_WIND_SPEED": float(spec["wind_speed"]),
            "INPUT_WIND_DIRECTION": float(spec["wind_direction"]),

            "RASTER_OUTPUT": None,
            "HORIZONTAL_RESOLUTION": int(round(float(spec["horizontal_res"]))),
            "VERTICAL_RESOLUTION": int(round(float(spec["vertical_res"]))),

            "WIND_HEIGHT": spec.get("output_heights", "1.5"),
            "UROCK_OUTPUT": str(out_dir),
            "OUTPUT_FILENAME": spec.get("output_filename", "urock_output"),
            # 关掉插件的栅格化：它在插值前用 randf(0,1) 把 58 万格点随机洗牌，
            # 运行时间因此变成抽签（180° 三张栅格 4 min 47 s；150° 的 HWS 那张
            # 空转 2.5 h 无产出）。斜向档点云是菱形、栅格外 46% 是空白格，
            # 必然踩这个坑。改由本进程用 gdal.Grid(linear) + 凸包掩膜自建，
            # 见 app/server/raster_from_fgb.py 与 DEV_GUIDE §5.7。
            "SAVE_RASTER": False,
            "SAVE_VECTOR": spec.get("save_vector", True),
            "SAVE_NETCDF": False,
            "LOAD_OUTPUT": False,          # 无头环境必须 False
        }

        # ---------------------------------------------------------- 运行
        # H2GIS 游标拦截：慢查询计时 +（可选）SQL 改写。
        # 见 app/server/h2_sql_guard.py —— 目的是在不改第三方插件文件的前提下，
        # ①把"哪条 SQL 在吃时间"变成可观测；②必要时改写已知的病态写法。
        try:
            from h2_sql_guard import install as _sqlguard_install
        except ImportError:
            try:
                from .h2_sql_guard import install as _sqlguard_install  # type: ignore
            except ImportError:
                _sqlguard_install = None
        if _sqlguard_install:
            try:
                _sqlguard_install()
            except Exception as exc:                              # noqa: BLE001
                print(f"[WARN] sqlguard 安装失败（不影响计算）：{exc}", flush=True)

        # 求解器迭代上限接管（**默认关闭**，只在设了 LW_SOLVER_ITERS 时生效）。
        # 用于"迭代轮数敏感性"实验：插件固定跑满 500 轮（eps 从未降到 1e-4），
        # 这一块实测要 ~13 分钟；降到 250 轮能否接受要看逐格对比结果。
        # 见 app/server/solver_iter_patch.py。
        try:
            from solver_iter_patch import (install as _iter_install,
                                           summary as _iter_summary)
        except ImportError:
            from .solver_iter_patch import (install as _iter_install,   # type: ignore
                                            summary as _iter_summary)
        try:
            _iter_info = _iter_install()
            if _iter_info.get("enabled"):
                stage(f"求解器迭代上限被接管为 {_iter_info['limit']} 轮"
                      f"（实验开关 LW_SOLVER_ITERS）")
                print(f"[iter] {_iter_info}", flush=True)
        except Exception as exc:                                  # noqa: BLE001
            print(f"[WARN] 迭代上限接管失败（不影响计算）：{exc}", flush=True)

        stage(f"开始 URock 计算：风向 {params['INPUT_WIND_DIRECTION']}°，"
              f"风速 {params['INPUT_WIND_SPEED']} m/s，"
              f"网格 {params['HORIZONTAL_RESOLUTION']} m")
        t_calc = time.time()
        processing.run(ALG_UROCK, params, feedback=build_feedback())
        calc_s = time.time() - t_calc
        summary["calc_elapsed_s"] = round(calc_s, 1)
        try:
            _iter_final = _iter_summary()
            if _iter_final.get("limit"):
                summary["solver_iter_limit"] = _iter_final["limit"]
                summary["solver_iter_patched"] = _iter_final["patched"]
                print(f"[iter] 最终接管情况：{_iter_final}", flush=True)
        except Exception:                                         # noqa: BLE001
            pass
        stage(f"URock 计算完成，用时 {calc_s:.0f} s（{calc_s / 60:.1f} min）")
        try:
            if _sqlguard_install:
                from h2_sql_guard import summary as _sqlguard_summary
                _sqlguard_summary()
        except Exception:                                         # noqa: BLE001
            pass

        # ---------------------------------------------------------- 产物定位
        out_height = str(spec.get("output_heights", "1.5")).split(",")[0].strip()
        zdir = "z" + out_height.replace(".", "_")
        hws_tif = out_dir / zdir / f"{params['OUTPUT_FILENAME']}HWS.tif"
        fgb = out_dir / zdir / f"{params['OUTPUT_FILENAME']}.fgb"

        # ------------------------------------------------------ 自建 HWS 栅格
        # 插件的栅格化已关闭（SAVE_RASTER=False），这里用 fgb 的 HWS 自己插。
        if not fgb.exists():
            return fail(f"未找到矢量输出 {fgb.name}，无法自建栅格")
        stage(f"由 fgb 自建 {params['HORIZONTAL_RESOLUTION']} m HWS 栅格")
        try:
            from raster_from_fgb import build_hws_raster
        except ImportError:
            from .raster_from_fgb import build_hws_raster  # type: ignore
        try:
            rinfo = build_hws_raster(
                fgb, hws_tif, mesh=float(params["HORIZONTAL_RESOLUTION"]))
        except Exception as exc:                                  # noqa: BLE001
            print(traceback.format_exc(), flush=True)
            return fail(f"自建栅格失败：{type(exc).__name__}: {exc}")
        summary["raster_from_fgb"] = rinfo
        stage(f"栅格完成：{rinfo['width']}×{rinfo['height']}，"
              f"凸包内 {rinfo['hull_cells']:,}/{rinfo['width'] * rinfo['height']:,} 格"
              f"（{rinfo['hull_ratio'] * 100:.1f}%），{rinfo['n_points']:,} 个格点")

        artifacts = {
            "run_info": next((str(p) for p in out_dir.glob("RunInfoURock*.txt")), None),
            "hws_tif": str(hws_tif) if hws_tif.exists() else None,
            "vector_fgb": str(fgb) if fgb.exists() else None,
            "z_dir": zdir,
        }
        summary["artifacts"] = artifacts

        if not hws_tif.exists():
            listing = [str(p.relative_to(out_dir)) for p in out_dir.rglob("*")
                       if p.is_file()][:40]
            return fail(f"未找到预期产物 {hws_tif.name}。实际产物：{listing}")

        summary["ok"] = True
        summary["elapsed_s"] = round(time.time() - t_start, 1)
        result_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False),
                               encoding="utf-8")
        stage(f"全部完成，总用时 {summary['elapsed_s']:.0f} s")
        print("[DONE]", flush=True)
        return 0

    except Exception as exc:                                  # noqa: BLE001
        tb = traceback.format_exc()
        print(tb, flush=True)
        return fail(f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
