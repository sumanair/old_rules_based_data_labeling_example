#!/usr/bin/env bash
set -euo pipefail

# -------------------------------------------------------------------
# Batch generator for all 3 patterns (morning, afternoon, evening).
#
# Usage:
#   ./scripts/run_all_generation.sh
#
# Override knobs on the fly:
#   RUNS=50 FORMAT=both OUT_DIR=outcomes/data/o10_generated DEVICE=gpu DEBUG=1 ./scripts/run_all_generation.sh
#
# Output:
#   outcomes/data/o10_generated/<pattern>/{jsonl|pb}/<prefix>_<suffix>.<ext>
#   + metadata sidecars
# -------------------------------------------------------------------

# Config (can be overridden via env vars)
PYTHONPATH=${PYTHONPATH:-src}
OUT_DIR=${OUT_DIR:-outcomes/data/o10_generated}
RUNS=${RUNS:-25}
FORMAT=${FORMAT:-jsonl}        # jsonl | pb | both
DEVICE=${DEVICE:-cpu}          # cpu | gpu
DEBUG=${DEBUG:-0}              # 0 (off) | 1 (on)

# Paths
SCENARIO_DIR="src/s10_generate/templates"

declare -A PATTERNS=(
  ["morning_school_run"]="morning_school_run.yaml"
  ["afternoon_school_pickup"]="afternoon_school_pickup.yaml"
  ["evening_work_commute"]="evening_work_commute.yaml"
)

mkdir -p "$OUT_DIR"

echo "────────────────────────────────────────────"
echo " Running batch generation for all patterns "
echo "────────────────────────────────────────────"
echo "  PYTHONPATH=$PYTHONPATH"
echo "  OUT_DIR=$OUT_DIR"
echo "  RUNS=$RUNS"
echo "  FORMAT=$FORMAT"
echo "  DEVICE=$DEVICE"
echo "  DEBUG=$DEBUG"
echo

for pattern in "${!PATTERNS[@]}"; do
  tpl="${SCENARIO_DIR}/${PATTERNS[$pattern]}"
  prefix="$pattern"

  echo "==> Generating: $pattern"
  PYTHONPATH="$PYTHONPATH" \
  python src/s10_generate/generator.py \
    --scenario_path "$tpl" \
    --out_dir "$OUT_DIR" \
    --runs "$RUNS" \
    --name_prefix "$prefix" \
    --format "$FORMAT" \
    --device "$DEVICE" \
    $( [ "$DEBUG" -eq 1 ] && echo --debug )

  echo "   ✓ Done: $pattern"
  echo
done

echo "All patterns completed. Output under: $OUT_DIR/"
