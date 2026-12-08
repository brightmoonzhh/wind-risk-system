#!/usr/bin/env bash
# Smoke test: session → login → health check → compute domain → estimate → (optional) submit a 20 m case
#
#   bash smoke_test.sh [--port 8080] [--host localhost] [--py /path/venv/bin/python] \
#                      [--user <account> --password <password>] [--submit]
#
# Note: since 2026-11-25 every /api/* requires a login token (except session/login/logout),
#       so this script first gets a token via /api/session + /api/login, then sends Authorization.
#       Prefer probing with python (urllib); fall back to curl only when python is absent.
set -uo pipefail
PORT=${PORT:-8080}
HOSTHDR=${HOSTHDR:-localhost}
DO_SUBMIT=0
USER_NAME=${LW_LOGIN_USER:-}
USER_PASS=${LW_LOGIN_PASSWORD:-}
PYBIN=${PYBIN:-python3}
while [ $# -gt 0 ]; do
  case "$1" in
    --port)     PORT=$2; shift 2 ;;
    --host)     HOSTHDR=$2; shift 2 ;;
    --py)       PYBIN=$2; shift 2 ;;
    --user)     USER_NAME=$2; shift 2 ;;
    --password) USER_PASS=$2; shift 2 ;;
    --submit)   DO_SUBMIT=1; shift ;;
    *) shift ;;
  esac
done
B="http://127.0.0.1:$PORT"

if command -v "$PYBIN" >/dev/null 2>&1; then
  "$PYBIN" - "$B" "$HOSTHDR" "$USER_NAME" "$USER_PASS" "$DO_SUBMIT" <<'PY'
import json, sys, urllib.request, urllib.error

base, hosthdr, user, pw, submit = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5] == "1"

def req(path, method="GET", body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method)
    r.add_header("Host", hosthdr)
    if body is not None:
        r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", "Bearer " + token)
    return r

def call(path, method="GET", body=None, token=None, show=400):
    try:
        with urllib.request.urlopen(req(path, method, body, token), timeout=30) as resp:
            text = resp.read().decode("utf-8", "replace")
            print(f"  [{resp.status}] {path}")
            print("  " + text[:show].replace("\n", " "))
            return json.loads(text) if text.strip().startswith(("{", "[")) else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        print(f"  [{e.code}] {path}")
        print("  " + body[:show].replace("\n", " "))
        return {}
    except Exception as e:
        print(f"  [ERR] {path}: {type(e).__name__}: {e}")
        return {}

print("== 1. /api/session ==")
sess = call("/api/session")
bypass = bool(sess.get("bypass"))
print(f"  bypass={bypass}")

print("== 2. /api/login ==")
if bypass:
    login = call("/api/login", "POST", {})
else:
    if not user:
        print("  ⚠️  站点需要账号密码：请加 --user <账号> --password <口令>（或用环境变量 LW_LOGIN_USER/LW_LOGIN_PASSWORD）")
        sys.exit(3)
    login = call("/api/login", "POST", {"user": user, "password": pw})
token = login.get("token")
if not token:
    print("  ❌ 没拿到令牌，后续接口都会 401")
    sys.exit(2)

print("== 3. /api/health ==")
call("/api/health", token=token, show=320)

print("== 4. /api/domain ==")
dom = call("/api/domain", token=token, show=240)
if isinstance(dom, dict) and dom.get("ready") is False:
    print("  ⚠️  计算域未就绪（首次启动会自动重建，约 1~2 min；也可 POST /api/domain/prepare）")

print("== 5. /api/estimate（15m/dz3/cap150）==")
call("/api/estimate", "POST", {"horizontal_res": 15, "vertical_res": 3, "height_cap": 150}, token=token, show=240)

if submit:
    print("== 6. 提交 20 m 算例 ==")
    job = call("/api/jobs", "POST",
               {"wind_speed": 10, "wind_direction": 0, "horizontal_res": 20,
                "vertical_res": 6, "height_cap": 150}, token=token, show=300)
    jid = ((job.get("job") or {}).get("job_id")) or job.get("job_id")
    if jid:
        print(f"  job_id={jid}  进度：GET /api/jobs/{jid}")
print("== 完成 ==")
PY
  exit $?
fi

# ---- fallback when python is absent (curl) ----
echo "== 兜底模式：curl =="
H=(-H "Host: $HOSTHDR")
echo "== 1. /api/session =="; curl -s "${H[@]}" "$B/api/session"; echo
echo "== 2. /api/login（免密模式可直接进；否则需 --user/--password）=="
LOGIN=$(curl -s "${H[@]}" -X POST -H 'Content-Type: application/json' \
        -d "{\"user\":\"$USER_NAME\",\"password\":\"$USER_PASS\"}" "$B/api/login")
echo "  ${LOGIN:0:120}"
TOK=$(printf '%s' "$LOGIN" | sed -n 's/.*"token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
[ -n "$TOK" ] || { echo "  ❌ 未拿到令牌"; exit 2; }
echo "== 3. /api/health =="
curl -s "${H[@]}" -H "Authorization: Bearer $TOK" "$B/api/health" | head -c 320; echo
echo "== 4. /api/domain =="
curl -s "${H[@]}" -H "Authorization: Bearer $TOK" "$B/api/domain" | head -c 240; echo
echo "== 5. /api/estimate =="
curl -s "${H[@]}" -H "Authorization: Bearer $TOK" -X POST -H 'Content-Type: application/json' \
     -d '{"horizontal_res":15,"vertical_res":3,"height_cap":150}' "$B/api/estimate" | head -c 240; echo
if [ "$DO_SUBMIT" = "1" ]; then
  echo "== 6. 提交 20 m 算例 =="
  curl -s "${H[@]}" -H "Authorization: Bearer $TOK" -X POST -H 'Content-Type: application/json' \
       -d '{"wind_speed":10,"wind_direction":0,"horizontal_res":20,"vertical_res":6,"height_cap":150}' \
       "$B/api/jobs" | head -c 300; echo
fi
echo "== 完成 =="
