"""
Labeler pipeline — Low/Mid/High rule stack with sliding-window scoring (spec-aligned).
"""
from __future__ import annotations

import argparse
import json
from collections import deque, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Iterable, Tuple, Any, Optional
from itertools import chain

from s00_utils.path_utils import DEBUG_DIR, SRC_DIR
from s20_label.context import DEFAULT_CONTEXT
from s20_label.low_level import apply_low_level_rules
from s20_label.mid_level import apply_mid_level_rules
from s20_label.high_level import apply_high_level_rules

# --------------------------- Helpers ---------------------------

def _iter_jsonl(path: Path) -> Iterable[dict]:
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue

def _iter_pb(path: Path) -> Iterable[dict]:
    raise SystemExit("PB reader not wired; convert to JSONL or supply a reader.")

def _avg_scores(dicts: List[Dict[str, Dict[str, float]]]) -> Dict[str, float]:
    acc: Dict[str, List[float]] = defaultdict(list)
    for d in dicts:
        if not isinstance(d, dict): continue
        for k, v in d.items():
            if isinstance(v, dict):
                acc[k].append(float(v.get("score", 0.0)))
            elif isinstance(v, (int, float)):
                acc[k].append(float(v))
    return {k: (sum(vals) / max(1, len(vals))) for k, vals in acc.items()}

def _aggregate_flags(flag_dicts: List[Dict[str, bool]]) -> Dict[str, bool]:
    out: Dict[str, bool] = defaultdict(bool)
    for d in flag_dicts:
        for k, v in d.items():
            out[k] = bool(out[k] or bool(v))
    return dict(out)

def _subset_since(buf: deque, cutoff_ts: int):
    return [item for item in buf if item[0] >= cutoff_ts]

def _avg_scores_from_subset(items) -> Dict[str, float]:
    return _avg_scores([sc for (_, _, _, sc, _) in items])

def _aggregate_flags_from_subset(items) -> Dict[str, bool]:
    return _aggregate_flags([{**lf, **mf} for (_, lf, mf, _, _) in items])

@dataclass
class WindowOutput:
    ts: int
    avg_scores: Dict[str, float]
    eligible: Dict[str, bool]
    winner: str
    winner_score: float
    thresholds: Dict[str, float]

# ----------------------- Eligibility gates -----------------------
GATES_SOFT = {
  "pattern__morning_school_run": {
    "all":  ["mid__morning_school_commute_window", "mid__kids_count_2", "mid__primary_driver_present"],
    "none": ["mid__front_passenger_occupied"],
  },
  "pattern__after_school_pickup_to_sports_class": {
    "all":  ["mid__after_school_pickup_window", "mid__kids_count_2", "mid__primary_driver_present"],
    "none": ["mid__front_passenger_occupied"],
  },
  "pattern__evening_work_commute_solo": {
    "all":  ["mid__work_commute_window", "mid__secondary_driver_present"],
    "none": ["mid__front_passenger_occupied", "mid__kids_count_nonzero"],
  },
}

GATES_STRICT = {
  "pattern__morning_school_run": {
    "all":  ["mid__morning_school_commute_window","mid__kids_count_2","mid__primary_driver_present","mid__route_progress_started"],
    "none": ["mid__front_passenger_occupied"],
  },
  "pattern__after_school_pickup_to_sports_class": {
    "all":  ["mid__after_school_pickup_window","mid__kids_count_2","mid__primary_driver_present","mid__route_progress_started"],
    "none": ["mid__front_passenger_occupied"],
  },
  "pattern__evening_work_commute_solo": {
    "all":  ["mid__work_commute_window","mid__secondary_driver_present","mid__route_progress_started"],
    "none": ["mid__front_passenger_occupied","mid__kids_count_nonzero"],
  },
}

PATTERNS = [
    "pattern__morning_school_run",
    "pattern__after_school_pickup_to_sports_class",
    "pattern__evening_work_commute_solo",
]

PATTERN_WINDOWS_MS = {
    "pattern__morning_school_run": 30000,                  # 30s
    "pattern__after_school_pickup_to_sports_class": 60000, # 60s
    "pattern__evening_work_commute_solo": 30000,           # 30s
}

