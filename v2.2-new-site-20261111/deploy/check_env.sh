#!/usr/bin/env bash
# 依赖体检：确认"不改代码就能跑"所需的一切都在
#   bash check_env.sh [--venv /path/to/venv] [--engine /path/to/engine]
set -uo pipefail
VENV=${VENV:-/opt/liwan/venv}
ENGINE=${ENGINE:-/opt/liwan-engine}
while [ $# -gt 0 ]; do
  case "$1" in
    --venv)   VENV=$2; shift 2 ;;
    --engine) ENGINE=$2; shift 2 ;;
    *) shift ;;
  esac
done
PY="$VENV/bin/python"
[ -x "$PY" ] || PY=$(command -v python3)

pass=0; fail=0
ok(){ printf "  ✅ %-34s %s\n" "$1" "${2:-}"; pass=$((pass+1)); }
no(){ printf "  ❌ %-34s %s\n" "$1" "${2:-}"; fail=$((fail+1)); }

echo "== Python =="
echo "  解释器：$PY  ($($PY -V 2>&1))"
for m in numpy numba pyogrio pyproj osgeo.gdal psutil; do
  v=$($PY - <<EOF 2>/dev/null
try:
    import importlib, importlib.metadata as md
    importlib.import_module("$m")
    name = "$m".split(".")[0]
    try: print(md.version(name))
    except Exception: print("ok")
except Exception as e:
    print("")
EOF
)
  [ -n "$v" ] && ok "import $m" "$v" || no "import $m" "缺失"
done

echo "== Java / H2 =="
if command -v java >/dev/null 2>&1; then
  ok "java" "$(java -version 2>&1 | head -1)"
else
  no "java" "未安装（需要 JDK 17）"
fi
JAR="$ENGINE/src/mirror/functions/URock/h2gis-standalone/urock_pack.jar"
if [ -f "$JAR" ]; then ok "urock_pack.jar" "$(du -h "$JAR" | cut -f1)"; else no "urock_pack.jar" "缺失：$JAR"; fi

echo "== 引擎脚本 =="
for f in "$ENGINE/tests/run_prod.sh" "$ENGINE/tests/halo_run.py" "$ENGINE/src/URock/InitWindField.py"; do
  [ -f "$f" ] && ok "$(basename "$f")" "$f" || no "$(basename "$f")" "缺失：$f"
done

echo "== 数据 =="
for f in "/opt/liwan/data/LIWANbuilding/LIWANbuilding.shp" ; do
  [ -f "$f" ] && ok "$(basename "$f")" || echo "  ⚠️  $f 不存在（若用 --root 其它路径，请忽略本行）"
done

echo "== 结论 =="
echo "  通过 $pass 项 · 失败 $fail 项"
[ "$fail" -eq 0 ] || { echo "  → 有缺失，按上面 ❌ 项补齐后重跑本脚本"; exit 1; }
echo "  → 环境满足，可直接部署运行"
