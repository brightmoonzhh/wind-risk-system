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
import json
import re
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


def issue(secret: bytes, user: str, ttl_s: int, now: float | None = None,
          pv: int = 0) -> str:
    """生成 `user|exp|pv|sig`。

    `pv` 是账号的口令版本号（users.json 里的 `pv`）：改密时 +1，
    旧令牌里的 pv 与新值不一致 ⇒ 立即失效（无需服务端会话表）。
    """
    exp = int((now if now is not None else time.time()) + ttl_s)
    body = f"{user}|{exp}|{int(pv)}"
    return f"{body}|{_sign(secret, body)}"


def verify(secret: bytes, token: str,
           now: float | None = None) -> tuple[str, int] | None:
    """校验令牌，返回 `(用户名, pv)`；无效/过期返回 None。

    兼容 2026-11-25 之前的 3 段令牌（`user|exp|sig`，视为 pv=0）。
    """
    if not token:
        return None
    parts = token.split("|")
    if len(parts) == 3:
        user, exp_s, sig = parts
        body = f"{user}|{exp_s}"
        pv = 0
    elif len(parts) == 4:
        user, exp_s, pv_s, sig = parts
        if not pv_s.isdigit():
            return None
        body = f"{user}|{exp_s}|{pv_s}"
        pv = int(pv_s)
    else:
        return None
    if not user or not exp_s.isdigit():
        return None
    want = _sign(secret, body)
    if not hmac.compare_digest(want, sig):
        return None
    if int(exp_s) < int(now if now is not None else time.time()):
        return None
    return user, pv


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


# ===========================================================================
# 多账号与密码哈希（2026-11-25）
# ===========================================================================
# 背景：上线要求"公网可访问 + 强密码账号才能用"。原实现只有 .env 里一个
# 明文账号，且代码里带默认口令。现在改成：
#   * 账号存 work/users.json（0600），密码只存 scrypt 哈希，不存明文；
#   * users.json 一旦非空，**.env 里的单账号立即失效**（避免弱口令后门）；
#   * 令牌里仍只放用户名，每次请求都回查账号是否仍存在/未停用 ⇒ 删号即踢人。
# ===========================================================================

USERS_FILE_VERSION = 1

# scrypt 参数：14 位内存 log2 ⇒ 16 MiB，单次约 40~80 ms（登录可接受）
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32

PASSWORD_MIN_LEN = 12
_SYMBOLS = set("!@#$%^&*-_=+?.,:;~")
_WEAK_PASSWORDS = {
    "password", "password1", "passw0rd", "123456", "12345678", "123456789",
    "1234567890", "qwerty", "qwerty123", "abc123", "admin", "admin123",
    "administrator", "liwan2026", "liwan123", "test123", "changeme",
}


def hash_password(pw: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R,
                  p: int = SCRYPT_P) -> str:
    """返回 `scrypt$n$r$p$<salt_hex>$<dk_hex>`（每次随机 salt）。"""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(str(pw).encode("utf-8"), salt=salt, n=n, r=r, p=p,
                        dklen=SCRYPT_DKLEN)
    return f"scrypt${n}${r}${p}${salt.hex()}${dk.hex()}"


def verify_password(stored: str, pw: str) -> bool:
    """校验 `hash_password()` 产出的字符串；任何异常都按失败处理。"""
    try:
        algo, n_s, r_s, p_s, salt_hex, dk_hex = str(stored).split("$")
        if algo != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        want = bytes.fromhex(dk_hex)
        got = hashlib.scrypt(str(pw).encode("utf-8"), salt=salt,
                             n=int(n_s), r=int(r_s), p=int(p_s),
                             dklen=len(want))
        return hmac.compare_digest(got, want)
    except Exception:                                         # noqa: BLE001
        return False


