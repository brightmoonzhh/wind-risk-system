"""Liwan District Wind Risk Website · HTTP service (pure Python standard library, zero third-party dependencies).

Why not FastAPI/Flask
---------------------
Field deployment environments often fail to install pip packages (proxy, intranet, disk, memory
limits). This service only needs "a few JSON endpoints + static files + forwarding one calculation
process", which the standard library fully covers. Fewer dependencies, more reliable delivery. The
only external dependencies are the GDAL/numpy/PIL bundled with QGIS — they are URock's original
prerequisites, not extra additions.

Startup::

    set QGIS_PREFIX_PATH=D:\\RuanJian\\QGIS\\apps\\qgis
    python app\\server\\http_server.py

Endpoints
---------
    GET  /                         frontend page
    GET  /api/health               environment and domain preparation status
    GET  /api/domain               compute domain metadata (area / grid / cell count / extent)
    POST /api/domain/prepare       first-time compute domain preparation (convex hull + edge trim + height cap)
    POST /api/jobs                 submit a calculation {'wind_speed':.., 'wind_direction':..}
    GET  /api/jobs                 recent job list
    GET  /api/jobs/{id}            single job status and progress
    POST /api/jobs/{id}/cancel     cancel a job (queued → skip; running → kill the process tree)
    GET  /api/results/{id}/image   level-colored PNG
    GET  /api/results/{id}/meta    result metadata (extent, statistics, level shares)
    GET  /api/results/{id}/legend  legend
    GET  /api/results/{id}/sample?x=&y=   sample by projected coordinates
    GET  /api/results/{id}/vector  simplified vector wind field (optional)
"""

from __future__ import annotations

import ipaddress
import json
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

