#!/usr/bin/env python3
"""
Batch Labeler Runner

Discovers JSONL files under one or more input roots, calls the labeling pipeline
(module: data_prep.labeling.labeler_pipeline by default), and writes:
  - labeled data to: outcomes/data/o20_labeled/<pattern>/<filename>.jsonl
  - debug logs to:   debug/d20_labeling/<pattern>/<stem>__YYYYMMDD-HHMMSS.log

A "pattern" is inferred from the parent directory of the JSONL folder
(e.g., .../<pattern>/jsonl/*.jsonl)

Examples:
  # Default single pattern:
  PYTHONPATH=src python src/s20_label/runner/batch_labeler.py \
      --input-roots outcomes/data/o10_generated/morning_school_run/jsonl

  # Multiple roots:
  PYTHONPATH=src python src/s20_label/runner/batch_labeler.py \
      --input-roots outcomes/data/o10_generated/morning_school_run/jsonl \
                    outcomes/data/o10_generated/afternoon_school_pickup/jsonl

  # Override module/window and pass through extra args:
  PYTHONPATH=src python src/s20_label/runner/batch_labeler.py \
      --input-roots outcomes/data/o10_generated/morning_school_run/jsonl \
      --module data_prep.labeling.labeler_pipeline \
      --window-ms 3000 --include-flags --debug

Notes:
- We set PYTHONPATH to "src" in the subprocess env by default.
- We pass args through to the underlying pipeline: --input, --output, --window_ms,
  and optional flags like --include_flags, --debug, --gpu if provided here.
"""

from __future__ import annotations
import argparse
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Tuple

# --- Defaults for your repo layout ---
DEFAULT_OUT_ROOT = Path("outcomes/data/o20_labeled")
DEFAULT_DEBUG_ROOT = Path("debug/d20_labeling")
DEFAULT_MODULE = "data_prep.labeling.labeler_pipeline"  # can be overridden
DEFAULT_WINDOW_MS = "3000"


def discover_jsonl(input_roots: List[Path]) -> List[Path]:
    files: List[Path] = []
    for root in input_roots:
        if not root.exists():
            print(f"[WARN] missing input root: {root}", file=sys.stderr)
            continue
        # Only immediate *.jsonl under this folder
        files.extend(sorted(root.glob("*.jsonl")))
    return files


def pattern_from_jsonl_path(jsonl_path: Path) -> str:
    """
    Expect structure like: <...>/<pattern>/jsonl/<file>.jsonl
    So pattern is parent of the 'jsonl' dir.
    If that assumption fails, fallback to parent.name.
    """
    parent = jsonl_path.parent  # e.g., .../<pattern>/jsonl
    if parent.name == "jsonl" and parent.parent:
        return parent.parent.name
    return parent.name


def move_first_jsonl(tmp_dir: Path, out_file: Path) -> Tuple[bool, str]:
    """Move the first produced .jsonl. Tries to pick a sensible one by name."""
    produced = sorted(tmp_dir.glob("*.jsonl"))
    if not produced:
        return False, "[WARN] No .jsonl produced in temp dir; leaving tmp_dir for inspection."

    # Prefer a file that matches the destination stem or contains 'labeled'
    preferred = None
    for cand in produced:
        if cand.stem == out_file.stem or "labeled" in cand.name:
            preferred = cand
            break
    if preferred is None:
        preferred = produced[0]

    shutil.move(str(preferred), str(out_file))
    # Clean remaining temp artifacts if any
    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass
    return True, f"[OK] Moved {preferred.name} → {out_file.name}"