def password_problems(pw: str, user: str = "") -> list[str]:
    """强密码策略：返回不满足的项（空列表 = 通过）。"""
    pw = str(pw or "")
    probs: list[str] = []
    if len(pw) < PASSWORD_MIN_LEN:
        probs.append(f"至少 {PASSWORD_MIN_LEN} 位")
    if not any(c.islower() for c in pw):
        probs.append("需含小写字母")
    if not any(c.isupper() for c in pw):
        probs.append("需含大写字母")
    if not any(c.isdigit() for c in pw):
        probs.append("需含数字")
    if not any(c in _SYMBOLS for c in pw):
        probs.append("需含符号（如 !@#$%^&*）")
    if user and str(user).lower() in pw.lower():
        probs.append("不能包含用户名")
    if pw.lower() in _WEAK_PASSWORDS:
        probs.append("过于常见")
    return probs


# --------------------------------------------------------------- 账号文件
_users_cache: dict = {"key": None, "data": None}


def _users_key(path: Path) -> tuple:
    try:
        st = Path(path).stat()
        return (str(path), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (str(path), 0, 0)


def load_users(path: Path) -> dict:
    """读 work/users.json（按 mtime 缓存）。

    返回 `{"version":1, "users": {名字: {...}}}`；文件不存在/损坏时返回空表。
    """
    key = _users_key(path)
    if _users_cache["key"] == key and _users_cache["data"] is not None:
        return _users_cache["data"]
    data: dict = {"version": USERS_FILE_VERSION, "users": {}}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("users"), dict):
            data = raw
    except Exception:                                         # noqa: BLE001
        pass
    _users_cache["key"] = key
    _users_cache["data"] = data
    return data


