import json
from pathlib import Path
import pytest

from s20_label import labeler_pipeline as lp


def test_process_path_writes_outputs(tmp_path, write_jsonl, monkeypatch):
    # Create a small input file
    rows = [
        {"timestamp": 1000, "driver_id": 1},
        {"timestamp": 2000, "driver_id": 1},
        {"timestamp": 3000, "driver_id": 1},
    ]
    inp = write_jsonl("trip.jsonl", rows)
    out_dir = tmp_path / "labeled_out"

    # Stub rules and thresholds
    monkeypatch.setattr(lp, "_load_thresholds", lambda debug=False: {
        "pattern__morning_school_run": 0.5,
        "pattern__after_school_pickup_to_sports_class": 0.5,
        "pattern__evening_work_commute_solo": 0.5,
    })
    monkeypatch.setattr(lp, "apply_low_level_rules", lambda r, context, debug=False: {"low__vehicle_in_motion": True})
    monkeypatch.setattr(lp, "apply_mid_level_rules", lambda r, low, context, debug=False: {
        "mid__journey_home_to_school": True,
        "mid__morning_school_commute_window": True,
        "mid__two_passengers_seated": True,
        "mid__adult_passenger_present": False,
        "mid__kids_count_nonzero": True,
        "mid__secondary_driver_present": False,
    })
    monkeypatch.setattr(lp, "apply_high_level_rules", lambda r, low, mid, context, debug=False: {
        "pattern__morning_school_run": {"score": 0.9},
        "pattern__after_school_pickup_to_sports_class": {"score": 0.1},
        "pattern__evening_work_commute_solo": {"score": 0.1},
    })

    lp.process_path(
        input_path=inp,
        output_dir=out_dir,
        window_ms=3000,
        debug=False,
        include_flags=True,
        debug_save=None,
    )

    # Check outputs exist and have plausible content
    out_jsonl = out_dir / "trip.labeled.jsonl"
    out_sum   = out_dir / "trip.label_summary.json"
    assert out_jsonl.exists()
    assert out_sum.exists()

    # Validate labeled rows
    with out_jsonl.open("r", encoding="utf-8") as f:
        lines = [json.loads(x) for x in f]
    assert len(lines) == 3
    assert "__labels" in lines[0]
    assert lines[0]["__labels"]["window_winner"]["pattern"] == "pattern__morning_school_run"

    # Validate summary
    with out_sum.open("r", encoding="utf-8") as f:
        summary = json.load(f)
    assert summary["n_records"] == 3
    assert summary["win_share"]["pattern__morning_school_run"] > 0.0
