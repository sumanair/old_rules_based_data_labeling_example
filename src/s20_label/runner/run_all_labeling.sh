#!/usr/bin/env bash
# Simple parallel wrapper for batch_labeler.py
# Usage:
#   ./run_all_labeling.sh -j 6 morning_school_run afternoon_school_pickup evening_work_commute
#   ./run_all_labeling.sh                 # uses defaults

set -euo pipefail

# Defaults
JOBS=${JOBS:-4}
SRC_DIR=${SRC_DIR:-src}
PYTHON=${PYTHON:-python}
RUNNER=${RUNNER:-$SRC_DIR/s20_label/runner/batch_labeler.py}
IN_ROOT=${IN_ROOT:-outcomes/data/o10_generated}
OUT_ROOT=${OUT_ROOT:-outcomes/data/o20_labeled}
DBG_ROOT=${DBG_ROOT:-debug/d20_labeling}
MODULE=${MODULE:-data_prep.labeling.labeler_pipeline}
WINDOW_MS=${WINDOW_MS:-3000}

usage() {
  echo "Usage: $0 [-j JOBS] [pattern ...]"
  exit 1
}

# Parse args
while getopts ":j:" opt; do
  case $opt in
    j) JOBS="$OPTARG" ;;
    *) usage ;;
  done
done
shift $((OPTIND -1))

# Patterns to run
if [ "$#" -gt 0 ]; then
  PATTERNS=("$@")
else
  PATTERNS=(morning_school_run afternoon_school_pickup evening_work_commute)
fi

echo ">> Patterns: ${PATTERNS[*]}"
echo ">> Jobs: $JOBS"

export PYTHONPATH="$SRC_DIR"

run_one() {
  local pat="$1"
  echo ">> Labeling: $pat"
  "$PYTHON" "$RUNNER" \
    --input-roots "$IN_ROOT/$pat/jsonl" \
    --out-root "$OUT_ROOT" \
    --debug-root "$DBG_ROOT" \
    --module "$MODULE" \
    --window-ms "$WINDOW_MS" \
    --include-flags --debug
}

export -f run_one

if command -v parallel >/dev/null 2>&1; then
  printf '%s\n' "${PATTERNS[@]}" | parallel -j "$JOBS" --halt now,fail=1 run_one {}
else
  # Fallback with xargs -P
  printf '%s\n' "${PATTERNS[@]}" | xargs -I{} -P "$JOBS" bash -lc 'run_one "$@"' _ {}
fi
