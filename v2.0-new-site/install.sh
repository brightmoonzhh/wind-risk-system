#!/usr/bin/env bash
# =============================================================================
# LIWAN 风风险图 · 一键部署脚本
#
#   用法（在解压后的包目录里执行）：
#     sudo bash install.sh --root /opt/liwan --engine /opt/liwan-engine \
#          --port 8080 --amap-key <高德JS-API-KEY> [--amap-sec <安全密钥>] \
#          [--venv /opt/liwan-venv] [--user <运行用户>]
#
#   只做四件事：铺文件 → 写 .env（路径按参数注入）→ 装 systemd → 起服务。
#   **不需要改动任何源码。**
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

while [ $# -gt 0 ]; do
  case "$1" in
    --root)     ROOT=$2; shift 2 ;;
    --engine)   ENGINE=$2; shift 2 ;;
    --port)     PORT=$2; shift 2 ;;
    --user)     USER_NAME=$2; shift 2 ;;
    --venv)     VENV=$2; shift 2 ;;
    --amap-key) AMAP_KEY=$2; shift 2 ;;
    --amap-sec) AMAP_SEC=$2; shift 2 ;;
    --no-service) NO_SERVICE=1; shift ;;
    -h|--help)  sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "未知参数：$1"; exit 2 ;;
  esac
done

HERE=$(cd "$(dirname "$0")" && pwd)
[ -d "$HERE/app/server" ] || { echo "❌ 请在解压后的包根目录执行（当前：$HERE）"; exit 2; }

if [ -z "$VENV" ]; then
  VENV="$ROOT/venv"
fi
PY="$VENV/bin/python"
[ -x "$PY" ] || PY=$(command -v python3)

echo "==> 站点根目录 : $ROOT"
echo "==> 引擎根目录 : $ENGINE"
echo "==> 运行用户   : $USER_NAME"
echo "==> Python     : $PY"
echo "==> 端口       : $PORT"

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

# 计算域引导产物（有就直接用，省掉首次重建）
if [ -d "$HERE/work/bootstrap" ] && [ ! -f "$ROOT/work/config/domain.json" ]; then
  cp -a "$HERE/work/bootstrap/." "$ROOT/work/config/"
  echo "    已铺计算域引导产物（domain_buildings.fgb 等）"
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
# 引擎入口/沙箱根（若模板里没写全，这里补齐）
grep -q '^LW_ENGINE_RUNNER=' "$ENV_DST" || echo "LW_ENGINE_RUNNER=$ENGINE/tests/run_prod.sh" >> "$ENV_DST"
grep -q '^LIWANWIND_SANDBOX=' "$ENV_DST" || echo "LIWANWIND_SANDBOX=$ROOT" >> "$ENV_DST"
sed -i "s#^LW_ENGINE_RUNNER=.*#LW_ENGINE_RUNNER=$ENGINE/tests/run_prod.sh#" "$ENV_DST"
sed -i "s#^LIWANWIND_SANDBOX=.*#LIWANWIND_SANDBOX=$ROOT#" "$ENV_DST"
grep -q '^LW_PYTHON=' "$ENV_DST" || echo "LW_PYTHON=$PY" >> "$ENV_DST"
sed -i "s#^LW_PYTHON=.*#LW_PYTHON=$PY#" "$ENV_DST"   # 引擎与站点用同一个解释器
chmod 600 "$ENV_DST"
echo "    已写 $ENV_DST"

echo "==> [4/5] 权限"
chown -R "$USER_NAME":"$USER_NAME" "$ROOT" "$ENGINE" 2>/dev/null || true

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
echo "   健康检查： curl -s -H 'Host: localhost' http://127.0.0.1:$PORT/api/health | head -c 300"
echo "   打开页面： http://<服务器IP>:$PORT/   （若只允许本机，见 .env 里 LW_HOST / LW_LOOPBACK_ONLY）"
echo "   首次使用： 打开页面会自动准备计算域（约 1~2 min）；也可 curl -X POST .../api/domain/prepare"
echo
echo "   下一步（如果还没做）："
echo "     1) 依赖体检： bash $ROOT/deploy/check_env.sh --venv $VENV --engine $ENGINE"
echo "     2) 冒烟测试： bash $ROOT/deploy/smoke_test.sh --port $PORT"
