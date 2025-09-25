# s20_label/low_level.py
"""
Low-level labeling engine for Honda model training (YAML-driven) with per-trip
door/belt hysteresis for robust driver & passenger detection.

What this module does
---------------------
Evaluates boolean low-level labels defined in `yaml/low.yaml` against a single
telemetry `record` and a mutable `context`. It supports two rule styles:

1) `conditions`: a list of key→expression pairs, e.g.
      conditions:
        - current_speed: "> 0"
        - gps_lat: "delta > 0.000005"
   These are converted into a single Python expression with safe `.get(...)`
   accessors. If the string contains the token `delta`, it is expanded to
   `abs(record[...] - context['prev_...'])`, and the engine will maintain the
   matching `context['prev_...']` values automatically (see below).

2) `condition`: a free-form Python expression string evaluated with this locals env:
      record, context, datetime, any, all, abs, min, max, sum,
      plus helper functions documented below.

Per-trip hysteresis (NEW)
-------------------------
We track a tiny amount of state in `context["_trip_state"]` to support reliable
occupancy detection from doors & belts:

- For each door: remember if it was ever seen OPEN, and later CLOSED after open.
- For each seatbelt: remember if it was ever engaged, and specifically engaged
  *after* we observed that seat’s door close.

This enables our spec:

- **Driver detection** = driver_id present **AND** driver door observed open→close
  during the trip.

- **Non-driver detection** (front passenger / rear seats) =
  that seat’s door open→close **AND** that seat’s belt engaged *after* that close.

Helpers exposed to YAML (safe_locals)
-------------------------------------
- `_norm_fan(val) -> int`                     : normalize fan level
- `_is_true(v) -> bool`, `_is_closed(v)`      : tolerant boolean-ish parsing
- `_is_locked(record) -> bool`                : best-effort locks aggregator (ptg_status ignored)
- `_rear_occ(record, context, side) -> bool`  : (kept for back-compat)
- `_door_closed_after_open(name) -> bool`     : hysteresis per door
- `_belt_engaged_after_close(name) -> bool`   : hysteresis per seat
- `_driver_present_by_spec(record, context) -> bool`
- `_seat_occupied_by_spec(record, context, name) -> bool`

Seat / door name aliases used by helpers
----------------------------------------
Doors:
    driver, front_passenger, rear_driver, rear_passenger
Belts / Seats:
    driver, front_passenger,
    second_row_rear_driver (alias: rear_driver),
    second_row_rear_passenger (alias: rear_passenger),
    third_row_rear_driver, third_row_rear_passenger

We can call helpers from YAML; e.g., in `low.yaml`:
    low__primary_driver_detected:
      condition: _driver_present_by_spec(record, context)

    low__rear_driver_occupied:
      condition: _seat_occupied_by_spec(record, context, "rear_driver")

Key behaviors kept from the previous engine
-------------------------------------------
- UTC time support is available to rules via `datetime`.
- `delta` fields: we scan all `conditions` across rules, extract every dotted key
  that uses `delta`, and after evaluation update `context['prev_<last_segment>']`
  for keys present in the current record.
- Results are returned as a dict `flags[name]`.
- `context` is mutated ONLY under `_trip_state` (hysteresis) and `prev_*`
  (delta tracking). Everything else remains caller-managed.

Usage
-----
    flags = apply_low_level_rules(record, context, debug=False)

Security note
-------------
The YAML is trusted and evaluated via `eval()` with a restricted locals
environment. Do not load untrusted rule files.
"""
from __future__ import annotations

import copy
import yaml
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Set, Any

from .context import DEFAULT_CONTEXT
from s00_utils.path_utils import SRC_DIR

RULES_PATH = SRC_DIR / "s20_label" / "yaml" / "low.yaml"

# ------------------------- Aliases / Maps -------------------------

# Door keys as they may appear in raw records (left side) → logical names (right).
_DOOR_ALIASES = {
    "driver": "driver",
    "driver_front": "driver",
    "passenger": "front_passenger",
    "front_passenger": "front_passenger",
    "rear_driver": "rear_driver",
    "rear_left": "rear_driver",
    "rear_passenger": "rear_passenger",
    "rear_right": "rear_passenger",
}

# Seatbelt keys → logical seat names
_BELT_ALIASES = {
    "driver": "driver",
    "passenger": "front_passenger",
    "front_passenger": "front_passenger",
    "second_row_rear_driver": "rear_driver",
    "second_row_rear_passenger": "rear_passenger",
    "third_row_rear_driver": "third_row_rear_driver",
    "third_row_rear_passenger": "third_row_rear_passenger",
}

