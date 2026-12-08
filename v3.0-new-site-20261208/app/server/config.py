"""Liwan District High-Wind Risk Website · Global configuration

All tunable parameters are centralized here, for on-site calibration and delivery audit.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
#
# Directory hierarchy: <repo root>/app/server/config.py
#   SERVER_DIR   = <repo root>/app/server
#   APP_DIR      = <repo root>/app
#   PROJECT_ROOT = <repo root>
# Building data lives in <repo root>/data/LIWANbuilding/ by default —— consistent with
# this project's existing data/LIWANbuilding/LIWANbuilding.shp (not under app/).
# ---------------------------------------------------------------------------
SERVER_DIR = Path(__file__).resolve().parent
APP_DIR = SERVER_DIR.parent
PROJECT_ROOT = APP_DIR.parent

DATA_DIR = Path(os.environ.get("LW_DATA_DIR", PROJECT_ROOT / "data"))
WORK_DIR = Path(os.environ.get("LW_WORK_DIR", APP_DIR / "work"))
BUILDINGS_SHP = Path(os.environ.get(
    "LW_BUILDINGS", DATA_DIR / "LIWANbuilding" / "LIWANbuilding.shp"))

RUNS_DIR = WORK_DIR / "runs"          # artifacts of each run
CACHE_DIR = WORK_DIR / "cache"        # single-value cache (indexed by signature)
CONFIG_DIR = WORK_DIR / "config"      # derived building layers etc.

for _d in (WORK_DIR, RUNS_DIR, CACHE_DIR, CONFIG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Storage budget (2026-12-01)
#
# Result directories are retained by **space**, not by count: when available space runs
# short, delete reference runs by "fewest reuses → oldest", and drop along with them the
# other wind-speed entries sharing the same direction and parameters
# (resolution/dz/cap/wind profile).
# Logic lives in app/server/storage.py. Three switches:
#   LW_MIN_FREE_GB   reserved free space, default 5 (GB)
#   LW_SIZE_SAFETY   headroom on the pre-submit size estimate, default 1.15
#   LW_RETENTION     0/false/off disables auto-cleanup, on by default
# ---------------------------------------------------------------------------
MIN_FREE_BYTES = int(float(os.environ.get("LW_MIN_FREE_GB", "5") or 5) * 1024 ** 3)
SIZE_SAFETY = float(os.environ.get("LW_SIZE_SAFETY", "1.15") or 1.15)
RETENTION_ON = str(os.environ.get("LW_RETENTION", "1")).lower() \
    not in ("0", "false", "off", "no")

# ---------------------------------------------------------------------------
# Login (added 2026-10-29: login page + in-memory token)
#
# Credentials come from environment variables; the defaults only exist so that a
# forgotten config still lets you in:
#   LW_LOGIN_USER / LW_LOGIN_PASSWORD
#   LW_SESSION_TTL_S     token lifetime (seconds), default 12 hours.
#                        ⚠️ the token lives only in browser memory: a refresh or closing the
#                        page always logs you out, so this TTL only bounds "one page left
#                        open for a long time".
#   LW_SESSION_SECRET    signing key; if unset it is auto-generated and persisted to
#                        work/.session_key (persisted → old tokens do not all go invalid on
#                        a service restart)
# ---------------------------------------------------------------------------
LOGIN_USER = (os.environ.get("LW_LOGIN_USER") or "admin").strip()
LOGIN_PASSWORD = os.environ.get("LW_LOGIN_PASSWORD") or "CHANGE_ME_LOGIN_PASSWORD"

# 【2026-11-25】Multi-account: work/users.json (0600, stores scrypt hashes only).
#   ⚠️ Once this file has accounts in it, the LW_LOGIN_USER/LW_LOGIN_PASSWORD above stop
#   working immediately (avoids the back door where a strong-password account is live but
#   the old weak password in .env still gets in).
USERS_FILE = WORK_DIR / "users.json"

# Password-free login (2026-10-29 request: one click on the "Login" button and you are in;
# no password check)
# ⚠️ Once enabled, **anyone who can reach this site** gets the whole site (including
#    submitting calculations) with one click on login.
#    To restore the check: delete LW_AUTH_BYPASS from .env or set it to 0, then restart the service.
LOGIN_BYPASS = (os.environ.get("LW_AUTH_BYPASS") or "0").strip().lower() in (
    "1", "true", "yes", "on")

try:
    SESSION_TTL_S = int(os.environ.get("LW_SESSION_TTL_S") or 12 * 3600)
except ValueError:
    SESSION_TTL_S = 12 * 3600

try:                                  # normal in-package import; fallback for the extreme case (run as a top-level module)
    from . import auth as _auth       # noqa: E402
except ImportError:                   # pragma: no cover
    import auth as _auth              # noqa: E402

SESSION_SECRET = _auth.load_secret(WORK_DIR,
                                   os.environ.get("LW_SESSION_SECRET") or None)

# ---------------------------------------------------------------------------
# QGIS / URock environment
# ---------------------------------------------------------------------------
QGIS_PREFIX = os.environ.get("QGIS_PREFIX_PATH")

# must match the building layer CRS (CGCS2000 / 3° Gauss-Krüger zone 38)
WORK_CRS = os.environ.get("LW_WORK_CRS", "EPSG:4526")
WEB_CRS = "EPSG:4326"

# ---------------------------------------------------------------------------
# URock's actual grid sizing (confirmed 2026-09-22 by back-calculation from a real run)
#
# ⚠️ The formula in the old comment, "layers = (cap height+20)/dz + 1", **is wrong**: it
#    omits the height of the Röckle wake zones — rooftop corner / vertical recirculation
#    zone tops can clearly exceed the building itself.
#    The old formula estimated 45 layers / 26.07 M cells, but the real result was
#    69 layers / 39.88 M, i.e. **53%** high, and that directly made the first 2 m/s job
#    fail with OOM in the solver stage (18 minutes wasted).
#
# Authoritative rules in the plugin (processing_umep/functions/URock/InitWindField.py:1537-1560
# and MainCalculation.py:556-560):
#     maxBuildZoneHeight = max(zone top height)
#         most zones (displacement/displacement eddy/cavity/wake/street canyon/
#                      cavity lee/wake lee): Z_UP_THRESH
#         rooftop vertical recirculation: Hr   + building height
#         rooftop corner recirculation:   Hccp + building height
#     maxHeight    = max(tallest building, maxBuildZoneHeight)
#     sketchHeight = maxHeight + VERTICAL_EXTEND(=20)
#     nz           = trunc(sketchHeight / dz) + 1     ← +1 is the Z=0 ground row
#
# ⚠️ Another pitfall: the plugin's VERTICAL_RESOLUTION is an **integer** parameter
#    (processor/urock_processing_algorithm.py:345 parameterAsInt),
#    so configuring 2.5 here is actually rounded to 2 — finer than expected, more memory.
#
# Back-calculation measured on this domain (plan grid 659×877, building cap 90 m):
#     maxBuildZoneHeight = 116.648 m (rooftop corner recirculation zone, summed per point)
#     sketchHeight       = 136.648 m
#     dz = 2  →  nz = trunc(136.648/2) + 1 = 69 layers
#     cells = 659 × 877 × 69 = 39,878,067 (same as the array shape in the solver error message)
#     single array = 659·877·69·8 B = 304 MiB (float64)
#
#    | cap | eff. dz | layers | 3D cells | estimated peak memory |
#    |-----|---------|--------|----------|-----------------------|
#    |  90 |    2    |   69   | 39.9 M   | ≈5.1 GiB     | ← this is the row actually run
#    |  90 |    3    |   46   | 26.6 M   | ≈3.4 GiB     |
#    |  90 |    4    |   35   | 20.2 M   | ≈2.6 GiB     |
#    |  60 |    2    |   50   | 28.9 M   | ≈3.7 GiB     |(wake zones get lower too at cap 60 m)
#
# Choosing a 15 m horizontal grid + 90 m cap: buildings above 90 m (about 540) have their
# high-level wind field underestimated, but the **1.5 m pedestrian height** results are
# governed mainly by building density, street canyons and near-ground wakes, and are
# insensitive to the absolute height of supertall towers. This trade-off must be written
# into the results report.
# ---------------------------------------------------------------------------
HORIZONTAL_RES = float(os.environ.get("LW_RES", 15.0))      # horizontal grid (m)
VERTICAL_RES = float(os.environ.get("LW_DZ", 2.0))          # vertical grid (m, plugin accepts integers only)
HEIGHT_CAP = float(os.environ.get("LW_HEIGHT_CAP", 90.0))   # default building height cap per request (m)
# 【2026-10-28】Cap applied when building the domain: **0 = no cap** (keep the original
#   heights; the tallest in this area is 270 m). This turns "cap" into a **per-request**
#   parameter (engine --cap) instead of something baked in at domain build time; the old
#   behaviour (clipping the domain to 150 m up front) made requests above 150 m ineffective.
DOMAIN_CAP = float(os.environ.get("LW_DOMAIN_CAP", 0) or 0)
OUTPUT_HEIGHT = float(os.environ.get("LW_OUT_HEIGHT", 1.5))  # pedestrian height of interest (m)

# The 3D cell limit declared by URock/UMEP. Note: a measured 39.88 M cells still ran
# through, so this number should be read as an "official recommended limit", not a hard reject threshold.
MAX_3D_CELLS = 30_000_000
VERTICAL_EXTEND = 20.0             # height URock reserves above the tallest building
ZONE_HEIGHT_FACTOR = 1.3           # wake zone top / building height (measured 1.296 here, 1.3 used)
SOLVER_ARRAYS = 16                 # number of same-size float64 arrays the solver holds at once
                                   # (11 inside WindSolver.solver + incoming u0/v0/w0 = 14, margin left)


def estimate_urock_shape(plan_cells: float,
                         height_cap: float | None = None,
                         dz: float | None = None) -> dict:
    """Estimate vertical layers, cell count and peak memory using URock's **real** rules.

    Rules and evidence are in the comment block above in this file (confirmed 2026-09-22 by
    back-calculation from a real run).
    The dz argument is rounded as the plugin requires (the plugin parameter is an integer).
    """
    cap = float(HEIGHT_CAP if height_cap is None else height_cap)
    dz_eff = max(1, int(round(float(VERTICAL_RES if dz is None else dz))))
    max_height = max(cap, cap * ZONE_HEIGHT_FACTOR)      # wake zone top is usually above the building itself
    sketch = max_height + VERTICAL_EXTEND
    nz = int(sketch // dz_eff) + 1                       # +1 is the Z=0 ground row
    cells = int(plan_cells) * nz
    per_array_mib = cells * 8 / 1024 / 1024               # float64
    peak_gib = per_array_mib * SOLVER_ARRAYS / 1024
    return {
        "dz_effective": dz_eff,
        "height_cap": cap,
        "max_height_m": round(max_height, 3),
        "sketch_height_m": round(sketch, 3),
        "vertical_layers": nz,
        "total_3d_cells": cells,
        "per_array_mib": round(per_array_mib, 1),
        "peak_gib": round(peak_gib, 2),
    }

# Study area definition: hull = building convex hull (saves 37% of the hull area vs. bbox)
DOMAIN_MODE = os.environ.get("LW_DOMAIN", "hull")
# Hull padding. Note that padding also enlarges the bounding rectangle, which directly
# increases the grid count, so it should not be too large.
HULL_PAD_M = float(os.environ.get("LW_HULL_PAD", 100.0))

# ---------------------------------------------------------------------------
# Wind parameters
# ---------------------------------------------------------------------------
REF_WIND_HEIGHT = float(os.environ.get("LW_REF_HEIGHT", 10.0))  # height of the input wind speed
PROFILE_TYPE = os.environ.get("LW_PROFILE", "power")            # power/urban/user
DEFAULT_WIND_SPEED = 10.0
DEFAULT_WIND_DIRECTION = 180.0     # direction of origin, 0=north, clockwise

# ---------------------------------------------------------------------------
# Reference wind speed of the precomputed library
#
# URock's wind field is **strictly linear** in the reference wind speed (DEV_GUIDE §5.4
# measurements: per-cell ratio at 2 vs 10 m/s 0.20001, CV 1.62%, least-squares slope 0.9997,
# intercept 0.00021 m/s). So the library stores only one reference wind speed entry per
# direction, and other speeds are derived by second-level scaling in
# app/server/derive_scaled.py instead of spending another 30 minutes recomputing.
#
# ⚠️ This value must equal the wind speed used when computing each library entry (all
#    12 entries are currently computed at 10 m/s); changing it changes the parameter
#    fingerprint and invalidates every existing cache (i.e. the whole library must be rebuilt).
# ---------------------------------------------------------------------------
REF_WIND_SPEED = float(os.environ.get("LW_REF_WIND_SPEED", 10.0))

# ---------------------------------------------------------------------------
# Risk classification thresholds (applied to gust speed at 1.5 m pedestrian height)
#
# Basis: common magnitudes from pedestrian wind comfort and safety criteria, trimmed
# conservatively for the traits of Liwan's old town (high share of elderly residents,
# dense arcades/canopies/billboards, many street trees).
# ⚠️ Must be calibrated with local measured data before going live, and the final
#    values written into model_params.json.
# ---------------------------------------------------------------------------
GUST_FACTOR = float(os.environ.get("LW_GUST_FACTOR", 1.5))   # gust factor
# Results are clipped to "building footprint buffered by N cells" (2026-11-05 user request):
# the domain is the building convex hull and its corners hold large building-free blanks, so
# clipping keeps the maps clean. Buildings rather than district boundaries are used because
# the data contains buildings outside the district boundary, and those need data too.
# 0 or a negative value disables clipping.
MASK_BUFFER_CELLS = float(os.environ.get("LW_MASK_CELLS", 5))   # 2026-11-05: 3 → 5 cells
# Closing radius (**metres**): fills internal gaps narrower than 2×radius (streets/courtyards/
# playgrounds/water) so the map does not look like a honeycomb; the outer contour still
# follows the real building boundary. 0 = buffer only, no fill.
# Converted to cells = radius / cell width, so 10 m and 20 m grids fill the same actual width.
MASK_CLOSE_M = float(os.environ.get("LW_MASK_CLOSE_M", 300))

RISK_LEVELS = [
    # (level id, name, gust speed lower bound m/s, colour)
    (1, "低",   0.0,  "#2c7bb6"),
    (2, "中",   8.0,  "#abd9e9"),
    (3, "高",   13.0, "#ffffbf"),
    (4, "很高", 17.0, "#fdae61"),
    (5, "极高", 24.0, "#d7191c"),
]

# ---------------------------------------------------------------------------
# Service
#
# 【Default: local machine only】
#
# Evolution of the bind strategy (all learned by measurement, recorded to avoid repeats):
#   ① first bound to 127.0.0.1 → but localhost resolves to IPv6 ::1 first on this machine, so
#      an IPv4-only listener left ::1 unreachable and the browser could not open the site.
#   ② changed to binding 0.0.0.0 → localhost worked, but **every NIC was being listened on**,
#      so the whole LAN could reach it (measured: http://<SERVER_IP>:8077 returned 200).
#   ③ current scheme: **bind IPv4 loopback 127.0.0.1 and IPv6 loopback ::1 together**.
#      Only loopback interfaces are listened on, LAN NICs are not listened on at all, and both
#      localhost and 127.0.0.1 work.
#
# Safety guarantees when LOOPBACK_ONLY = True:
#   · only loopback addresses are bound (127.0.0.1 / ::1), the LAN cannot connect
#   · connections from non-loopback origins are rejected (belt and braces)
#   · the Host header is validated and non-local hostnames are rejected (anti DNS rebinding)
#
# To temporarily let other devices on the LAN in (e.g. demoing to a colleague), set explicitly:
#     set LW_HOST=0.0.0.0
# A prominent warning is printed in that case. **The default must be safe.**
# ---------------------------------------------------------------------------
LOOPBACK_ONLY = os.environ.get("LW_LOOPBACK_ONLY", "1").lower() not in (
    "0", "false", "no", "off")
HOST = os.environ.get("LW_HOST", "127.0.0.1")
PORT = int(os.environ.get("LW_PORT", 8077))

# ---------------------------------------------------------------------------
# Basemaps / map services
#
# ⚠️ The AMap Key and security code **must come from environment variables**; do not hardcode
#    them into the code or commit them to the repository.
#    The current version is reachable only from this machine and the key only appears on
#    localhost pages, so the risk is low; but **before any public-facing service you must
#    re-apply for the Key and fill in the domain whitelist** (see the compliance notes in
#    data_license.md).
#
# ⚠️ After integrating AMap, mind the exclusivity clause in its terms of service:
#    "While using the AMap Web Service API, you and your affiliates shall no longer use any
#     map service provided in any form by any third party" —— therefore third-party basemaps
#    such as Tianditu cannot be offered at the same time.
#    The basemap list is controlled by BASEMAP_ENABLED, and by default only AMap is enabled.
#
# CRS: AMap is GCJ-02, computation results are WGS84, the front end converts (app/web/gcj.js)
# ---------------------------------------------------------------------------
AMAP_KEY = os.environ.get("LW_AMAP_KEY", os.environ.get("AMAP_KEY", ""))
AMAP_SECURITY_CODE = os.environ.get(
    "LW_AMAP_SECURITY", os.environ.get("AMAP_SECURITY_CODE", ""))

# Available basemap sources (the front end renders the switch buttons from these)
# As long as AMAP_KEY is set, AMap is used by default; otherwise it falls back to no-basemap
# mode, keeping offline use working.
def basemaps() -> list[dict]:
    out: list[dict] = []
    if AMAP_KEY:
        out.append({
            "id": "amap",
            "name": "高德地图",
            "type": "amap",
            "crs": "GCJ-02",
        })
        # AMap satellite imagery (also GCJ-02, an AMap-owned service, so it does not violate the exclusivity clause)
        out.append({
            "id": "amap-satellite",
            "name": "高德影像",
            "type": "amap",
            "crs": "GCJ-02",
            "satellite": True,      # ★ imagery must use TileLayer.Satellite (mapStyle does not accept satellite)
        })
    out.append({
        "id": "none",
        "name": "无底图",
        "type": "none",
        "crs": "WGS84",
    })
    return out


def available_ram_gb() -> float:
    """Available physical memory (GB). Returns 0 if it cannot be determined."""
    try:
        if sys.platform == "win32":
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            st = _MS()
            st.dwLength = ctypes.sizeof(_MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return st.ullAvailPhys / 1024 ** 3
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024 ** 2
    except Exception:                                         # noqa: BLE001
        pass
    return 0.0


def default_java_opts() -> str:
    """Adapt the JVM options to the available memory.

    Why adaptation is mandatory: on trial runs on this machine the JVM **crashed outright**
    from insufficient available memory (leaving hs_err_pid*.log) instead of failing gracefully.
    A heap larger than available memory is the most common on-site failure, so the heap cap
    here is 55% of the measured available memory, clamped to 1–8 GB.

    ⚠️ **The heap value must be integer megabytes, never fractional GB.**
    Measured lesson: writing ``-Xmx4.5g`` makes JVM startup fail, and the error message goes to
    stdout without being captured by jpype, so all you see is a detail-free
    ``RuntimeError: Unable to start JVM``, which is extremely hard to pin down. The real
    error is:

        Invalid maximum heap size: -Xmx4.5g

    HotSpot's ``-Xmx`` does not accept fractions (``4g`` and ``4500m`` are valid, ``4.5g`` is not).
    """
    avail = available_ram_gb()
    if avail <= 0:
        heap_mb = 4096
    else:
        heap_mb = int(min(8192, max(1024, avail * 1024 * 0.55)) // 64 * 64)
    return (
        f"-Xmx{heap_mb}m -Xms256m -XX:+UseSerialGC "
        "-XX:MaxMetaspaceSize=256m -XX:ReservedCodeCacheSize=64m "
        "-XX:MaxDirectMemorySize=128m"
    )


JAVA_TOOL_OPTIONS = os.environ.get("JAVA_TOOL_OPTIONS") or default_java_opts()

# Number of concurrent calculation processes. Each URock process peaks at about 4–6 GB, so
# size this by memory, not by CPU core count.
# Rule of thumb: 1 concurrent job per 6 GB of available memory, at most 4.
MAX_CONCURRENT_JOBS = int(os.environ.get(
    "LW_MAX_JOBS",
    max(1, min(4, int(available_ram_gb() // 6) or 1))))


def risk_level(v_gust: float) -> tuple[int, str, str]:
    """Return (level, name, colour) for the given gust speed."""
    level, name, color = RISK_LEVELS[0][0], RISK_LEVELS[0][1], RISK_LEVELS[0][3]
    for (lv, nm, lo, col) in RISK_LEVELS:
        if v_gust >= lo:
            level, name, color = lv, nm, col
    return level, name, color
