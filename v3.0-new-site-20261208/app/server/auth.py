"""Login token: an HMAC-signed opaque string (standard library only).

Design trade-offs (single-user internal system; switched to **in-memory tokens** on 2026-10-29)
----------------------------------------------------------------------------------------------
* **No session table**: one process, one account, a signed token is enough. The signing key is
  persisted in ``work/.session_key`` (auto-generated on first use, 0600), so restarts keep the key.
* **The token is not put in a cookie and not written to storage**: the frontend (`LWAuth` in
  `app/web/login.js`) keeps it in memory only and sends `Authorization: Bearer <token>` on every
  `/api` request. That way **refreshing the page / closing the page forces a new login**
  (explicitly requested by the user on 2026-10-29). A cookie scheme cannot do this — cookies
  inherently survive refreshes and may live out the whole Max-Age.
* **The token contains no password**: `user|expiry timestamp|HMAC`. The server also compares the
  username against the currently configured account, so changing accounts invalidates old tokens.
* **Failure rate limiting**: same IP failing 8 times within 5 minutes is locked for 60 seconds,
  to stop dictionary attacks from the public internet. This is the only realistic risk of exposing
  this site on :2000, so it must be blocked.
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

COOKIE_NAME = "lw_sess"      # only used to **clear** the cookie issued by historical versions

# Rate-limit parameters
FAIL_WINDOW_S = 300.0        # counting window
FAIL_MAX = 8                 # failures allowed inside the window
LOCK_S = 60.0                # lock duration once tripped

_lock = threading.RLock()
_failures: dict[str, list[float]] = {}


# --------------------------------------------------------------------------- secret
def load_secret(work_dir: Path, env_value: str | None = None) -> bytes:
    """Get the signing key: env var first, otherwise read/write work/.session_key (create if missing)."""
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
        # In the extreme case (read-only disk) fall back to an in-process random key:
        # a restart forces a new login, but at least the service starts
        return secrets.token_hex(32).encode("utf-8")


# --------------------------------------------------------------------------- token
def _sign(secret: bytes, msg: str) -> str:
    return hmac.new(secret, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def issue(secret: bytes, user: str, ttl_s: int, now: float | None = None,
          pv: int = 0) -> str:
    """Build `user|exp|pv|sig`.

    `pv` is the account's password version (the `pv` field in users.json): +1 on password change;
    an old token whose pv differs from the new value ⇒ invalid immediately (no server-side session table).
    """
    exp = int((now if now is not None else time.time()) + ttl_s)
    body = f"{user}|{exp}|{int(pv)}"
    return f"{body}|{_sign(secret, body)}"


def verify(secret: bytes, token: str,
           now: float | None = None) -> tuple[str, int] | None:
    """Validate a token, returning `(username, pv)`; None if invalid/expired.

    Also compatible with the 3-part tokens used before 2026-11-25 (`user|exp|sig`, treated as pv=0).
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


# --------------------------------------------------------------------------- rate limiting
def retry_after(ip: str) -> int:
    """How many more seconds to wait before retrying (0 = may try)."""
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
    """Constant-time comparison; both fields are compared, so timing cannot reveal which half was wrong."""
    a = hmac.compare_digest(str(secret_user).encode(), str(user).encode())
    b = hmac.compare_digest(str(secret_pw).encode(), str(pw).encode())
    return a and b


# ===========================================================================
# Multiple accounts and password hashing (2026-11-25)
# ===========================================================================
# Background: going live requires "publicly reachable + strong-password accounts only". The old
# implementation had a single plaintext account in .env and a default password in the code. Now:
#   * accounts live in work/users.json (0600), passwords stored only as scrypt hashes, never plaintext;
#   * once users.json is non-empty, **the single .env account is void immediately** (no weak-password backdoor);
#   * tokens still carry only the username; every request re-checks that the account still exists/is not
#     disabled ⇒ deleting an account boots the user out.
# ===========================================================================

USERS_FILE_VERSION = 1

# scrypt parameters: 14-bit memory log2 ⇒ 16 MiB, ~40~80 ms per call (acceptable for login)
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
    """Return `scrypt$n$r$p$<salt_hex>$<dk_hex>` (random salt each time)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(str(pw).encode("utf-8"), salt=salt, n=n, r=r, p=p,
                        dklen=SCRYPT_DKLEN)
    return f"scrypt${n}${r}${p}${salt.hex()}${dk.hex()}"


def verify_password(stored: str, pw: str) -> bool:
    """Verify a string produced by `hash_password()`; any exception counts as failure."""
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
    """Strong password policy: return the unmet items (empty list = pass)."""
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


# --------------------------------------------------------------- account file
_users_cache: dict = {"key": None, "data": None}


def _users_key(path: Path) -> tuple:
    try:
        st = Path(path).stat()
        return (str(path), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (str(path), 0, 0)


def load_users(path: Path) -> dict:
    """Read work/users.json (cached by mtime).

    Returns `{"version":1, "users": {name: {...}}}`; returns an empty table if the file is missing/corrupt.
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
    """Atomic write + 0600 (used only by the account management script)."""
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
    """Compatibility channel while users.json is empty: only that one account in .env is accepted."""
    if users:
        return False
    return credentials_matched(legacy_user, legacy_pw, user, pw)


def authenticate(path: Path, user: str, pw: str,
                 legacy_user: str, legacy_pw: str) -> str | None:
    """Login check: returns the **normalized username** (the key in users.json) on success, else None."""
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
    """Whether the username/password version in the token is still valid (delete, disable or password change voids it)."""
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
    """Self-service password change: verify the old password + strength policy, update the hash and bump `pv` by one.

    Returns `(succeeded, hint, new pv)`. On success **all other tokens of the same account become invalid**.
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


# --------------------------------------------------------------- roles and account management
# 【2026-12-04】New admin system:
#   · every users.json record gains role ("user" | "admin", absent ⇒ treated as user);
#   · an admin, once logged in, only reaches the /admin page (frontend routing; the server
#     enforces it with _require_admin);
#   · create/delete/rename/change-password all go through the functions below, with unified
#     validation and pv increment.

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
_ROLES = ("user", "admin")


def role_of(path: Path, user: str) -> str:
    """Account role; empty string if the account does not exist."""
    rec = (load_users(path).get("users") or {}).get(user)
    if not isinstance(rec, dict) or rec.get("disabled"):
        return ""
    return str(rec.get("role") or "user")


def list_users(path: Path) -> list[dict]:
    """Account list (for the admin page), containing no hashes."""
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
    """Create an account. The password must satisfy the strong password policy."""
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
    """Delete an account. Guard: the last admin cannot be deleted."""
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
    """Rename / change password (both at once possible). Rename moves the record; a password change bumps pv, voiding old tokens at once."""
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
