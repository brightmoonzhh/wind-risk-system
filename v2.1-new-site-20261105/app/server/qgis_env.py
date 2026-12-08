"""QGIS 运行环境自检与自动修复。

为什么需要这个模块
------------------
实测踩到的坑：直接调用 QGIS 自带的 ``python.exe`` 运行 PyQGIS 脚本会失败：

    ImportError: DLL load failed while importing QtCore: 找不到指定的模块。

原因是 QGIS 的 Qt 运行时**不**在 PyQt6 包的默认搜索路径下。QGIS 自己提供的
标准启动器 ``<QGIS>/bin/python-qgis.bat``（Windows）会先设置好一串环境变量：

    PATH            += %OSGEO4W_ROOT%\\apps\\qgis\\bin
    QGIS_PREFIX_PATH = %OSGEO4W_ROOT%/apps/qgis
    QT_PLUGIN_PATH   = %OSGEO4W_ROOT%\\apps\\qgis\\qtplugins;%OSGEO4W_ROOT%\\apps\\qt6\\plugins
    PYTHONPATH      += %OSGEO4W_ROOT%\\apps\\qgis\\python

**所以：启动本服务时应该用 python-qgis.bat，而不是裸的 python.exe。**
本模块在此基础上再加一层保险：如果检测到 QT_PLUGIN_PATH 缺失，
就主动探测 OSGeo4W 布局并补上，让子进程也能正常加载 Qt。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _looks_like_osgeo4w_root(p: Path) -> bool:
    return (p / "apps" / "qgis" / "bin").is_dir()


def find_osgeo4w_root() -> Path | None:
    """探测 OSGeo4W 安装根目录（含 apps/qgis/bin 的那一层）。"""
    cands: list[Path] = []

    for env in ("OSGEO4W_ROOT", "QGIS_PREFIX"):
        if os.environ.get(env):
            cands.append(Path(os.environ[env]))

    # 从当前 Python 解释器位置反推：<root>/apps/Python312/python.exe
    exe = Path(sys.executable).resolve()
    for parent in exe.parents:
        if _looks_like_osgeo4w_root(parent):
            cands.append(parent)
            break

    if os.environ.get("QGIS_PREFIX_PATH"):
        qp = Path(os.environ["QGIS_PREFIX_PATH"])
        # 可能是 <root>/apps/qgis，也可能是 <root>
        for cand in (qp.parent.parent, qp):
            if _looks_like_osgeo4w_root(cand):
                cands.append(cand)

    if sys.platform == "win32":
        for base in (r"C:\OSGeo4W", r"C:\OSGeo4W64", r"D:\RuanJian\QGIS",
                     r"C:\Program Files\QGIS 3.44.0",
                     r"C:\Program Files\QGIS 3.40.0",
                     r"C:\Program Files\QGIS 3.34.0"):
            cands.append(Path(base))

    for c in cands:
        try:
            if _looks_like_osgeo4w_root(c):
                return c
        except OSError:
            continue
    return None


def ensure_qgis_env(verbose: bool = True) -> dict:
    """确保 Qt / QGIS 相关环境变量就位。返回诊断信息。

    必须在 ``from qgis.core import ...`` **之前**调用。
    """
    info: dict = {"changed": [], "root": None, "problems": []}

    root = find_osgeo4w_root()
    if root is None:
        info["problems"].append(
            "未找到 OSGeo4W/QGIS 安装根目录（应包含 apps/qgis/bin）。"
            "请设置 QGIS_PREFIX_PATH，或改用 <QGIS>/bin/python-qgis.bat 启动。")
        return info
    info["root"] = str(root)

    qgis_apps = root / "apps" / "qgis"
    qt6_apps = root / "apps" / "Qt6"

    def add_path(p: Path) -> None:
        if p.is_dir():
            cur = os.environ.get("PATH", "")
            sp = str(p)
            if sp.lower() not in cur.lower():
                os.environ["PATH"] = sp + os.pathsep + cur
                info["changed"].append(f"PATH += {sp}")

    def set_env(name: str, value: str) -> None:
        if os.environ.get(name) != value:
            os.environ[name] = value
            info["changed"].append(f"{name} = {value}")

    # 1) Qt6 DLL 所在目录必须在 PATH 上
    add_path(qt6_apps / "bin")
    # 2) QGIS 自身的 DLL
    add_path(qgis_apps / "bin")
    add_path(root / "bin")

    # 3) QGIS 前缀
    set_env("QGIS_PREFIX_PATH", str(qgis_apps).replace("\\", "/"))

    # 4) Qt 插件路径 —— 这一步是 PyQt6 能否导入的关键
    qt_plugin_dirs = [qgis_apps / "qtplugins", qt6_apps / "plugins"]
    existing = [str(p) for p in qt_plugin_dirs if p.is_dir()]
    if existing:
        cur = os.environ.get("QT_PLUGIN_PATH", "")
        merged = os.pathsep.join(existing + ([cur] if cur else []))
        set_env("QT_PLUGIN_PATH", merged)
    else:
        info["problems"].append("未找到 Qt 插件目录（qtplugins / Qt6/plugins）")

    # 5) PyQGIS 的 Python 包路径
    py_path = qgis_apps / "python"
    if py_path.is_dir():
        cur = os.environ.get("PYTHONPATH", "")
        sp = str(py_path)
        if sp.lower() not in cur.lower():
            os.environ["PYTHONPATH"] = sp + os.pathsep + cur
            info["changed"].append(f"PYTHONPATH += {sp}")
        if sp not in sys.path:
            sys.path.insert(0, sp)

    # 6) 无头运行必需
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("GDAL_FILENAME_IS_UTF8", "YES")
    os.environ.setdefault("VSI_CACHE", "TRUE")
    os.environ.setdefault("VSI_CACHE_SIZE", "1000000")

    if verbose and info["changed"]:
        print("[env] 已补全 QGIS 运行环境：", flush=True)
        for c in info["changed"]:
            print(f"[env]   {c}", flush=True)
    return info


def validate_java_opts(opts: str) -> list[str]:
    """检查 JAVA_TOOL_OPTIONS 里的堆参数是否合法。

    ⚠️ 实测教训：把堆写成 ``-Xmx4.5g`` 会让 JVM **启动失败**，而错误信息
    打在 stdout 里不被 jpype 捕获，最终只抛一句无细节的
    ``RuntimeError: Unable to start JVM``。真实报错是
    ``Invalid maximum heap size: -Xmx4.5g`` —— HotSpot 的 ``-Xmx``
    **不接受小数**（``4g``/``4500m`` 合法，``4.5g`` 非法）。

    这个检查把那种"跑半小时才发现的诡异失败"提前到启动阶段暴露。
    """
    import re

    problems: list[str] = []
    for m in re.finditer(r"-Xm[xs](\d+(?:\.\d+)?)([gGmMkK]?)", opts or ""):
        value, unit = m.group(1), m.group(2)
        if "." in value:
            problems.append(
                f"堆参数 {m.group(0)} 含小数，HotSpot 不接受。"
                f"请改用整数兆字节，例如 -Xmx{int(float(value) * 1024)}m")
    return problems


def find_qgis_python() -> Path | None:
    """找到 QGIS 自带的 Python 解释器（优先用 python-qgis.bat 的场景）。"""
    root = find_osgeo4w_root()
    if root is None:
        return None
    for cand in (root / "apps" / "Python312" / "python.exe",
                 root / "apps" / "Python311" / "python.exe",
                 root / "apps" / "Python310" / "python.exe",
                 root / "bin" / "python3.exe",
                 root / "bin" / "python.exe"):
        if cand.exists():
            return cand
    return None


def find_qgis_launcher() -> Path | None:
    """找到 QGIS 官方启动器 python-qgis.bat（Windows）。

    用它启动才能保证 Qt 环境完整 —— 这是排查
    "DLL load failed while importing QtCore" 的首选方案。
    """
    root = find_osgeo4w_root()
    if root is None:
        return None
    for cand in (root / "bin" / "python-qgis.bat",
                 root / "bin" / "python-qgis-ltr.bat"):
        if cand.exists():
            return cand
    return None


def find_plugin_dirs() -> list[str]:
    """列出候选的 QGIS 插件目录（URock 所在位置）。"""
    root = find_osgeo4w_root()
    out: list[str] = []
    if os.environ.get("QGIS_PLUGINPATH"):
        out += [p for p in os.environ["QGIS_PLUGINPATH"].split(os.pathsep) if p]

    appdata_roots: list[Path] = []
    if os.environ.get("APPDATA"):
        appdata_roots.append(Path(os.environ["APPDATA"]))
    # 某些环境会把 %APPDATA% 重定向，改从注册表读真实路径
    if sys.platform == "win32":
        try:
            import winreg                                   # noqa: PLC0415
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
            try:
                val, _ = winreg.QueryValueEx(key, "AppData")
                appdata_roots.append(Path(os.path.expandvars(val)))
            finally:
                winreg.CloseKey(key)
        except Exception:                                     # noqa: BLE001
            pass

    if root is not None:
        appdata_roots.append(root)

    for base in appdata_roots:
        for ver in ("QGIS4", "QGIS3"):
            out.append(str(base / "QGIS" / ver / "profiles" / "default"
                           / "python" / "plugins"))
        # OSGeo4W 布局下也可能是 <root>/apps/qgis/python/plugins
        out.append(str(base / "apps" / "qgis" / "python" / "plugins"))

    home = Path.home()
    for ver in ("QGIS4", "QGIS3"):
        out.append(str(home / ".local" / "share" / "QGIS" / ver / "profiles"
                       / "default" / "python" / "plugins"))

    seen: set[str] = set()
    result: list[str] = []
    for p in out:
        if p and p.lower() not in seen and Path(p).is_dir():
            seen.add(p.lower())
            result.append(p)
    return result


if __name__ == "__main__":
    info = ensure_qgis_env()
    print("OSGeo4W 根目录 :", info["root"])
    print("问题           :", info["problems"] or "无")
    print("QGIS Python    :", find_qgis_python())
    print("启动器         :", find_qgis_launcher())
    print("插件目录       :")
    for d in find_plugin_dirs():
        has_umep = (Path(d) / "processing_umep").is_dir()
        print(f"   {'✅' if has_umep else '  '} {d}")
