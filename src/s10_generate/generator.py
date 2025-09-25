# src/s10_generate/generator.py
"""
Synthetic trip generator.

Reads a pattern template YAML and shared config, picks a route variant,
resamples + jitters GPS, synthesizes per-record variables, applies events,
applies control_targets (if enabled), and writes data as JSONL, PB, or both.
Also writes a sidecar <data_file>.metadata.json next to each output.
"""
from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict, deque
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from datetime import datetime, date, timedelta, timezone
import yaml

# ---------------------------------------------------------------------
# Repo paths (canonical)
# NOTE: With PYTHONPATH=src;., the package root is s00_utils (not src.s00_utils)
# ---------------------------------------------------------------------
from s00_utils.path_utils import (
    REPO_ROOT as ROOT,
    SRC_DIR as SRC,
    ROUTES_DIR,
)

SHARED_CONFIG = SRC / "s10_generate" / "config.yaml"  # lives with templates

# Optional features backend (JSONL writing uses raw dicts if not present)
try:
    from features.raw_record import RawRecord  # type: ignore
except Exception:
    import sys
    sys.path.append(str((SRC / "features").resolve()))
    try:
        from raw_record import RawRecord  # type: ignore
    except Exception:
        RawRecord = None  # JSONL fallback to dicts

# Utils (package-relative)
from s10_generate.utils.time_utils import ensure_start_epoch
from s10_generate.utils.meta_utils import build_metadata  # write helper replaced locally
from s10_generate.utils.route_utils import (
    read_route_csv, resample_route, add_smooth_jitter, on_route_fraction, haversine_m
)
from s10_generate.utils.pattern_utils import (
    compute_base_pattern, get_lagged_value, get_latest_history_value, round_value
)
from s10_generate.utils.occupancy_utils import apply_seat_occupancy
from s10_generate.utils.control_utils import apply_enforcement, normalize_fan
from s10_generate.utils.pb_utils import pb_available, write_pb_records, PBWriteResult

# ------------------------------- helpers -------------------------------

def load_yaml(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}

def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = deepcopy(v)
    return out

def _resolve_route_csv(csv_rel: str) -> Path:
    p = Path(csv_rel)
    if p.is_absolute() and p.exists():
        return p
    candidates: List[Path] = []
    if not p.is_absolute():
        candidates += [SRC / p, ROOT / p]
        parts = p.parts
        try:
            i = parts.index("s00_utils")
            if i + 1 < len(parts) and parts[i + 1] == "routes":
                sub = Path(*parts[i + 2:]) if (i + 2) <= len(parts) else Path()
                if str(sub):
                    candidates.append(ROUTES_DIR / sub)
        except ValueError:
            pass
        candidates.append(ROUTES_DIR / p)
        candidates.append(ROUTES_DIR / p.name)
    for c in candidates:
        if c.exists():
            return c.resolve()
    tried = ", ".join(str(c) for c in candidates) or str(p)
    raise FileNotFoundError(f"Route CSV not found for '{csv_rel}'. Tried: {tried}")

def _build_out_paths(out_root: Path, pattern: str, base_name: str, fmt: str) -> Dict[str, Path]:
    pattern_dir = out_root / pattern
    paths: Dict[str, Path] = {}
    if fmt in ("jsonl", "both"):
        d = pattern_dir / "jsonl"; d.mkdir(parents=True, exist_ok=True)
        paths["jsonl"] = d / f"{base_name}.jsonl"
    if fmt in ("pb", "both"):
        d = pattern_dir / "pb"; d.mkdir(parents=True, exist_ok=True)
        paths["pb"] = d / f"{base_name}.pb"
    return paths

