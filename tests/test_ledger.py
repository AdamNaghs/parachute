import json
import time

from parachute.ledger import report


def test_report_counts_commands_billed_and_saved(tmp_path):
    now = time.time()
    lines = [
        {"ts": now - 1, "event": "session_end", "open_s": 120, "skydive_mic_s": 30, "billed_s": 30},
        {"ts": now - 1, "event": "session_end", "open_s": 60, "skydive_mic_s": 0},  # before billed_s: 0 saved
        {"ts": now - 1, "event": "mic", "s": 12},
        {"ts": now - 1, "event": "command", "latency_s": 1.0},
        {"ts": now - 1, "event": "command", "latency_s": 1.0},
        {"ts": now - 3 * 86400, "event": "session_end", "open_s": 600, "skydive_mic_s": 0, "billed_s": 0},
        {"ts": now - 3 * 86400, "event": "command", "latency_s": 1.0},
        {"ts": now - 10 * 86400, "event": "command", "latency_s": 1.0},
    ]
    path = tmp_path / "l.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in lines) + '{"ts": 1, "ev')  # torn last line is skipped
    r = report(str(path), now)
    assert {"commands": 2, "billed_min": 1.7, "saved_min": 1.5, "outside_min": 0.2, "sessions": 2}.items() \
        <= {k: round(v, 3) for k, v in r["today"].items()}.items()
    assert {"commands": 3, "billed_min": 1.7, "saved_min": 11.5, "outside_min": 0.2}.items() \
        <= {k: round(v, 3) for k, v in r["last 7 days"].items()}.items()
    assert set(r["today"]) >= {"sessions", "open_min", "listen_min", "guard", "false_triggers"}



def test_usage_json_round_trips_atomically_owner_only(tmp_path):
    import os
    import stat

    from parachute.ledger import Ledger
    led = Ledger(str(tmp_path / "ledger.jsonl"))
    assert led.load_usage() is None  # missing
    u = {"window": "weekly", "used_pct": 10, "resets": "Tue 9:03 AM", "seen_at": 1797559476.5}
    led.save_usage(u)
    assert led.load_usage() == u and stat.S_IMODE(os.stat(tmp_path / "usage.json").st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["usage.json"]  # no temp file left behind


import pytest  # noqa: E402


@pytest.mark.parametrize("text", ["not json", "[1]", '{"window": "weekly"}', '{"window": "weekly", "used_pct": 101, '
                                  '"resets": null, "seen_at": 1}', '{"window": "weekly", "used_pct": true, '
                                  '"resets": null, "seen_at": 1}', '{"window": 3, "used_pct": 5, "resets": null, '
                                  '"seen_at": 1}'])
def test_a_bad_usage_json_is_none(tmp_path, text):
    from parachute.ledger import Ledger
    led = Ledger(str(tmp_path / "ledger.jsonl"))
    led.usage_path.write_text(text)
    assert led.load_usage() is None
