#!/usr/bin/env bash
# =============================================================================
# LIWAN wind-risk map · one-click deployment script
#
#   Online deployment (internet available, dependencies already installed):
#     sudo bash install.sh --root /opt/liwan --engine /opt/liwan-engine \
#          --port 8080 --amap-key <AMap JS-API-KEY> [--amap-sec <security key>] \
#          [--venv /opt/liwan-venv] [--user <run user>]
#
#   Offline deployment (no internet at all):
#     sudo bash install.sh --offline --wheelhouse ./wheelhouse \
#          --root /opt/liwan --engine /opt/liwan-engine --port 8080
#
#   Does five things only: lay files → (offline) create venv + install deps → write .env → install systemd → start service.
#   **No source code changes required.**
#
#   Optional parameters:
#     --host a,b        extra allowed Hosts (by default auto-adds hostname / 127.0.0.1 / localhost / local IP)
#     --users <file>    account table (work/users.json) source; if omitted, reuse the one already in the target dir
#     --password <str>  emergency login password in .env (effective only when work/users.json is missing); random if omitted
#     --allow-bypass    enable password-less login (demo only, off by default)
#     --no-hosts        do not write /etc/hosts (by default appends "127.0.0.1 <local hostname>")
#     --skip-deps       skip dependency check
#     --no-service      lay files only, do not install systemd
# =============================================================================
set -euo pipefail

ROOT=/opt/liwan
ENGINE=/opt/liwan-engine
PORT=8080
USER_NAME=${SUDO_USER:-$(id -un)}
VENV=""
AMAP_KEY=""
AMAP_SEC=""
NO_SERVICE=0
OFFLINE=0
WHEELHOUSE=""
EXTRA_HOSTS=""
LOGIN_PASSWORD=""
ALLOW_BYPASS=0
WRITE_HOSTS=1
SKIP_DEPS=0
USERS_FILE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --root)        ROOT=$2; shift 2 ;;
    --engine)      ENGINE=$2; shift 2 ;;
    --port)        PORT=$2; shift 2 ;;
    --user)        USER_NAME=$2; shift 2 ;;
    --venv)        VENV=$2; shift 2 ;;
    --amap-key)    AMAP_KEY=$2; shift 2 ;;
    --amap-sec)    AMAP_SEC=$2; shift 2 ;;
    --offline)     OFFLINE=1; shift ;;
    --wheelhouse)  WHEELHOUSE=$2; shift 2 ;;
    --host)        EXTRA_HOSTS=$2; shift 2 ;;
    --users)       USERS_FILE=$2; shift 2 ;;
    --password)    LOGIN_PASSWORD=$2; shift 2 ;;
    --allow-bypass) ALLOW_BYPASS=1; shift ;;
    --no-hosts)    WRITE_HOSTS=0; shift ;;
    --skip-deps)   SKIP_DEPS=1; shift ;;
    --no-service)  NO_SERVICE=1; shift ;;
    -h|--help)     sed -n '2,31p' "$0"; exit 0 ;;
    *) echo "未知参数：$1"; exit 2 ;;
  esac
done

HERE=$(cd "$(dirname "$0")" && pwd)
[ -d "$HERE/app/server" ] || { echo "❌ 请在解压后的包根目录执行（当前：$HERE）"; exit 2; }

HOSTNAME_SHORT=$(hostname)
HOSTNAME_FQDN=$(hostname -f 2>/dev/null || echo "$HOSTNAME_SHORT")
LOCAL_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
if [ -z "$VENV" ]; then
  VENV="$ROOT/venv"
fi
PY="$VENV/bin/python"

echo "==> 站点根目录 : $ROOT"
echo "==> 引擎根目录 : $ENGINE"
echo "==> 运行用户   : $USER_NAME"
echo "==> 端口       : $PORT"
echo "==> 模式       : $([ "$OFFLINE" = "1" ] && echo '离线（不联网）' || echo '在线')"
echo "==> 主机名     : $HOSTNAME_SHORT（IP ${LOCAL_IP:-未知}）"

# ---------------------------------------------------------------- offline: create venv
if [ "$OFFLINE" = "1" ]; then
  [ -n "$WHEELHOUSE" ] || WHEELHOUSE="$HERE/wheelhouse"
  [ -d "$WHEELHOUSE" ] || { echo "❌ 离线模式需要 wheelhouse 目录：$WHEELHOUSE"; exit 2; }
  [ -f "$HERE/requirements.txt" ] || { echo "❌ 缺少 requirements.txt"; exit 2; }
  if [ ! -x "$PY" ]; then
    echo "==> 离线建 venv：$VENV"
    PY312=$(command -v python3.12 || command -v python3)
    "$PY312" -m venv "$VENV" || { echo "❌ 建 venv 失败（需要 python3.12 + python3.12-venv）"; exit 1; }
    echo "==> 从 wheelhouse 安装依赖（--no-index）"
    "$VENV/bin/pip" install --no-index --find-links="$WHEELHOUSE" \
        --disable-pip-version-check -q -r "$HERE/requirements.txt" \
      || { echo "❌ 离线安装依赖失败（检查 wheelhouse 是否完整）"; exit 1; }
  else
    echo "==> 复用已有 venv：$VENV"
  fi
