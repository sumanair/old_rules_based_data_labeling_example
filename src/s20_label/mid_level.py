# s20_label/mid_level.py
"""
Mid-level labeling engine: UTC time features, hysteretic GPS arrivals, route matching,
and route progression for Honda model training.

Key points in this version
--------------------------
- Trip-context optional: candidates can be inferred from endpoint proximity.
- Route-first labeling: route_is_* is only set after a real match (no time/intent pass-through).
- Stricter pinning: requires min score AND min coverage within a tighter tolerance.
- Progress metric: % completion against the pinned route only (no time buckets).
- Pre-pin "intent → route_is_*" fallbacks are disabled by default.

Usage
-----
    from s20_label.mid_level import apply_mid_level_rules
    from s20_label.context import DEFAULT_CONTEXT

    ctx = DEFAULT_CONTEXT.copy()
    # Optional overrides (tune per dataset):
    ctx.update({
        "route_match_min_points":   8,
        "route_match_min_score":    0.80,
        "route_match_min_coverage": 0.65,
        "route_match_tol_m":        40.0,
        "route_match_every_n":      4,
        "track_points_maxlen":      180,
        "gps_min_step_m":           12.0,
        # "allow_route_intent_fallback": True,  # only if you want permissive behavior
    })

    for rec in stream_records:
        low = compute_low_flags(rec)  # your low-level
        mid = apply_mid_level_rules(rec, low, ctx, debug=False)
        if mid.get("mid__route_progress_complete") or mid.get("mid__journey_stopped"):
            ctx = DEFAULT_CONTEXT.copy()
"""
from __future__ import annotations

import csv
import yaml
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Tuple, Optional
from datetime import datetime, timezone
from math import radians, cos, sin, sqrt, atan2
from collections import deque

from s00_utils.path_utils import SRC_DIR
from .context import DEFAULT_CONTEXT

# ---------------------------------------------------------------------
# Paths / rule files
# ---------------------------------------------------------------------
RULES_PATH = SRC_DIR / "s20_label" / "yaml" / "mid.yaml"
DEFAULT_ROUTES_DIR = SRC_DIR / "s00_utils" / "routes"

# Route registry (aligned with templates & YAML)
ROUTE_FILES = {
    # Home → School (morning dropoff)
    "home2school_v1": "morning_school_dropoff_1.csv",
    "home2school_v2": "morning_school_dropoff_2.csv",

    # School → Sports (afternoon pickup to sports class)
    "school2sports_v1": "school_to_sports_1.csv",
    "school2sports_v2": "school_to_sports_2.csv",

    # Work → Home (evening)
    "work2home_v1": "evening_work_commute_1.csv",
    "work2home_v2": "evening_work_commute_2.csv",

    # (Optional) Home → Work
    "home2work_v1": "morning_home2work_commute_1.csv",
    "home2work_v2": "morning_home2work_commute_2.csv",
}

# ---------------------------------------------------------------------
# Streaming-friendly defaults (can be overridden in context)
# ---------------------------------------------------------------------
FAST_DEFAULTS = {
    # Stricter pinning
    "route_match_min_points":   8,
    "route_match_min_score":    0.80,
    "route_match_min_coverage": 0.65,  # fraction of track points within tol
    "route_match_tol_m":        40.0,  # point-to-route tolerance for scoring/progress

    # Streaming controls
    "route_match_every_n":      4,
    "track_points_maxlen":      180,
    "gps_min_step_m":           12.0,

    # Keep False unless you explicitly want permissive behavior
    "allow_route_intent_fallback": False,
}

# ---------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------
def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371000.0  # meters
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2.0) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2.0) ** 2
    # Note: common form is 2*atan2(sqrt(a), sqrt(1-a)); we keep behavior consistent here.
    return R * 2.0 * atan2(sqrt(1.0 - a), sqrt(a))

def load_mid_rules() -> list:
    """
    Load mid-level rules from YAML and normalize to a list of dicts:
      [{"name": "<rule_name>", ...}, ...]
    Supports mapping-style and list-style YAML.
    """
    if not RULES_PATH.exists():
        return []
    with open(RULES_PATH, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    if isinstance(data, dict):
        out = []
        for k, v in data.items():
            if isinstance(v, dict):
                item = {"name": str(k)}
                item.update(v or {})
                out.append(item)
        return out

    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict) and d.get("name")]

    return []

