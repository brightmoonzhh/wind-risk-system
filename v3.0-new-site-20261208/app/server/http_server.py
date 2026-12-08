"""荔湾区大风风险网站 · HTTP 服务（纯 Python 标准库，零第三方依赖）。

为什么不用 FastAPI/Flask
------------------------
现场部署环境常常装不上 pip 包（代理、内网、磁盘、内存限制）。而这个服务的
全部需求只是"几个 JSON 接口 + 静态文件 + 转发一次计算进程"，标准库完全够用。
依赖越少，交付越可靠。唯一的外部依赖是 QGIS 自带的 GDAL/numpy/PIL —— 而
它们是 URock 本来的前置条件，不算额外引入。

启动::

    set QGIS_PREFIX_PATH=D:\\RuanJian\\QGIS\\apps\\qgis
    python app\\server\\http_server.py

接口一览
--------
    GET  /                         前端页面
    GET  /api/health               环境与域准备状态
    GET  /api/domain               计算域元信息（面积/网格/单元数/范围）
    POST /api/domain/prepare       首次准备计算域（凸包+裁边+高度封顶）
    POST /api/jobs                 提交计算 {'wind_speed':.., 'wind_direction':..}
    GET  /api/jobs                 最近任务列表
    GET  /api/jobs/{id}            单个任务状态与进度
    POST /api/jobs/{id}/cancel     取消任务（排队中→跳过；运行中→杀进程树）
    GET  /api/results/{id}/image   分级着色 PNG
    GET  /api/results/{id}/meta    结果元信息（范围、统计、分级占比）
    GET  /api/results/{id}/legend  图例
    GET  /api/results/{id}/sample?x=&y=   按投影坐标取点
    GET  /api/results/{id}/vector  精简矢量风场（可选）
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

# 不需要登录就能访问的接口（其余 /api/* 一律要会话 cookie）
_AUTH_PUBLIC = {"/api/session", "/api/login", "/api/logout"}

# ===========================================================================
# 访问控制：仅本机可访问
#
# 设计目标（对应"这个网站只能我这台电脑私用"）：
#   1. 只绑定回环地址 —— 局域网网卡根本不监听，外部连不上
#   2. 拒绝非回环来源的连接 —— 双保险，万一绑定被改错也拦住
#   3. 校验 Host 头 —— 防 DNS 重绑定（恶意网页把域名解析到 127.0.0.1，
#      诱导你的浏览器去访问本机服务；绑回环挡不住这种"从你浏览器发起"的攻击）
#
# 为什么同时绑 127.0.0.1 和 ::1：
#   实测这台机器上 localhost 优先解析到 IPv6 的 ::1（DNS 顺序是 verbatim，
#   返回 [::1, 127.0.0.1]）。只绑 IPv4 会导致浏览器访问 localhost 打不开；
#   只绑 0.0.0.0 则会让局域网也能访问。两个回环都绑才同时满足
#   "只有本机能用" 和 "localhost 与 127.0.0.1 都能打开"。
# ===========================================================================

# ===========================================================================
# 【S3 · 2026-10-27】提交限流 + 队列上限（"所有人可提交"必须防刷）
#
# 背景：新站公网开放，任何人点一下"开始计算"就吃掉整机 24 核 ~11 min。
# 规则（都可用环境变量调）：
#   · LW_SUBMIT_WINDOW（默认 60 s）：同一 IP 两次提交的最小间隔
#   · LW_QUEUE_MAX（默认 3）      ：排队上限，超了直接 429
# 反代场景下优先取 X-Forwarded-For 的第一个地址（目前未上反代，留着备用）。
# ===========================================================================
_SUBMIT_RL: dict[str, float] = {}
#: 【S3b】可按需 gzip 的 MIME（文本类产物）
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
    """解析并校验 分辨率/dz/封顶，返回估算结果（前端"预计时间"用）。

    允许值（与前端滑杆一致）：
        水平分辨率 **5–20 m（整数步进 1）**
        垂直分辨率 **2–10 m（整数步进 1）**   —— 引擎入参 `--dz` 是 int
        封顶高度 **90 m ~ 本区域最高建筑（步进 10 m）**

    ⚠️ 封顶的"有效值"受**当前计算域**限制：域是按 `LW_HEIGHT_CAP`（现 150 m）建的，
       请求更高时按 150 m 计算（要真正放开必须重建计算域，会让缓存全部失效）。
       返回值里给 `cap_effective` 与 `cap_note`，前端据此提示。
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

    # 当前计算域的实际封顶：0/缺省 = 不封顶（域里保留真实高度）
    dom_cap = float(dom.get("height_cap") or 0.0)
    cap_eff = cap if dom_cap <= 0 else min(cap, dom_cap)

    plan_ref = dom.get("hull_cells") or dom.get("plan_cells") or None
    ref_res = dom.get("horizontal_res") or config.HORIZONTAL_RES
    # 域可能是按别的 res 建的；规划格数按面积换算到 15 m 口径。
    # ⚠️ 层数**不**从 domain.json 取：那里是 estimate_urock_shape（按默认封顶 150 推的 72 层），
    #    而 estimate.py 里的 72 层是**实测**基准；两者数值相同但来源不同，别混用。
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
    """确保 `config/buildings_3d.bld.json` 存在（前端 3D 视图用）。

    · 幂等：文件在就直接返回；`force=True` 时重建；
    · 依赖域产物 `config/domain_buildings.fgb`；域未准备时返回 None；
    · 失败抛异常，由调用方决定记日志还是报错。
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
    """排队/运行中的任务数 + 限流参数（给 /api/health 与 429 提示用）。"""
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
    """None = 放行；否则返回"已发送的 429 响应"。"""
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
    # 顺手清理过期记录，避免字典无限增长
    if len(_SUBMIT_RL) > 256:
        horizon = now - SUBMIT_WINDOW * 10
        for k in [k for k, v in _SUBMIT_RL.items() if v < horizon]:
            _SUBMIT_RL.pop(k, None)
    return None


# 允许的 Host 头（含端口形式，比对时会剥掉端口）
_HOST_ALLOW_BASE = {
    "127.0.0.1", "localhost", "::1",
    "0:0:0:0:0:0:0:1", "0000:0000:0000:0000:0000:0000:0000:0001",
}


def _is_loopback_ip(host: str) -> bool:
    """判断一个地址字符串是否为回环地址。"""
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def allowed_hosts() -> set[str]:
    """本机允许的 Host 头集合（含本机主机名，方便用 http://<计算机名>:8077 访问）。

    【新站 · 2026-10-27】新增 `LW_ALLOWED_HOSTS`（逗号/空格分隔）：
    旧站只服务本机，公网部署后必须显式放行对外的域名/IP，否则一律 403。
    未设置时行为与旧站**完全一致**（向后兼容）。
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


