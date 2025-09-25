# src/s20_label/context.py
from __future__ import annotations
from pathlib import Path
from typing import Any, Dict

try:
    import yaml  # type: ignore
except Exception:
    yaml = None  # we'll fall back to hardcoded defaults

# Repo-relative path to context.yaml
SRC_DIR = Path(__file__).resolve().parents[1]
_CONTEXT_YAML = SRC_DIR / "s20_label" / "yaml" / "context.yaml"

# Conservative defaults that work for tests if YAML isn't present.
_FALLBACK: Dict[str, Any] = {
    "motion_threshold": 1.0,           # mph or kmh depending on your generator
    "window_defaults_ms": 30000,
    "commute_windows": {
        "morning": {"start": "06:30", "end": "09:30"},
        "after_school": {"start": "14:00", "end": "17:30"},
        "evening": {"start": "16:30", "end": "20:30"},
    },
    "route_match": {
        "tolerance_m": 120.0,
        "min_progress_points": 3,
    },
    "occupancy": {"adult_weight": 1.0, "kid_weight": 0.8},
}

def _load_from_yaml() -> Dict[str, Any]:
    if yaml is None:
        return dict(_FALLBACK)
    try:
        if _CONTEXT_YAML.exists():
            with _CONTEXT_YAML.open("r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
                # Shallow-merge YAML over the fallback defaults
                merged = dict(_FALLBACK)
                merged.update(data)
                return merged
    except Exception:
        pass
    return dict(_FALLBACK)

# Exported default context used by the pipeline & tests
DEFAULT_CONTEXT: Dict[str, Any] = _load_from_yaml()