def save_users(path: Path, data: dict) -> None:
    """原子写 + 0600（仅账号管理脚本使用）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except Exception:                                         # noqa: BLE001
        pass
    tmp.replace(p)
    _users_cache["key"] = None
    _users_cache["data"] = None


def _legacy_ok(users: dict, user: str, pw: str,
               legacy_user: str, legacy_pw: str) -> bool:
    """users.json 为空时的兼容通道：只认 .env 里那一个账号。"""
    if users:
        return False
    return credentials_matched(legacy_user, legacy_pw, user, pw)


def authenticate(path: Path, user: str, pw: str,
                 legacy_user: str, legacy_pw: str) -> str | None:
    """登录校验：成功返回**规范化的用户名**（users.json 里的键），失败 None。"""
    data = load_users(path)
    users = data.get("users") or {}
    if users:
        rec = users.get(user)
        if not isinstance(rec, dict) or rec.get("disabled"):
            return None
        if not verify_password(str(rec.get("hash") or ""), pw):
            return None
        return user
    return user if _legacy_ok(users, user, pw, legacy_user, legacy_pw) else None


def user_active(path: Path, user: str, pv: int, legacy_user: str) -> bool:
    """令牌里的用户名/口令版本当前是否仍有效（删号、停用、改密即失效）。"""
    if not user:
        return False
    data = load_users(path)
    users = data.get("users") or {}
    if users:
        rec = users.get(user)
        if not isinstance(rec, dict) or rec.get("disabled"):
            return False
        return int(rec.get("pv", 0)) == int(pv)
    return user == legacy_user and int(pv) == 0


_write_lock = threading.Lock()


def change_password(path: Path, user: str, old_pw: str,
                    new_pw: str) -> tuple[bool, str, int]:
    """自助改密：校验旧密码 + 强度策略，更新哈希并把 `pv` 加一。

    返回 `(是否成功, 提示, 新 pv)`。成功后**同一账号的其它令牌全部失效**。
    """
    with _write_lock:
        data = load_users(path)
        users = data.get("users") or {}
        rec = users.get(user)
        if not isinstance(rec, dict) or rec.get("disabled"):
            return False, "账号不存在或已停用", 0
        if not verify_password(str(rec.get("hash") or ""), old_pw):
            return False, "旧密码不正确", 0
        if new_pw == old_pw:
            return False, "新密码不能与旧密码相同", 0
        probs = password_problems(new_pw, user)
        if probs:
            return False, "；".join(probs), 0
        pv = int(rec.get("pv", 0)) + 1
        rec["hash"] = hash_password(new_pw)
        rec["pv"] = pv
        rec["password_changed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        data["updated_at"] = rec["password_changed_at"]
        save_users(path, data)
        return True, "密码已修改", pv


# --------------------------------------------------------------- 角色与账号管理
# 【2026-12-04】新增管理员体系：
#   · users.json 每条记录增加 role（"user" | "admin"，缺省按 user 处理）；
#   · 管理员登录后只进 /admin 管理页（前端路由，服务端用 _require_admin 把关）；
#   · 账号的增/删/改名/改密全部走下面的函数，统一做校验与 pv 递增。

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
_ROLES = ("user", "admin")


def role_of(path: Path, user: str) -> str:
    """账号角色；账号不存在返回空串。"""
    rec = (load_users(path).get("users") or {}).get(user)
    if not isinstance(rec, dict) or rec.get("disabled"):
        return ""
    return str(rec.get("role") or "user")


def list_users(path: Path) -> list[dict]:
    """账号列表（给管理员页面用），不含任何哈希。"""
    out: list[dict] = []
    for u, rec in (load_users(path).get("users") or {}).items():
        if not isinstance(rec, dict):
            continue
        out.append({
            "user": u,
            "role": str(rec.get("role") or "user"),
            "disabled": bool(rec.get("disabled")),
            "created_at": rec.get("created_at") or "",
            "password_changed_at": rec.get("password_changed_at") or "",
            "pv": int(rec.get("pv", 0)),
        })
    out.sort(key=lambda r: (0 if r["role"] == "admin" else 1, r["user"].lower()))
    return out


def _check_new_user(users: dict, user: str) -> str:
    name = str(user or "").strip()
    if not _NAME_RE.match(name):
        return "账号名需 3–32 位，只能包含字母、数字、下划线、点、短横线"
    if name in users:
        return "账号名已存在"
    return ""


def create_user(path: Path, user: str, pw: str,
                role: str = "user") -> tuple[bool, str]:
    """新建账号。密码必须满足强密码策略。"""
    role = str(role or "user")
    if role not in _ROLES:
        return False, "角色只能是 user 或 admin"
    with _write_lock:
        data = load_users(path)
        users = data.setdefault("users", {})
        err = _check_new_user(users, user)
        if err:
            return False, err
        probs = password_problems(pw, user)
        if probs:
            return False, "；".join(probs)
        users[str(user)] = {
            "hash": hash_password(pw),
            "pv": 1,
            "role": role,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        data["updated_at"] = users[str(user)]["created_at"]
        save_users(path, data)
        return True, "已创建"


def delete_user(path: Path, user: str) -> tuple[bool, str]:
    """删除账号。保护：不能删掉最后一个管理员。"""
    with _write_lock:
        data = load_users(path)
        users = data.get("users") or {}
        if user not in users:
            return False, "账号不存在"
        if str(users[user].get("role") or "user") == "admin":
            admins = [u for u, r in users.items()
                      if isinstance(r, dict) and (r.get("role") or "user") == "admin"]
            if len(admins) <= 1:
                return False, "至少要保留一个管理员账号"
        del users[user]
        data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        save_users(path, data)
        return True, "已删除"


def update_user(path: Path, user: str, new_user: str | None = None,
                pw: str | None = None) -> tuple[bool, str]:
    """改名 / 改密（可同时）。改名会搬移记录；改密把 pv 加一，旧令牌立即失效。"""
    with _write_lock:
        data = load_users(path)
        users = data.get("users") or {}
        rec = users.get(user)
        if not isinstance(rec, dict):
            return False, "账号不存在"
        new_name = (new_user or "").strip()
        if new_name and new_name != user:
            err = _check_new_user(users, new_name)
            if err:
                return False, err
            users[new_name] = rec
            del users[user]
            user = new_name
        if pw:
            probs = password_problems(pw, user)
            if probs:
                return False, "；".join(probs)
            rec["hash"] = hash_password(pw)
            rec["pv"] = int(rec.get("pv", 0)) + 1
            rec["password_changed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        save_users(path, data)
        return True, "已保存"