SERVER_DIR = Path(__file__).resolve().parent
APP_DIR = SERVER_DIR.parent
PROJECT_ROOT = APP_DIR.parent
for p in (str(PROJECT_ROOT), str(APP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from server import config                      # noqa: E402
from server import gdal_ops                    # noqa: E402
from server import jobs                        # noqa: E402
from server import storage                     # noqa: E402
from server import auth as _auth               # noqa: E402
from server import estimate as _estimate      # noqa: E402

WEB_DIR = APP_DIR / "web"

# Endpoints reachable without login (all other /api/* require a session cookie)
_AUTH_PUBLIC = {"/api/session", "/api/login", "/api/logout"}

# ===========================================================================
# Access control: local machine only
#
# Design goals (matching "this site is for private use on this machine only"):
#   1. Bind loopback addresses only — the LAN interface never listens, nothing external can connect
#   2. Reject non-loopback sources — belt and braces, catches a mis-set bind as well
#   3. Validate the Host header — blocks DNS rebinding (a malicious page resolving a domain to
#      127.0.0.1 to lure your browser into hitting the local service; a loopback bind cannot stop
#      this "launched from your browser" attack)
#
# Why bind both 127.0.0.1 and ::1:
#   Measured on this machine, localhost resolves to IPv6 ::1 first (DNS order is verbatim,
#   returning [::1, 127.0.0.1]). Binding IPv4 only makes localhost fail to open in the browser;
#   binding 0.0.0.0 exposes the service to the LAN. Binding both loopbacks is the only way to get
#   "only this machine can use it" together with "both localhost and 127.0.0.1 open".
# ===========================================================================

# ===========================================================================
# 【S3 · 2026-10-27】Submit rate limit + queue cap ("anyone can submit" must resist abuse)
#
# Background: the new site is public, one click on "start calculation" burns all 24 cores of
# the machine for ~11 min.
# Rules (all tunable via environment variables):
#   · LW_SUBMIT_WINDOW (default 60 s): minimum interval between two submissions from one IP
#   · LW_QUEUE_MAX (default 3)      : queue cap, anything beyond returns 429
# Behind a reverse proxy the first X-Forwarded-For address wins (no proxy deployed yet, kept for later).
# ===========================================================================
_SUBMIT_RL: dict[str, float] = {}
#: 【S3b】MIME types eligible for on-demand gzip (text-like artifacts)
_COMPRESSIBLE_RE = re.compile(
    r"^(application/(json|geojson|x-ndjson)|text/|image/svg)", re.I)


def _accepts_gzip(accept_encoding: str | None) -> bool:
    if not accept_encoding:
        return False
    ae = accept_encoding.lower()
    if "gzip" not in ae and "*" not in ae:
        return False
    return "gzip;q=0" not in ae and "gzip; q=0" not in ae


def _estimate_params(body: dict) -> dict:
    """Parse and validate resolution/dz/cap, returning the estimate (for the frontend "estimated time").

    Allowed values (matching the frontend sliders):
        horizontal resolution **5–20 m (integer step 1)**
        vertical resolution **2–10 m (integer step 1)**   — engine argument `--dz` is an int
        height cap **90 m ~ tallest building in the area (step 10 m)**

    ⚠️ The "effective" cap is bounded by the **current compute domain**: the domain is built with
       `LW_HEIGHT_CAP` (currently 150 m), so higher requests are computed at 150 m (really raising
       it requires rebuilding the domain, which invalidates every cache).
       The return value carries `cap_effective` and `cap_note` for the frontend to surface.
    """
    def _num(key, default):
        v = body.get(key, None)
        if v in (None, ""):
            return float(default)
        try:
            return float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须是数字")

    res = _num("horizontal_res", config.HORIZONTAL_RES)
    dz = _num("vertical_res", config.VERTICAL_RES)
    cap = _num("height_cap", config.HEIGHT_CAP)

    if abs(res - round(res)) > 1e-9 or not (5.0 <= res <= 20.0):
        raise ValueError("水平分辨率只支持 5~20 m（整数）")
    if abs(dz - round(dz)) > 1e-9 or not (2.0 <= dz <= 10.0):
        raise ValueError("垂直分辨率只支持 2~10 m（整数）")
    if abs(cap / 10.0 - round(cap / 10.0)) > 1e-9:
        raise ValueError("封顶高度请按 10 m 步进")

    dom = _domain_state["info"] or _load_existing_domain() or {}
    raw_max = float(dom.get("max_height_original")
                    or dom.get("max_height_capped") or 150.0)
    cap_max = max(90.0, min(400.0, round(raw_max / 10.0) * 10.0))
    if not (90.0 <= cap <= cap_max):
        raise ValueError(f"封顶高度只支持 90~{cap_max:.0f} m（本区最高建筑）")

    # Effective cap of the current compute domain: 0/default = no cap (the domain keeps real heights)
    dom_cap = float(dom.get("height_cap") or 0.0)
    cap_eff = cap if dom_cap <= 0 else min(cap, dom_cap)

    plan_ref = dom.get("hull_cells") or dom.get("plan_cells") or None
    ref_res = dom.get("horizontal_res") or config.HORIZONTAL_RES
    # The domain may be built at another res; convert the planning cell count by area to the 15 m basis.
    # ⚠️ The layer count is **not** taken from domain.json: that value is estimate_urock_shape (72 layers
    #    derived from the default 150 m cap), while the 72 layers in estimate.py are the **measured**
    #    baseline; same number, different source — do not mix them.
    if plan_ref and abs(ref_res - 15.0) > 1e-9:
        plan_ref = int(round(plan_ref * (ref_res / 15.0) ** 2))

    info = _estimate.estimate(res, dz, cap_eff, plan_cells_ref=plan_ref)
    info["cap_requested"] = cap
    info["cap_effective"] = cap_eff
    info["cap_max"] = cap_max
    info["cap_note"] = (""
                        if abs(cap_eff - cap) < 1e-9
                        else f"当前计算域按 {dom_cap:.0f} m 建的，超过部分按 {dom_cap:.0f} m 计算")
    return info


def _ensure_buildings_3d(force: bool = False) -> Path | None:
    """Ensure `config/buildings_3d.bld.json` exists (for the frontend 3D view).

    · Idempotent: returns directly if the file exists; rebuilt when `force=True`;
    · Depends on the domain artifact `config/domain_buildings.fgb`; returns None if the domain is not prepared;
    · Raises on failure; the caller decides whether to log or report.
    """
    bld = config.CONFIG_DIR / "buildings_3d"
    out = bld.with_suffix(".bld.json")
    src = config.CONFIG_DIR / "domain_buildings.fgb"
    if out.exists() and not force:
        return out
    if not src.exists():
        return None
    gdal_ops.export_buildings_3d(src, bld, simplify_tol_m=1.5)
    return out if out.exists() else None


try:
    SUBMIT_WINDOW = float(os.environ.get("LW_SUBMIT_WINDOW", "60"))
except ValueError:
    SUBMIT_WINDOW = 60.0
try:
    QUEUE_MAX = int(os.environ.get("LW_QUEUE_MAX", "3"))
except ValueError:
    QUEUE_MAX = 3


def _client_ip(handler) -> str:
    ip = handler.client_address[0] if handler.client_address else "?"
    xff = handler.headers.get("X-Forwarded-For") if handler.headers else None
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            ip = first
    return ip


def _queue_snapshot(mgr) -> dict:
    """Queued/running job counts + rate-limit parameters (for /api/health and 429 messages)."""
    queued = running = 0
    try:
        for j in mgr.list_recent(200):
            st = getattr(j, "status", "")
            if st == "queued":
                queued += 1
            elif st == "running":
                running += 1
    except Exception:                                         # noqa: BLE001
        pass
    return {
        "queued": queued,
        "running": running,
        "queue_max": QUEUE_MAX,
        "max_concurrent": getattr(mgr, "max_concurrent", None),
        "submit_window_s": SUBMIT_WINDOW,
        "tracked_ips": len(_SUBMIT_RL),
    }


def _submit_guard(handler, mgr):
    """None = allow; otherwise returns the already-sent 429 response."""
    snap = _queue_snapshot(mgr)
    if snap["queued"] >= QUEUE_MAX:
        return handler._error(
            429, f"排队已满（{snap['queued']}/{QUEUE_MAX}），请稍后再试")
    ip = _client_ip(handler)
    now = time.time()
    last = _SUBMIT_RL.get(ip)
    if last is not None and now - last < SUBMIT_WINDOW:
        wait = int(SUBMIT_WINDOW - (now - last)) + 1
        return handler._error(
            429,
            f"提交太频繁：同一 IP 每 {int(SUBMIT_WINDOW)} s 只能提交 1 次"
            f"（还需等 {wait} s）")
    # Prune expired records so the dict does not grow without bound
    if len(_SUBMIT_RL) > 256:
        horizon = now - SUBMIT_WINDOW * 10
        for k in [k for k, v in _SUBMIT_RL.items() if v < horizon]:
            _SUBMIT_RL.pop(k, None)
    return None


# Allowed Host headers (port forms included; the port is stripped when comparing)
_HOST_ALLOW_BASE = {
    "127.0.0.1", "localhost", "::1",
    "0:0:0:0:0:0:0:1", "0000:0000:0000:0000:0000:0000:0000:0001",
}


def _is_loopback_ip(host: str) -> bool:
    """Return whether an address string is a loopback address."""
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def allowed_hosts() -> set[str]:
    """Set of Host headers allowed on this machine (includes the host name, so http://<computer-name>:8077 works).

    【New site · 2026-10-27】Added `LW_ALLOWED_HOSTS` (comma/space separated):
    the old site served this machine only; after a public deployment the external domain/IP must be
    allowed explicitly, otherwise everything is 403.
    When unset, behaviour is **identical** to the old site (backward compatible).
    """
    hosts = set(_HOST_ALLOW_BASE)
    try:
        for _h in os.environ.get("LW_ALLOWED_HOSTS", "").replace(",", " ").split():
            if _h.strip():
                hosts.add(_h.strip().lower())
    except Exception:                                         # noqa: BLE001
        pass
    try:
        name = socket.gethostname()
        if name:
            hosts.add(name.lower())
            hosts.add((name + ".local").lower())
    except Exception:                                         # noqa: BLE001
        pass
    return hosts


# Host header parsing: RFC 3986 allows three forms
#   hostname / IPv4          example.com:8080
#   IPv6 literal (bracketed) [::1]:8080
# The bracket form must match through the end, otherwise "[::1].evil.com" would be taken for ::1.
_HOST_BRACKET_RE = re.compile(r"^\[([0-9A-Fa-f:.]+)\](?::(\d+))?$")
_HOST_PLAIN_RE = re.compile(r"^([^:]+)(?::(\d+))?$")


def _host_header_ok(value: str | None) -> bool:
    """Validate that the Host header points at this machine.

    Parsing must be strict: an early version used `v[1:].split("]")[0]` to take the bracket contents,
    which parsed `[::1].evil.com` as `::1` and **wrongly allowed** it — and that is exactly the
    attack Host validation exists to stop. A regex now requires the whole string to match.
    """
    if not value:
        # HTTP/1.0 or no Host header: allowed for compatibility (the source is already loopback-restricted)
        return True
    v = value.strip().lower()
    if v.startswith("["):
        m = _HOST_BRACKET_RE.match(v)
        if not m:
            return False                     # bracket not closed, or trailing content
        host = m.group(1)
    else:
        m = _HOST_PLAIN_RE.match(v)
        if not m:
            return False
        host = m.group(1)
    return host in allowed_hosts()


def loopback_bind_targets() -> list[tuple[int, str]]:
    """Return the available loopback bind targets [(address family, address), ...]."""
    targets: list[tuple[int, str]] = []
    # IPv4 loopback
    targets.append((socket.AF_INET, "127.0.0.1"))
    # IPv6 loopback (not enabled on every system; skip if probing fails)
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            s.bind(("::1", 0))
            targets.append((socket.AF_INET6, "::1"))
        finally:
            s.close()
    except OSError:
        pass
    return targets


class _V6Server(ThreadingHTTPServer):
    """HTTP service on the IPv6 loopback.

    Dual stack must be off (IPV6_V6ONLY=1), otherwise the ::1 socket also occupies the IPv4 port,
    competing with the other 127.0.0.1 service so that the second bind fails.
    """
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


def bind_servers(handler_cls, host: str, port: int) -> list[ThreadingHTTPServer]:
    """Create the listening sockets per configuration. Returns the list of bound servers."""
    servers: list[ThreadingHTTPServer] = []
    try:
        if config.LOOPBACK_ONLY:
            for family, addr in loopback_bind_targets():
                cls = _V6Server if family == socket.AF_INET6 else ThreadingHTTPServer
                try:
                    servers.append(cls((addr, port), handler_cls))
                except OSError as exc:
                    print(f"  ⚠️ 无法绑定 {addr}:{port} —— {exc}", flush=True)
            if not servers:
                raise OSError(f"回环地址上都无法绑定端口 {port}")
        else:
            servers.append(ThreadingHTTPServer((host, port), handler_cls))
    except OSError:
        for s in servers:
            try:
                s.server_close()
            except Exception:                                 # noqa: BLE001
                pass
        raise
    return servers


def serve_forever(servers: list[ThreadingHTTPServer]) -> None:
    """Start one server on each background thread; the main thread waits for an interrupt."""
    threads = []
    for srv in servers:
        t = threading.Thread(target=srv.serve_forever, name="http-serve",
                             daemon=True)
        t.start()
        threads.append(t)
    try:
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(timeout=0.5)
    except KeyboardInterrupt:
        print("\n收到中断，正在关闭 ...")
    finally:
        for srv in servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:                                 # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Compute domain preparation (may be slow; done once on a dedicated thread)
# ---------------------------------------------------------------------------
_domain_state = {"ready": False, "running": False, "error": None, "info": None}
_domain_lock = threading.Lock()


def _domain_json_path() -> Path:
    return config.CONFIG_DIR / "domain.json"


def _load_existing_domain() -> dict | None:
    p = _domain_json_path()
    fgb = config.CONFIG_DIR / "domain_buildings.fgb"
    if p.exists() and fgb.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:                                     # noqa: BLE001
            return None
    return None


def _prepare_domain_blocking() -> dict:
    info = gdal_ops.prepare_domain(
        buildings=config.BUILDINGS_SHP,
        out_dir=config.CONFIG_DIR,
        height_field="height",
        # 【2026-10-28】0 = no cap: leave capping to the per-request --cap, keep real heights in the domain
        height_cap=config.DOMAIN_CAP,
        hull_pad_m=config.HULL_PAD_M,
        horizontal_res=config.HORIZONTAL_RES,
        vertical_res=config.VERTICAL_RES,
        crs_epsg=int(config.WORK_CRS.split(":")[1]),
        verbose=True,
    )
    return json.loads(info.to_json())


def ensure_domain(blocking: bool = True) -> dict | None:
    with _domain_lock:
        if _domain_state["ready"]:
            return _domain_state["info"]
        existing = _load_existing_domain()
        if existing:
            _domain_state.update(ready=True, info=existing, error=None)
            return existing
        if _domain_state["running"]:
            return None
        _domain_state["running"] = True

    def work():
        try:
            info = _prepare_domain_blocking()
            with _domain_lock:
                _domain_state.update(ready=True, info=info, error=None,
                                     running=False)
        except Exception as exc:                              # noqa: BLE001
            traceback.print_exc()
            with _domain_lock:
                _domain_state.update(ready=False, running=False,
                                     error=f"{type(exc).__name__}: {exc}")

    if blocking:
        with _domain_lock:
            _domain_state["running"] = False
        work()
    else:
        threading.Thread(target=work, daemon=True).start()
    with _domain_lock:
        return _domain_state["info"]


# ---------------------------------------------------------------------------
# Result access
# ---------------------------------------------------------------------------
def _job_result_paths(job_id: str) -> dict:
    """Get the result paths of a job. Restores from disk when not in memory (e.g. after a restart).

    Why restoration is needed: the job table lives in memory and is empty after every restart, but
    history entries still point at those job_ids — without restoring from disk, clicking a history
    entry reports "job does not exist". runs/<job_id>/job.json and result.json on disk are the
    complete source of truth.

    【2026-10-29】The block-level (Tier-2) mode has been removed entirely; only the main runs/ store counts here.
    """
    mgr = jobs.get_manager()
    job = mgr.get(job_id)
    if job is None:
        job = _restore_job_from_disk(job_id)
    if job is None or job.status != "done" or not job.result:
        return {}
    art = (job.result.get("artifacts") or {})
    return {
        "job": job,
        "hws_tif": art.get("hws_tif"),
        "fgb": art.get("vector_fgb"),
        "run_dir": job.run_dir,
    }


def _restore_job_from_disk(job_id: str):
    """Restore a finished job from runs/<job_id>/ or work/derived/<job_id>/.

    Derived entries (linear scalings other than 10 m/s) land in work/derived/ and history points at
    them, so clicking history must still open after a restart (2026-11-04).
    """
    run_dir = config.RUNS_DIR / job_id
    if not (run_dir / "job.json").exists():
        alt = config.WORK_DIR / "derived" / job_id
        if (alt / "job.json").exists():
            run_dir = alt
    jf = run_dir / "job.json"
    rf = run_dir / "result.json"
    if not (jf.exists() and rf.exists()):
        return None
    try:
        jd = json.loads(jf.read_text(encoding="utf-8"))
        res = json.loads(rf.read_text(encoding="utf-8"))
    except Exception:                                         # noqa: BLE001
        return None
    if not res.get("ok"):
        return None

    mgr = jobs.get_manager()
    job = jobs.Job(
        job_id=jd.get("job_id", job_id),
        signature=jd.get("signature", ""),
        wind_speed=jd.get("wind_speed", 0.0),
        wind_direction=jd.get("wind_direction", 0.0),
        ref_wind_height=jd.get("ref_wind_height", 10.0),
        horizontal_res=jd.get("horizontal_res", 0.0),
        vertical_res=jd.get("vertical_res", 0.0),
        height_cap=jd.get("height_cap", 0.0),
        output_height=jd.get("output_height", 1.5),
        run_dir=str(run_dir),
    )
    job.status = "done"
    job.progress = 100.0
    job.stage = "已完成（从磁盘恢复）"
    job.result = res
    job.created_at = jd.get("created_at") or 0.0
    job.started_at = jd.get("started_at")
    job.finished_at = jd.get("finished_at")
    with mgr._lock:                                           # noqa: SLF001
        mgr.jobs[job.job_id] = job
    return job


def _render(job_id: str) -> tuple[Path, dict]:
    """Render the PNG and return (png path, statistics). Disk-cached."""
    paths = _job_result_paths(job_id)
    if not paths:
        raise KeyError("任务不存在或未完成")
    hws = paths["hws_tif"]
    if not hws or not Path(hws).exists():
        raise FileNotFoundError("结果栅格不存在")

    png = Path(paths["run_dir"]) / "result.png"
    meta = Path(paths["run_dir"]) / "render.json"

    if png.exists() and meta.exists():
        try:
            return png, json.loads(meta.read_text(encoding="utf-8"))
        except Exception:                                     # noqa: BLE001
            pass

    summary = gdal_ops.render_risk_png(
        Path(hws), png, config.RISK_LEVELS,
        gust_factor=config.GUST_FACTOR)
    meta.write_text(json.dumps(summary, indent=2, ensure_ascii=False),
                    encoding="utf-8")
    return png, summary


# ---------------------------------------------------------------------------
# Request handling
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "LiwanWindRisk/1.0"

    # ------------------------------------------------------------- Utilities
    def log_message(self, fmt, *args):                        # noqa: A003
        sys.stderr.write("[http] %s - %s\n" % (self.address_string(), fmt % args))

    # --------------------------------------------------------- Access control
    def _access_check(self) -> bool:
        """Access check. Returns True to allow processing to continue.

        Three checks:
          1. (only with `LOOPBACK_ONLY`) the source address must be a loopback address
          2. **the Host header must be in the allowed set** (DNS rebinding defense)
          3. (only with `LOOPBACK_ONLY`) the bind itself is already restricted to loopback

        【New site · 2026-10-27】Check 2 now **also applies to public deployments**:
        as soon as `LW_ALLOWED_HOSTS` is set, Host is validated against that whitelist; when it is
        unset, behaviour matches the old site exactly (validate in loopback mode, allow in all-interfaces mode).
        """
        if not config.LOOPBACK_ONLY and not os.environ.get("LW_ALLOWED_HOSTS", "").strip():
            return True

        if config.LOOPBACK_ONLY:
            client = self.client_address[0] if self.client_address else ""
            if not _is_loopback_ip(client):
                self.log_message("拒绝非本机来源 %s", client)
                self._send(403, (
                    "403 仅允许本机访问\n"
                    "本服务绑定在回环地址上，只能从运行它的这台电脑访问。\n"
                    "如需局域网访问，请显式设置环境变量 LW_HOST=0.0.0.0 后重启。\n"
                ).encode("utf-8"), "text/plain; charset=utf-8")
                return False

        host_hdr = self.headers.get("Host")
        if not _host_header_ok(host_hdr):
            self.log_message("拒绝异常 Host 头 %r", host_hdr)
            self._send(403, (
                "403 Host 头不被允许\n"
                f"Host: {host_hdr}\n"
                "请使用 http://127.0.0.1:%d/ 或 http://localhost:%d/ 访问。\n"
                % (config.PORT, config.PORT)
            ).encode("utf-8"), "text/plain; charset=utf-8")
            return False
        return True

    def _send(self, code: int, body: bytes, ctype: str,
              extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200, extra: dict | None = None) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False,
                                    default=str).encode("utf-8"),
                   "application/json; charset=utf-8", extra)

    def _error(self, code: int, message: str,
               extra: dict | None = None) -> None:
        self._json({"error": message}, code, extra)

    def _static(self, rel: str) -> None:
        """Serve only regular files inside WEB_DIR (2026-11-25 directory traversal fix).

        Before the fix this was `self._file(WEB_DIR / rel)`: `/static/../../.env` could read the `.env`
        at the site root (AMap security code, login password), `work/.session_key` (the token signing
        key, enough to forge any token), sources and logs — observed as HTTP 200 on the public deployment.

        Rules (prefer 404 over escaping the root):
          · percent-decode per URL rules first, then treat backslashes as separators uniformly;
          · reject absolute paths, any `..` segment, and any segment starting with `.` (.env/.git/.session_key);
          · after `resolve()` the path must still be inside WEB_DIR (also blocks symlink escapes).
        """
        from urllib.parse import unquote
        rel = unquote(rel).replace("\\", "/")
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." or p.startswith(".") for p in parts):
            return self._error(404, "文件不存在")
        base = WEB_DIR.resolve()
        try:
            p = (base / "/".join(parts)).resolve()
        except OSError:
            return self._error(404, "文件不存在")
        if p != base and base not in p.parents:
            return self._error(404, "文件不存在")
        return self._file(p)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:                                     # noqa: BLE001
            return {}

    def _file(self, path: Path, ctype: str | None = None) -> None:
        if not path.exists() or not path.is_file():
            return self._error(404, f"文件不存在：{path.name}")
        if ctype is None:
            ctype = mimetypes.guess_type(str(path))[0] or \
                "application/octet-stream"
        # 【S3b · 2026-10-27】Text-like artifacts (JSON/GeoJSON/JS/CSS) are **gzipped on demand**:
        #   3D building model 3.7 MB, wind-field grid 4.4 MB — 5~8x worse on slow public links.
        #   Enabled only for responses >1 KB where the client advertises gzip; binaries untouched.
        raw = path.read_bytes()
        if (_accepts_gzip(self.headers.get("Accept-Encoding"))
                and len(raw) > 1024 and _COMPRESSIBLE_RE.search(ctype)):
            try:
                import gzip
                gz = gzip.compress(raw, compresslevel=6)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(gz)))
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Cache-Control", "no-store")   # ⚠️ this branch used to miss it
                self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                self.wfile.write(gz)
                return
            except Exception:                                 # noqa: BLE001
                pass
        self._send(200, raw, ctype)

    # ------------------------------------------------------------- Routing
    def _session_user(self) -> str | None:
        """Logged-in user of the current request; counts only if the token is valid **and** still the configured account.

        The token comes from `Authorization: Bearer <token>` (the frontend keeps it in memory only, so it
        is gone on refresh/close — user requirement 2026-10-29). A `?t=` fallback remains for loading
        paths that cannot set custom headers (e.g. future <img>/<a> data fetches).

        ⚠️ Why compare against `config.LOGIN_USER`: the signature only proves "we signed it"; without the
        comparison an old token keeps working after an account change (the account was changed once on 2026-10-29).
        """
        tok = ""
        auth = self.headers.get("Authorization") or ""
        if auth[:7].lower() == "bearer ":
            tok = auth[7:].strip()
        if not tok:
            tok = (parse_qs(urlparse(self.path).query).get("t") or [""])[0]
        if not tok:
            return None
        res = _auth.verify(config.SESSION_SECRET, tok)
        # 【2026-11-25】Multiple accounts + password-change invalidation: the user name must still
        #   exist and not be disabled, and the token's pv must equal the account's current password version.
        if res:
            user, pv = res
            if _auth.user_active(config.USERS_FILE, user, pv, config.LOGIN_USER):
                return user
        return None

    def _require_admin(self) -> str | None:
        """Admin check: token valid and the account role is admin; returns the user name, else None."""
        user = self._session_user()
        if not user:
            return None
        try:
            if _auth.role_of(config.USERS_FILE, user) != "admin":
                return None
        except Exception:                                     # noqa: BLE001
            return None
        return user

    def _gate(self, path: str) -> bool:
        """Login gate: every `/api/*` path outside the whitelist requires a token.

        Why static resources are exempt: the login page itself lives at `/` (index.html) and `/static/*`;
        blocking them means the login form cannot even load. All data endpoints require login — this site
        used to be bare on :2000 and anyone could submit calculations.
        """
        if not path.startswith("/api/"):
            return True
        if path in _AUTH_PUBLIC:
            return True
        if self._session_user():
            return True
        self._json({"error": "未登录", "auth_required": True}, 401)
        return False

    def do_GET(self):                                         # noqa: N802
        if not self._access_check():
            return
        try:
            u = urlparse(self.path)
            if not self._gate(u.path):
                return
            self._route_get()
        except BrokenPipeError:
            pass
        except Exception as exc:                              # noqa: BLE001
            traceback.print_exc()
            self._error(500, f"{type(exc).__name__}: {exc}")

    def do_HEAD(self):                                        # noqa: N802
        self.do_GET()

    def do_POST(self):                                        # noqa: N802
        if not self._access_check():
            return
        try:
            u = urlparse(self.path)
            if not self._gate(u.path):
                return
            self._route_post()
        except Exception as exc:                              # noqa: BLE001
            traceback.print_exc()
            self._error(500, f"{type(exc).__name__}: {exc}")

    def do_DELETE(self):                                      # noqa: N802
        if not self._access_check():
            return
        try:
            u = urlparse(self.path)
            if not self._gate(u.path):
                return
            if u.path == "/api/history":
                jobs.get_history().clear()
                return self._json({"ok": True, "items": []})
            return self._error(404, f"未知路径：{u.path}")
        except Exception as exc:                              # noqa: BLE001
            traceback.print_exc()
            self._error(500, f"{type(exc).__name__}: {exc}")

    def _route_get(self) -> None:
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)

        # -------- static frontend
        if path in ("/", "/index.html"):
            return self._file(WEB_DIR / "index.html", "text/html; charset=utf-8")
        # Admin pages (2026-12-04): static HTML; the /api/admin/* data endpoints check the role separately
        if path in ("/admin", "/admin/", "/admin.html"):
            return self._file(WEB_DIR / "admin.html", "text/html; charset=utf-8")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")

        # -------- admin endpoints (2026-12-04): token + role=admin double check
        if path == "/api/admin/users":
            if not self._require_admin():
                return self._error(403, "需要管理员权限")
            return self._json({"ok": True,
                               "users": _auth.list_users(config.USERS_FILE)})

        if path == "/api/admin/history":
            if not self._require_admin():
                return self._error(403, "需要管理员权限")
            try:
                items = jobs.get_history().list()
                rc = jobs.get_reclaimer()
                groups = rc.groups(items)
            except Exception as exc:                          # noqa: BLE001
                return self._error(500, f"读取历史失败：{exc}")
            out = []
            # 【2026-12-04】Reuse count now uses **the real number of derived entries in history**:
            #   the cached reuse counter is bumped once per derived path (measured +2 for a single
            #   submission) and would overstate the figure; "how many history records derive from this
            #   reference entry" is deterministic and shrinks as derived entries are deleted, matching
            #   the list the user sees.
            derived_count = {}
            for it in items:
                src = it.get("derived_from")
                if src:
                    derived_count[src] = derived_count.get(src, 0) + 1
            for g in groups.values():
                e = g["entries"][0] if g.get("entries") else {}
                # Reference job_ids in this group (non-derived) → sum their derived counts
                ref_ids = [str(x.get("job_id")) for x in (g.get("entries") or [])
                           if not x.get("derived_from")]
                n_derived = sum(derived_count.get(rid, 0) for rid in ref_ids)
                out.append({
                    "key": list(g["key"]),
                    "job_ids": [j for j in g["job_ids"] if j],
                    "bytes": g["bytes"],
                    "reuse": n_derived,
                    "reuse_cached": g["reuse"],
                    "last_used": g["last_used"],
                    "entries": len(g["entries"]),
                    "wind_direction": e.get("wind_direction"),
                    "wind_speed": e.get("wind_speed"),
                    "ref_wind_height": e.get("ref_wind_height"),
                    "horizontal_res": e.get("horizontal_res"),
                    "vertical_res": e.get("vertical_res"),
                    "height_cap": e.get("height_cap"),
                    "profile_type": e.get("profile_type") or "power",
                    "created_at": e.get("created_at"),
                    "finished_at": e.get("finished_at"),
                })
            out.sort(key=lambda r: -(float(r.get("last_used") or 0)))
            return self._json({"ok": True, "groups": out})

        # -------- health check
        if path == "/api/health":
            mgr = jobs.get_manager()
            # 【S3b】This used to read only the in-memory `_domain_state`, so after a restart it reported
            #   `domain_ready: false` even when the domain was ready (the on-disk domain.json was fine).
            #   A read-back from disk here realigns the semantics with `/api/domain`.
            dom = _domain_state["info"] or _load_existing_domain()
            return self._json({
                "ok": True,
                "access_mode": "loopback-only" if config.LOOPBACK_ONLY
                               else "all-interfaces",
                "loopback_only": config.LOOPBACK_ONLY,
                "allowed_hosts": sorted(allowed_hosts()),
                "domain_ready": bool(dom),
                "domain_preparing": _domain_state["running"],
                "domain_error": _domain_state["error"],
                "buildings_file": str(config.BUILDINGS_SHP),
                "buildings_exists": config.BUILDINGS_SHP.exists(),
                "work_crs": config.WORK_CRS,
                "horizontal_res": config.HORIZONTAL_RES,
                "vertical_res": config.VERTICAL_RES,
                "height_cap": config.HEIGHT_CAP,
                "output_height": config.OUTPUT_HEIGHT,
                "max_concurrent_jobs": mgr.max_concurrent,
                "qgis_prefix": config.QGIS_PREFIX,
                "python": sys.executable,
                # ---- map configuration (key and security code come from env vars, see config.py) ----
                "amap_key": config.AMAP_KEY,
                "amap_security": config.AMAP_SECURITY_CODE,
                "amap_configured": bool(config.AMAP_KEY),
                "basemaps": config.basemaps(),
                # ---- 【S3】queue and rate limiting (for frontend/ops load visibility) ----
                "queue": _queue_snapshot(mgr),
            })

        if path == "/api/domain":
            dom = _domain_state["info"] or _load_existing_domain()
            if not dom:
                return self._json({
                    "ready": False,
                    "preparing": _domain_state["running"],
                    "error": _domain_state["error"],
                })
            info = dict(dom)
            if "bounds_wgs84" not in info:
                info["bounds_wgs84"] = _bounds_from_domain(info)
            # feasible varies with currently available memory, so it is recomputed **live** here,
            # with exactly the same rule as the urock_runner memory pre-check (estimated peak + 1 GiB headroom).
            try:
                est = config.estimate_urock_shape(info.get("plan_cells", 0))
                avail = config.available_ram_gb()
                info["estimate"] = est
                info["available_ram_gb"] = round(avail, 1)
                info["feasible"] = avail >= est["peak_gib"] + 1.0
            except Exception:                                 # noqa: BLE001
                pass
            return self._json({"ready": True, "domain": info})

        if path == "/api/domain/buildings":
            # 3D building model (**WGS84** coordinates; converted to GCJ-02 by the frontend for an AMap basemap)
            try:
                p = _ensure_buildings_3d()
            except Exception as exc:                          # noqa: BLE001
                traceback.print_exc()
                return self._error(500, f"建筑模型生成失败：{exc}")
            if p is None:
                return self._error(404, "建筑模型不存在（计算域还没准备？）")
            return self._file(p, "application/json; charset=utf-8")

        # -------- history
        if path == "/api/history":
            try:
                items = jobs.get_history().list()
            except Exception as exc:                          # noqa: BLE001
                traceback.print_exc()
                return self._error(500, f"读取历史失败：{exc}")
            # 【2026-12-01】History is no longer truncated by count; max is null (field kept for older frontends)
            return self._json({"items": items, "max": None})

        # -------- storage status (2026-12-01: budget and usage for ops/frontend)
        if path == "/api/storage":
            try:
                r = jobs.get_reclaimer()
                free = r.free()
                runs = r.runs_bytes()
                est = {}
                for label, (a, b, c) in (("20/3/150", (20, 3, 150)),
                                         ("15/3/150", (15, 3, 150)),
                                         ("10/3/150", (10, 3, 150))):
                    est[label] = r.estimate(a, b, c)
                return self._json({
                    "retention_on": bool(config.RETENTION_ON),
                    "floor_gb": round(r.min_free / 1024 ** 3, 2),
                    "free_gb": round(free / 1024 ** 3, 2),
                    "runs_gb": round(runs / 1024 ** 3, 2),
                    "history_count": len(jobs.get_history().list()),
                    "estimate_gb": {k: round(v / 1024 ** 3, 3) for k, v in est.items()},
                    "size_stats": r.stats(),
                })
            except Exception as exc:                          # noqa: BLE001
                traceback.print_exc()
                return self._error(500, f"读取存储状态失败：{exc}")

        # -------- login status (the login page and auto-login rely on it)
        if path == "/api/session":
            user = self._session_user()
            return self._json({"authenticated": bool(user), "user": user,
                               "bypass": config.LOGIN_BYPASS})

        # -------- jobs
        if path == "/api/jobs":
            mgr = jobs.get_manager()
            return self._json({
                # view() rather than to_dict(): derived entries (not 10 m/s) must inherit the progress of the
                # pending reference entry, otherwise the frontend progress bar stays at 0 (see jobs.view)
                "jobs": [mgr.view(j) for j in mgr.list_recent(50)],
            })

        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)", path)
        if m:
            jid = m.group(1)
            job = jobs.get_manager().get(jid)
            if job is None:
                # Not in memory after a restart; try restoring from disk (history depends on this)
                job = _restore_job_from_disk(jid)
            if not job:
                return self._error(404, "任务不存在")
            d = jobs.get_manager().view(job)      # derived entries follow the reference entry's progress
            d["log_tail"] = job.log_tail[-25:]
            return self._json(d)

        # -------- results
        m = re.fullmatch(
            r"/api/results/([0-9a-f]+)/"
            r"(image|meta|legend|vector|sample|grid|gridmeta|gridpng|buildings)",
            path)
        if m:
            job_id, kind = m.group(1), m.group(2)

            if kind == "image":
                png, _ = _render(job_id)
                return self._file(png, "image/png")

            if kind == "gridpng":
                # Backend-rendered cell image: one cell per pixel.
                # The frontend shows it with <img> (native browser rendering, no drawing failures).
                meta = _ensure_grid(job_id)
                if not meta:
                    return self._error(404, "格子数据不存在")
                paths = _job_result_paths(job_id)
                base = Path(paths["job"].run_dir) / "viz" / "grid"
                png = base.with_suffix(".grid.png")
                if not png.exists():
                    try:
                        gdal_ops.export_cell_png(
                            base, meta, config.RISK_LEVELS,
                            config.GUST_FACTOR)
                    except Exception as exc:                  # noqa: BLE001
                        traceback.print_exc()
                        return self._error(500, f"格子图生成失败：{exc}")
                if not png.exists():
                    return self._error(404, "格子图不存在")
                return self._file(png, "image/png")

            if kind == "grid":
                # Note: this is a module-level function, not a Handler method.
                # Writing self._serve_grid_blob(...) raises AttributeError.
                return _serve_grid_blob(self, job_id)

            if kind == "gridmeta":
                paths = _job_result_paths(job_id)
                if not paths:
                    return self._error(404, "任务未完成")
                meta = _ensure_grid(job_id)
                if not meta:
                    return self._error(404, "格子数据不存在")
                return self._json(meta)

            if kind == "buildings":
                # The 3D building model does not depend on wind conditions; it is a domain-level artifact,
                # not a job-level one. The route is kept for older frontend calls; /api/domain/buildings serves it.
                p = config.CONFIG_DIR / "buildings_3d.bld.json"
                if not p.exists():
                    return self._error(404, "建筑 3D 模型尚未生成")
                return self._file(p, "application/json; charset=utf-8")

            if kind == "meta":
                paths = _job_result_paths(job_id)
                if not paths:
                    return self._error(404, "任务未完成")
                _, summary = _render(job_id)
                tif = paths["hws_tif"]
                ds = gdal_ops.gdal.Open(str(tif)) if tif else None
                bounds = gdal_ops.raster_bounds_wgs84(ds) if ds else None
                ds = None
                job = paths["job"]
                return self._json({
                    "job_id": job_id,
                    "wind_speed": job.wind_speed,
                    "wind_direction": job.wind_direction,
                    "ref_wind_height": job.ref_wind_height,
                    "horizontal_res": job.horizontal_res,
                    "vertical_res": job.vertical_res,
                    "height_cap": job.height_cap,
                    "output_height": job.output_height,
                    "gust_factor": config.GUST_FACTOR,
                    # 【2026-10-28】now that resolution is selectable, the frontend "each cell = ? m" must follow this result
                    "cell_size_m": job.horizontal_res,
                    "bounds_wgs84": bounds,
                    "stats": summary,
                    "elapsed_s": job.elapsed_s,
                    "artifacts": (job.result or {}).get("artifacts"),
                })

            if kind == "legend":
                return self._json({
                    "gust_factor": config.GUST_FACTOR,
                    "levels": [
                        {"level": lv, "name": nm, "min_gust": lo, "color": col}
                        for (lv, nm, lo, col) in config.RISK_LEVELS
                    ],
                })

            if kind == "vector":
                paths = _job_result_paths(job_id)
                if not paths or not paths["fgb"]:
                    return self._error(404, "无矢量产物")
                gj = gdal_ops.build_overview_geojson(Path(paths["fgb"]))
                return self._json(gj)

            if kind == "sample":
                paths = _job_result_paths(job_id)
                if not paths:
                    return self._error(404, "任务未完成")
                # Two uses:
                #   ?i=&j=      by grid index (frontend hover, fast)
                #   ?x=&y=      by projected coordinates (kept for compatibility)
                if "i" in qs and "j" in qs:
                    try:
                        gi = int(float(qs["i"][0]))
                        gj = int(float(qs["j"][0]))
                    except ValueError:
                        return self._error(400, "i / j 必须是整数")
                    d = sample_grid_cell(job_id, gi, gj)
                    if d is None:
                        return self._error(404, "取不到该格数据")
                    return self._json(d)

                try:
                    x = float(qs.get("x", [""])[0])
                    y = float(qs.get("y", [""])[0])
                except ValueError:
                    return self._error(400, "需要 i/j 或 x/y 参数")
                v = gdal_ops.sample_raster(Path(paths["hws_tif"]), x, y)
                if v is None:
                    return self._json({"x": x, "y": y, "hws": None})
                lv, nm, col = config.risk_level(v * config.GUST_FACTOR)
                return self._json({
                    "x": x, "y": y, "hws": round(v, 3),
                    "gust": round(v * config.GUST_FACTOR, 3),
                    "level": lv, "level_name": nm, "color": col,
                })

        return self._error(404, f"未知路径：{path}")

    def _route_post(self) -> None:
        u = urlparse(self.path)
        path = u.path

        # -------- login / logout
        if path == "/api/login":
            body = self._read_json()
            user = str(body.get("user") or "").strip()
            pw = str(body.get("password") or "")
            ip = _client_ip(self)
            # 【2026-12-04】Mutually exclusive entries: the user entry accepts only users, the admin entry only admins
            mode = str(body.get("mode") or "user").lower()
            if mode not in ("user", "admin"):
                mode = "user"

            if config.LOGIN_BYPASS:
                # Passwordless mode (user request 2026-10-29): no credential check, one click gets in.
                # 【2026-11-25】With multiple accounts, config.LOGIN_USER can no longer be hardcoded:
                #   if users.json has no such key ⇒ the issued token is rejected by _session_user.
                #   Use the first enabled account instead; fall back to the configured account only if none.
                # 【2026-12-04】Pick an account of the same role as the entry, otherwise entry exclusivity blocks passwordless login
                users = (_auth.load_users(config.USERS_FILE).get("users") or {})
                active = [u for u, r in users.items()
                          if isinstance(r, dict) and not r.get("disabled")
                          and (str(r.get("role") or "user") == mode)]
                if not active:
                    active = [u for u, r in users.items()
                              if isinstance(r, dict) and not r.get("disabled")]
                user = active[0] if active else config.LOGIN_USER
                print(f"[auth] 免密登录 ip={ip} as={user!r} mode={mode}", flush=True)
            else:
                wait = _auth.retry_after(ip)
                if wait > 0:
                    return self._error(429, f"尝试次数过多，请 {wait} 秒后再试")
                who = _auth.authenticate(config.USERS_FILE, user, pw,
                                         config.LOGIN_USER, config.LOGIN_PASSWORD)
                if not who:
                    _auth.note_failure(ip)
                    print(f"[auth] 登录失败 ip={ip} user={user!r}", flush=True)
                    return self._error(401, "账号或密码不正确")
                _auth.clear_failures(ip)
                user = who
                print(f"[auth] 登录成功 ip={ip} user={user!r}", flush=True)

            _users = (_auth.load_users(config.USERS_FILE).get("users") or {})
            _rec = _users.get(user)
            _role = str((_rec or {}).get("role") or "user")
            # 【2026-12-04】Mutually exclusive entries: admins enter via the admin entry only, users via the user entry only
            if mode == "admin" and _role != "admin":
                _auth.clear_failures(ip)
                return self._error(403, "该账号不是管理员，请从「用户登录」进入")
            if mode == "user" and _role == "admin":
                _auth.clear_failures(ip)
                return self._error(403, "管理员账号请从「管理员登录」进入")
            _pv = int(_rec.get("pv", 0)) if isinstance(_rec, dict) else 0
            token = _auth.issue(config.SESSION_SECRET, user, config.SESSION_TTL_S,
                                pv=_pv)
            # The token goes in the **response body** and the frontend keeps it in memory; any cookie issued
            # historically is cleared so old browsers stop sending lw_sess (cookie scheme before 2026-10-29).
            return self._json(
                {"ok": True, "user": user, "token": token,
                 # The role decides where the frontend goes after login: admin → /admin, user → the main site
                 "role": _role,
                 "bypass": config.LOGIN_BYPASS},
                extra={"Set-Cookie": _auth.clear_cookie_header()})

        # -------- admin: account management (2026-12-04)
        if path == "/api/admin/users":
            me = self._require_admin()
            if not me:
                return self._error(403, "需要管理员权限")
            body = self._read_json()
            name = str(body.get("user") or "").strip()
            # 【2026-12-04】Admins can only create "user" accounts: the role is hardcoded to user, any role in the request is ignored
            ok, msg = _auth.create_user(config.USERS_FILE, name,
                                        str(body.get("password") or ""),
                                        "user")
            if not ok:
                return self._error(400, msg)
            print(f"[admin] {me} 创建用户 {name!r}", flush=True)
            return self._json({"ok": True, "message": msg})

        if path == "/api/admin/users/update":
            me = self._require_admin()
            if not me:
                return self._error(403, "需要管理员权限")
            body = self._read_json()
            target = str(body.get("user") or "").strip()
            # 【2026-12-04】Admin accounts cannot modify each other; one's **own** user name and password can change
            if _auth.role_of(config.USERS_FILE, target) == "admin" and target != me:
                return self._error(400, "不能修改其他管理员账号（只能修改用户账号）")
            new_user = (str(body.get("new_user")).strip()
                        if body.get("new_user") is not None else None)
            pw = str(body.get("password") or "") or None
            if not new_user and not pw:
                return self._error(400, "没有要修改的内容")
            ok, msg = _auth.update_user(config.USERS_FILE, target, new_user, pw)
            if not ok:
                return self._error(400, msg)
            print(f"[admin] {me} 修改账号 {target!r} -> {new_user or target!r}"
                  + ("（含改密）" if pw else ""), flush=True)
            return self._json({"ok": True, "message": msg,
                               "user": new_user or target})

        if path == "/api/admin/users/delete":
            me = self._require_admin()
            if not me:
                return self._error(403, "需要管理员权限")
            body = self._read_json()
            target = str(body.get("user") or "").strip()
            if target == me:
                return self._error(400, "不能删除当前登录的管理员账号")
            # 【2026-12-04】Admin accounts cannot be deleted (only user accounts)
            if _auth.role_of(config.USERS_FILE, target) == "admin":
                return self._error(400, "管理员账号不能删除（只能删除用户账号）")
            ok, msg = _auth.delete_user(config.USERS_FILE, target)
            if not ok:
                return self._error(400, msg)
            print(f"[admin] {me} 删除账号 {target!r}", flush=True)
            return self._json({"ok": True, "message": msg})

        # -------- admin: history (reference entries) management
        if path == "/api/admin/history/delete":
            me = self._require_admin()
            if not me:
                return self._error(403, "需要管理员权限")
            body = self._read_json()
            ids = [str(x) for x in (body.get("job_ids") or []) if x]
            if not ids:
                return self._error(400, "缺少 job_ids")
            hist = jobs.get_history()
            rc = jobs.get_reclaimer()
            items = hist.list()
            groups = rc.groups(items)
            # Target set + all derived entries (derived_from points into the deleted set; recursive)
            targets = set(ids)
            changed = True
            while changed:
                changed = False
                for it in items:
                    jid = it.get("job_id")
                    if jid and jid not in targets and it.get("derived_from") in targets:
                        targets.add(jid)
                        changed = True
            # Delete group by group (any group containing a target or a derived entry is deleted)
            freed = 0
            removed_dirs = []
            for g in groups.values():
                if set(g["job_ids"]) & targets:
                    res = rc.evict(g)
                    freed += int(res.get("bytes") or 0)
                    removed_dirs.extend(res.get("dirs") or [])
            hist.drop(targets)
            print(f"[admin] {me} 删除参考档 {sorted(targets)} 释放 {freed/1048576:.1f} MB",
                  flush=True)
            return self._json({"ok": True, "deleted": sorted(targets),
                               "freed_bytes": freed, "dirs": removed_dirs})

        if path == "/api/logout":
            # Tokens are stateless and live only in client memory — the server just clears any stale cookie
            return self._json({"ok": True},
                              extra={"Set-Cookie": _auth.clear_cookie_header()})

        # -------- self-service password change (2026-11-25): login required; all old tokens become invalid
        if path == "/api/password":
            user = self._session_user()
            if not user:
                return self._error(401, "未登录")
            body = self._read_json()
            old_pw = str(body.get("old_password") or "")
            new_pw = str(body.get("new_password") or "")
            ip = _client_ip(self)
            wait = _auth.retry_after(ip)
            if wait > 0:
                return self._error(429, f"尝试次数过多，请 {wait} 秒后再试")
            ok, msg, pv = _auth.change_password(config.USERS_FILE, user, old_pw, new_pw)
            if not ok:
                # Guessing the old password is as sensitive as guessing the login password; shared failure counter
                if msg == "旧密码不正确":
                    _auth.note_failure(ip)
                return self._error(400, msg)
            _auth.clear_failures(ip)
            token = _auth.issue(config.SESSION_SECRET, user, config.SESSION_TTL_S,
                                pv=pv)
            print(f"[auth] 修改密码 ip={ip} user={user!r}", flush=True)
            return self._json({"ok": True, "user": user, "token": token,
                               "note": "其它页面的登录已失效，需要重新登录"})

        # -------- parameter estimate (for the frontend "estimated time"; creates no job, changes no state)
        if path == "/api/estimate":
            body = self._read_json()
            try:
                info = _estimate_params(body)
            except ValueError as exc:
                return self._error(400, str(exc))
            return self._json(info)

        if path == "/api/history/clear":
            try:
                jobs.get_history().clear()
            except Exception as exc:                          # noqa: BLE001
                return self._error(500, f"清空失败：{exc}")
            return self._json({"ok": True, "items": []})

        if path == "/api/domain/prepare":
            # 【Public edition】This repository ships no building data: report it clearly instead of raising a GDAL error
            if not config.BUILDINGS_SHP.exists():
                return self._error(409,
                    "本仓库是公开代码版，不含城市建筑/树木数据（data/LIWANbuilding、data/LIWANtree）。"
                    "请自行放入数据后重试，详见仓库根目录 DATA.md。")
            info = ensure_domain(blocking=True)
            if not info:
                return self._error(500, _domain_state["error"] or "准备失败")
            if "bounds_wgs84" not in info:
                info = dict(info)
                info["bounds_wgs84"] = _bounds_from_domain(info)
            # 【S3b · 2026-10-27】Build the **3D building model** right after the domain is prepared
            #   (18,835 blocks / 3.7 MB, measured 1~2 s).
            #   The first switch to the 3D view then needs no lazy build; failures are only logged and do not affect the domain.
            try:
                b3d = _ensure_buildings_3d()
                info = dict(info)
                info["buildings_3d"] = bool(b3d)
            except Exception as exc:                          # noqa: BLE001
                traceback.print_exc()
                print(f"[domain] 3D 建筑模型生成失败（不影响域准备）：{exc}",
                      flush=True)
            return self._json({"ready": True, "domain": info})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/cancel", path)
        if m:
            mgr = jobs.get_manager()
            job_id = m.group(1)
            # If it is not in memory (e.g. after a restart), check disk first:
            # otherwise a "finished old job" is misreported as "job does not exist".
            if mgr.get(job_id) is None:
                _restore_job_from_disk(job_id)
            ok, msg = mgr.cancel(job_id)
            job = mgr.get(job_id)
            if job is None:
                jf = config.RUNS_DIR / job_id / "job.json"
                if jf.exists():
                    try:
                        st = json.loads(jf.read_text(encoding="utf-8")).get("status")
                    except Exception:                         # noqa: BLE001
                        st = None
                    if st:
                        return self._error(409, f"该任务状态是 {st}，无需取消")
                return self._error(404, msg)
            if not ok:
                return self._error(409, msg)
            return self._json({
                "ok": True,
                "message": msg,
                "job": mgr.view(job),
            })

        if path == "/api/jobs":
            body = self._read_json()
            try:
                speed = float(body.get("wind_speed", config.DEFAULT_WIND_SPEED))
                direction = float(body.get("wind_direction",
                                           config.DEFAULT_WIND_DIRECTION))
            except (TypeError, ValueError):
                return self._error(400, "wind_speed / wind_direction 必须是数字")

            if not (0 <= speed <= 80):
                return self._error(400, "wind_speed 需在 0–80 m/s 之间")
            direction %= 360.0

            # ---- 【2026-11-12】Wind reference height exposed to users (was hardcoded to 10 m) ----
            #   Engine-side this maps to z_ref: power-law profile V(z) = V_ref·(z/z_ref)^p,
            #   so with the same V_ref the wind speed at 1.5 m changes with the reference height.
            #   Range 0.5–500 m: below 0.5 m is unphysical; above 500 m exceeds local buildings and
            #   common observation heights, and power-law extrapolation error grows large.
            try:
                ref_h = float(body.get("ref_wind_height",
                                       config.REF_WIND_HEIGHT)
                              or config.REF_WIND_HEIGHT)
            except (TypeError, ValueError):
                return self._error(400, "ref_wind_height 必须是数字")
            if not (0.5 <= ref_h <= 500):
                return self._error(400, "风速参考高度需在 0.5–500 m 之间")

            # ---- 【2026-11-18】Wind profile: power (default) / urban / user ----
            #   power: V(z)=V_ref·(z/z_ref)^p (p derived from building density)
            #   urban: urban canopy exponential profile (exponential below mean building height, logarithmic above)
            #   user : user-supplied table (height, wind speed) — **absolute speeds, the input wind speed has no effect**
            profile_type = str(body.get("profile_type") or "power").lower()
            if profile_type not in ("power", "urban", "user"):
                return self._error(400, "profile_type 只能是 power / urban / user")
            profile_points = None
            if profile_type == "user":
                raw = body.get("profile_points")
                if not isinstance(raw, list) or len(raw) < 2:
                    return self._error(400, "自定义廓线至少需要 2 个点")
                if len(raw) > 200:
                    return self._error(400, "自定义廓线最多 200 个点")
                pts = []
                for it in raw:
                    try:
                        z = float(it[0]); v = float(it[1])
                    except (TypeError, ValueError, IndexError):
                        return self._error(400, "自定义廓线的每一行都要是 [高度, 风速]")
                    if not (0 <= z <= 600):
                        return self._error(400, "自定义廓线高度需在 0–600 m")
                    if not (0 <= v <= 200):
                        return self._error(400, "自定义廓线风速需在 0–200 m/s")
                    pts.append([z, v])
                pts.sort(key=lambda p: p[0])
                for i in range(1, len(pts)):
                    if pts[i][0] - pts[i - 1][0] < 0.1:
                        return self._error(400, "自定义廓线的高度必须严格递增（间隔 ≥0.1 m）")
                    if pts[i][1] < pts[i - 1][1]:
                        return self._error(400, "自定义廓线的风速必须随高度不减")
                profile_points = pts

            if not (_domain_state["info"] or _load_existing_domain()):
                return self._error(409, "计算域尚未准备，请先调用 /api/domain/prepare")

            # ---- 【2026-10-28】resolution / dz / cap come from the frontend (previously hardcoded in config) ----
            est = None
            try:
                est = _estimate_params(body)
            except ValueError as exc:
                return self._error(400, str(exc))
            # 【2026-10-28】Per user request, **"over-limit submission forbidden" is removed**:
            # previously exceeding the memory/time limits returned 409 immediately; now the job is submitted anyway
            # and the over-limit information comes back via estimate.warn for an orange frontend warning (not blocking).
            if est.get("reason"):
                print(f"[submit] ⚠️ 超出建议上限但不拦：{est['reason']}", flush=True)

            mgr = jobs.get_manager()

            # ---- 【S3】queue cap + per-IP submit rate limit ("anyone can submit" must resist abuse) ----
            _deny = _submit_guard(self, mgr)
            if _deny is not None:
                return _deny

            try:
                job = mgr.submit(
                    wind_speed=speed, wind_direction=direction,
                    ref_wind_height=ref_h,
                    profile_type=profile_type,
                    profile_points=profile_points,
                    horizontal_res=est["horizontal_res"],
                    vertical_res=est["vertical_res"],
                    height_cap=est["height_cap"],
                    force=bool(body.get("force")),
                )
            except storage.StorageError as exc:
                # 【2026-12-01】Not enough space even after cleanup → 507, do not start the calculation
                print(f"[submit] 空间不足，拒绝提交：{exc}", flush=True)
                return self._json({"error": str(exc), "storage": exc.detail}, 507)
            _SUBMIT_RL[_client_ip(self)] = time.time()
            return self._json({"job": mgr.view(job), "estimate": est}, 201)

        return self._error(404, f"未知路径：{path}")


