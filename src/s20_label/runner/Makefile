# ===== Labeling batch runner (GNU Make) =====
# Usage:
#   make label-all            # run for all PATTERNS (in parallel)
#   make label/morning_school_run
#   make label PATTERN=evening_work_commute
#   make label-all JOBS=8     # override parallelism
#
# Requires: GNU make; for best parallelism install 'parallel' (else xargs -P is used)

PY        ?= python
SRC_DIR   ?= src
RUNNER    ?= $(SRC_DIR)/s20_label/runner/batch_labeler.py
OUT_ROOT  ?= outcomes/data/o20_labeled
DBG_ROOT  ?= debug/d20_labeling
MODULE    ?= data_prep.labeling.labeler_pipeline
WINDOW_MS ?= 3000
IN_ROOT   ?= outcomes/data/o10_generated

# Default patterns — edit to suit the repo as definitions evolve
PATTERNS ?= morning_school_run afternoon_school_pickup evening_work_commute

# Default parallel jobs
JOBS ?= 4

# Internal: build input roots list for a pattern
define INPUT_ROOT_FOR
$(IN_ROOT)/$1/jsonl
endef

# Single pattern target
.PHONY: label/%
label/%:
	@echo ">> Labeling pattern: $*"
	PYTHONPATH=$(SRC_DIR) $(PY) $(RUNNER) \
	  --input-roots $(call INPUT_ROOT_FOR,$*) \
	  --out-root $(OUT_ROOT) \
	  --debug-root $(DBG_ROOT) \
	  --module $(MODULE) \
	  --window-ms $(WINDOW_MS) \
	  --include-flags --debug

# Convenience target: label a single pattern via PATTERN var
.PHONY: label
label:
	@if [ -z "$(PATTERN)" ]; then \
	  echo "Usage: make label PATTERN=<name>"; exit 2; \
	fi
	$(MAKE) label/$(PATTERN)

# All patterns (parallel)
.PHONY: label-all
label-all:
	@echo ">> Patterns: $(PATTERNS)"
	@if command -v parallel >/dev/null 2>&1; then \
	  echo ">> Using GNU parallel with $(JOBS) jobs"; \
	  printf '%s\n' $(PATTERNS) | parallel -j $(JOBS) --halt now,fail=1 \
	    'PYTHONPATH=$(SRC_DIR) $(PY) $(RUNNER) --input-roots $(IN_ROOT)/{}/jsonl --out-root $(OUT_ROOT) --debug-root $(DBG_ROOT) --module $(MODULE) --window-ms $(WINDOW_MS) --include-flags --debug'; \
	else \
	  echo ">> Using xargs -P $(JOBS) (install 'parallel' for better control)"; \
	  printf '%s\n' $(PATTERNS) | xargs -I{} -P $(JOBS) sh -c 'PYTHONPATH=$(SRC_DIR) $(PY) $(RUNNER) --input-roots $(IN_ROOT)/{}/jsonl --out-root $(OUT_ROOT) --debug-root $(DBG_ROOT) --module $(MODULE) --window-ms $(WINDOW_MS) --include-flags --debug'; \
	fi