else
  [ -x "$PY" ] || PY=$(command -v python3)
fi

# ---------------------------------------------------------------- /etc/hosts
if [ "$WRITE_HOSTS" = "1" ]; then
  if grep -qE "^[^#]*[[:space:]]${HOSTNAME_SHORT}([[:space:]]|$)" /etc/hosts 2>/dev/null; then
    echo "==> /etc/hosts 已有主机名 $HOSTNAME_SHORT，跳过"
  else
    echo "==> /etc/hosts 写入：127.0.0.1 $HOSTNAME_SHORT"
    printf "127.0.0.1 %s\n" "$HOSTNAME_SHORT" >> /etc/hosts
  fi
fi

echo "==> [1/5] 建目录"
mkdir -p "$ROOT"/{logs,data,work/config,deploy} "$ENGINE"

echo "==> [2/5] 铺代码 / 数据 / 引擎"
cp -a "$HERE/app/."      "$ROOT/app/"      2>/dev/null || { mkdir -p "$ROOT/app"; cp -a "$HERE/app/." "$ROOT/app/"; }
cp -a "$HERE/data/."     "$ROOT/data/"
[ -d "$HERE/docs" ]   && cp -a "$HERE/docs/."   "$ROOT/docs/"
cp -a "$HERE/deploy/."   "$ROOT/deploy/"
cp -a "$HERE/engine/src/."   "$ENGINE/src/"
mkdir -p "$ENGINE/tests"
cp -a "$HERE/engine/tests/." "$ENGINE/tests/"

# Compute-domain bootstrap artifacts (use them if present, skipping the first rebuild)
if [ -d "$HERE/work/bootstrap" ] && [ ! -f "$ROOT/work/config/domain.json" ]; then
  cp -a "$HERE/work/bootstrap/." "$ROOT/work/config/"
  echo "    已铺计算域引导产物（domain_buildings.fgb 等）"
fi

# Account table (optional): stores scrypt hashes only, 0600
if [ -n "$USERS_FILE" ]; then
  [ -f "$USERS_FILE" ] || { echo "❌ --users 指定的文件不存在：$USERS_FILE"; exit 2; }
  install -m 600 "$USERS_FILE" "$ROOT/work/users.json"
  echo "    已铺账号表：$ROOT/work/users.json（$(grep -c '"hash"' "$USERS_FILE" 2>/dev/null || echo '?') 个账号）"
fi

echo "==> [3/5] 生成 .env（路径按本次参数注入，源码零改动）"
ENV_SRC="$HERE/deploy/web.env.example"
ENV_DST="$ROOT/.env"
sed -e "s#@SITE_ROOT@#$ROOT#g" \
    -e "s#@ENGINE_ROOT@#$ENGINE#g" \
    -e "s#^LW_PORT=.*#LW_PORT=$PORT#" \
    -e "s#^LW_AMAP_KEY=.*#LW_AMAP_KEY=$AMAP_KEY#" \
    -e "s#^LW_AMAP_SECURITY=.*#LW_AMAP_SECURITY=$AMAP_SEC#" \
    "$ENV_SRC" > "$ENV_DST"

# Allowed Hosts: generated for this deployment (never reuse the old machine from the template)
ALLOWED="127.0.0.1,localhost,${HOSTNAME_SHORT},${HOSTNAME_FQDN}"
[ -n "$LOCAL_IP" ] && ALLOWED="$ALLOWED,$LOCAL_IP"
if [ -n "$EXTRA_HOSTS" ]; then
  ALLOWED="$ALLOWED,$EXTRA_HOSTS"
fi
ALLOWED=$(printf '%s' "$ALLOWED" | tr ',' '\n' | awk 'NF && !seen[$0]++' | paste -sd, -)
if grep -q '^LW_ALLOWED_HOSTS=' "$ENV_DST"; then
  sed -i "s#^LW_ALLOWED_HOSTS=.*#LW_ALLOWED_HOSTS=$ALLOWED#" "$ENV_DST"
else
  echo "LW_ALLOWED_HOSTS=$ALLOWED" >> "$ENV_DST"
fi

# Bypass switch: off by default; enabled only by an explicit --allow-bypass
BYPASS=0
[ "$ALLOW_BYPASS" = "1" ] && BYPASS=1
if grep -q '^LW_AUTH_BYPASS=' "$ENV_DST"; then
  sed -i "s#^LW_AUTH_BYPASS=.*#LW_AUTH_BYPASS=$BYPASS#" "$ENV_DST"
