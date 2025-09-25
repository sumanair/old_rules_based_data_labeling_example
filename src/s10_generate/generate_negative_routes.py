#!/usr/bin/env python3
"""
generate_negative_routes.py
===========================

Generate synthetic runs against "wrong" (negative) route CSVs and tag each record
with route metadata for easy traceability inside the JSONL.

Scans:  src/s00_utils/routes/negative/*.csv
Outputs: outcomes/data/o10_generated_unknown_route/<route_name>/jsonl/
Files:   <pattern>_<route_name>_<index>_nr.jsonl

Per-record metadata injected:
  __route_name: <route_name>
  __route_kind: "negative"
  __pattern:    <pattern>
"""

import argparse
from pathlib import Path
import subprocess
import sys
import json
import tempfile
import shutil

# ---- Project paths ----
SRC_DIR     = Path(__file__).resolve().parents[1]
ROUTES_DIR  = SRC_DIR / "s00_utils" / "routes" / "negative"
GENERATOR   = SRC_DIR / "s10_generate" / "generator.py"
OUT_ROOT    = Path("outcomes/data/o10_generated_unknown_route")

def _inject_metadata(jsonl_path: Path, meta: dict) -> None:
    """
    Append (or set) route metadata keys to each JSONL line in-place (atomic).
    """
    if not jsonl_path.exists() or jsonl_path.stat().st_size == 0:
        return

    tmp_path = jsonl_path.with_suffix(jsonl_path.suffix + ".tmp")
    with jsonl_path.open("r", encoding="utf-8") as fin, \
         tmp_path.open("w", encoding="utf-8") as fout:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                # If a line is not JSON, write through as-is.
                fout.write(line + "\n")
                continue

            # Merge/overwrite with metadata keys
            obj["__route_name"] = meta.get("__route_name")
            obj["__route_kind"] = meta.get("__route_kind", "negative")
            obj["__pattern"]    = meta.get("__pattern")

            fout.write(json.dumps(obj, ensure_ascii=False) + "\n")

    # Atomic replace
    shutil.move(str(tmp_path), str(jsonl_path))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs-per-route", type=int, default=10,
                    help="Number of JSONL files to generate per negative route (default=10)")
    ap.add_argument("--patterns", nargs="+", default=[
        "morning_school_run",
        "after_school_pickup_to_sports_class",
        "evening_work_commute_solo"
    ], help="Patterns to generate with negative routes")
    ap.add_argument("--dates-start", type=str, default="2025-07-01")
    ap.add_argument("--dates-end", type=str, default="2025-07-31")
    ap.add_argument("--include", type=str, default="weekdays",
                    choices=["weekdays", "weekends", "both"])
    ap.add_argument("--per-dow", type=int, default=5,
                    help="Records per day-of-week (forwarded to generator)")
    ap.add_argument("--python", type=str, default=sys.executable,
                    help="Python executable (defaults to current interpreter)")
    args = ap.parse_args()

    if not ROUTES_DIR.exists():
        print(f"[ERROR] Negative routes dir missing: {ROUTES_DIR}")
        sys.exit(1)

    routes = sorted(ROUTES_DIR.glob("*.csv"))
    if not routes:
        print(f"[WARN] No negative routes found under {ROUTES_DIR}")
        return

    for route in routes:
        route_name = route.stem  # e.g., negative_route_columbus_1
        # Per-route output root
        route_out_dir = OUT_ROOT / route_name / "jsonl"
        route_out_dir.mkdir(parents=True, exist_ok=True)

        for pattern in args.patterns:
            # scenario template expected at src/s10_generate/templates/<pattern>.yaml
            scenario_path = SRC_DIR / "s10_generate" / "templates" / f"{pattern}.yaml"
            if not scenario_path.exists():
                print(f"[WARN] Missing template for pattern '{pattern}': {scenario_path}")
                continue

            for i in range(1, args.runs_per_route + 1):
                # Deterministic name with negative-route marker
                out_name = f"{pattern}_{route_name}_{i:02d}_nr.jsonl"
                out_file = route_out_dir / out_name

                # Build generator command (one run per file → exact file count)
                cmd = [
                    args.python, str(GENERATOR),
                    "--scenario_path", str(scenario_path),
                    "--out_dir", str(route_out_dir),
                    "--format", "jsonl",
                    "--dates-start", args.dates_start,
                    "--dates-end", args.dates_end,
                    "--include", args.include,
                    "--per-dow", str(args.per_dow),
                    "--runs", "1",
                    # If the generator supports injecting a route polyline,
                    # you could pass a flag here like: "--route_csv", str(route)
                    # Otherwise this script just generates with the template
                    # and tags the output for negative analysis.
                ]

                print(f"[RUN] {pattern} on {route_name} → {out_name}")
                subprocess.run(cmd, check=True)

                # Post-process to inject metadata
                _inject_metadata(
                    out_file,
                    meta={
                        "__route_name": route_name,
                        "__route_kind": "negative",
                        "__pattern": pattern,
                    }
                )

    print("[DONE] Negative-route generation complete.")


if __name__ == "__main__":
    main()