def _grid_paths(job) -> tuple[Path, Path]:
    """Return the paths of (grd binary, grd.json metadata)."""
    base = Path(job.run_dir) / "viz" / "grid"
    return base.with_suffix(".grd"), base.with_suffix(".grd.json")


def _ensure_grid(job_id: str) -> dict | None:
    """Ensure the cell data exists and is the current format version; regenerate otherwise."""
    paths = _job_result_paths(job_id)
    if not paths:
        return None
    job = paths["job"]
    grd, meta_p = _grid_paths(job)

    need_build = not (grd.exists() and meta_p.exists())
    if not need_build:
        # ⚠️ Version check: checking file existence alone is not enough — after a code upgrade old
        #    caches lack fields, so the format version must be compared and stale data regenerated.
        try:
            cur = json.loads(meta_p.read_text(encoding="utf-8"))
            if cur.get("grid_format_version") != gdal_ops.GRID_FORMAT_VERSION:
                need_build = True
        except Exception:                                     # noqa: BLE001
            need_build = True

    if need_build:
        hws = paths.get("hws_tif")
        if not hws:
            return None
        # The building file always uses the main config/ store (the Tier-2 domain was removed on 2026-10-29)
        bld = config.CONFIG_DIR / "domain_buildings.fgb"
        try:
            gdal_ops.export_cell_grid(
                Path(hws), bld,
                grd.with_suffix(""), gust_factor=config.GUST_FACTOR)
        except Exception as exc:                              # noqa: BLE001
            traceback.print_exc()
            raise RuntimeError(f"格子数据生成失败：{exc}") from exc

    if not meta_p.exists():
        return None
    try:
        return json.loads(meta_p.read_text(encoding="utf-8"))
    except Exception:                                         # noqa: BLE001
        return None