# Host 头解析：RFC 3986 允许三种形式
#   主机名 / IPv4        example.com:8080
#   IPv6 字面量（带方括号） [::1]:8080
# 方括号形式必须严格匹配到底，否则像 "[::1].evil.com" 这种会被误当成 ::1。
_HOST_BRACKET_RE = re.compile(r"^\[([0-9A-Fa-f:.]+)\](?::(\d+))?$")
_HOST_PLAIN_RE = re.compile(r"^([^:]+)(?::(\d+))?$")


def _host_header_ok(value: str | None) -> bool:
    """校验 Host 头是否指向本机。

    注意解析要严格：早期版本用 `v[1:].split("]")[0]` 取方括号内容，
    会把 `[::1].evil.com` 解析成 `::1` 从而**误放行** ——
    而这正是 Host 校验要防的攻击方式。现在用正则严格要求整串匹配。
    """
    if not value:
        # HTTP/1.0 或未带 Host：出于兼容放行（来源已被回环限制）
        return True
    v = value.strip().lower()
    if v.startswith("["):
        m = _HOST_BRACKET_RE.match(v)
        if not m:
            return False                     # 方括号没闭合或后面还有东西
        host = m.group(1)
    else:
        m = _HOST_PLAIN_RE.match(v)
        if not m:
            return False
        host = m.group(1)
    return host in allowed_hosts()


