#!/usr/bin/env bash
# Delivery package self-check (run once on the server against the unpacked package)
set -uo pipefail
PKG=${1:-/opt/liwan/_dist/liwan-wind-v1.0-20261029}
cd "$PKG" || { echo "包目录不存在"; exit 2; }
fail=0
chk(){ if [ -e "$2" ]; then printf "  ✅ %-46s\n" "$1"; else printf "  ❌ %s（缺 %s）\n" "$1" "$2"; fail=$((fail+1)); fi; }

echo "== 入口脚本 =="
for f in install.sh check_env.sh smoke_test.sh README-部署.md requirements.txt VERSION.txt; do chk "$f" "$f"; done

echo "== 语法检查 =="
for f in install.sh check_env.sh smoke_test.sh deploy/check_env.sh deploy/smoke_test.sh; do
  if bash -n "$f" 2>/dev/null; then printf "  ✅ %-46s\n" "bash -n $f"; else printf "  ❌ bash -n %s\n" "$f"; fail=$((fail+1)); fi
done

echo "== 后端 =="
n=$(ls app/server/*.py 2>/dev/null | wc -l)
printf "  · 后端 .py 文件数：%s\n" "$n"
/usr/bin/env python3 -m py_compile app/server/*.py 2>&1 | head -5 && echo "  ✅ 全部可编译" || { echo "  ❌ 编译失败"; fail=$((fail+1)); }
for f in app/server/http_server.py app/server/config.py app/server/jobs.py app/server/engine_runner.py app/server/gdal_ops.py app/server/raster_from_fgb.py app/server/estimate.py app/server/build_trees.py; do chk "$(basename $f)" "$f"; done

echo "== 前端 =="
for f in app/web/index.html app/web/app.js app/web/map3d.js app/web/style.css app/web/gcj.js app/web/history.js app/web/tile.js app/web/trees_points.json; do chk "$(basename $f)" "$f"; done

echo "== 引擎 =="
for f in engine/tests/run_prod.sh engine/tests/halo_run.py engine/tests/accept15.py \
         engine/src/URock/InitWindField.py engine/src/URock/WindSolver.py \
         engine/src/mirror/functions/URock/h2gis-standalone/urock_pack.jar; do chk "$(basename $f)" "$f"; done

echo "== 数据 =="
for f in data/LIWANbuilding/LIWANbuilding.shp data/LIWANbuilding/LIWANbuilding.dbf \
         data/LIWANtree/24-26树木倒伏点位pj.shp; do chk "$(basename $f)" "$f"; done

echo "== 部署模板 =="
for f in deploy/web.env.example deploy/liwanweb.service.tmpl; do chk "$(basename $f)" "$f"; done
grep -q '@SITE_ROOT@' deploy/web.env.example && echo "  ✅ .env 模板已参数化（@SITE_ROOT@）" || { echo "  ❌ .env 模板仍是绝对路径"; fail=$((fail+1)); }

echo "== 引导产物 =="
for f in work/bootstrap/domain.json work/bootstrap/domain_buildings.fgb work/bootstrap/buildings_3d.bld.json; do chk "$(basename $f)" "$f"; done

echo "== 文档 =="
printf "  · docs 文件数：%s\n" "$(ls docs/*.md 2>/dev/null | wc -l)"

echo
if [ "$fail" -eq 0 ]; then echo "✅ 交付包自检全部通过（0 项缺失）"; else echo "❌ 有 $fail 项缺失/异常"; fi
du -sh "$PKG"
