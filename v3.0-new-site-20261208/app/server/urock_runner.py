"""URock calculation subprocess (one process per job).

Launched as a subprocess by `jobs.py`, and **never run inside the web service process**:
URock creates a JVM (H2GIS) and does not release memory gracefully, so process exit is the
only reliable way to reclaim it; process isolation also keeps a single crash from taking
down the whole site.

Usage::

    python urock_runner.py --spec work/runs/<job>/spec.json

On completion it writes into the directory named in the spec:
    RunInfoURock.txt / z1_5/*.fgb / z1_5/*HWS.tif / Rockle_zones/*
and writes the execution summary to ``result.json`` (read by the web layer).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

try:                                    # running as a script: app/server is on sys.path
    import config
except ImportError:                     # when imported as part of the package
    from . import config                # type: ignore

# --- JVM options must be set before importing jaydebeapi/jpype -------------------------
os.environ.setdefault(
    "JAVA_TOOL_OPTIONS",
    "-Xmx6g -Xms512m -XX:+UseSerialGC -XX:MaxMetaspaceSize=256m "
    "-XX:ReservedCodeCacheSize=64m -XX:MaxDirectMemorySize=128m",
)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ALG_UROCK = "umep:Urban Wind Field: URock"
PROFILE_TYPES = ("power", "urban", "user")

# UMEP's algorithms are loaded lazily on demand: the provider's algorithms() lists the
# names, but when an algorithm module is actually imported it **fails silently** if a
# dependency is missing, giving "provider registered successfully, algorithm list empty".
# Measured exactly that: without pyshp(shapefile) the provider reported 26 algorithms, yet
# 0 were registered into the registry.
#
# So these dependencies are checked explicitly before startup, turning silent failure into a clear error.
REQUIRED_PY_DEPS = [
    ("osgeo",        "GDAL（QGIS 自带）"),
    ("numpy",        "numpy（QGIS 自带）"),
    ("jaydebeapi",   "URock 访问 H2GIS 必需；缺失会让整个 provider 静默失效"),
    ("jpype",        "JVM 桥（jaydebeapi 的后端）"),
    ("numba",        "URock 数值加速"),
    ("shapefile",    "pyshp；URock 算法模块导入期依赖它"),
    ("xarray",       "仅 NetCDF 输出需要"),
]

# module path of each URock algorithm, used to pinpoint the error when an algorithm is missing
UROCK_MODULES = [
    "processing_umep.processor.urock_processing_algorithm",
    "processing_umep.preprocessor.urock_prepare_algorithm",
]


def check_dependencies() -> list[str]:
    """Return the list of missing-dependency descriptions (empty means all present)."""
    missing = []
    for mod, why in REQUIRED_PY_DEPS:
        try:
            __import__(mod)
        except Exception as exc:                              # noqa: BLE001
            missing.append(f"{mod} —— {why}（{type(exc).__name__}: {exc}）")
    return missing


def jvm_diagnostics() -> None:
    """Print JVM-related diagnostics.

    Why this is needed: URock starts a JVM via jaydebeapi → jpype to reach H2GIS, and on
    failure jpype throws only a detail-free ``RuntimeError: Unable to start JVM``; the real
    cause (jvm.dll not found / invalid heap options / JVM already started) is swallowed.
    This surfaces jpype's actual error and checks JAVA_HOME.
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
    """Try importing each URock algorithm module in turn; return the list of failure reasons."""
    problems = []
    for path in UROCK_MODULES:
        try:
            __import__(path)
        except Exception as exc:                              # noqa: BLE001
            problems.append(f"{path}: {type(exc).__name__}: {exc}")
    return problems


def stage(msg: str) -> None:
    """Print a tagged stage message to stdout; the parent process collects it in real time."""
    print(f"[STAGE] {msg}", flush=True)