def _serve_grid_blob(handler, job_id: str) -> None:
    """Send the cell binary data (Float32 little-endian, row-major).

    Binary instead of JSON: 578k cells as JSON would be 10 MB+, the binary is only 2.2 MB.
    The first argument is a Handler instance (module-level function, not in the class).
    """
    paths = _job_result_paths(job_id)
    if not paths:
        return handler._error(404, "任务未完成")
    _ensure_grid(job_id)
    grd, _meta = _grid_paths(paths["job"])
    if not grd.exists():
        return handler._error(404, "格子数据不存在")
    handler._send(200, grd.read_bytes(), "application/octet-stream",
                  extra={"X-Data-Format": "float32-le-rowmajor"})


def _grid_cache():
    """Single-slot cache for the cell binary (invalidated by path + mtime).

    Sampling a cell by grid index on hover needs to read a 2.2 MB binary. Re-reading it on every
    request makes mouse movement visibly stutter, so one copy is cached.
    """
    return _GRID_CACHE


_GRID_CACHE: dict = {"key": None, "arr": None}


def sample_grid_cell(job_id: str, i: int, j: int) -> dict | None:
    """Return the gust wind speed of one cell by grid index (None means no data in that cell)."""
    import numpy as _np

    paths = _job_result_paths(job_id)
    if not paths:
        return None
    job = paths["job"]
    meta = _ensure_grid(job_id)
    if not meta:
        return None
    grd = Path(job.run_dir) / "viz" / "grid.grd"
    if not grd.exists():
        return None

    key = (str(grd), grd.stat().st_mtime_ns)
    cache = _grid_cache()
    if cache["key"] != key:
        arr = _np.fromfile(str(grd), dtype="<f4")
        cache["key"] = key
        cache["arr"] = arr
    arr = cache["arr"]
    W, H = int(meta["width"]), int(meta["height"])
    if arr.size != W * H:
        return None
    if not (0 <= i < W and 0 <= j < H):
        return None

    v = float(arr[j * W + i])
    if not (v == v) or v <= 0:          # NaN or 0 (inside a building / not solved)
        return {"i": i, "j": j, "hws": None}
    gf = config.GUST_FACTOR
    lv, nm, col = config.risk_level(v * gf)
    return {
        "i": i, "j": j,
        "hws": round(v, 3),
        "gust": round(v * gf, 3),
        "level": lv, "level_name": nm, "color": col,
    }


