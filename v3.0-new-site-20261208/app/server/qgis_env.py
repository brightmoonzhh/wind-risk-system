"""QGIS runtime environment self-check and auto-repair.

Why this module is needed
-------------------------
Measured pitfall: directly calling QGIS's bundled ``python.exe`` to run a PyQGIS script fails:

    ImportError: DLL load failed while importing QtCore: 找不到指定的模块。

Cause: QGIS's Qt runtime is **not** on PyQt6's default search path. QGIS's own
standard launcher ``<QGIS>/bin/python-qgis.bat`` (Windows) sets a bunch of env vars first:

    PATH            += %OSGEO4W_ROOT%\\apps\\qgis\\bin
    QGIS_PREFIX_PATH = %OSGEO4W_ROOT%/apps/qgis
    QT_PLUGIN_PATH   = %OSGEO4W_ROOT%\\apps\\qgis\\qtplugins;%OSGEO4W_ROOT%\\apps\\qt6\\plugins
    PYTHONPATH      += %OSGEO4W_ROOT%\\apps\\qgis\\python

**So: start this service with python-qgis.bat, not a bare python.exe.**
This module adds another layer of safety on top: if QT_PLUGIN_PATH is found missing,
it actively probes the OSGeo4W layout and fills it in, so child processes can load Qt too.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _looks_like_osgeo4w_root(p: Path) -> bool:
    return (p / "apps" / "qgis" / "bin").is_dir()


def find_osgeo4w_root() -> Path | None:
    """Probe the OSGeo4W install root (the level that contains apps/qgis/bin)."""
    cands: list[Path] = []

    for env in ("OSGEO4W_ROOT", "QGIS_PREFIX"):
        if os.environ.get(env):
            cands.append(Path(os.environ[env]))

    # Derive from the current Python interpreter location: <root>/apps/Python312/python.exe
    exe = Path(sys.executable).resolve()
    for parent in exe.parents:
        if _looks_like_osgeo4w_root(parent):
            cands.append(parent)
            break

    if os.environ.get("QGIS_PREFIX_PATH"):
        qp = Path(os.environ["QGIS_PREFIX_PATH"])
        # may be <root>/apps/qgis, or <root>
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
    """Make sure the Qt / QGIS related env vars are in place. Returns diagnostic info.

    Must be called **before** ``from qgis.core import ...``.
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

    # 1) The directory holding the Qt6 DLLs must be on PATH
    add_path(qt6_apps / "bin")
    # 2) QGIS's own DLLs
    add_path(qgis_apps / "bin")
    add_path(root / "bin")

    # 3) QGIS prefix
    set_env("QGIS_PREFIX_PATH", str(qgis_apps).replace("\\", "/"))

    # 4) Qt plugin path — this step decides whether PyQt6 can be imported
    qt_plugin_dirs = [qgis_apps / "qtplugins", qt6_apps / "plugins"]
    existing = [str(p) for p in qt_plugin_dirs if p.is_dir()]
    if existing:
        cur = os.environ.get("QT_PLUGIN_PATH", "")
        merged = os.pathsep.join(existing + ([cur] if cur else []))
        set_env("QT_PLUGIN_PATH", merged)
    else:
        info["problems"].append("未找到 Qt 插件目录（qtplugins / Qt6/plugins）")

    # 5) PyQGIS Python package path
    py_path = qgis_apps / "python"
    if py_path.is_dir():
        cur = os.environ.get("PYTHONPATH", "")
        sp = str(py_path)
        if sp.lower() not in cur.lower():
            os.environ["PYTHONPATH"] = sp + os.pathsep + cur
            info["changed"].append(f"PYTHONPATH += {sp}")
        if sp not in sys.path:
            sys.path.insert(0, sp)

    # 6) Required for headless operation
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
    """Check whether the heap parameters in JAVA_TOOL_OPTIONS are legal.

    ⚠️ Measured lesson: writing the heap as ``-Xmx4.5g`` makes the JVM **fail to start**, and the
    error goes to stdout where jpype does not capture it, so only a detail-less
    ``RuntimeError: Unable to start JVM`` is raised. The real error is
    ``Invalid maximum heap size: -Xmx4.5g`` — HotSpot's ``-Xmx``
    **does not accept decimals** (``4g``/``4500m`` legal, ``4.5g`` illegal).

    This check surfaces that "weird failure discovered after half an hour" at start-up instead.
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
    """Find QGIS's bundled Python interpreter (preferred when using python-qgis.bat)."""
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
    """Find QGIS's official launcher python-qgis.bat (Windows).

    Launching through it is the only way to guarantee a complete Qt environment — this is the
    first-choice workaround for "DLL load failed while importing QtCore".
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
    """List candidate QGIS plugin directories (where URock lives)."""
    root = find_osgeo4w_root()
    out: list[str] = []
    if os.environ.get("QGIS_PLUGINPATH"):
        out += [p for p in os.environ["QGIS_PLUGINPATH"].split(os.pathsep) if p]

    appdata_roots: list[Path] = []
    if os.environ.get("APPDATA"):
        appdata_roots.append(Path(os.environ["APPDATA"]))
    # Some environments redirect %APPDATA%, so read the real path from the registry instead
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
        # In the OSGeo4W layout it may also be <root>/apps/qgis/python/plugins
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
