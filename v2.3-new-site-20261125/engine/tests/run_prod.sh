#!/usr/bin/env bash
# =====================================================================
# run_prod.sh —— URock 引擎「生产运行」唯一入口（上线用）
#
# 设计原则
#   1) 开关全部固化在这里，不靠人记：现行生效的开关写死，探针全部 unset。
#   2) 每次运行留可追溯信息：环境、5 个关键文件哈希、耗时、退出码，
#      落在 <out>.log 与 <out>/run_meta.json。
#   3) 不做任何"聪明事"：不自动删旧结果、不自动改参数、失败返回非 0。
#
# 用法
#   ./run_prod.sh -b <buildings.fgb> -o <out_dir> [选项...]
#
#   -b, --buildings  建筑 fgb（必填，含 THE_GEOM）
#   -o, --out        输出目录（必填；已存在且非空时需 -f）
#   -r, --res        网格分辨率 m（默认 15）
#       --dz         竖向步长（默认 3）
#       --cap        建筑高度封顶（默认 150）
#       --dir        风向（默认 330）
#       --speed      风速（默认 10）
#       --ref-height 风速参考高度 m（默认 10；幂律廓线取 V(z)=V_ref·(z/z_ref)^p）
#       --profile    风廓线：power（默认）/ urban / user
#       --profile-file  user 廓线的 CSV（两列：高度 m, 风速 m/s，无表头）
#       --zout       输出高度（默认 1.5）
#       --max-iter   最大迭代（默认 2000）
#       --threshold  收敛阈值（默认 1e-4）
#       --ref        给定时跑完自动 accept15 对比该基线（如 v15_w47b）
#   -f, --force      out 目录非空也继续（会混入旧文件，慎用）
#   -h, --help       帮助
#
# 退出码：0=跑完；非 0=halo_run 的原样退出码（4=产物缺失、5=异常…）
# =====================================================================
set -uo pipefail

LW_ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LW_TESTS_DIR="$LW_ENGINE_DIR/tests"
LW_WORK_DIR="$(cd "$LW_ENGINE_DIR/.." && pwd)"

BUILDINGS=""
OUT=""
RES=15
DZ=3
CAP=150
DIRW=330
SPEED=10
REF_H=10
PROFILE=power
PROFILE_FILE=""
ZOUT=1.5
MAXITER=2000
THRESH=1e-4
REF=""
FORCE=0

die() { echo "[run_prod] 错误：$*" >&2; exit 2; }
usage() { sed -n '2,38p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0; }

while [ $# -gt 0 ]; do
  case "$1" in
    -b|--buildings) BUILDINGS="$2"; shift 2 ;;
    -o|--out)       OUT="$2"; shift 2 ;;
    -r|--res)       RES="$2"; shift 2 ;;
    --dz)           DZ="$2"; shift 2 ;;
    --cap)          CAP="$2"; shift 2 ;;
    --dir)          DIRW="$2"; shift 2 ;;
    --speed)        SPEED="$2"; shift 2 ;;
    --ref-height)   REF_H="$2"; shift 2 ;;
    --profile|--profile-type) PROFILE="$2"; shift 2 ;;
    --profile-file) PROFILE_FILE="$2"; shift 2 ;;
    --zout)         ZOUT="$2"; shift 2 ;;
    --max-iter)     MAXITER="$2"; shift 2 ;;
    --threshold)    THRESH="$2"; shift 2 ;;
    --ref)          REF="$2"; shift 2 ;;
    -f|--force)     FORCE=1; shift ;;
    -h|--help)      usage ;;
    *) die "未知参数：$1（-h 看用法）" ;;
  esac
done

[ -n "$BUILDINGS" ] || die "必须给 -b <buildings.fgb>"
[ -n "$OUT" ] || die "必须给 -o <out_dir>"
[ -f "$BUILDINGS" ] || die "建筑文件不存在：$BUILDINGS"
if [ -e "$OUT" ] && [ -n "$(ls -A "$OUT" 2>/dev/null)" ] && [ "$FORCE" -ne 1 ]; then
  die "输出目录非空：$OUT（换一个，或加 -f）"