def _bounds_from_domain(info: dict) -> list[list[float]]:
    """Convert the projected compute-domain extent to WGS84 [[s,w],[n,e]]."""
    from osgeo import osr
    src = osr.SpatialReference()
    src.ImportFromEPSG(int(str(info["crs"]).split(":")[1]))
    dst = osr.SpatialReference()
    dst.ImportFromEPSG(4326)
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    dst.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    ct = osr.CoordinateTransformation(src, dst)
    x0, y0, _ = ct.TransformPoint(info["xmin"], info["ymin"])
    x1, y1, _ = ct.TransformPoint(info["xmax"], info["ymax"])
    return [[y0, x0], [y1, x1]]


def _lan_ips() -> list[str]:
    """List the LAN IPv4 addresses of this machine, so startup output can show directly usable URLs."""
    import socket
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:                                         # noqa: BLE001
        pass
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("<SERVER_IP>", 80))       # no actual packet is sent; only used to obtain the local egress IP
            ips.append(s.getsockname()[0])
            s.close()
        except Exception:                                     # noqa: BLE001
            pass
    return ips


def main() -> int:
    print("=" * 74)
    print("荔湾区大风风险网站 · 服务启动")
    print("=" * 74)

    # JVM option sanity check — surface "weird failures found after half an hour" early
    from server.qgis_env import validate_java_opts
    jvm_problems = validate_java_opts(config.JAVA_TOOL_OPTIONS)
    if jvm_problems:
        print("  ❌ JVM 参数非法，计算一定会失败：")
        for p in jvm_problems:
            print(f"     · {p}")
        print()

    print(f"  建筑数据 : {config.BUILDINGS_SHP} "
          f"({'存在' if config.BUILDINGS_SHP.exists() else '❌ 不存在'})")
    print(f"  工作坐标系: {config.WORK_CRS}")
    print(f"  网格      : 水平 {config.HORIZONTAL_RES:g} m / "
          f"垂直 {config.VERTICAL_RES:g} m / 封顶 {config.HEIGHT_CAP:g} m")
    print(f"  行人高度  : {config.OUTPUT_HEIGHT:g} m")
    print(f"  QGIS 前缀 : {config.QGIS_PREFIX or '(未设置 QGIS_PREFIX_PATH)'}")
    print(f"  Python    : {sys.executable}")

    dom = _load_existing_domain()
    if dom:
        print(f"  计算域    : 已就绪 {dom['area_km2']:.2f} km²，"
              f"3D 单元 {dom['total_3d_cells']:,.0f}"
              f"（{'可行' if dom['feasible'] else '⚠️ 内存可能不足'}）")
    else:
        print("  计算域    : 未准备（首次提交计算或调用 /api/domain/prepare 时自动准备）")

    # ---------------------------------------------------------------- binding
    print()
    print("  " + "-" * 68)
    try:
        servers = bind_servers(Handler, config.HOST, config.PORT)
    except OSError as exc:
        print(f"  ❌ 无法绑定端口 {config.PORT} —— {exc}")
        print("     常见原因：端口已被占用。可用环境变量换端口，例如：")
        print("       set LW_PORT=8080")
        print("  " + "-" * 68)
        return 1

    bound = [s.server_address for s in servers]

    if config.LOOPBACK_ONLY:
        print("  🔒 访问模式：仅本机（局域网无法访问）")
        print()
        print("  【在浏览器里打开】")
        print(f"      http://127.0.0.1:{config.PORT}/")
        print(f"      http://localhost:{config.PORT}/")
        print()
        print("  ✅ localhost 与 127.0.0.1 都可以用")
        print("     （已同时监听 IPv4 回环与 IPv6 回环，两个名字都通）")
        print("  ✅ 只监听回环接口，同一局域网的其他设备连不上")
        print("  ✅ 已开启 Host 头校验，防 DNS 重绑定")
        print()
        print("  如需临时让局域网访问（例如给同事演示）：")
        print("      set LW_HOST=0.0.0.0 & set LW_LOOPBACK_ONLY=0")
        print("      ⚠️ 这会把服务暴露给整个局域网，用完请改回。")
    else:
        print("  ⚠️  访问模式：全局监听（局域网可访问）")
        print()
        for addr in bound:
            host = addr[0]
            shown = f"[{host}]" if ":" in host else host
            print(f"      http://{shown}:{config.PORT}/")
        for ip in _lan_ips():
            print(f"      http://{ip}:{config.PORT}/        （局域网内其他设备可用）")
        print()
        print("  ⚠️ 当前配置会让同网段任何设备访问本服务。")
        print("     仅建议临时演示使用；用完后去掉 LW_LOOPBACK_ONLY=0 重启即可。")
    print("  " + "-" * 68)
    print()

    for srv in servers:
        srv.daemon_threads = True
    try:
        serve_forever(servers)
    finally:
        jobs.get_manager().stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