def loopback_bind_targets() -> list[tuple[int, str]]:
    """返回可用的回环绑定目标 [(地址族, 地址), ...]。"""
    targets: list[tuple[int, str]] = []
    # IPv4 回环
    targets.append((socket.AF_INET, "127.0.0.1"))
    # IPv6 回环（不是所有系统都启用，探测失败就跳过）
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
    """IPv6 回环上的 HTTP 服务。

    必须关掉双栈（IPV6_V6ONLY=1），否则 ::1 的套接字会同时占用 IPv4 端口，
    与另一个 127.0.0.1 的服务争抢，第二个绑定就会失败。
    """
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


def bind_servers(handler_cls, host: str, port: int) -> list[ThreadingHTTPServer]:
    """按配置创建监听套接字。返回已绑定的 server 列表。"""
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
    """在后台线程中各启动一个 server，主线程等待中断。"""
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
# 计算域准备（可能耗时，用独立线程做一次）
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
        # 【2026-10-28】0 = 不封顶：把"封顶"留给每次请求的 --cap，域里保留真实高度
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
# 结果访问
# ---------------------------------------------------------------------------
def _job_result_paths(job_id: str) -> dict:
    """取任务的结果路径。若内存里没有（例如服务重启过），从磁盘恢复。

    为什么需要恢复：任务表在内存里，服务一重启就空了。但历史记录里的条目
    仍然指向那些 job_id —— 如果不从磁盘恢复，点历史记录会报"任务不存在"。
    磁盘上的 runs/<job_id>/job.json 与 result.json 是完整的事实来源。

    【2026-10-29】小区级精算（Tier-2）功能已整体删除，这里只认主库 runs/。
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
    """从 runs/<job_id>/ 或 work/derived/<job_id>/ 恢复一个已完成的任务。

    派生档（非 10 m/s 的线性缩放结果）落在 work/derived/，历史记录指向它们，
    服务重启后点历史必须能打开（2026-11-04）。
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
    """渲染 PNG 并返回 (png 路径, 统计)。带磁盘缓存。"""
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
# 请求处理
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "LiwanWindRisk/1.0"

    # ------------------------------------------------------------- 工具
    def log_message(self, fmt, *args):                        # noqa: A003
        sys.stderr.write("[http] %s - %s\n" % (self.address_string(), fmt % args))

    # --------------------------------------------------------- 访问控制
    def _access_check(self) -> bool:
        """访问校验。返回 True 表示允许继续处理。

        三道检查：
          1. （仅 `LOOPBACK_ONLY`）来源地址必须是回环地址
          2. **Host 头必须在允许集里**（防 DNS 重绑定）
          3. （仅 `LOOPBACK_ONLY`）绑定本身已限制在回环

        【新站 · 2026-10-27】第 2 条改为**公网部署也生效**：
        只要设置了 `LW_ALLOWED_HOSTS`，就按白名单校验 Host；未设置时
        行为与旧站完全一致（回环模式下校验、全局监听模式下放行）。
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
        """只服务 WEB_DIR 内的普通文件（2026-11-25 修目录穿越）。

        修之前是 `self._file(WEB_DIR / rel)`：`/static/../../.env` 能直接读到
        站点根下的 `.env`（含 AMap 安全密钥、登录密码）、`work/.session_key`
        （令牌签名密钥，可伪造任意令牌）、源码与日志 —— 公网实测 200。

        规则（宁可 404 不可越界）：
          · 先按 URL 规则百分号解码，再把反斜杠当分隔符统一处理；
          · 拒绝绝对路径、任何 `..` 段、任何以 `.` 开头的段（.env/.git/.session_key）；
          · `resolve()` 后必须仍在 WEB_DIR 内（同时挡住符号链接逃逸）。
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
        # 【S3b · 2026-10-27】文本类产物（JSON/GeoJSON/JS/CSS）**按需 gzip**：
        #   3D 建筑模型 3.7 MB、风场格网 4.4 MB —— 公网慢链路差 5~8 倍。
        #   只对 >1 KB 且客户端声明支持 gzip 的响应启用；二进制不动。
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
                self.send_header("Cache-Control", "no-store")   # ⚠️ 压缩分支以前漏了它
                self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                self.wfile.write(gz)
                return
            except Exception:                                 # noqa: BLE001
                pass
        self._send(200, raw, ctype)

    # ------------------------------------------------------------- 路由
    def _session_user(self) -> str | None:
        """当前请求的登录用户；令牌有效**且**仍是配置里的那个账号才算数。

        令牌从 `Authorization: Bearer <token>` 取（前端只把它放在内存里，
        刷新/关页就没了 —— 用户 2026-10-29 的要求）。另外留一个 `?t=` 兜底，
        给那些没法自定义请求头的加载方式（将来若用 <img>/<a> 取数据）用。

        ⚠️ 为什么要和 `config.LOGIN_USER` 比：签名只证明"是我们签的"，
        换了账号之后旧令牌若不比对还能继续用（2026-10-29 换过一次账号）。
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
        # 【2026-11-25】多账号 + 改密失效：用户名必须仍存在且未停用，
        #   令牌里的 pv 必须等于账号当前的口令版本。
        if res:
            user, pv = res
            if _auth.user_active(config.USERS_FILE, user, pv, config.LOGIN_USER):
                return user
        return None

    def _require_admin(self) -> str | None:
        """管理员身份校验：令牌有效且账号角色是 admin，返回用户名，否则 None。"""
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
        """登录闸门：除白名单外的 `/api/*` 一律要求令牌。

        为什么静态资源放行：登录页自己就住在 `/`（index.html）与 `/static/*`，
        不放行连登录框都加载不出来。数据接口全部要登录 —— 之前这个站在 :2000
        上是裸的，谁都能提交计算。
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

        # -------- 静态前端
        if path in ("/", "/index.html"):
            return self._file(WEB_DIR / "index.html", "text/html; charset=utf-8")
        # 管理员页面（2026-12-04）：静态 HTML，数据接口 /api/admin/* 另行校验角色
        if path in ("/admin", "/admin/", "/admin.html"):
            return self._file(WEB_DIR / "admin.html", "text/html; charset=utf-8")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")

        # -------- 管理员接口（2026-12-04）：令牌 + role=admin 双重校验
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
            # 【2026-12-04】调用次数改为**按历史里真实的派生档数量**统计：
            #   缓存里的 reuse 计数会被多条派生路径重复 +1（实测一次提交 +2），
            #   用来展示会虚高；而"历史里有多少条从该参考档派生出来的记录"是
            #   确定性的，删掉派生档时也会同步减少，和用户看到的列表一致。
            derived_count = {}
            for it in items:
                src = it.get("derived_from")
                if src:
                    derived_count[src] = derived_count.get(src, 0) + 1
            for g in groups.values():
                e = g["entries"][0] if g.get("entries") else {}
                # 该组里的参考档 job_id（非派生）→ 汇总它们的派生数量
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

        # -------- 健康检查
        if path == "/api/health":
            mgr = jobs.get_manager()
            # 【S3b】原来只读内存里的 `_domain_state`，服务重启后即便是"域已就绪"
            #   也会报 `domain_ready: false`（磁盘上的 domain.json 是好的）。
            #   这里加一次落盘回读，语义与 `/api/domain` 对齐。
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
                # ---- 地图配置（Key 与安全密钥走环境变量，见 config.py）----
                "amap_key": config.AMAP_KEY,
                "amap_security": config.AMAP_SECURITY_CODE,
                "amap_configured": bool(config.AMAP_KEY),
                "basemaps": config.basemaps(),
                # ---- 【S3】队列与限流（供前端/运维看负载）----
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
            # feasible 随当前可用内存变化，这里**实时**重算，
            # 口径与 urock_runner 的内存预检完全一致（预计峰值 + 1 GiB 余量）。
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
            # 建筑 3D 模型（**WGS84** 坐标；用高德底图时由前端换算成 GCJ-02）
            try:
                p = _ensure_buildings_3d()
            except Exception as exc:                          # noqa: BLE001
                traceback.print_exc()
                return self._error(500, f"建筑模型生成失败：{exc}")
            if p is None:
                return self._error(404, "建筑模型不存在（计算域还没准备？）")
            return self._file(p, "application/json; charset=utf-8")

        # -------- 历史记录
        if path == "/api/history":
            try:
                items = jobs.get_history().list()
            except Exception as exc:                          # noqa: BLE001
                traceback.print_exc()
                return self._error(500, f"读取历史失败：{exc}")
            # 【2026-12-01】历史不再按条数截断，max 置空（保留字段兼容旧前端）
            return self._json({"items": items, "max": None})

        # -------- 存储状态（2026-12-01：给运维/前端看预算与用量）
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

        # -------- 登录状态（登录页与自动登录都靠它）
        if path == "/api/session":
            user = self._session_user()
            return self._json({"authenticated": bool(user), "user": user,
                               "bypass": config.LOGIN_BYPASS})

        # -------- 任务
        if path == "/api/jobs":
            mgr = jobs.get_manager()
            return self._json({
                # 用 view() 而不是 to_dict()：派生档（非 10 m/s）要把等待中
                # 参考档的进度接过来，否则前端进度条一直是 0（见 jobs.view）
                "jobs": [mgr.view(j) for j in mgr.list_recent(50)],
            })

        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)", path)
        if m:
            jid = m.group(1)
            job = jobs.get_manager().get(jid)
            if job is None:
                # 服务重启后内存里没有，尝试从磁盘恢复（历史记录依赖这个）
                job = _restore_job_from_disk(jid)
            if not job:
                return self._error(404, "任务不存在")
            d = jobs.get_manager().view(job)      # 派生档进度跟随参考档
            d["log_tail"] = job.log_tail[-25:]
            return self._json(d)

        # -------- 结果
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
                # 后端渲染的格子图：一个格子一个像素。
                # 前端用 <img> 显示（浏览器原生渲染，不存在画不出来的问题）。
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
                # 注意：这是模块级函数，不是 Handler 的方法。
                # 写成 self._serve_grid_blob(...) 会抛 AttributeError。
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
                # 建筑 3D 模型与风况无关，是计算域级产物而不是任务级产物。
                # 这里保留路由以兼容前端旧调用；实际由 /api/domain/buildings 提供。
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
                    # 【2026-10-28】分辨率可选后，前端"每个方格 = ? m"要跟着本次结果走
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
                # 两种用法：
                #   ?i=&j=      按网格下标（前端悬停用，快）
                #   ?x=&y=      按投影坐标（保留兼容）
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

        # -------- 登录 / 登出
        if path == "/api/login":
            body = self._read_json()
            user = str(body.get("user") or "").strip()
            pw = str(body.get("password") or "")
            ip = _client_ip(self)
            # 【2026-12-04】入口互斥：用户入口只收用户，管理员入口只收管理员
            mode = str(body.get("mode") or "user").lower()
            if mode not in ("user", "admin"):
                mode = "user"

            if config.LOGIN_BYPASS:
                # 免密模式（2026-10-29 用户要求）：不校验账号密码，点一下就进。
                # 【2026-11-25】多账号后不能再固定用 config.LOGIN_USER：
                #   users.json 里没有这个键 ⇒ 签出来的令牌会被 _session_user 判无效。
                #   改为取第一个未停用的账号；实在没有才退回配置账号。
                # 【2026-12-04】按入口挑同角色的账号，否则入口互斥会把免密登录挡掉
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
            # 【2026-12-04】入口互斥：管理员只能从管理员入口进，用户只能从用户入口进
            if mode == "admin" and _role != "admin":
                _auth.clear_failures(ip)
                return self._error(403, "该账号不是管理员，请从「用户登录」进入")
            if mode == "user" and _role == "admin":
                _auth.clear_failures(ip)
                return self._error(403, "管理员账号请从「管理员登录」进入")
            _pv = int(_rec.get("pv", 0)) if isinstance(_rec, dict) else 0
            token = _auth.issue(config.SESSION_SECRET, user, config.SESSION_TTL_S,
                                pv=_pv)
            # 令牌放在**响应体**里，由前端存内存；同时清掉历史上发过的 cookie，
            # 免得老浏览器还带着 lw_sess（2026-10-29 之前是 cookie 方案）。
            return self._json(
                {"ok": True, "user": user, "token": token,
                 # 角色决定前端登录后去哪儿：admin → /admin，user → 原站点
                 "role": _role,
                 "bypass": config.LOGIN_BYPASS},
                extra={"Set-Cookie": _auth.clear_cookie_header()})

        # -------- 管理员：账号管理（2026-12-04）
        if path == "/api/admin/users":
            me = self._require_admin()
            if not me:
                return self._error(403, "需要管理员权限")
            body = self._read_json()
            name = str(body.get("user") or "").strip()
            # 【2026-12-04】管理员只能建"用户"账号：角色写死 user，忽略请求里的 role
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
            # 【2026-12-04】管理员账号之间互不可改；**自己**的账号名与密码可以改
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
            # 【2026-12-04】管理员账号不能被删（只能删用户账号）
            if _auth.role_of(config.USERS_FILE, target) == "admin":
                return self._error(400, "管理员账号不能删除（只能删除用户账号）")
            ok, msg = _auth.delete_user(config.USERS_FILE, target)
            if not ok:
                return self._error(400, msg)
            print(f"[admin] {me} 删除账号 {target!r}", flush=True)
            return self._json({"ok": True, "message": msg})

        # -------- 管理员：历史记录（参考档）管理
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
            # 目标集合 + 所有派生档（derived_from 指向被删集合，递归）
            targets = set(ids)
            changed = True
            while changed:
                changed = False
                for it in items:
                    jid = it.get("job_id")
                    if jid and jid not in targets and it.get("derived_from") in targets:
                        targets.add(jid)
                        changed = True
            # 逐组删除（组内包含目标或派生档的都删）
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
            # 令牌无状态、只在客户端内存里 —— 服务端只负责把可能的旧 cookie 清掉
            return self._json({"ok": True},
                              extra={"Set-Cookie": _auth.clear_cookie_header()})

        # -------- 自助改密（2026-11-25）：需要登录；改完旧令牌全部失效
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
                # 猜旧密码与猜登录密码同等敏感，共用同一套失败计数
                if msg == "旧密码不正确":
                    _auth.note_failure(ip)
                return self._error(400, msg)
            _auth.clear_failures(ip)
            token = _auth.issue(config.SESSION_SECRET, user, config.SESSION_TTL_S,
                                pv=pv)
            print(f"[auth] 修改密码 ip={ip} user={user!r}", flush=True)
            return self._json({"ok": True, "user": user, "token": token,
                               "note": "其它页面的登录已失效，需要重新登录"})

        # -------- 参数估算（前端"预计时间"用；不建任务、不改状态）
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
            # 【公开版】本仓库不附带建筑数据：缺数据时给明确提示，而不是抛 GDAL 异常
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
            # 【S3b · 2026-10-27】域准备完就顺手把 **3D 建筑模型**生成好
            #   （18,835 个体块 / 3.7 MB，实测量级 1~2 s）。
            #   这样前端第一次切到 3D 视图不用等懒生成；失败只记日志，不影响域。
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
            # 内存里没有（例如服务重启过）时先看一眼磁盘：
            # 否则会把"已完成的老任务"误报成"任务不存在"。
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

            # ---- 【2026-11-12】风速参考高度放开给用户（原来固定 10 m）----
            #   引擎侧对应 z_ref：幂律廓线 V(z) = V_ref·(z/z_ref)^p，
            #   参考高度变了，同一 V_ref 下 1.5 m 处的风速随之改变。
            #   范围 0.5–500 m：低于 0.5 m 没有物理意义，高于 500 m 已超出本区建筑与
            #   常用观测高度，且幂律外推误差大。
            try:
                ref_h = float(body.get("ref_wind_height",
                                       config.REF_WIND_HEIGHT)
                              or config.REF_WIND_HEIGHT)
            except (TypeError, ValueError):
                return self._error(400, "ref_wind_height 必须是数字")
            if not (0.5 <= ref_h <= 500):
                return self._error(400, "风速参考高度需在 0.5–500 m 之间")

            # ---- 【2026-11-18】风廓线：power（默认）/ urban / user ----
            #   power：V(z)=V_ref·(z/z_ref)^p（p 由建筑密度算）
            #   urban：城市冠层指数廓线（低于平均楼高指数、以上对数）
            #   user ：用户给的表（高度, 风速）——**绝对风速，输入风速不生效**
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

            # ---- 【2026-10-28】分辨率 / dz / 封顶 由前端传入（原来写死 config）----
            est = None
            try:
                est = _estimate_params(body)
            except ValueError as exc:
                return self._error(400, str(exc))
            # 【2026-10-28】按用户要求**取消"超限禁止提交"**：
            # 以前超过内存/耗时上限直接 409 挡掉；现在照常提交，
            # 超限信息随 estimate.warn 返回给前端做橙色提醒（不拦）。
            if est.get("reason"):
                print(f"[submit] ⚠️ 超出建议上限但不拦：{est['reason']}", flush=True)

            mgr = jobs.get_manager()

            # ---- 【S3】队列上限 + 每 IP 提交限流（"所有人可提交"必须防刷）----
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
                # 【2026-12-01】空间不足且清理后仍不够 → 507，不启动计算
                print(f"[submit] 空间不足，拒绝提交：{exc}", flush=True)
                return self._json({"error": str(exc), "storage": exc.detail}, 507)
            _SUBMIT_RL[_client_ip(self)] = time.time()
            return self._json({"job": mgr.view(job), "estimate": est}, 201)

        return self._error(404, f"未知路径：{path}")