fi
mkdir -p "$(dirname "$OUT")" || die "无法创建输出目录的父目录"

if [ -n "${LW_PYTHON:-}" ]; then PY="$LW_PYTHON"
elif [ -x "$LW_WORK_DIR/venv/bin/python" ]; then PY="$LW_WORK_DIR/venv/bin/python"
else PY="python3"; fi

export LIWANWIND_SOLVER_RB=1
export LIWANWIND_IO_PACK=1
export LIWANWIND_IW_KEEP_CSV=0
export LIWANWIND_GEO_PROCS=16
export LIWANWIND_CITY_CACHE=1
export LIWANWIND_CITY_CACHE_DIR="${LIWANWIND_CITY_CACHE_DIR:-$LW_WORK_DIR/city_cache}"
export LIWANWIND_NO_VEG="${LIWANWIND_NO_VEG:-1}"

# 【2026-10-28】A 路验证开关：`=1` 会让负索引不回绕（=修正原版疑似 bug）。
#   已实测与默认路径**逐位相同**（docs/已知问题.md 问题 1），但生产必须显式清零，
#   否则运维 shell 里残留的变量会静默改变行为。
export LIWANWIND_LINIDX_NO_WRAP=0

unset LIWANWIND_STAGE_TRACE LIWANWIND_STAGE_TRACE_MIN LIWANWIND_IW_STMT_TRACE \
      LIWANWIND_AJ_STMT_TRACE LIWANWIND_GRID_TREE_TRACE LIWANWIND_C3D_TRACE \
      LIWANWIND_DBG_IO LIWANWIND_DBG_EPS LIWANWIND_DBG_U0 LIWANWIND_DBG_TIE \
      LIWANWIND_DBG_SB LIWANWIND_DBG_SB_BID LIWANWIND_DBG_BC LIWANWIND_DBG_MU \
      LIWANWIND_DBG_STKD LIWANWIND_DBG_SYS LIWANWIND_DBG_ROCKLE \
      LIWANWIND_DBG_ZONE_DUMP LIWANWIND_BENCH_IO LIWANWIND_SQL_TRACE \
      LIWANWIND_SQL_TRACE_MIN LIWANWIND_SQL_TRACE_SPLIT LIWANWIND_SQL_DUMP_MIN \
      LIWANWIND_SQL_DUMP_DIR LIWANWIND_NUMA_TRACE LIWANWIND_CNT_TRACE \
      LIWANWIND_ZONE_TRACE LIWANWIND_PALETTE_PROBE LIWANWIND_PALETTE_PROBE_EXIT \
      LIWANWIND_PALETTE_PROBE_FILE LIWANWIND_PACK_CHUNK LIWANWIND_AJ_WINDOW \
      LIWANWIND_AJ_CTAS_EMPTY LIWANWIND_GRID_CSVREAD LIWANWIND_IO_D2L \
      LIWANWIND_SOLVER_PREFETCH LIWANWIND_SOLVER_PAR LIWANWIND_AJ_PROCS \
      NUMBA_NUM_THREADS NUMBA_THREADING_LAYER OMP_WAIT_POLICY OMP_PROC_BIND \
      2>/dev/null || true