# Doors associated with each logical seat (used for belt-after-close check)
_SEAT_TO_DOOR = {
    "driver": "driver",
    "front_passenger": "front_passenger",
    "rear_driver": "rear_driver",
    "rear_passenger": "rear_passenger",
    "third_row_rear_driver": "rear_driver",      # best-effort mapping
    "third_row_rear_passenger": "rear_passenger",
}

# ----------------------------- Helpers ----------------------------

def _norm_fan(val) -> int:
    if val is None:
        return 0
    s = str(val).strip().upper()
    if s in {"FAN_LEVEL_OFF", "OFF", "0", ""}:
        return 0
    try:
        return int(s.split("_")[-1])
    except Exception:
        try:
            return int(s)
        except Exception:
            return 1

def _is_true(v) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    s = str(v).strip().lower()
    return s in {"1", "true", "t", "yes", "y", "on", "locked", "closed"}

def _is_closed(v) -> bool:
    if isinstance(v, bool):
        return v is True
    if v is None:
        return False
    s = str(v).strip().lower()
    return s in {"true", "closed", "1"}

def _is_locked(record: dict) -> bool:
    """
    Best-effort lock aggregator. NOTE: 'ptg_status' is intentionally ignored.
    """
    door_lock_status = record.get("doorLockStatus", {})
    if isinstance(door_lock_status, dict) and "locked" in door_lock_status:
        return _is_true(door_lock_status.get("locked"))

    # Intentionally ignore record.get("ptg_status")

    d = record.get("door_lock_status", {})
    if isinstance(d, dict) and d:
        return all(_is_true(d.get(k)) for k in ["driver", "passenger", "rear_driver", "rear_passenger"])

    return _is_true(record.get("doors_locked") or record.get("central_lock") or record.get("door_locked"))

def _rear_occ(record: dict, context: dict, side: str) -> bool:
    """
    Back-compat helper retained for older YAML. Prefer the new helpers below.
    """
    ctx_ok = context.get("_trip_state", {}).get("doors", {}).get(side, {}).get("seen_close_after_open", False)
    belt = bool(record.get("seatbelt_status", {}).get(side, False))
    door_key = "rear_driver" if side.endswith("_driver") else "rear_passenger"
    door_closed_now = (record.get("door_switch_status", {}).get(door_key, True) == False)
    occ = bool(record.get("seat_occupancy", {}).get(side, False))
    return (ctx_ok and belt and door_closed_now) or (occ and belt and door_closed_now)

# --------------------- Trip hysteresis internals -------------------

def _init_trip_state(context: Dict[str, Any]) -> Dict[str, Any]:
    if "_trip_state" not in context:
        context["_trip_state"] = {
            "doors": {
                # logical_door: {"last": None|bool, "seen_open": bool, "seen_close_after_open": bool}
            },
            "belts": {
                # logical_seat: {"engaged_once": bool, "engaged_after_close": bool}
            },
        }
    return context["_trip_state"]

def _update_hysteresis_from_record(record: dict, context: Dict[str, Any]) -> None:
    """
    Update per-trip door/belt state:
      - Door open/close transitions
      - Belt engaged events, and whether they happened after a proper close
    """
    ts = _init_trip_state(context)
    doors_state = ts["doors"]
    belts_state = ts["belts"]

    door_raw = record.get("door_switch_status") or {}
    belt_raw = record.get("seatbelt_status") or {}

    # Normalize door states into logical names, then update transitions
    for raw_key, raw_val in door_raw.items():
        logical = _DOOR_ALIASES.get(raw_key)
        if not logical:
            continue
        is_open = bool(raw_val)  # True means "open" per our samples from frontend
        st = doors_state.get(logical, {"last": None, "seen_open": False, "seen_close_after_open": False})
        last = st["last"]

        if is_open:
            st["seen_open"] = True

        # open -> closed transition
        if (last is True) and (is_open is False):
            if st["seen_open"]:
                st["seen_close_after_open"] = True

        st["last"] = is_open
        doors_state[logical] = st

    # Normalize belts into logical seats, then update engagement (and after-close)
    for raw_key, raw_val in belt_raw.items():
        logical_seat = _BELT_ALIASES.get(raw_key)
        if not logical_seat:
            continue
        engaged_now = bool(raw_val)
        bs = belts_state.get(logical_seat, {"engaged_once": False, "engaged_after_close": False})

        if engaged_now:
            bs["engaged_once"] = True
            door_for_seat = _SEAT_TO_DOOR.get(logical_seat)
            if door_for_seat:
                door_st = doors_state.get(door_for_seat, {})
                if door_st.get("seen_close_after_open", False):
                    bs["engaged_after_close"] = True

        belts_state[logical_seat] = bs

