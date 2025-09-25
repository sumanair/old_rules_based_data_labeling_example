import json
import types
import builtins
import importlib
import pytest

# Import the unit-under-test
from s20_label import labeler_pipeline as lp


def test__avg_scores_and_aggregate_flags():
    scores = [
        {"pattern__a": {"score": 0.2}, "pattern__b": {"score": 0.4}},
        {"pattern__a": {"score": 0.8}, "pattern__b": {"score": 0.6}},
    ]
    avg = lp._avg_scores(scores)
    assert pytest.approx(avg["pattern__a"], rel=1e-6) == 0.5
    assert pytest.approx(avg["pattern__b"], rel=1e-6) == 0.5

    flags = [{"x": True, "y": False}, {"y": True}]
    merged = lp._aggregate_flags(flags)
    assert merged == {"x": True, "y": True}


def test_pick_winner_with_thresholds_and_eligibility():
    window_scores = {
        "pattern__morning_school_run": 0.7,
        "pattern__after_school_pickup_to_sports_class": 0.65,
        "pattern__evening_work_commute_solo": 0.55,
    }
    eligible = {
        "pattern__morning_school_run": True,
        "pattern__after_school_pickup_to_sports_class": True,
        "pattern__evening_work_commute_solo": True,
    }
    thresholds = {
        "pattern__morning_school_run": 0.62,
        "pattern__after_school_pickup_to_sports_class": 0.66,  # just above 0.65 -> should fail
        "pattern__evening_work_commute_solo": 0.50,
    }
    name, score = lp.pick_winner(window_scores, eligible, thresholds)
    assert name == "pattern__morning_school_run"
    assert pytest.approx(score, rel=1e-6) == 0.7


def test_label_trip_happy_path(monkeypatch, tiny_stream_records):
    """
    Monkeypatch low/mid/high rules so that only morning_school_run becomes eligible.
    """
    # low: ignore
    def fake_low(record, context, debug=False):
        return {"low__vehicle_in_motion": True}

    # mid: set gates so morning_school_run passes "all" and violates none
    def fake_mid(record, low_flags, context, debug=False):
        return {
            "mid__journey_home_to_school": True,
            "mid__morning_school_commute_window": True,
            "mid__two_passengers_seated": True,
            "mid__adult_passenger_present": False,
            "mid__kids_count_nonzero": True,
            "mid__secondary_driver_present": False,
            "mid__journey_work_to_home": False,
            "mid__work_commute_window": False,
            "mid__after_school_pickup_window": False,
            "mid__journey_school_to_sports_class": False,
        }

    # high: give scores that favor morning_school_run across the window
    def fake_high(record, low, mid, context, debug=False):
        return {
            "pattern__morning_school_run": {"score": 0.8},
            "pattern__after_school_pickup_to_sports_class": {"score": 0.2},
            "pattern__evening_work_commute_solo": {"score": 0.1},
        }

    # thresholds: keep defaults but make sure morning threshold < 0.8
    def fake_load_thresholds(debug=False):
        return {
            "pattern__morning_school_run": 0.6,
            "pattern__after_school_pickup_to_sports_class": 0.7,
            "pattern__evening_work_commute_solo": 0.7,
        }

    monkeypatch.setattr(lp, "_load_thresholds", fake_load_thresholds)
    monkeypatch.setattr(lp, "apply_low_level_rules", fake_low)
    monkeypatch.setattr(lp, "apply_mid_level_rules", fake_mid)
    monkeypatch.setattr(lp, "apply_high_level_rules", fake_high)

    labeled, summary = lp.label_trip(
        tiny_stream_records,
        window_ms=3000,
        debug=False,
        include_flags=True,
        debug_save_path=None,
    )

    # All records should have labels and morning_school_run should dominate
    assert len(labeled) == 3
    wins = [r["__labels"]["window_winner"]["pattern"] for r in labeled]
    assert set(wins) == {"pattern__morning_school_run"}

    # Trip-level summary sanity
    assert summary["n_records"] == 3
    assert "avg_scores" in summary and "win_share" in summary
    assert summary["avg_scores"]["pattern__morning_school_run"] > 0.0
    assert summary["win_share"]["pattern__morning_school_run"] == pytest.approx(1.0, rel=1e-6)