else
  echo "LW_AUTH_BYPASS=$BYPASS" >> "$ENV_DST"
fi

# Emergency password: generated randomly if not supplied (no effect when users.json exists)
if [ -z "$LOGIN_PASSWORD" ]; then
  LOGIN_PASSWORD=$("$PY" -c 'import secrets;print(secrets.token_hex(8))' 2>/dev/null || echo "")
fi
if [ -z "$LOGIN_PASSWORD" ]; then
  LOGIN_PASSWORD=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
fi
if grep -q '^LW_LOGIN_PASSWORD=' "$ENV_DST"; then
  sed -i "s#^LW_LOGIN_PASSWORD=.*#LW_LOGIN_PASSWORD=$LOGIN_PASSWORD#" "$ENV_DST"
else
  echo "LW_LOGIN_PASSWORD=$LOGIN_PASSWORD" >> "$ENV_DST"
fi

# Engine entry / sandbox root / Python
grep -q '^LW_ENGINE_RUNNER=' "$ENV_DST" || echo "LW_ENGINE_RUNNER=$ENGINE/tests/run_prod.sh" >> "$ENV_DST"
grep -q '^LIWANWIND_SANDBOX=' "$ENV_DST" || echo "LIWANWIND_SANDBOX=$ROOT" >> "$ENV_DST"
sed -i "s#^LW_ENGINE_RUNNER=.*#LW_ENGINE_RUNNER=$ENGINE/tests/run_prod.sh#" "$ENV_DST"
sed -i "s#^LIWANWIND_SANDBOX=.*#LIWANWIND_SANDBOX=$ROOT#" "$ENV_DST"
grep -q '^LW_PYTHON=' "$ENV_DST" || echo "LW_PYTHON=$PY" >> "$ENV_DST"
sed -i "s#^LW_PYTHON=.*#LW_PYTHON=$PY#" "$ENV_DST"   # engine and site share one interpreter
chmod 600 "$ENV_DST"
echo "    已写 $ENV_DST"
echo "    Host 白名单：$ALLOWED"
echo "    免密登录  ：$([ "$BYPASS" = "1" ] && echo 已开启 || echo 关闭)"

echo "==> [4/5] 权限"
chown -R "$USER_NAME":"$USER_NAME" "$ROOT" "$ENGINE" 2>/dev/null || true

# Dependency check (fail fast, to avoid "service starts but the engine dies on first run")
if [ "$SKIP_DEPS" != "1" ] && [ -f "$HERE/check_env.sh" ]; then
  echo "==> 依赖体检"
  if ! bash "$HERE/check_env.sh" --venv "$VENV" --engine "$ENGINE" --root "$ROOT" \
        $([ "$OFFLINE" = "1" ] && echo "--offline"); then
    echo "❌ 依赖体检未通过，已停止部署。修好后可加 --skip-deps 跳过。"
    exit 1
  fi
fi

if [ "$NO_SERVICE" = "1" ]; then
  echo "==> [5/5] 跳过 systemd（--no-service）"
  echo "    手动启动： sudo -u $USER_NAME bash -c 'cd $ROOT && set -a && . ./.env && set +a && $PY -u app/server/http_server.py'"
  exit 0
fi

echo "==> [5/5] 安装 systemd 服务 liwanweb"
UNIT=/etc/systemd/system/liwanweb.service
sed -e "s#@SITE_ROOT@#$ROOT#g" \
    -e "s#@VENV_PY@#$PY#g" \
    -e "s#@RUN_USER@#$USER_NAME#g" \
    "$HERE/deploy/liwanweb.service.tmpl" > "$UNIT"
systemctl daemon-reload
systemctl enable liwanweb >/dev/null 2>&1 || true
systemctl restart liwanweb
sleep 6
systemctl is-active liwanweb || { echo "❌ 服务未起来，看 journalctl -u liwanweb -n 50"; exit 1; }

echo
echo "✅ 部署完成"
echo "   健康检查： curl -s http://127.0.0.1:$PORT/api/session"
echo "   打开页面： http://<服务器IP>:$PORT/   （若只允许本机，见 .env 里 LW_HOST / LW_LOOPBACK_ONLY）"
echo "   登录账号： work/users.json 里的账号；若该文件不存在，用 .env 的 LW_LOGIN_USER/LW_LOGIN_PASSWORD"
echo
echo "   下一步："
echo "     1) 冒烟测试： bash $ROOT/deploy/smoke_test.sh --port $PORT --py $PY"
echo "     2) 用户手册： $ROOT/docs/站点使用说明-计算逻辑与输入参数-2026-11-11.md"
