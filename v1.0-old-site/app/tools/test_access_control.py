"""访问控制测试：验证"仅本机可访问"是否真正生效。

离线部分（不启动服务）：
  · Host 头校验逻辑
  · 回环地址判定
  · 绑定目标探测

在线部分（启动真实服务）：
  · 127.0.0.1:端口      必须可访问
  · localhost:端口      必须可访问（这是上次踩坑的地方）
  · [::1]:端口          必须可访问
  · 局域网IP:端口        必须「连不上」（核心要求）
  · 伪造 Host 头         必须被 403 拒绝

用法::

    python app/tools/test_access_control.py
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
while not (ROOT / "app" / "server").is_dir() and ROOT.parent != ROOT:
    ROOT = ROOT.parent
sys.path.insert(0, str(ROOT))

from app.server import config                              # noqa: E402
from app.server import http_server as hs                   # noqa: E402

PASS, FAIL = "✅", "❌"
results: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    results.append((ok, label))
    mark = PASS if ok else FAIL
    print(f"  {mark} {label}" + (f"   [{detail}]" if detail else ""))


# ===========================================================================
print("=" * 74)
print("一、Host 头校验（离线）")
print("=" * 74)
cases = [
    ("127.0.0.1", True), ("127.0.0.1:8077", True),
    ("localhost", True), ("localhost:8077", True),
    ("LOCALHOST:8077", True),
    ("[::1]:8077", True), ("[::1]", True),
    ("[0:0:0:0:0:0:0:1]:8077", True),
    (None, True), ("", True),
    ("evil.com", False), ("<SERVER_IP>:8077", False),
    ("127.0.0.1.evil.com", False), ("[::1].evil.com", False),
]
for host, expect in cases:
    got = hs._host_header_ok(host)
    check(got == expect, f"Host={host!r} → {'放行' if expect else '拒绝'}",
          f"实际 {'放行' if got else '拒绝'}")

print()
print("=" * 74)
print("二、回环地址判定（离线）")
print("=" * 74)
for ip, expect in [("127.0.0.1", True), ("::1", True), ("localhost", True),
                   ("<SERVER_IP>", True), ("<SERVER_IP>", False),
                   ("<SERVER_IP>", False), ("<SERVER_IP>", False), ("", False)]:
    got = hs._is_loopback_ip(ip)
    check(got == expect, f"{ip!r} → {'回环' if expect else '非回环'}",
          f"实际 {'回环' if got else '非回环'}")

print()
print("=" * 74)
print("三、绑定目标探测（离线）")
print("=" * 74)
targets = hs.loopback_bind_targets()
addrs = [a for _f, a in targets]
check("127.0.0.1" in addrs, "探测到 IPv4 回环 127.0.0.1", str(addrs))
check("::1" in addrs, "探测到 IPv6 回环 ::1（决定 localhost 能否访问）",
      "已探测到" if "::1" in addrs else "未探测到 —— localhost 可能打不开")
check(config.LOOPBACK_ONLY, "配置默认开启仅本机模式",
      f"LOOPBACK_ONLY={config.LOOPBACK_ONLY}")

# ===========================================================================
print()
print("=" * 74)
print("四、端到端访问测试（启动真实服务）")
print("=" * 74)

PORT = 8099          # 用独立端口，避免和正在运行的服务冲突
env = dict(__import__("os").environ)
env["LW_PORT"] = str(PORT)
env["LW_LOOPBACK_ONLY"] = "1"

server_py = ROOT / "app" / "server" / "http_server.py"
proc = subprocess.Popen(
    [sys.executable, str(server_py)], env=env, cwd=str(ROOT),
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

time.sleep(6)


def lan_ip() -> str | None:
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:                                         # noqa: BLE001
        pass
    return None


def try_get(url: str, host_header: str | None = None,
            timeout: float = 4.0) -> tuple[bool, str]:
    req = urllib.request.Request(url)
    if host_header:
        req.add_header("Host", host_header)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:                                    # noqa: BLE001
        return False, type(e).__name__


try:
    ok, detail = try_get(f"http://127.0.0.1:{PORT}/api/health")
    check(ok, "127.0.0.1 可访问", detail)

    ok, detail = try_get(f"http://localhost:{PORT}/api/health")
    check(ok, f"localhost 可访问（上次打不开的地方）", detail)

    try:
        import urllib.request as ur
        with ur.urlopen(f"http://[::1]:{PORT}/api/health", timeout=4) as r:
            check(True, "IPv6 回环 [::1] 可访问", f"HTTP {r.status}")
    except Exception as e:                                    # noqa: BLE001
        check(False, "IPv6 回环 [::1] 可访问", type(e).__name__)

    ip = lan_ip()
    if ip:
        ok, detail = try_get(f"http://{ip}:{PORT}/api/health")
        check(not ok, f"局域网 {ip} 被拒绝（核心要求）",
              "拒绝连接" if not ok else f"⚠️ 仍可访问：{detail}")
    else:
        check(False, "局域网 IP 拒绝测试", "未能探测到局域网 IP，跳过")

    # Host 头伪造：从本机连但伪装成别的域名
    ok, detail = try_get(f"http://127.0.0.1:{PORT}/api/health",
                         host_header="evil.example.com")
    check(not ok and "403" in detail, "伪造 Host 头被 403 拒绝", detail)

    # 健康检查里的访问模式
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/health",
                                    timeout=4) as r:
            data = json.loads(r.read().decode("utf-8"))
        check(data.get("access_mode") == "loopback-only",
              "健康检查报告 access_mode=loopback-only",
              str(data.get("access_mode")))
    except Exception as e:                                    # noqa: BLE001
        check(False, "健康检查读取访问模式", type(e).__name__)
finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()

# ===========================================================================
print()
print("=" * 74)
passed = sum(1 for ok, _ in results if ok)
total = len(results)
print(f"测试结果：{passed}/{total} 通过")
failed = [label for ok, label in results if not ok]
if failed:
    print("未通过：")
    for f in failed:
        print(f"  {FAIL} {f}")
    print("=" * 74)
    raise SystemExit(1)
print("访问控制验证通过 ✅ —— 服务已限制为仅本机可访问")
print("=" * 74)