LOG="$OUT.log"
mkdir -p "$OUT"
: > "$LOG"
{
  echo "=== run_prod $(date '+%F %T') ==="
  echo "host      : $(uname -n)  kernel $(uname -r)"
  echo "python    : $PY ($("$PY" -V 2>&1))"
  echo "workdir   : $LW_WORK_DIR"
  echo "buildings : $BUILDINGS"
  echo "out       : $OUT"
  echo "params    : res=$RES dz=$DZ cap=$CAP dir=$DIRW speed=$SPEED refh=$REF_H profile=$PROFILE zout=$ZOUT maxIter=$MAXITER thr=$THRESH"
  echo "switches  : SOLVER_RB=$LIWANWIND_SOLVER_RB IO_PACK=$LIWANWIND_IO_PACK IW_KEEP_CSV=$LIWANWIND_IW_KEEP_CSV GEO_PROCS=$LIWANWIND_GEO_PROCS NO_VEG=$LIWANWIND_NO_VEG CITY_CACHE=$LIWANWIND_CITY_CACHE"
  echo "cache dir : $LIWANWIND_CITY_CACHE_DIR"
  echo "--- 关键文件 sha256（可追溯）---"
  for f in InitWindField.py CalculatesIndicators.py io_plane.py Superimposition.py WindSolver.py; do
    [ -f "$LW_ENGINE_DIR/src/URock/$f" ] && sha256sum "$LW_ENGINE_DIR/src/URock/$f"
  done
  JAR="$LW_ENGINE_DIR/src/mirror/functions/URock/h2gis-standalone/urock_pack.jar"
  [ -f "$JAR" ] && sha256sum "$JAR"
  echo "--- halo_run 输出 ---"
} >> "$LOG" 2>&1

T0=$(date +%s)
cd "$LW_TESTS_DIR" || die "进不去 $LW_TESTS_DIR"
PROFILE_FILE_ARG=()
if [ -n "$PROFILE_FILE" ]; then PROFILE_FILE_ARG=(--profile-file "$PROFILE_FILE"); fi
"$PY" -u -X utf8 halo_run.py \
  --buildings "$BUILDINGS" --out "$OUT" \
  --res "$RES" --dz "$DZ" --cap "$CAP" --dir "$DIRW" --speed "$SPEED" \
  --ref-height "$REF_H" \
  --profile-type "$PROFILE" \
  "${PROFILE_FILE_ARG[@]}" \
  --zout "$ZOUT" --max-iter "$MAXITER" --threshold "$THRESH" --keep \
  >> "$LOG" 2>&1
RC=$?
T1=$(date +%s)
ELAPSED=$((T1 - T0))
echo "EXIT=$RC ELAPSED=${ELAPSED}s END $(date '+%F %T')" >> "$LOG"

NAS_TOP=$(ls -1 "$OUT" 2>/dev/null | wc -l | tr -d ' ')
NAS_ALL=$(find "$OUT" -type f 2>/dev/null | wc -l | tr -d ' ')
cat > "$OUT/run_meta.json" <<EOF
{
  "tool": "run_prod.sh",
  "elapsed_s": $ELAPSED,
  "exit_code": $RC,
  "params": {"res": $RES, "dz": $DZ, "cap": $CAP, "dir": $DIRW,
             "speed": $SPEED, "ref_height": $REF_H, "profile": "$PROFILE",
             "zout": $ZOUT,
             "max_iter": $MAXITER, "threshold": $THRESH},
  "switches": {"SOLVER_RB": 1, "IO_PACK": 1, "IW_KEEP_CSV": 0,
               "GEO_PROCS": 16, "NO_VEG": $LIWANWIND_NO_VEG,
               "CITY_CACHE": 1},
  "buildings": "$BUILDINGS",
  "out": "$OUT",
  "log": "$LOG",
  "artifacts_top_level": $NAS_TOP,
  "artifacts_files_total": $NAS_ALL
}
EOF

if [ -n "$REF" ]; then
  echo "=== ACCEPT vs $REF ===" >> "$LOG"
  "$PY" -X utf8 accept15.py "$(basename "$OUT")" --ref "$REF" >> "$LOG" 2>&1
  ACC=$?
  echo "ACCEPT_EXIT=$ACC" >> "$LOG"
  if [ "$ACC" -eq 0 ]; then echo "[run_prod] 验收 vs $REF ⇒ PASS"; else echo "[run_prod] 验收 vs $REF ⇒ FAIL"; fi
fi

echo "[run_prod] EXIT=$RC ELAPSED=${ELAPSED}s ARTIFACTS=${NAS_ALL}文件/${NAS_TOP}项 OUT=$OUT"
echo "[run_prod] 日志：$LOG"
exit "$RC"
