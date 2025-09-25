import json
import time
import pytest

# A simple helper to emit a tiny synthetic stream
@pytest.fixture
def tiny_stream_records():
    """
    Three records ~1s apart; flags/scores will be provided by monkeypatched rules.
    """
    ts0 = int(time.time() * 1000)
    return [
        {"timestamp": ts0 + 0,   "driver_id": 1, "gps_lat": 40.0, "gps_lon": -83.0},
        {"timestamp": ts0 + 800, "driver_id": 1, "gps_lat": 40.0, "gps_lon": -83.0},
        {"timestamp": ts0 + 1600,"driver_id": 1, "gps_lat": 40.0, "gps_lon": -83.0},
    ]


@pytest.fixture
def write_jsonl(tmp_path):
    def _write(fname: str, rows):
        p = tmp_path / fname
        with p.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        return p
    return _write