def _load_thresholds(debug: bool = False) -> Dict[str, float]:
    candidate = SRC_DIR / "s20_label" / "yaml" / "confidence_thresholds.yaml"
    if candidate.exists():
        try:
            import yaml
            with candidate.open("r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
                out = {str(k): float(v) for k, v in data.items() if isinstance(v, (int, float, str))}
                if debug: print(f"[pipeline] thresholds loaded: {candidate}")
                return out
        except Exception as e:
            if debug: print(f"[pipeline] failed thresholds read: {e}")
    defaults = {
        "pattern__morning_school_run": 0.62,
        "pattern__after_school_pickup_to_sports_class": 0.62,
        "pattern__evening_work_commute_solo": 0.60,
    }
    if debug: print(f"[pipeline] thresholds: defaults {defaults}")
    return defaults

def _eligibility_reasons(flags: Dict[str, bool], all_list, none_list):
    missing = [f for f in (all_list or []) if not flags.get(f, False)]
    forbidden = [f for f in (none_list or []) if flags.get(f, False)]
    return {"missing_all": missing, "violated_none": forbidden}

def _compute_eligibility(per_pattern_flags, per_pattern_avg_scores, gates, debug=False):
    eligible: Dict[str, bool] = {}
    masked: Dict[str, float] = {}
    for pname, rule in gates.items():
        flags = per_pattern_flags.get(pname, {})
        must_all = all(flags.get(f, False) for f in rule.get("all", []))
        must_none = all(not flags.get(f, False) for f in rule.get("none", []))
        ok = bool(must_all and must_none)
        eligible[pname] = ok
        raw = per_pattern_avg_scores.get(pname, 0.0)
        masked[pname] = raw if ok else 0.0
        if debug:
            reasons = _eligibility_reasons(flags, rule.get("all", []), rule.get("none", []))
            print(f"  - {pname}: eligible={ok} raw={raw:.3f} masked={masked[pname]:.3f} "
                  f"missing_all={reasons['missing_all']} violated_none={reasons['violated_none']}")
    return eligible, masked

def pick_winner(window_scores: Dict[str, float], eligible: Dict[str, bool], thresholds: Dict[str, float]) -> Tuple[str, float]:
    # stable, threshold-aware selection
    candidates = []
    for name, s in window_scores.items():
        if not eligible.get(name, False): continue
        thr = float(thresholds.get(name, 0.7))
        if s >= thr:
            candidates.append((name, s))
    if not candidates:
        return "unknown", 0.0
    candidates.sort(key=lambda t: (-t[1], t[0]))
    return candidates[0][0], candidates[0][1]

def score_record(record: dict, ctx: Dict[str, Any], debug: bool = False) -> Tuple[dict, dict, dict]:
    low_flags = apply_low_level_rules(record, context=ctx, debug=debug)
    mid_flags = apply_mid_level_rules(record, low_flags, context=ctx, debug=debug)
    high_scores = apply_high_level_rules(record, low_flags, mid_flags, context=ctx, debug=debug)
    return low_flags, mid_flags, high_scores

def label_trip(
    records: Iterable[dict],
    window_ms: int,
    debug: bool = False,
    include_flags: bool = False,
    debug_save_path: Optional[Path] = None,
    *,
    stream_f=None,
    stream_every: int = 1,
    accumulate: bool = False,
    # >>> New fast-route tunables passed into ctx <<<
    route_match_min_points: int = 5,
    route_match_min_score: float = 0.45,
    route_match_every_n: int = 4,
    track_points_maxlen: int = 120,
    gps_min_step_m: float = 12.0,
) -> Tuple[List[dict], Dict[str, Any]]:
    """
    Label a single trip/file, streaming outputs as they’re computed.
    Context is PERSISTED across the file so mid-level can pin routes and apply hysteresis.
    """
    ctx = DEFAULT_CONTEXT.copy()
    # Inject fast streaming tunables for mid_level.py
    ctx.update({
        "route_match_min_points": int(route_match_min_points),
        "route_match_min_score":  float(route_match_min_score),
        "route_match_every_n":    int(route_match_every_n),
        "track_points_maxlen":    int(track_points_maxlen),
        "gps_min_step_m":         float(gps_min_step_m),
    })
    thresholds = _load_thresholds(debug=debug)

    buf: deque = deque()
    dbg_f = None
    if debug_save_path is not None and debug:
        debug_save_path.parent.mkdir(parents=True, exist_ok=True)
        dbg_f = debug_save_path.open("w", encoding="utf-8")

    max_win = max(window_ms, max(PATTERN_WINDOWS_MS.values()))
    per_record_out: List[dict] = [] if accumulate else []

    n_records = 0
    sum_scores = defaultdict(float)
    win_counts = defaultdict(int)

    for rec in records:
        n_records += 1
        ts = int(rec.get("timestamp", 0))

        low_flags, mid_flags, high_scores = score_record(rec, ctx, debug=debug)

        # normalize scores
        score_dict: Dict[str, Dict[str, float]] = {}
        for pname in PATTERNS:
            info = high_scores.get(pname, {})
            if isinstance(info, dict):
                score_dict[pname] = {"score": float(info.get("score", 0.0))}
            elif isinstance(info, (int, float)):
                score_dict[pname] = {"score": float(info)}
            else:
                score_dict[pname] = {"score": 0.0}

        # push into buffer
        buf.append((ts, low_flags, mid_flags, score_dict, rec))

        # trim buffer to the largest window
        min_ts = ts - max_win
        while buf and buf[0][0] < min_ts:
            _ = buf.popleft()

        per_pattern_avg_scores: Dict[str, float] = {}
        per_pattern_flags: Dict[str, Dict[str, bool]] = {}
        for pname in PATTERNS:
            win = PATTERN_WINDOWS_MS.get(pname, window_ms)
            subset = _subset_since(buf, ts - win)
            per_pattern_avg_scores[pname] = _avg_scores_from_subset(subset).get(pname, 0.0)
            per_pattern_flags[pname] = _aggregate_flags_from_subset(subset)

        # eligibility & masking
        eligible_soft, masked_soft = _compute_eligibility(per_pattern_flags, per_pattern_avg_scores, GATES_SOFT, debug=False)
        _, masked_strict = _compute_eligibility(per_pattern_flags, per_pattern_avg_scores, GATES_STRICT, debug=False)

        # select winner from SOFT
        winner_name, winner_score = pick_winner(masked_soft, eligible_soft, thresholds)

        window_scores_raw = {k: round(float(per_pattern_avg_scores.get(k, 0.0)), 3) for k in PATTERNS}
        labels_payload = {
            "window_scores":        {k: round(float(masked_soft.get(k, 0.0)), 3) for k in PATTERNS},
            "window_scores_raw":    window_scores_raw,
            "window_scores_strict": {k: round(float(masked_strict.get(k, 0.0)), 3) for k in PATTERNS},
            "thresholds": thresholds,
            "eligible_soft":  eligible_soft,
            "eligible_strict": {k: (masked_strict.get(k, 0.0) > 0.0) for k in PATTERNS},
            "window_winner": {"pattern": winner_name, "score": round(float(winner_score), 3)},
        }
        if include_flags:
            labels_payload["window_flags"] = {k: bool(v) for k, v in sorted(per_pattern_flags.get(winner_name, {}).items())}
            labels_payload["window_flags_all_patterns"] = {
                pat: {k: bool(v) for k, v in sorted(per_pattern_flags.get(pat, {}).items())}
                for pat in PATTERNS
            }

        out_rec = dict(rec)
        out_rec["__labels"] = labels_payload

        if stream_f is not None and (n_records % max(1, int(stream_every)) == 0):
            stream_f.write(json.dumps(out_rec, ensure_ascii=False) + "\n")

        if accumulate:
            pass  # keep RAM low by default

        if dbg_f is not None:
            dbg_obj = {
                "ts": ts,
                "low_flags": low_flags,
                "mid_flags": mid_flags,
                "high_scores": high_scores,
                "window_scores_raw": window_scores_raw,
                "window_scores_soft": labels_payload["window_scores"],
                "window_scores_strict": labels_payload["window_scores_strict"],
                "eligible_soft": eligible_soft,
                "winner": labels_payload["window_winner"],
            }
            dbg_f.write(json.dumps(dbg_obj, ensure_ascii=False) + "\n")

        # incremental stats
        for k, v in window_scores_raw.items():
            sum_scores[k] += float(v)
        win_counts[winner_name] += 1

        # NOTE: we DO NOT reset ctx here — mid_level keeps history across tiny windows.
        # If you want auto-reset, detect trip end with mid flags and reset outside this loop.

    if dbg_f is not None:
        dbg_f.close()

    if n_records <= 0:
        trip_avg_scores = {k: 0.0 for k in PATTERNS}
    else:
        trip_avg_scores = {k: round(sum_scores.get(k, 0.0) / float(n_records), 3) for k in PATTERNS}

    total_windows = max(1, n_records)
    win_share = {k: round(v / total_windows, 3) for k, v in win_counts.items()}

    trip_summary = {
        "avg_scores": trip_avg_scores,
        "win_share": win_share,
        "n_records": n_records,
        "window_ms": window_ms,
        "route_tuning": {
            "route_match_min_points": route_match_min_points,
            "route_match_min_score":  route_match_min_score,
            "route_match_every_n":    route_match_every_n,
            "track_points_maxlen":    track_points_maxlen,
            "gps_min_step_m":         gps_min_step_m,
        },
    }
    return [], trip_summary

# --------------------------- I/O & CLI ---------------------------

def _iter_input(path: Path) -> Iterable[dict]:
    if path.suffix.lower() == ".jsonl":
        yield from _iter_jsonl(path)
    elif path.suffix.lower() == ".pb":
        yield from _iter_pb(path)
    else:
        raise SystemExit(f"[ERROR] Unsupported file type: {path.name}")

def process_path(
    input_path: Path,
    output_dir: Path,
    window_ms: int,
    debug: bool,
    include_flags: bool,
    debug_save: Optional[Path],
    *,
    route_match_min_points: int,
    route_match_min_score: float,
    route_match_every_n: int,
    track_points_maxlen: int,
    gps_min_step_m: float,
):
    output_dir.mkdir(parents=True, exist_ok=True)

    # discover files
    input_files: List[Path] = []
    if input_path.is_dir():
        for p in sorted(input_path.iterdir()):
            if p.suffix.lower() in (".jsonl", ".pb"):
                input_files.append(p)
    else:
        input_files = [input_path]

    for p in input_files:
        records_iter = _iter_input(p)
        first = next(records_iter, None)
        if first is None:
            if debug:
                print(f"[warn] No records in {p.name}, skipping.")
            continue
        records = chain([first], records_iter)

        per_file_debug_path: Optional[Path] = None
        if debug and debug_save is not None:
            if debug_save.is_dir() or str(debug_save).endswith("/"):
                per_file_debug_path = (debug_save / f"{p.stem}.debug.jsonl")
            else:
                per_file_debug_path = debug_save

        out_jsonl = output_dir / f"{p.stem}.labeled.jsonl"
        with out_jsonl.open("w", encoding="utf-8") as out_f:
            _, trip_summary = label_trip(
                records,
                window_ms=window_ms,
                debug=debug,
                include_flags=include_flags,
                debug_save_path=per_file_debug_path,
                stream_f=out_f,
                stream_every=1,
                accumulate=False,
                route_match_min_points=route_match_min_points,
                route_match_min_score=route_match_min_score,
                route_match_every_n=route_match_every_n,
                track_points_maxlen=track_points_maxlen,
                gps_min_step_m=gps_min_step_m,
            )

        out_summary = output_dir / f"{p.stem}.label_summary.json"
        with out_summary.open("w", encoding="utf-8") as f:
            json.dump(trip_summary, f, indent=2, ensure_ascii=False)

        if debug:
            print(f"[ok] Wrote: {out_jsonl}")
            print(f"[ok] Wrote: {out_summary}")

def main():
    ap = argparse.ArgumentParser(description="Sliding-window labeling pipeline (low/mid/high).")
    ap.add_argument("--input", required=True, type=Path, help="JSONL/PB file or directory.")
    ap.add_argument("--output", required=True, type=Path, help="Output directory for labeled files.")
    ap.add_argument("--window_ms", type=int, default=30000, help="Default sliding window size in ms.")
    ap.add_argument("--debug", action="store_true", help="Verbose logs.")
    ap.add_argument("--include_flags", action="store_true", help="Include OR'ed window flags in output.")
    ap.add_argument("--debug_save", type=Path, default=None, help="If set with --debug, write JSONL debug traces here.")

    # >>> New CLI knobs to make mid-level fast with tiny windows <<<
    ap.add_argument("--route_match_min_points", type=int, default=5, help="Min GPS points before attempting a route pin.")
    ap.add_argument("--route_match_min_score", type=float, default=0.45, help="Min score to accept a route pin.")
    ap.add_argument("--route_match_every_n", type=int, default=4, help="Only re-attempt route matching every N points.")
    ap.add_argument("--track_points_maxlen", type=int, default=120, help="Max GPS points kept in mid-level context.")
    ap.add_argument("--gps_min_step_m", type=float, default=12.0, help="Downsample GPS: ignore moves less than this.")

    args = ap.parse_args()

    input_path: Path = args.input
    output_dir: Path = args.output
    window_ms: int = int(args.window_ms)
    debug: bool = bool(args.debug)
    include_flags: bool = bool(args.include_flags)
    debug_save: Optional[Path] = args.debug_save

    if debug and debug_save is None:
        debug_save = (DEBUG_DIR / "d20_labeling")
    if not debug:
        debug_save = None
    if debug:
        print(f"[cli] input={input_path}")
        print(f"[cli] output={output_dir}")
        print(f"[cli] window_ms={window_ms}")
        print(f"[cli] include_flags={include_flags}")
        print(f"[cli] debug_save={debug_save}")
        print(f"[cli] route tuning: points={args.route_match_min_points} score={args.route_match_min_score} "
              f"every_n={args.route_match_every_n} maxlen={args.track_points_maxlen} step_m={args.gps_min_step_m}")

    # Only mkdir if actually used
    if debug_save is not None:
        (debug_save.parent if debug_save.suffix else debug_save).mkdir(parents=True, exist_ok=True)

    process_path(
        input_path=input_path,
        output_dir=output_dir,
        window_ms=window_ms,
        debug=debug,
        include_flags=include_flags,
        debug_save=debug_save,
        route_match_min_points=args.route_match_min_points,
        route_match_min_score=args.route_match_min_score,
        route_match_every_n=args.route_match_every_n,
        track_points_maxlen=args.track_points_maxlen,
        gps_min_step_m=args.gps_min_step_m,
    )

if __name__ == "__main__":
    main()
