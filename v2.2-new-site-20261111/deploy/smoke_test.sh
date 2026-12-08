#!/usr/bin/env bash
# 冒烟测试：健康检查 → 计算域 → 估算 → 提交一个 20 m 算例（可选 --submit）
set -uo pipefail
PORT=${PORT:-8080}
HOSTHDR=${HOSTHDR:-localhost}
DO_SUBMIT=0
while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT=$2; shift 2 ;;
    --host) HOSTHDR=$2; shift 2 ;;
    --submit) DO_SUBMIT=1; shift ;;
    *) shift ;;
  esac
done
B="http://127.0.0.1:$PORT"
H=(-H "Host: $HOSTHDR")

echo "== 1. /api/health =="
curl -s "${H[@]}" "$B/api/health" | head -c 500; echo

echo "== 2. /api/domain =="
curl -s "${H[@]}" "$B/api/domain" | head -c 400; echo

echo "== 3. /api/estimate（15m/dz3/cap150）=="
curl -s "${H[@]}" -X POST -H 'Content-Type: application/json' \
     -d '{"horizontal_res":15,"vertical_res":3,"height_cap":150}' \
     "$B/api/estimate" | head -c 400; echo

if [ "$DO_SUBMIT" = "1" ]; then
  echo "== 4. 提交 20 m 算例 =="
  curl -s "${H[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"wind_speed":10,"wind_direction":0,"horizontal_res":20,"vertical_res":6,"height_cap":150}' \
       "$B/api/jobs" | head -c 400; echo
  echo "   （进度看页面或 GET /api/jobs）"
fi
echo "== 完成 =="