def progress_sink(kind: str, message, elapsed: float) -> None:
    """Turn QgsProcessingFeedback callbacks into parseable stdout lines."""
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
        # ------------------------------------------------------ Environment completion
        # Must come before import qgis.core.
        # This step fixes two kinds of on-site failure:
        #   · "DLL load failed while importing QtCore" —— QT_PLUGIN_PATH missing
        #   · "No module named 'processing'" —— QGIS's Python plugin directory is not on sys.path
        stage("补全 QGIS 运行环境")
        try:
            from qgis_env import ensure_qgis_env, find_plugin_dirs
        except ImportError:                     # when run directly as a script
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from qgis_env import ensure_qgis_env, find_plugin_dirs

        env_info = ensure_qgis_env(verbose=True)
        for prob in env_info.get("problems", []):
            print(f"[WARN] {prob}", flush=True)

        # ---------------------------------------------------------- QGIS startup
        stage("启动 QGIS（无 GUI）")
        from qgis.core import QgsApplication, QgsVectorLayer

        prefix = spec.get("qgis_prefix") or os.environ.get("QGIS_PREFIX_PATH")
        if prefix:
            QgsApplication.setPrefixPath(prefix, True)
        app = QgsApplication([], False)
        app.initQgis()

        # ---- sys.path: Processing framework + UMEP plugin ----
        # The `processing` framework ships with QGIS under <root>/apps/qgis/python/plugins/,
        # while `processing_umep` is in the user profile's python/plugins; both must be added.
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

        # First turn "silent failure" into "explicit error": with a dependency missing the
        # algorithm module is swallowed at import time, showing up as
        # "provider registered successfully, algorithm list empty".
        missing = check_dependencies()
        if missing:
            for m in missing:
                print(f"[WARN] 缺失依赖：{m}", flush=True)

        # JVM diagnostics (only emitted when needed, to avoid log spam)
        if os.environ.get("LW_JVM_DIAG") or missing:
            jvm_diagnostics()

        from processing_umep.processing_umep_provider import (
            ProcessingUMEPProvider)
        provider = ProcessingUMEPProvider()
        app.processingRegistry().addProvider(provider)

        import processing

        # Note: the provider's algorithms are **loaded lazily** —— right after instantiation
        # provider.algorithms() may return 0, but they are in the registry after addProvider.
        # So query the **registry**, never provider.algorithms().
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

        # ---------------------------------------------------------- Building layer
        buildings_path = spec["buildings"]
        stage(f"加载建筑图层 {buildings_path}")
        layer = QgsVectorLayer(buildings_path, "buildings", "ogr")
        if not layer.isValid():
            return fail(f"无法加载建筑图层：{buildings_path}")
        n_feat = layer.featureCount()
        print(f"[INFO] 建筑要素 {n_feat:,}，CRS={layer.crs().authid()}", flush=True)
        summary["n_buildings"] = n_feat

        # ------------------------------------------------------ Memory precheck
        # Measured lesson: the first 2 m/s job was submitted with the old estimate
        # (45 layers / 26.07 M cells), while URock's real rules give 69 layers / 39.88 M —— it
        # only failed with ArrayMemoryError in the solver stage (around 18 minutes in), after
        # waiting for nothing. Here peak memory is estimated with config.estimate_urock_shape
        # (the real rules); if it does not fit, the job is **rejected on the spot**, with the
        # numbers spelled out.
        hres = float(spec["horizontal_res"])
        dz_req = float(spec["vertical_res"])
        try:
            ext = layer.extent()
            if layer.crs().isGeographic():
                est = None                       # a geographic CRS cannot yield a metric grid directly
            else:
                plan_cells = (ext.width() / hres) * (ext.height() / hres)
                # ⚠️ Estimating from the building layer extent comes out about 3% low: URock lays
                #    the grid on the **rotated bounding rectangle with grid alignment**, a bit
                #    larger than the data extent.
                #    The guard rail must be conservative, so take the larger of this and the
                #    planned value from domain.json.
                # ⚠️ domain.json must be the one for **the same domain as this spec**:
                #    the main library is app/work/library, tile refinement is app/work/tiles/<key>.
                #    When the spec carries domain_dir, that wins, otherwise fall back to the main library.
                #    Measured pitfall: a refinement job read the main library's 41.7M cells and
                #    was blocked by the memory precheck at a 5 GiB requirement (0.5 GiB was enough).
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
                # This domain was computed with a custom cap, so the precheck uses the same cap value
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
            need = est["peak_gib"] + 1.0         # leave 1 GiB headroom for the JVM / system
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

        # ---------------------------------------------------------- Parameters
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
            # Rasterization in the plugin is off: before interpolating it shuffles 580k grid
            # points randomly with randf(0,1), so runtime becomes a lottery (three rasters at
            # 180° took 4 min 47 s; the HWS one at 150° idled 2.5 h with no output).
            # Oblique directions have a diamond-shaped point cloud with 46% blank cells
            # outside the grid, so this pitfall is unavoidable. Instead this process builds
            # it with gdal.Grid(linear) + convex-hull mask,
            # see app/server/raster_from_fgb.py and DEV_GUIDE §5.7.
            "SAVE_RASTER": False,
            "SAVE_VECTOR": spec.get("save_vector", True),
            "SAVE_NETCDF": False,
            "LOAD_OUTPUT": False,          # must be False in a headless environment
        }

        # ---------------------------------------------------------- Run
        # H2GIS cursor interception: slow-query timing + (optional) SQL rewriting.
        # See app/server/h2_sql_guard.py —— the aim, without editing third-party plugin
        # files, is ① to make "which SQL is eating the time" observable; ② to rewrite known
        # pathological forms when needed.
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

        # Solver iteration cap override (**off by default**, effective only with LW_SOLVER_ITERS set).
        # Used for the "iteration-count sensitivity" experiment: the plugin always runs the
        # full 500 rounds (eps never drops to 1e-4), which measures at ~13 minutes;
        # whether 250 rounds is acceptable depends on the per-cell comparison.
        # See app/server/solver_iter_patch.py.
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

        # ---------------------------------------------------------- Artifact location
        out_height = str(spec.get("output_heights", "1.5")).split(",")[0].strip()
        zdir = "z" + out_height.replace(".", "_")
        hws_tif = out_dir / zdir / f"{params['OUTPUT_FILENAME']}HWS.tif"
        fgb = out_dir / zdir / f"{params['OUTPUT_FILENAME']}.fgb"

        # ------------------------------------------------------ Self-built HWS raster
        # The plugin's rasterization is off (SAVE_RASTER=False), so the HWS is interpolated
        # here from the fgb ourselves.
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