# --------------------- Hysteresis-based preprocessors --------------

def preprocess_doors(record: dict, context: dict) -> None:
    """
    Debounce/latch door 'open' while moving:
      - Require K consecutive 'open' samples to consider open when moving.
      - When stationary, pass the raw 'any open' state.
    """
    moving = record.get("current_speed", 0) > context.get("motion_threshold_mph", 1.0)
    any_open_raw = any(record.get("door_switch_status", {}).values())
    st = context.setdefault("__doors_state", {"consec_open": 0})
    st["consec_open"] = (st["consec_open"] + 1) if any_open_raw else 0
    K = context.get("door_open_consec_k", 3)
    record["__doors_effective_any_open"] = (st["consec_open"] >= K) if moving else any_open_raw

def preprocess_occupancy(record: dict, context: dict) -> None:
    """
    Compute derived occupant counts:
      - __passenger_count: number of occupied seats EXCLUDING the driver seat
      - __kids_count: how many second-row rear seats are occupied
    """
    occ = record.get("seat_occupancy", {}) or {}

    passenger_count = sum(
        1 for k, v in occ.items()
        if k != "driver" and bool(v)
    )

    kids_count = sum(
        1 for k in ("second_row_rear_driver", "second_row_rear_passenger")
        if bool(occ.get(k))
    )

    record["__passenger_count"] = passenger_count
    record["__kids_count"] = kids_count

# --------------------- Hysteresis-based helpers --------------------

def _door_closed_after_open(context: Dict[str, Any], name: str) -> bool:
    return bool(context.get("_trip_state", {}).get("doors", {}).get(name, {}).get("seen_close_after_open", False))

def _belt_engaged_after_close(context: Dict[str, Any], seat_name: str) -> bool:
    return bool(context.get("_trip_state", {}).get("belts", {}).get(seat_name, {}).get("engaged_after_close", False))

def _driver_present_by_spec(record: dict, context: Dict[str, Any]) -> bool:
    """
    Driver detection = driver_id present AND driver door observed open→close.
    """
    driver_id_present = (record.get("driver_id") is not None)
    driver_door_ok = _door_closed_after_open(context, "driver")
    return bool(driver_id_present and driver_door_ok)

def _seat_occupied_by_spec(record: dict, context: Dict[str, Any], seat_name: str) -> bool:
    """
    Non-driver detection (seat) = that seat's door open→close AND that seat's belt
    engaged AFTER that close. `seat_name` is logical (see maps above).
    """
    door_name = _SEAT_TO_DOOR.get(seat_name, seat_name)
    door_ok = _door_closed_after_open(context, door_name)
    belt_ok = _belt_engaged_after_close(context, seat_name)
    return bool(door_ok and belt_ok)

# -------------------------- Engine core ----------------------------

def _load_rules() -> List[dict]:
    with open(RULES_PATH, "r", encoding="utf-8") as f:
        raw_rules = yaml.safe_load(f) or {}
    rules: List[dict] = []
    for name, body in raw_rules.items():
        rule = {"name": name}
        rule.update(body or {})
        rules.append(rule)
    return rules

def _collect_delta_keys(rules: List[dict]) -> Set[str]:
    delta_keys: Set[str] = set()
    for rule in rules:
        conds = rule.get("conditions") or []
        for cond in conds:
            for key, val in cond.items():
                if isinstance(val, str) and "delta" in val:
                    delta_keys.add(key)
    return delta_keys

def convert_conditions_to_expr(conditions_list: List[dict]) -> str:
    exprs: List[str] = []
    for cond in (conditions_list or []):
        for key, val in cond.items():
            sval = str(val)
            if "delta" in sval:
                parts = key.split(".")
                rec_acc = "record"
                ctx_acc = "context"
                for i, p in enumerate(parts):
                    last = (i == len(parts) - 1)
                    rec_acc += f".get('{p}', {{}})" if not last else f".get('{p}', 0)"
                    ctx_acc += f".get('prev_{p}', {{}})" if not last else f".get('prev_{p}', 0)"
                delta_expr = sval.replace("delta", f"abs({rec_acc} - {ctx_acc})")
                exprs.append(delta_expr)
                continue
            sval = sval.replace("true", "True").replace("false", "False").replace("null", "None")
            op = sval.replace(" ", "")
            default_for_last = "0"
            if "==" in op or "!=" in op:
                default_for_last = "None"
            parts = key.split(".")
            acc = "record"
            for i, p in enumerate(parts):
                last = (i == len(parts) - 1)
                if not last:
                    acc += f".get('{p}', {{}})"
                else:
                    acc += f".get('{p}', {default_for_last})"
            exprs.append(f"{acc} {sval}")
    return " and ".join(exprs) if exprs else "True"