def _grid_paths(job) -> tuple[Path, Path]:
    """返回 (grd 二进制, grd.json 元信息) 的路径。"""
    base = Path(job.run_dir) / "viz" / "grid"
    return base.with_suffix(".grd"), base.with_suffix(".grd.json")


def _ensure_grid(job_id: str) -> dict | None:
    """确保格子数据存在且为当前格式版本；不满足则重新生成。"""
    paths = _job_result_paths(job_id)
    if not paths:
        return None
    job = paths["job"]
    grd, meta_p = _grid_paths(job)

    need_build = not (grd.exists() and meta_p.exists())
    if not need_build:
        # ⚠️ 版本检查：只看文件是否存在是不够的 —— 代码升级后旧缓存会缺字段，
        #    必须比对格式版本号，不匹配就重新生成。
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
        # 建筑文件固定用主库 config/（2026-10-29 精算域已删除，没有第二套域）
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
    """发送格子二进制数据（Float32 小端，行优先）。

    用二进制而不是 JSON：578k 个格子写 JSON 有 10 MB+，二进制只有 2.2 MB。
    第一个参数是 Handler 实例（模块级函数，不在类里）。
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
    """格子二进制的单槽缓存（按路径 + 修改时间失效）。

    悬停时按网格下标取值需要读 2.2 MB 的二进制。每次请求都重读会让
    鼠标移动明显卡顿，所以缓存一份。
    """
    return _GRID_CACHE


_GRID_CACHE: dict = {"key": None, "arr": None}


def sample_grid_cell(job_id: str, i: int, j: int) -> dict | None:
    """按网格下标取某一格的阵风风速（返回 None 表示该格无数据）。"""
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
    if not (v == v) or v <= 0:          # NaN 或 0（建筑内/未解算）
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
    """把投影坐标的计算域范围转成 WGS84 的 [[s,w],[n,e]]。"""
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
    """列出本机的局域网 IPv4 地址，便于在启动信息里给出可直接访问的地址。"""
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
            s.connect(("<SERVER_IP>", 80))       # 不实际发包，只为拿到本机出口 IP
            ips.append(s.getsockname()[0])
            s.close()
        except Exception:                                     # noqa: BLE001
            pass
    return ips


def main() -> int:
    print("=" * 74)
    print("荔湾区大风风险网站 · 服务启动")
    print("=" * 74)

    # JVM 参数合法性检查 —— 提前暴露"跑半小时才发现的诡异失败"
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

    # ---------------------------------------------------------------- 绑定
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
