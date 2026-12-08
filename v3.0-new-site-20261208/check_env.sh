#!/usr/bin/env bash
# Dependency check: confirm everything needed to "run without changing the code" is present
#   bash check_env.sh [--venv /path/to/venv] [--engine /path/to/engine] \
#                     [--root /opt/liwan] [--offline]
#
# Checks: Python 3.12, 15 Python packages, JDK 17, H2GIS jar, engine scripts,
#         hostname resolvable (required by H2GIS AUTO_SERVER), building data, Host allowlist contains the local name.
set -uo pipefail
VENV=${VENV:-/opt/liwan/venv}
ENGINE=${ENGINE:-/opt/liwan-engine}
ROOT=${ROOT:-/opt/liwan}
OFFLINE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --venv)   VENV=$2; shift 2 ;;
    --engine) ENGINE=$2; shift 2 ;;
    --root)   ROOT=$2; shift 2 ;;
    --offline) OFFLINE=1; shift ;;
    *) shift ;;
  esac
done
PY="$VENV/bin/python"
[ -x "$PY" ] || PY=$(command -v python3)

pass=0; fail=0; warn=0
ok(){ printf "  ✅ %-30s %s\n" "$1" "${2:-}"; pass=$((pass+1)); }
no(){ printf "  ❌ %-30s %s\n" "$1" "${2:-}"; fail=$((fail+1)); }
warn(){ printf "  ⚠️  %-30s %s\n" "$1" "${2:-}"; warn=$((warn+1)); }

echo "== Python =="
echo "  解释器：$PY  ($($PY -V 2>&1))  $([ "$OFFLINE" = "1" ] && echo '［离线模式］')"
VER=$($PY -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null)
if [ "$VER" = "3.12" ]; then ok "Python 版本" "3.12"; else no "Python 版本" "需要 3.12，当前 ${VER:-未知}"; fi

echo "== Python 包（15 个，缺一个引擎/站点就起不来）=="
check_mod() {
  v=$($PY - "$1" <<'EOF' 2>/dev/null
import importlib, importlib.metadata as md, sys
m = sys.argv[1]
try:
    importlib.import_module(m)
    try:
        print(md.version(m.split(".")[0]))
    except Exception:
        print("ok")
except Exception:
    print("")
EOF
)
  [ -n "$v" ] && ok "import $1" "$v" || no "import $1" "缺失"
}
for m in numpy numba pandas shapely geopandas netCDF4 urllib3 PIL packaging \
         pyogrio pyproj osgeo.gdal psutil jpype jaydebeapi; do
  check_mod "$m"
done

echo "== Java / H2GIS =="
if command -v java >/dev/null 2>&1; then
  JV=$(java -version 2>&1 | head -1)
  MAJ=$(java -version 2>&1 | head -1 | sed -E 's/.*"([0-9]+).*/\1/')
  if [ -n "$MAJ" ] && [ "$MAJ" -ge 17 ] 2>/dev/null; then ok "java" "$JV"; else no "java 版本" "需要 JDK 17+：$JV"; fi
else
  no "java" "未安装（需要 JDK 17）"
fi
JAR="$ENGINE/src/mirror/functions/URock/h2gis-standalone/urock_pack.jar"
if [ -f "$JAR" ]; then ok "urock_pack.jar" "$(du -h "$JAR" | cut -f1)"; else no "urock_pack.jar" "缺失：$JAR"; fi

echo "== 引擎脚本 =="
for f in "$ENGINE/tests/run_prod.sh" "$ENGINE/tests/halo_run.py" "$ENGINE/src/URock/InitWindField.py"; do
  [ -f "$f" ] && ok "$(basename "$f")" "$f" || no "$(basename "$f")" "缺失：$f"
done

echo "== 主机名解析（H2GIS AUTO_SERVER 必需）=="
HN=$(hostname)
if getent hosts "$HN" >/dev/null 2>&1; then
  ok "getent hosts $HN" "$(getent hosts "$HN" | awk '{print $1}' | head -1)"
else
  no "getent hosts $HN" "解析失败，请在 /etc/hosts 加：127.0.0.1 $HN"
fi

echo "== 数据 =="
for f in "$ROOT/data/LIWANbuilding/LIWANbuilding.shp" "$ROOT/data/LIWANtree"; do
  [ -e "$f" ] && ok "$(basename "$f")" || no "$(basename "$f")" "缺失：$f"
done
[ -f "$ROOT/work/config/domain.json" ] && ok "计算域引导" "$ROOT/work/config/domain.json" \
  || warn "计算域引导" "无（首次启动会自动重建，约 1~2 min）"

echo "== Host 白名单 =="
ENVF="$ROOT/.env"
if [ -f "$ENVF" ]; then
  AH=$(grep -E '^LW_ALLOWED_HOSTS=' "$ENVF" | cut -d= -f2- || true)
  if [ -n "$AH" ]; then
    if printf '%s' "$AH" | tr ',' '\n' | grep -qx "$HN"; then
      ok "白名单含主机名" "$HN"
    else
      no "白名单含主机名" "LW_ALLOWED_HOSTS 需包含 $HN（否则请求 403）"
    fi
  else
    warn "LW_ALLOWED_HOSTS" "未设置（非回环模式会拒绝所有请求）"
  fi
else
  warn ".env" "尚未生成（装之前先跑 install.sh）"
fi

echo "== 结论 =="
echo "  通过 $pass 项 · 失败 $fail 项 · 提醒 $warn 项"
[ "$fail" -eq 0 ] || { echo "  → 有缺失，按上面 ❌ 项补齐后重跑本脚本"; exit 1; }
echo "  → 环境满足，可以部署运行"
