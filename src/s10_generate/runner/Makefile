# Makefile — orchestration for synthetic data generation

PYTHONPATH ?= src
OUT_DIR    ?= outcomes/data/o10_generated
RUNS       ?= 25
FORMAT     ?= jsonl    # jsonl | pb | both
DEVICE     ?= cpu      # cpu | gpu
DEBUG      ?= 0        # 0 (off) | 1 (on)
SCENARIO_DIR = src/s10_generate/templates

PATTERNS = morning_school_run afternoon_school_pickup evening_work_commute

.PHONY: all generate_all clean

all: generate_all

generate_all:
	@echo "────────────────────────────────────────────"
	@echo " Running batch generation for all patterns "
	@echo "────────────────────────────────────────────"
	@echo "  PYTHONPATH=$(PYTHONPATH)"
	@echo "  OUT_DIR=$(OUT_DIR)"
	@echo "  RUNS=$(RUNS)"
	@echo "  FORMAT=$(FORMAT)"
	@echo "  DEVICE=$(DEVICE)"
	@echo "  DEBUG=$(DEBUG)"
	@echo

	@mkdir -p $(OUT_DIR)

	@for pattern in $(PATTERNS); do \
	  tpl="$(SCENARIO_DIR)/$$pattern.yaml"; \
	  echo "==> Generating: $$pattern"; \
	  PYTHONPATH=$(PYTHONPATH) \
	    python src/s10_generate/generator.py \
	      --scenario_path $$tpl \
	      --out_dir $(OUT_DIR) \
	      --runs $(RUNS) \
	      --name_prefix $$pattern \
	      --format $(FORMAT) \
	      --device $(DEVICE) \
	      $$( [ "$(DEBUG)" = "1" ] && echo --debug ); \
	  echo "   ✓ Done: $$pattern"; \
	  echo; \
	done

	@echo "All patterns completed. Output under: $(OUT_DIR)/"

clean:
	rm -rf outcomes/data/o10_generated/jsonl/*
	rm -rf outcomes/data/o10_generated/pb/*
	rm -rf debug/d10_generation/*