def run_pipeline(
    module: str,
    jsonl: Path,
    tmp_dir: Path,
    window_ms: str,
    include_flags: bool,
    debug_mode: bool,
    gpu: bool,
    extra_args: List[str],
    dbg_file: Path,
    python_exe: str,
) -> Tuple[int, float]:
    """
    Execute the underlying labeler pipeline as a module with subprocess.
    Returns (return_code, elapsed_seconds).
    """
    from subprocess import run, STDOUT

    args = [
        python_exe, "-m", module,
        "--input", str(jsonl),
        "--output", str(tmp_dir),             # pipeline writes to a directory
        "--window_ms", str(window_ms),
    ]
    if include_flags:
        args.append("--include_flags")
    if debug_mode:
        args.append("--debug")
    if gpu:
        args.append("--gpu")

    # forward any additional passthrough args (e.g., --something=value)
    args.extend(extra_args)

    env = dict(os.environ)
    # Ensure repo src is importable
    env.setdefault("PYTHONPATH", "src")

    start_time = datetime.now()
    with open(dbg_file, "w", encoding="utf-8") as fh:
        fh.write(f"[START] {start_time:%Y-%m-%d %H:%M:%S} input={jsonl}\n")
        fh.flush()
        result = run(args, env=env, stdout=fh, stderr=STDOUT)
        end_time = datetime.now()
        elapsed = (end_time - start_time).total_seconds()
        hrs, mins, secs = int(elapsed // 3600), int((elapsed % 3600) // 60), elapsed % 60
        pretty = f"{hrs}:{mins:02d}:{secs:06.3f}"
        fh.write(f"\n[END] {end_time:%Y-%m-%d %H:%M:%S} status={result.returncode} elapsed={pretty} ({elapsed:.3f}s)\n")
        fh.flush()
    return result.returncode, elapsed


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch label JSONL files via labeler_pipeline.")
    parser.add_argument(
        "--input-roots",
        nargs="+",
        required=True,
        help="One or more folders containing *.jsonl (e.g., outcomes/data/o10_generated/<pattern>/jsonl)",
    )
    parser.add_argument("--out-root", default=str(DEFAULT_OUT_ROOT), help="Output root for labeled files.")
    parser.add_argument("--debug-root", default=str(DEFAULT_DEBUG_ROOT), help="Debug logs root.")
    parser.add_argument("--module", default=DEFAULT_MODULE, help="Labeling pipeline module path.")
    parser.add_argument("--window-ms", default=DEFAULT_WINDOW_MS, help="Window (ms) to pass to pipeline.")
    parser.add_argument("--include-flags", action="store_true", help="Pass --include_flags to pipeline.")
    parser.add_argument("--debug", action="store_true", help="Pass --debug to pipeline.")
    parser.add_argument("--gpu", action="store_true", help="Pass --gpu to pipeline (if supported).")
    parser.add_argument("--python-exe", default=sys.executable, help="Python executable to invoke the module.")
    parser.add_argument(
        "--extra-args",
        nargs=argparse.REMAINDER,
        help="Any extra args appended verbatim after '--' (e.g., -- --foo bar).",
    )
    args = parser.parse_args()

    input_roots = [Path(p) for p in args.input_roots]
    out_root = Path(args.out_root)
    dbg_root = Path(args.debug_root)
    extra_args = args.extra_args or []

    out_root.mkdir(parents=True, exist_ok=True)
    dbg_root.mkdir(parents=True, exist_ok=True)

    files = discover_jsonl(input_roots)
    if not files:
        print("[INFO] No JSONL files discovered. Nothing to do.")
        return 0

    print(f"[INFO] Discovered {len(files)} JSONL files.")

    ok = 0
    failed = 0
    skipped = 0
    total_elapsed = 0.0

    for jsonl in files:
        pattern = pattern_from_jsonl_path(jsonl)
        pattern_out_dir = out_root / pattern
        pattern_dbg_dir = dbg_root / pattern
        pattern_out_dir.mkdir(parents=True, exist_ok=True)
        pattern_dbg_dir.mkdir(parents=True, exist_ok=True)

        stem = jsonl.stem
        out_file = pattern_out_dir / f"{stem}.jsonl"
        tmp_dir = pattern_out_dir / f"__tmp_{stem}__"
        dbg_file = pattern_dbg_dir / f"{stem}__{datetime.now():%Y%m%d-%H%M%S}.log"

        # Skip if already labeled
        if out_file.exists():
            print(f"[skip] {jsonl} → {out_file} (already exists)")
            skipped += 1
            continue

        tmp_dir.mkdir(parents=True, exist_ok=True)
        print(f"[run] {jsonl} → {out_file}")
        print(f"      debug → {dbg_file}")

        rc, elapsed = run_pipeline(
            module=args.module,
            jsonl=jsonl,
            tmp_dir=tmp_dir,
            window_ms=args.window_ms,
            include_flags=bool(args.include_flags),
            debug_mode=bool(args.debug),
            gpu=bool(args.gpu),
            extra_args=extra_args,
            dbg_file=dbg_file,
            python_exe=args.python_exe,
        )
        total_elapsed += elapsed

        if rc == 0:
            moved, note = move_first_jsonl(tmp_dir, out_file)
            if moved:
                print(f"      {note}")
                ok += 1
            else:
                print(f"      {note}")
                failed += 1
        else:
            print(f"[ERROR] pipeline failed (rc={rc}) for {jsonl}; tmp retained at {tmp_dir}")
            failed += 1

    # Summary
    print("\n=== SUMMARY ===")
    print(f"processed: {len(files)}  ok: {ok}  failed: {failed}  skipped: {skipped}")
    hrs, mins, secs = int(total_elapsed // 3600), int((total_elapsed % 3600) // 60), total_elapsed % 60
    pretty = f"{hrs}:{mins:02d}:{secs:06.3f}"
    print(f"total elapsed: {pretty} ({total_elapsed:.3f}s)")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