def _coords_match(start_lat, start_lon, end_lat, end_lon,
                  A: Tuple[float, float], B: Tuple[float, float],
                  thresh_m: float = 350) -> bool:
    try:
        return (
            haversine_meters(float(start_lat), float(start_lon), A[0], A[1]) < thresh_m and
            haversine_meters(float(end_lat),   float(end_lon),   B[0], B[1]) < thresh_m
        )
    except Exception:
        return False

def _set_utc_time_context(record: dict, context: Dict) -> None:
    """Date-agnostic: only hour/weekday (UTC) from the record timestamp."""
    ts_ms = record.get("timestamp", 0) or 0
    try:
        ts_s = float(ts_ms) / 1000.0
    except Exception:
        ts_s = 0.0
    dt_utc = datetime.fromtimestamp(ts_s, tz=timezone.utc)
    context["utc_hour"] = dt_utc.hour
    context["utc_weekday"] = dt_utc.weekday()
    # Back-compat aliases
    context["hour"] = context["utc_hour"]
    context["weekday"] = context["utc_weekday"]

# ---------------------------------------------------------------------
# Route I/O + matching and progress
# ---------------------------------------------------------------------
def _read_route_csv(path: Path) -> List[Tuple[float, float]]:
    pts: List[Tuple[float, float]] = []
    if not path.exists():
        return pts
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            lat = (row.get("lat") or row.get("gps_lat") or row.get("latitude"))
            lon = (row.get("lon") or row.get("lng") or row.get("gps_lon") or row.get("longitude"))
            if lat is None or lon is None:
                continue
            try:
                pts.append((float(lat), float(lon)))
            except Exception:
                continue
    return pts

@lru_cache(maxsize=1)
def _load_route_bank(routes_dir: Path) -> Dict[str, List[Tuple[float, float]]]:
    bank: Dict[str, List[Tuple[float, float]]] = {}
    for key, fname in ROUTE_FILES.items():
        p = routes_dir / fname
        if p.exists():
            bank[key] = _read_route_csv(p)
    return bank

def _resample(poly: List[Tuple[float, float]], step_m: float = 25.0) -> List[Tuple[float, float]]:
    if not poly:
        return []
    out = [poly[0]]
    acc = 0.0
    last = poly[0]
    for (lat, lon) in poly[1:]:
        d = haversine_meters(last[0], last[1], lat, lon)
        acc += d
        if acc >= step_m:
            out.append((lat, lon))
            acc = 0.0
            last = (lat, lon)
    if out[-1] != poly[-1]:
        out.append(poly[-1])
    return out

def _nearest_index_and_distance(p: Tuple[float, float], poly: List[Tuple[float, float]]) -> Tuple[int, float]:
    """Return (index of nearest poly point, distance meters)."""
    best_i, best_d = -1, 1e12
    for i, q in enumerate(poly):
        d = haversine_meters(p[0], p[1], q[0], q[1])
        if d < best_d:
            best_i, best_d = i, d
    return best_i, best_d

def _score_and_coverage(track: List[Tuple[float, float]],
                        route: List[Tuple[float, float]],
                        tol_m: float = 60.0) -> Tuple[float, float]:
    """
    Returns (score, coverage) where:
      - coverage = fraction of track points within tol_m of the route
      - score    = 0.7*coverage + 0.3*(1 - mean_dist/(tol_m*3)), clamped
    """
    if not track or not route:
        return 0.0, 0.0
    route_rs = _resample(route, 25.0)
    dists: List[float] = []
    within = 0
    for p in track:
        _, d = _nearest_index_and_distance(p, route_rs)
        dists.append(d)
        if d <= tol_m:
            within += 1
    coverage = within / max(1, len(track))
    tol3 = tol_m * 3.0
    mean_d = min(sum(dists) / max(1, len(dists)), tol3)
    score = 0.7 * coverage + 0.3 * (1.0 - (mean_d / tol3))
    return score, coverage