def _pick_route_variant(cfg: Dict[str, Any], tpl: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    ctx = tpl.get("context", {}) or {}
    pattern_id = str(ctx.get("pattern_id", ""))
    plan = tpl.get("pattern_plan", {}) or {}
    routes_reg = (cfg.get("defaults", {}) or {}).get("routes") or cfg.get("routes", {})

    selection = plan.get("selection")
    if selection:
        if selection not in routes_reg:
            raise KeyError(f"Route '{selection}' not in config routes registry")
        return selection, routes_reg[selection]

    weights = plan.get("weights")
    if weights:
        keys = list(weights.keys())
        probs = [float(weights[k]) for k in keys]
        total = sum(probs)
        r = random.random() * total if total > 0 else 0
        acc = 0.0
        chosen = keys[-1]
        for k, p in zip(keys, probs):
            acc += p
            if r <= acc:
                chosen = k
                break
        if chosen not in routes_reg:
            raise KeyError(f"Weighted route '{chosen}' not in config routes registry")
        return chosen, routes_reg[chosen]

    prs = (cfg.get("defaults", {}) or {}).get("pattern_route_sets", {})
    candidates = (prs.get(pattern_id, {}) or {}).get("routes", [])
    if not candidates:
        raise KeyError(f"No route candidates for pattern_id={pattern_id}")
    chosen = random.choice(candidates)
    if chosen not in routes_reg:
        raise KeyError(f"Candidate route '{chosen}' not in config routes registry")
    return chosen, routes_reg[chosen]

# ---------------- UTC date expansion (balanced by DOW) ------------------

def _expand_uniform_dow_utc(start: str, end: str, include: str, per_dow: int, rng: random.Random) -> List[date]:
    s = datetime.strptime(start, "%Y-%m-%d").date()
    e = datetime.strptime(end,   "%Y-%m-%d").date()
    assert s <= e, "dates-start must be <= dates-end"
    target = {"weekdays": {0,1,2,3,4}, "weekends": {5,6}, "both": set(range(7))}[include]
    by_dow: Dict[int, List[date]] = {d: [] for d in target}
    d = s
    while d <= e:
        if d.weekday() in target:
            by_dow[d.weekday()].append(d)
        d += timedelta(days=1)
    out: List[date] = []
    for dow, pool in by_dow.items():
        if not pool:
            continue
        k = max(1, int(per_dow))
        out.extend(rng.choices(pool, k=k))
    rng.shuffle(out)
    return out

# ------------------------------ sidecar -------------------------------

def _write_sidecar_for(data_path: Path, md: Dict[str, Any]) -> Path:
    """
    Write <data_path>.metadata.json next to the data file, atomically when possible.
    Example: foo.jsonl -> foo.jsonl.metadata.json
    Windows-safe: uses tmp file + replace, with unlink fallback.
    """
    sidecar = data_path.with_name(data_path.name + ".metadata.json")
    sidecar.parent.mkdir(parents=True, exist_ok=True)

    tmp = sidecar.with_suffix(sidecar.suffix + ".tmp")
    # Ensure md points at the real data file path
    md = dict(md or {})
    md["data_path"] = str(data_path)

    content = json.dumps(md, ensure_ascii=False, indent=2)
    tmp.write_text(content, encoding="utf-8")
    try:
        tmp.replace(sidecar)  # atomic on most filesystems
    except PermissionError:
        try:
            if sidecar.exists():
                sidecar.unlink()
        finally:
            tmp.replace(sidecar)
    return sidecar

# ------------------------------ core run -------------------------------

def _generate_one_run(cfg: Dict[str, Any], tpl: Dict[str, Any], device: str = "auto", debug_dir: Optional[Path] = None) -> Dict[str, Any]:
    # Time (UTC-only)
    start_ms, derived = ensure_start_epoch(cfg, tpl)

    duration = int(tpl.get("duration_ms", (cfg["defaults"]["duration_ms"])))
    interval = int(tpl.get("sampling_interval_ms", cfg["defaults"]["sampling_interval_ms"]))
    n_records = max(1, duration // interval)

    # Seed for deterministic run-level randomness
    run_seed = ((tpl.get("route_sampling") or {}).get("jitter") or {}).get("seed")
    rng = random.Random(run_seed) if run_seed is not None else random.Random()

    # Route
    chosen_route_name, route_def = _pick_route_variant(cfg, tpl)
    csv_rel = route_def.get("csv_path")
    buffer_m = float(route_def.get("buffer_m", 50.0))
    if not csv_rel:
        raise ValueError(f"Route '{chosen_route_name}' missing csv_path in config")
    csv_path = _resolve_route_csv(csv_rel)
    route_pts = read_route_csv(csv_path)

    # Resample + jitter
    rs_def = (cfg.get("defaults") or {}).get("route_sampling", {})
    rs_tpl = tpl.get("route_sampling", {})
    progress = dict(rs_def.get("progress", {})); progress.update(rs_tpl.get("progress", {}))
    jitter = dict(rs_def.get("jitter", {}));     jitter.update(rs_tpl.get("jitter", {}))

    base_track = resample_route(route_pts, n_records, progress)
    jittered_track = add_smooth_jitter(
        base_track, interval,
        float(jitter.get("std_m", 0.0)),
        float(jitter.get("corr_seconds", 3.0)),
        jitter.get("seed")
    )

    # ----------------- Event synthesis (doors + belts) -----------------
    event_map = defaultdict(list)

    # YAML "passenger_occupancy.events" -> door/seatbelt pulses
    occ_spec = tpl.get("passenger_occupancy") or {}
    if occ_spec:
        ev = occ_spec.get("events") or {}
        drv_idx   = int(ev.get("driver_board_at_record", 100))
        open_idx  = int(ev.get("board_at_record", 500))
        close_idx = int(ev.get("close_at_record", 700))
        # single-frame pulses; expanded later
        if drv_idx >= 0: event_map[drv_idx].append({"open_doors": ["driver"]})
        if open_idx >= 0: event_map[open_idx].append({"open_doors": ["rear_driver", "rear_passenger"]})
        if close_idx >= 0: event_map[close_idx].append({"close_doors": ["driver", "rear_driver", "rear_passenger"]})

        # seatbelt delays handled in utils; we only seed explicit commands if YAML asked
        if "belt_at_record" in ev:
            bi = int(ev["belt_at_record"])
            if bi >= 0:
                event_map[bi].append({"engage_seatbelts": {"second_row_rear_driver": True, "second_row_rear_passenger": True}})

    # ---- Build per-record dicts ----
    records: List[Dict[str, Any]] = []
    history: Dict[str, deque] = defaultdict(deque)

    for i in range(n_records):
        ts = start_ms + i * interval
        lat, lon = jittered_track[i]
        rec: Dict[str, Any] = {
            "timestamp": ts,
            "gps_lat": round_value("gps_lat", lat),
            "gps_lon": round_value("gps_lon", lon),
        }
        # base per-var patterns
        for var, details in (tpl.get("variables") or {}).items():
            val = compute_base_pattern(var, details, i * interval, duration, history, rec, rng=rng)
            if val is not None:
                # store nested using dotted path
                cur = rec
                parts = var.split(".")
                for p in parts[:-1]:
                    cur = cur.setdefault(p, {})
                cur[parts[-1]] = round_value(var, val)
                # keep a tiny history for lagged lookups
                history[var].append((ts, cur[parts[-1]]))
                # cap history length
                if len(history[var]) > 64:
                    history[var].popleft()

        # materialize one-frame events
        for e in event_map.get(i, []):
            if "open_doors" in e or "close_doors" in e:
                d = rec.setdefault("door_switch_status", {})
                for door in e.get("open_doors", []):
                    d[str(door)] = True
                for door in e.get("close_doors", []):
                    d[str(door)] = False
            if "engage_seatbelts" in e:
                sb = rec.setdefault("seatbelt_status", {})
                for seat, flg in e["engage_seatbelts"].items():
                    sb[str(seat)] = bool(flg)

        records.append(rec)

    # Expand door holds + belt lags after we have base records
    from s10_generate.utils.occupancy_utils import expand_event_holds_and_seatbelt_lag
    expand_event_holds_and_seatbelt_lag(records, tpl.get("passenger_occupancy") or {}, interval, rng)

    # Apply enforced HVAC profiles / mirroring (fan profile, temp profile)
    enforcement_info = apply_enforcement(
        records, tpl, duration_ms=duration,
        rng_seed=((tpl.get("route_sampling") or {}).get("jitter") or {}).get("seed")
    )

    # Route adherence stats
    on_frac = on_route_fraction(base_track, jittered_track, buffer_m)
    stats = {
        "num_records": len(records),
        "on_route_fraction": on_frac,
    }

    # Build metadata sidecar
    ctx = tpl.get("context") or {}
    trip = {
        "start_ms": int(records[0]["timestamp"]) if records else None,
        "end_ms":   int(records[-1]["timestamp"]) if records else None,
        "timezone": "UTC",
        "date_local": (tpl.get("trip") or {}).get("date_local"),
        "pattern_id": str(ctx.get("pattern_id", "")),
    }
    segments = [{
        "index": 0,
        "route_name": chosen_route_name,
        "csv_path": str(_resolve_route_csv(csv_rel)),
        "n_records": len(records),
        "buffer_m": buffer_m,
        "on_route_fraction": on_frac,
        "duration_ms": duration,
    }]
    md = build_metadata(
        data_path="",  # will be set to the actual file path during write
        run={
            "pattern": tpl.get("pattern", "unknown"),
            "seed": run_seed, "actual_seed": run_seed,
            "generator_version": "0.1.0"
        },
        trip=trip, segments=segments, stats=stats, labels={}, code={}
    )

    return {"records": records, "metadata": md}

# ------------------------------ writer -------------------------------

def _write_jsonl(path: Path, records: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario_path", type=str, required=True, help="Path to pattern YAML")
    ap.add_argument("--out_dir", type=str, default=None, help="Output root dir; if omitted, use --output_path")
    ap.add_argument("--output_path", type=str, default=None, help="Explicit file path (jsonl or pb by extension)")
    ap.add_argument("--format", type=str, default="jsonl", choices=["jsonl", "pb", "both"], help="Output format")
    ap.add_argument("--runs", type=int, default=None, help="If set, number of runs; otherwise derived from date expansion")
    # NEW: UTC date spread + weekday gating
    ap.add_argument("--dates-start", type=str, default=None, help="UTC start date YYYY-MM-DD to override template generation.dates.start")
    ap.add_argument("--dates-end",   type=str, default=None, help="UTC end date YYYY-MM-DD to override template generation.dates.end")
    ap.add_argument("--include",     type=str, default=None, choices=["weekdays","weekends","both"], help="Which days to include")
    ap.add_argument("--per-dow",     type=int, default=None, help="Samples per included weekday/weekend")
    ap.add_argument("--weekday",     type=str, default=None, choices=["true","false"], help="Override scenario_condition.time_rules.require_weekday")
    args = ap.parse_args()

    tpl = load_yaml(Path(args.scenario_path))
    cfg = load_yaml(SHARED_CONFIG)

    # Override require_weekday if provided
    if args.weekday is not None:
        val = (args.weekday.lower() == "true")
        tpl.setdefault("scenario_condition", {}).setdefault("time_rules", {})["require_weekday"] = val

    # Resolve date expansion
    gen_dates = (tpl.get("generation") or {}).get("dates") or {}
    start = args.dates_start or gen_dates.get("start") or datetime.now(timezone.utc).date().isoformat()
    end   = args.dates_end   or gen_dates.get("end")   or start
    include = (args.include or gen_dates.get("include") or "both").lower()
    per_dow = int(args.per_dow or gen_dates.get("per_dow") or 1)

    # RNG tied to route jitter seed if present
    run_seed = ((tpl.get("route_sampling") or {}).get("jitter") or {}).get("seed")
    rng = random.Random(run_seed) if run_seed is not None else random.Random()

    date_list = _expand_uniform_dow_utc(start, end, include, per_dow, rng)

    # If --runs is provided, cap to that many
    if args.runs and args.runs > 0:
        if len(date_list) >= args.runs:
            date_list = date_list[:args.runs]
        else:
            # sample with replacement to reach requested runs
            extra = args.runs - len(date_list)
            date_list += rng.choices(date_list, k=extra)

    # time window & jitter config from template (used below per-run)
    tj = (tpl.get("generation") or {}).get("time_jitter") or {}
    min_j_lo, min_j_hi = [int(x) for x in (tj.get("minute_jitter") or [0, 0])]
    sec_j_lo, sec_j_hi = [int(x) for x in (tj.get("second_jitter") or [0, 0])]
    ctx = tpl.setdefault("context", {})
    sh  = int(ctx.get("start_hour", 7))
    eh  = int(ctx.get("end_hour",   sh+1))

    # Prepare output layout
    if args.out_dir:
        out_root = Path(args.out_dir)
    elif args.output_path:
        out_root = Path(args.output_path).parent
    else:
        out_root = Path("outcomes") / "data" / "o10_generated"

    pattern = tpl.get("pattern", "unknown")
    base_name_prefix = pattern

    all_paths: List[Path] = []

    for idx, d in enumerate(date_list):
        # --- choose a start time that keeps the whole trip inside [sh, eh) UTC ---
        duration_sec = int(round((tpl.get("duration_ms") or cfg["defaults"]["duration_ms"]) / 1000.0))
        window_start_s = sh * 3600
        window_end_s   = eh * 3600
        window_span_s  = max(0, window_end_s - window_start_s)

        if duration_sec >= window_span_s:
            base_offset_s = 0  # clamp
        else:
            max_offset = window_span_s - duration_sec
            base_offset_s = rng.randint(0, max_offset)

        # bounded jitter inside the window
        jitter_min_s = rng.randint(min(0, min_j_lo), max(0, min_j_hi)) * 60
        jitter_sec_s = rng.randint(min(0, sec_j_lo), max(0, sec_j_hi))
        start_offset_s = base_offset_s + jitter_min_s + jitter_sec_s
        start_offset_s = max(0, min(start_offset_s, max(0, window_span_s - duration_sec)))

        # Convert to h:m:s within [sh, eh)
        abs_s = window_start_s + start_offset_s
        hour   = abs_s // 3600
        minute = (abs_s % 3600) // 60
        second = abs_s % 60

        # inject per-run UTC date + time (fixed date for the whole file)
        tpl["trip"] = dict((tpl.get("trip") or {}), **{"date_local": d.isoformat(), "timezone": "UTC"})
        ctx["start_hour"]   = int(hour)
        ctx["start_minute"] = int(minute)
        ctx["start_second"] = int(second)

        run = _generate_one_run(cfg, tpl)
        records = run["records"]
        md = run["metadata"]

        # Choose output paths
        base_name = f"{base_name_prefix}_{d.isoformat()}_{hour:02d}-{minute:02d}-{second:02d}_utc"
        paths = _build_out_paths(out_root, pattern, base_name, args.format)

        # Write JSONL + sidecar
        if args.format in ("jsonl", "both"):
            _write_jsonl(paths["jsonl"], records)
            md["data_path"] = str(paths["jsonl"])
            _write_sidecar_for(paths["jsonl"], md)
            all_paths.append(paths["jsonl"])

        # Write PB + sidecar (if PB writer available)
        if args.format in ("pb", "both") and pb_available():
            res: PBWriteResult = write_pb_records(records, paths["pb"])
            # Keep existing data_path if JSONL already set; else set to PB
            if "data_path" not in md:
                md["data_path"] = str(paths["pb"])
            _write_sidecar_for(Path(md["data_path"]), md)
            all_paths.append(paths["pb"])

    print(f"[ok] wrote {len(all_paths)} files under {out_root}")

if __name__ == "__main__":
    main()
