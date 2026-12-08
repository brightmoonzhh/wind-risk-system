"""登录令牌：HMAC 签名的不透明字符串（只用标准库）。

设计取舍（单用户内部系统，2026-10-29 改为**内存令牌**）
-----------------------------------------------------
* **不做会话表**：一个进程、一个账号，签名令牌就够。签名密钥落盘在
  ``work/.session_key``（首次自动生成，0600），重启不会换密钥。
* **令牌不落 cookie、不写 storage**：前端（`app/web/login.js` 的 `LWAuth`）
  只把它放在内存里，每个 `/api` 请求带 `Authorization: Bearer <token>`。
  这样**刷新页面 / 关掉页面都得重新登录**（用户 2026-10-29 明确要求）。
  cookie 方案做不到这点 —— cookie 天生跨刷新、还可能活满 Max-Age。
* **令牌里不含密码**：`user|过期时间戳|HMAC`。服务端还会比对用户名与当前
  配置的账号，换账号即让旧令牌失效。
* **失败限流**：同一 IP 5 分钟内错 8 次就锁 60 秒，防止公网被字典爆破。
  这是这个站暴露在 :2000 上唯一的现实风险，必须挡一下。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from pathlib import Path

COOKIE_NAME = "lw_sess"      # 仅用于**清除**历史版本发过的 cookie

# 限流参数
FAIL_WINDOW_S = 300.0        # 统计窗口
FAIL_MAX = 8                 # 窗口内允许的失败次数
LOCK_S = 60.0                # 触发后锁多久

_lock = threading.RLock()
_failures: dict[str, list[float]] = {}


# --------------------------------------------------------------------------- 密钥
def load_secret(work_dir: Path, env_value: str | None = None) -> bytes:
    """拿签名密钥：环境变量优先，否则读写 work/.session_key（不存在就生成）。"""
    if env_value:
        return env_value.encode("utf-8")
    p = Path(work_dir) / ".session_key"
    try:
        if p.exists():
            s = p.read_text(encoding="utf-8").strip()
            if len(s) >= 32:
                return s.encode("utf-8")
        s = secrets.token_hex(32)
        p.write_text(s + "\n", encoding="utf-8")
        try:
            p.chmod(0o600)
        except Exception:                                     # noqa: BLE001
            pass
        return s.encode("utf-8")
    except Exception:                                         # noqa: BLE001
        # 极端情况下（只读盘）退化成进程内随机：重启要重新登录，但不至于起不来
        return secrets.token_hex(32).encode("utf-8")


# --------------------------------------------------------------------------- 令牌
def _sign(secret: bytes, msg: str) -> str:
    return hmac.new(secret, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def issue(secret: bytes, user: str, ttl_s: int, now: float | None = None) -> str:
    """生成 `user|exp|sig`。"""
    exp = int((now if now is not None else time.time()) + ttl_s)
    body = f"{user}|{exp}"
    return f"{body}|{_sign(secret, body)}"


def verify(secret: bytes, token: str, now: float | None = None) -> str | None:
    """校验令牌，返回用户名；无效/过期返回 None。"""
    if not token or token.count("|") != 2:
        return None
    user, exp_s, sig = token.split("|")
    if not user or not exp_s.isdigit():
        return None
    want = _sign(secret, f"{user}|{exp_s}")
    if not hmac.compare_digest(want, sig):
        return None
    if int(exp_s) < int(now if now is not None else time.time()):
        return None
    return user


def clear_cookie_header() -> str:
    return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"


# --------------------------------------------------------------------------- 限流
def retry_after(ip: str) -> int:
    """还要等几秒才能再试（0 = 可以试）。"""
    now = time.time()
    with _lock:
        hist = [t for t in _failures.get(ip, []) if now - t < FAIL_WINDOW_S]
        if len(hist) < FAIL_MAX:
            _failures[ip] = hist
            return 0
        last = max(hist)
        wait = LOCK_S - (now - last)
        _failures[ip] = hist
        return int(wait) + 1 if wait > 0 else 0


def note_failure(ip: str) -> None:
    now = time.time()
    with _lock:
        hist = [t for t in _failures.get(ip, []) if now - t < FAIL_WINDOW_S]
        hist.append(now)
        _failures[ip] = hist[-FAIL_MAX * 2:]


def clear_failures(ip: str) -> None:
    with _lock:
        _failures.pop(ip, None)


def credentials_matched(secret_user: str, secret_pw: str,
                        user: str, pw: str) -> bool:
    """常量时间比较；两个字段都走一遍，避免按耗时猜哪一半错了。"""
    a = hmac.compare_digest(str(secret_user).encode(), str(user).encode())
    b = hmac.compare_digest(str(secret_pw).encode(), str(pw).encode())
    return a and b