def apply_low_level_rules(record: dict, context: Dict = None, debug: bool = False) -> Dict[str, bool]:
    """
    Evaluate low-level YAML rules, with door/belt hysteresis updated from `record`
    before evaluation so helpers reflect the latest state.
    """
    ctx = copy.deepcopy(DEFAULT_CONTEXT) if context is None else context

    # Update per-trip hysteresis first (doors/belts) so YAML sees current truth.
    _update_hysteresis_from_record(record, ctx)

    # Normalize noisy door signals and derive occupancy counts BEFORE YAML rules
    preprocess_doors(record, ctx)
    preprocess_occupancy(record, ctx)

    rules = _load_rules()

    delta_keys = _collect_delta_keys(rules)
    flags: Dict[str, bool] = {}

    safe_locals = {
        # Raw & context
        "record": record,
        "context": ctx,
        "datetime": datetime,

        # Python built-ins
        "any": any, "all": all, "abs": abs, "min": min, "max": max, "sum": sum,

        # Legacy helpers
        "_norm_fan": _norm_fan,
        "_is_true": _is_true,
        "_is_locked": _is_locked,
        "_is_closed": _is_closed,
        "_rear_occ": _rear_occ,  # kept for back-compat

        # NEW hysteresis helpers (preferred)
        "_door_closed_after_open": _door_closed_after_open,
        "_belt_engaged_after_close": _belt_engaged_after_close,
        "_driver_present_by_spec": _driver_present_by_spec,
        "_seat_occupied_by_spec": _seat_occupied_by_spec,
    }

    if debug:
        print(f"[ctx] primary={context.get('primary_driver_ids')} "
              f"secondary={context.get('secondary_driver_ids')} "
              f"mom={context.get('mom_driver_ids')} primary_is_mom={context.get('primary_is_mom')}")
        print("\n=== APPLYING LOW-LEVEL RULES ===")
        print(f"Rules file: {RULES_PATH}")
        print(f"Record timestamp: {record.get('timestamp')}")
        print(f"Driver ID: {record.get('driver_id')}")
        print(f"GPS: lat={record.get('gps_lat')}, lon={record.get('gps_lon')}")
        print(f"Fan speed: {record.get('fan_speed')} (norm={_norm_fan(record.get('fan_speed'))}), Drive mode: {record.get('drive_mode')}")
        # Quick peek at hysteresis interesting bits
        ts = ctx.get('_trip_state', {})
        d_dbg = {k: {"seen_open": v.get("seen_open"), "seen_close_after_open": v.get("seen_close_after_open")}
                 for k, v in (ts.get("doors", {}) or {}).items()}
        b_dbg = {k: {"engaged_once": v.get("engaged_once"), "engaged_after_close": v.get("engaged_after_close")}
                 for k, v in (ts.get("belts", {}) or {}).items()}
        print(f"Door hist: {d_dbg}")
        print(f"Belt hist: {b_dbg}")
        print("================================")

    # Evaluate YAML rules
    for rule in rules:
        name = rule["name"]
        try:
            if "condition" in rule and rule["condition"] is not None:
                condition = str(rule["condition"]).replace("\n", " ").strip()
            elif "conditions" in rule and rule["conditions"] is not None:
                condition = convert_conditions_to_expr(rule["conditions"])
            else:
                raise ValueError(f"No 'condition' or 'conditions' found for rule {name}")
            result = bool(eval(condition, {}, safe_locals))
            flags[name] = result
            if debug and name.startswith("low__"):
                print(f"[LOW] {name} → {result}  (cond: {condition})")
        except Exception as e:
            flags[name] = False
            if debug:
                print(f"[LOW] Failed rule '{name}': {e}")

    # Update prev_* for delta keys
    for dotted in delta_keys:
        parts = dotted.split(".")
        last = parts[-1]
        cur = record
        for p in parts:
            if not isinstance(cur, dict):
                cur = None
                break
            cur = cur.get(p)
        if cur is not None:
            ctx[f"prev_{last}"] = cur

    # Convenience alias (back-compat)
    if "low__main_doors_closed" in flags and "low__doors_closed" not in flags:
        flags["low__doors_closed"] = flags["low__main_doors_closed"]

    if debug:
        true_flags = [k for k, v in flags.items() if v]
        print("\n[LOW] TRUE flags:", true_flags)
        print("===================================")

    return flags