def _route_progress(track: List[Tuple[float, float]],
                    route: List[Tuple[float, float]],
                    tol_m: float = 60.0) -> float:
    """
    Estimate progress [0..1] along route by mapping each track point to its nearest
    index in the resampled route and taking the max normalized index among points
    that are within tolerance of the route.
    """
    if not track or not route:
        return 0.0
    route_rs = _resample(route, 25.0)
    last_idx = 0
    N = max(1, len(route_rs) - 1)
    for p in track:
        i, d = _nearest_index_and_distance(p, route_rs)
        if d <= tol_m and i > last_idx:
            last_idx = i
    return min(1.0, last_idx / float(N))

def _pick_route_variant(track: List[Tuple[float, float]],
                        routes_dir: Path,
                        candidates: List[str],
                        min_score: float = 0.55,
                        min_coverage: float = 0.5,
                        tol_m: float = 60.0) -> Tuple[Optional[str], float]:
    bank = _load_route_bank(routes_dir)
    best_key, best_score, best_cov = None, 0.0, 0.0
    for key in candidates:
        route = bank.get(key, [])
        if not route:
            continue
        s, cov = _score_and_coverage(track, route, tol_m=tol_m)
        if s > best_score:
            best_key, best_score, best_cov = key, s, cov
    if best_key and best_score >= min_score and best_cov >= min_coverage:
        return best_key, best_score
    return None, best_score

# ---------------------------------------------------------------------
# Kids count helpers
# ---------------------------------------------------------------------
_REAR_OCC_KEYS = (
    "second_row_rear_driver",
    "second_row_rear_passenger",
    "third_row_rear_driver",
    "third_row_rear_passenger",
)

def _derive_kids_count(record: dict, low_flags: dict) -> int:
    """
    Prefer seat_occupancy rear seats, fall back to low-level rear occupied flags.
    Returns a non-negative integer (0..4 practical).
    """
    occ = record.get("seat_occupancy") or {}
    rear_bits = [bool(occ.get(k)) for k in _REAR_OCC_KEYS]
    kids = sum(1 for b in rear_bits if b)
    if kids > 0:
        return kids
    rear_driver = bool(low_flags.get("low__rear_driver_occupied"))
    rear_pass   = bool(low_flags.get("low__rear_passenger_occupied"))
    return int(rear_driver) + int(rear_pass)

def _apply_kids_flags(flags: Dict[str, bool], kids: int) -> None:
    """
    Mutually exclusive mid__kids_count_0/1/2 plus helpers.
    Clears any pre-existing contradictory settings.
    """
    for k in ("mid__kids_count_0", "mid__kids_count_1", "mid__kids_count_2"):
        flags[k] = False

    flags["mid__kids_present"]       = (kids > 0)
    flags["mid__kids_count_nonzero"] = (kids > 0)
    flags["mid__two_kids_seated"]    = (kids == 2)

    if kids <= 0:
        flags["mid__kids_count_0"] = True
    elif kids == 1:
        flags["mid__kids_count_1"] = True
    else:
        flags["mid__kids_count_2"] = True  # cap at 2 for gating purposes

