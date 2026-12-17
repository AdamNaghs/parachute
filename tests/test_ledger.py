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
