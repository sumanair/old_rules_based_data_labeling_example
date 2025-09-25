"""
High-level pattern evaluator for Honda model training.

Purpose
-------
Evaluates *high-level* driving patterns (e.g., “morning school run”) defined in
`yaml/high.yaml`. Each pattern lists weighted mid/low flags; we compute a raw score,
normalize it to [0, 1] based on the pattern’s weight bounds, and compare against a
per-pattern confidence threshold. Thresholds come from `yaml/confidence_thresholds.yaml`
(if present) with sensible defaults as fallback.
"""
from __future__ import annotations

import yaml
from typing import Dict, Any, List, Tuple
from s00_utils.path_utils import SRC_DIR
from .context import DEFAULT_CONTEXT

RULES_PATH = SRC_DIR / "s20_label" / "yaml" / "high.yaml"
THRESHOLDS_PATH = SRC_DIR / "s20_label" / "yaml" / "confidence_thresholds.yaml"

DEFAULT_THRESHOLDS: Dict[str, float] = {
    "pattern__morning_school_run": 0.60,
    "pattern__after_school_pickup_to_sports_class": 0.60,
    "pattern__evening_work_commute_solo": 0.60,
}

def load_high_rules() -> list:
    with open(RULES_PATH, "r", encoding="utf-8") as f:
        rules = yaml.safe_load(f) or []
    return [r for r in rules if isinstance(r, dict) and r.get("name")]

def load_confidence_thresholds() -> Dict[str, float]:
    if not THRESHOLDS_PATH.exists():
        return DEFAULT_THRESHOLDS.copy()
    with open(THRESHOLDS_PATH, "r", encoding="utf-8") as f:
        file_vals = yaml.safe_load(f) or {}
    out = DEFAULT_THRESHOLDS.copy()
    out.update({str(k): float(v) for k, v in file_vals.items()})
    return out

def _normalize_score(flag_defs: List[dict], raw_score: float) -> float:
    max_pos = sum(max(0.0, float(fd.get("weight", 0.0))) for fd in flag_defs)
    min_neg = sum(min(0.0, float(fd.get("weight", 0.0))) for fd in flag_defs)  # ≤ 0
    denom = (max_pos - min_neg) if (max_pos - min_neg) > 0 else 1.0
    norm = (raw_score - min_neg) / denom
    return 0.0 if norm < 0 else 1.0 if norm > 1 else round(norm, 4)

def _validate_thresholds(rules: list, thresholds: Dict[str, float], debug: bool) -> None:
    if not debug:
        return
    pattern_names = {r["name"] for r in rules if r.get("name")}
    thr_names = set(thresholds.keys())
    missing = pattern_names - thr_names
    extra = thr_names - pattern_names
    if missing:
        print(f"[high] NOTE: thresholds missing for: {sorted(missing)} → using defaults/0.60")
    if extra:
        print(f"[high] NOTE: thresholds provided for unknown patterns: {sorted(extra)}")

def apply_high_level_rules(
    record: dict,
    low_flags: dict,
    mid_flags: dict,
    context: Dict[str, Any] | None = None,
    debug: bool = False
) -> Dict[str, Any]:
    context = context or DEFAULT_CONTEXT.copy()
    rules = load_high_rules()
    thresholds = load_confidence_thresholds()
    _validate_thresholds(rules, thresholds, debug)

    combined_flags = {**low_flags, **mid_flags}
    results: Dict[str, Any] = {}
    scoreboard: List[Tuple[str, float, bool, dict]] = []

    if debug:
        print("\n================ HIGH-LEVEL =================")
        print(f"[high] Rules:      {RULES_PATH}")
        print(f"[high] Thresholds: {THRESHOLDS_PATH if THRESHOLDS_PATH.exists() else '(defaults)'}")
        true_flags = sorted([k for k, v in combined_flags.items() if v])
        print(f"[high] TRUE flags ({len(true_flags)}): " + (", ".join(true_flags) if true_flags else "(none)"))
        print("============================================")

    for rule in rules:
        name = rule["name"]
        description = rule.get("description", "")
        flag_defs = rule.get("required_flags", []) or []

        matched, missing_pos, present_neg = [], [], []
        contributions: Dict[str, float] = {}
        raw = 0.0

        for fd in flag_defs:
            fname = fd["name"]
            w = float(fd.get("weight", 0.0))
            val = bool(combined_flags.get(fname, False))
            if val:
                raw += w
                matched.append(fname)
                contributions[fname] = w
                if w < 0:
                    present_neg.append(fname)
            else:
                contributions[fname] = 0.0
                if w > 0:
                    missing_pos.append(fname)

        norm = _normalize_score(flag_defs, raw)
        thr = float(thresholds.get(name, DEFAULT_THRESHOLDS.get(name, 0.60)))
        passed = (norm >= thr)

        detail = {
            "description": description,
            "score_raw": round(raw, 4),
            "score": norm,
            "threshold": thr,
            "passed": passed,
            "matched_flags": matched,
            "missing_positive_flags": missing_pos,
            "present_negative_flags": present_neg,
            "contributions_by_flag": contributions,
        }
        results[name] = detail
        scoreboard.append((name, norm, passed, detail))

        if debug:
            print(f"\n{name} — {description}")
            print(f"  Raw={raw:.4f}  Norm={norm:.4f} (thr={thr:.2f})  passed={passed}")
            if matched: print(f"  Matched: {matched}")
            if present_neg: print(f"  NEG present: {present_neg}")
            if missing_pos: print(f"  Missing +: {missing_pos}")

    # Unknown if none pass
    any_pass = any(p for _, _, p, _ in scoreboard)
    if not any_pass:
        best = max(scoreboard, key=lambda t: t[1]) if scoreboard else None
        unknown = {
            "description": "No pattern exceeded its confidence threshold.",
            "passed": False,
            "score": 0.0,
            "threshold": 1.0,
            "matched_flags": [],
            "missing_positive_flags": [],
            "present_negative_flags": [],
            "explanation": None,
        }
        if best:
            n, s, _, d = best
            unknown["explanation"] = {
                "best_candidate": n,
                "best_score": s,
                "candidate_threshold": d.get("threshold"),
                "top_missing_positive_flags": d.get("missing_positive_flags", [])[:3],
                "present_negative_flags": d.get("present_negative_flags", []),
            }
        results["pattern__unknown"] = unknown

    # Winner selection (stable for ties by name)
    winners = [(n, s, d) for (n, s, p, d) in scoreboard if p]
    if winners:
        winners.sort(key=lambda t: (-t[1], t[0]))
        results["_winner"] = {"name": winners[0][0], "score": winners[0][1]}
    else:
        if scoreboard:
            best = max(scoreboard, key=lambda t: (t[1], t[0]))
            results["_winner"] = {"name": best[0], "score": best[1], "below_threshold": True}
        else:
            results["_winner"] = None

    # Winner margin
    if scoreboard:
        ranked = sorted(scoreboard, key=lambda t: (-t[1], t[0]))
        results["_winner_margin"] = round(ranked[0][1] - (ranked[1][1] if len(ranked) > 1 else 0.0), 4)

    if debug:
        ranked = sorted(scoreboard, key=lambda t: (-t[1], t[0]))
        print("\n[high] Scoreboard:")
        for n, s, p, _ in ranked:
            print(f"  - {n}: {s:.3f}{' ✅' if p else ''}")
        print(f"[high] Winner: {results.get('_winner')}")
        print(f"[high] Winner margin: {results.get('_winner_margin')}")
        print("============================================\n")

    return results