# ---------------------------------------------------------------------
# Main mid-level rule application
# ---------------------------------------------------------------------
def apply_mid_level_rules(record: dict, low_flags: dict, context: Dict = None, debug: bool = False) -> dict:
    """
    Route-first mid-level:
      - Proximity (home/school/work/sports)
      - Candidates from trip_context OR endpoint proximity (trip_context optional)
      - Passenger & kids-count flags
      - Route matcher (pinned variant) + % progress (only against matched route)
      - Evaluate YAML mid rules (mid.yaml)
    """
    context = (context or DEFAULT_CONTEXT.copy())
    flags: Dict[str, bool] = {}

    # --- Apply fast-streaming defaults if missing ---
    for k, v in FAST_DEFAULTS.items():
        context.setdefault(k, v)

    # ---- Location defaults ----
    HOME   = context.get("home_coords",         (32.990000, -96.750000))
    SCHOOL = context.get("school_coords",       (33.000000, -96.720000))
    WORK   = context.get("work_coords",         (33.020000, -96.760000))
    SPORT  = context.get("sports_class_coords", (33.010000, -96.710000))
    THRESH = float(context.get("location_threshold_meters", 350.0))

    # ---- Proximity (compute + mirror to mid__near_*) ----
    lat = record.get("gps_lat"); lon = record.get("gps_lon")
    if lat is not None and lon is not None:
        try:
            context["is_at_home"]         = haversine_meters(lat, lon, *HOME)   < THRESH
            context["is_at_school"]       = haversine_meters(lat, lon, *SCHOOL) < THRESH
            context["is_at_work"]         = haversine_meters(lat, lon, *WORK)   < THRESH
            context["is_at_sports_class"] = haversine_meters(lat, lon, *SPORT)  < THRESH
        except Exception:
            pass

    flags["mid__near_home"]         = bool(low_flags.get("low__near_home"))         or bool(context.get("is_at_home"))
    flags["mid__near_school"]       = bool(low_flags.get("low__near_school"))       or bool(context.get("is_at_school"))
    flags["mid__near_work"]         = bool(low_flags.get("low__near_work"))         or bool(context.get("is_at_work"))
    flags["mid__near_sports_class"] = bool(low_flags.get("low__near_sports_class")) or bool(context.get("is_at_sports_class"))

    # ---- Journey inference (trip_context optional) ----
    trip = record.get("trip_context", {}) or {}
    src, dst = trip.get("source"), trip.get("destination")
    s_lat, s_lon = trip.get("start_gps_lat"), trip.get("start_gps_lon")
    e_lat, e_lon = trip.get("end_gps_lat"),   trip.get("end_gps_lon")
    have_endpoints = all(v is not None for v in [s_lat, s_lon, e_lat, e_lon])

    def _journey(A_label, B_label, A_coords, B_coords):
        by_label  = (src == A_label and dst == B_label)
        by_coords = have_endpoints and _coords_match(s_lat, s_lon, e_lat, e_lon, A_coords, B_coords, THRESH)
        return by_label or by_coords

    flags["mid__journey_home_to_school"]         = _journey("home",   "school",       HOME,   SCHOOL)
    flags["mid__journey_school_to_sports_class"] = _journey("school", "sports_class", SCHOOL, SPORT)
    flags["mid__journey_work_to_home"]           = _journey("work",   "home",         WORK,   HOME)
    flags["mid__journey_home_to_work"]           = _journey("home",   "work",         HOME,   WORK)

    # If none set via trip_context, infer initial intent from current endpoint proximity.
    if not any([flags["mid__journey_home_to_school"],
                flags["mid__journey_school_to_sports_class"],
                flags["mid__journey_work_to_home"],
                flags["mid__journey_home_to_work"]]):
        def _prefer(a: bool, b: bool) -> bool:  # a and not b
            return bool(a) and not bool(b)
        if _prefer(flags["mid__near_home"], flags["mid__near_school"]):
            flags["mid__journey_home_to_school"] = True
        elif _prefer(flags["mid__near_school"], flags["mid__near_sports_class"]):
            flags["mid__journey_school_to_sports_class"] = True
        elif _prefer(flags["mid__near_work"], flags["mid__near_home"]):
            flags["mid__journey_work_to_home"] = True
        elif _prefer(flags["mid__near_home"], flags["mid__near_work"]):
            flags["mid__journey_home_to_work"] = True

    # ---- Time helpers (UTC) ----
    _set_utc_time_context(record, context)

    # ---- Passenger & adult/kids breakdown ----
    belts = (record.get("seatbelt_status") or {})
    passenger_belts = [
        bool(belts.get("passenger")),  # front passenger
        bool(belts.get("second_row_rear_driver")),
        bool(belts.get("second_row_rear_passenger")),
        bool(belts.get("third_row_rear_driver")),
        bool(belts.get("third_row_rear_passenger")),
    ]
    pcount = sum(1 for b in passenger_belts if b)
    context["passenger_count"] = pcount
    flags["mid__one_passenger_seated"]  = (pcount == 1)
    flags["mid__two_passengers_seated"] = (pcount == 2)

    kids = _derive_kids_count(record, low_flags)
    context["kids_count"] = kids
    _apply_kids_flags(flags, kids)

    flags["mid__front_passenger_occupied"] = bool(belts.get("passenger")) or bool(low_flags.get("low__front_passenger_occupied"))
    flags["mid__adult_passenger_present"]  = max(0, pcount - max(0, kids)) > 0

    # ---- Drive mode transitions ----
    current_mode = record.get("drive_mode")
    prev_mode = context.get("prev_drive_mode")
    flags["mid__drive_mode_changed_to_comfort"] = bool(prev_mode is not None and prev_mode != "Comfort" and current_mode == "Comfort")
    flags["mid__drive_mode_changed_to_sport"]   = bool(prev_mode is not None and prev_mode != "Sport"   and current_mode == "Sport")
    context["prev_drive_mode"] = current_mode

    # ======================= TRACK POINTS (streaming) =================
    if "track_points" not in context or not isinstance(context["track_points"], deque):
        context["track_points"] = deque(maxlen=int(context.get("track_points_maxlen", FAST_DEFAULTS["track_points_maxlen"])))

    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        pt = (float(lat), float(lon))
        if not context["track_points"]:
            context["track_points"].append(pt)
        else:
            last = context["track_points"][-1]
            if haversine_meters(last[0], last[1], pt[0], pt[1]) >= float(context.get("gps_min_step_m", FAST_DEFAULTS["gps_min_step_m"])):
                context["track_points"].append(pt)

    routes_dir: Path = Path(context.get("routes_dir") or DEFAULT_ROUTES_DIR)
    bank = _load_route_bank(routes_dir)

    # -------- Candidate set (trip_context optional) -------------------
    candidates: List[str] = []
    # Priority 1: journey flags (either from trip_context or endpoint inference)
    if flags.get("mid__journey_home_to_school"):
        candidates = ["home2school_v1", "home2school_v2"]
    elif flags.get("mid__journey_school_to_sports_class"):
        candidates = ["school2sports_v1", "school2sports_v2"]
    elif flags.get("mid__journey_work_to_home"):
        candidates = ["work2home_v1", "work2home_v2"]
    elif flags.get("mid__journey_home_to_work"):
        candidates = ["home2work_v1", "home2work_v2"]

    # Priority 2: if none, infer by nearest endpoints only (no trip_context needed)
    if not candidates:
        def near(p, c): 
            return haversine_meters(p[0], p[1], c[0], c[1]) < THRESH if p else False
        head = context["track_points"][0] if context["track_points"] else None

        if (near(head, HOME) or flags["mid__near_home"]) and not flags["mid__near_school"]:
            candidates = ["home2school_v1", "home2school_v2"]
        elif (near(head, SCHOOL) or flags["mid__near_school"]) and not flags["mid__near_sports_class"]:
            candidates = ["school2sports_v1", "school2sports_v2"]
        elif (near(head, WORK) or flags["mid__near_work"]) and not flags["mid__near_home"]:
            candidates = ["work2home_v1", "work2home_v2"]
        elif (near(head, HOME) or flags["mid__near_home"]) and not flags["mid__near_work"]:
            candidates = ["home2work_v1", "home2work_v2"]

    # Priority 3: if still none (unknown origin), allow all to compete
    if not candidates:
        candidates = list(bank.keys())

    # ======================= ROUTE MATCHING (throttled) ===============
    if candidates:
        context.setdefault("route_pinned", False)
        every_n = int(context.get("route_match_every_n", FAST_DEFAULTS["route_match_every_n"]))
        enough_pts = len(context["track_points"]) >= int(context.get("route_match_min_points", FAST_DEFAULTS["route_match_min_points"]))
        should_try = (not context["route_pinned"]) and enough_pts and (len(context["track_points"]) % max(1, every_n) == 0)

        if should_try:
            best, score = _pick_route_variant(
                list(context["track_points"]),
                routes_dir,
                candidates,
                min_score=float(context.get("route_match_min_score", FAST_DEFAULTS["route_match_min_score"])),
                min_coverage=float(context.get("route_match_min_coverage", FAST_DEFAULTS["route_match_min_coverage"])),
                tol_m=float(context.get("route_match_tol_m", FAST_DEFAULTS["route_match_tol_m"])),
            )
            if best:
                context["matched_route"] = best
                context["route_pinned"] = True
                context["route_progress"] = 0.0

    matched = str(context.get("matched_route") or "")
    flags["mid__route_matched"]          = bool(matched)
    flags["mid__route_is_home2school"]   = matched.startswith("home2school_")
    flags["mid__route_is_school2sports"] = matched.startswith("school2sports_")
    flags["mid__route_is_work2home"]     = matched.startswith("work2home_")
    flags["mid__route_is_home2work"]     = matched.startswith("home2work_")

    # Legacy alias for compatibility in some YAMLs:
    flags["mid__school_to_sports_run"] = flags.get("mid__journey_school_to_sports_class", False)

    # Mirror route → journey so YAML can reason without time buckets
    if flags["mid__route_is_home2school"]:
        flags["mid__journey_home_to_school"] = True
    if flags["mid__route_is_school2sports"]:
        flags["mid__journey_school_to_sports_class"] = True
    if flags["mid__route_is_work2home"]:
        flags["mid__journey_work_to_home"] = True
    if flags["mid__route_is_home2work"]:
        flags["mid__journey_home_to_work"] = True

    # Journey → Route intent (without forcing a variant)
    if flags.get("mid__journey_home_to_school"):
        flags["mid__route_intent_home2school"] = True
    if flags.get("mid__journey_school_to_sports_class"):
        flags["mid__route_intent_school2sports"] = True
    if flags.get("mid__journey_work_to_home"):
        flags["mid__route_intent_work2home"] = True
    if flags.get("mid__journey_home_to_work"):
        flags["mid__route_intent_home2work"] = True

    # -------- Optional pre-pin fallbacks (off by default) -------------
    if not flags["mid__route_matched"] and bool(context.get("allow_route_intent_fallback", FAST_DEFAULTS["allow_route_intent_fallback"])):
        if flags.get("mid__route_intent_home2school") and (flags["mid__near_home"] or flags["mid__near_school"]):
            flags["mid__route_is_home2school"] = True
        if flags.get("mid__route_intent_school2sports") and (flags["mid__near_school"] or flags["mid__near_sports_class"]):
            flags["mid__route_is_school2sports"] = True
        if flags.get("mid__route_intent_work2home") and (flags["mid__near_work"] or flags["mid__near_home"]):
            flags["mid__route_is_work2home"] = True
        if flags.get("mid__route_intent_home2work") and (flags["mid__near_home"] or flags["mid__near_work"]):
            flags["mid__route_is_home2work"] = True

    # ======================= PROGRESS (pinned route) ==================
    # Compute % completion against the pinned route only; robust to time-of-day.
    if flags["mid__route_matched"]:
        route_poly = _load_route_bank(routes_dir).get(matched, [])
        prog = _route_progress(list(context["track_points"]), route_poly, tol_m=float(context.get("route_match_tol_m", FAST_DEFAULTS["route_match_tol_m"])))
        context["route_progress"] = prog
    else:
        prog = float(context.get("route_progress", 0.0))

    # Progress flags (no time windows)
    flags["mid__route_progress_started"]     = flags["mid__route_matched"] and prog >= 0.05
    flags["mid__route_progress_halfway"]     = flags["mid__route_matched"] and prog >= 0.50
    flags["mid__route_progress_almost_done"] = flags["mid__route_matched"] and prog >= 0.85

    # Journey start/stop purely from speed (no date dependence)
    speed = float(record.get("current_speed", 0) or 0)
    motion_thresh = float(context.get("motion_threshold_mph", 1.0))
    flags["mid__journey_started"] = speed > motion_thresh
    flags["mid__journey_stopped"] = speed <= motion_thresh

    # Complete when stopped near any known destination (or >97% progress)
    near_any_terminal = (
        flags["mid__near_school"] or flags["mid__near_home"] or
        flags["mid__near_sports_class"] or flags["mid__near_work"]
    )
    flags["mid__route_progress_complete"] = (flags["mid__journey_stopped"] and near_any_terminal) or (flags["mid__route_matched"] and prog >= 0.97)

    # ---- Evaluate YAML mid rules ----
    combined = {**low_flags, **flags}
    for rule in load_mid_rules():
        name = rule.get("name")
        if not name:
            continue
        try:
            condition = (rule.get("condition") or "").replace("\n", " ").strip()
            if not condition:
                flags[name] = False
                combined[name] = False
                continue
            result = eval(condition, {}, {
                "record": record,
                "flags": combined,
                "context": context,
                "datetime": datetime,
            })
            flags[name] = bool(result)
            combined[name] = bool(result)
        except Exception:
            flags[name] = False

    # ---- ENFORCE kids-count consistency AFTER YAML -------------------
    kids = int(context.get("kids_count", _derive_kids_count(record, low_flags)))
    _apply_kids_flags(flags, kids)

    if debug:
        true_flags = [k for k, v in flags.items() if v]
        print(f"[mid] matched={matched} progress={context.get('route_progress', 0):.2f} true={sorted(true_flags)}")

    return flags
