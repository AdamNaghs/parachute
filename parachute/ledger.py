"""Append-only usage ledger (JSON lines) and the `parachute report` sums. OWNER: task T4."""
import json
import time
from datetime import date
from pathlib import Path


class Ledger:
    def __init__(self, path: str, now=time.time):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.now = now

    def log(self, event: str, **fields) -> None:
        line = json.dumps({"ts": round(self.now(), 3), "event": event, **fields})
        with self.path.open("a") as f:
            f.write(line + "\n")
        print(line, flush=True)


def report(path: str, now: float | None = None) -> dict[str, dict[str, float]]:
    """Sums for 'today' (local date) and 'last 7 days'. Listening = mic seconds in and out of our sessions."""
    now = time.time() if now is None else now
    today = date.fromtimestamp(now)
    out = {k: {"sessions": 0, "open_min": 0.0, "listen_min": 0.0, "guard": 0, "false_triggers": 0}
           for k in ("today", "last 7 days")}
    path = Path(path).expanduser()
    lines = path.read_text().splitlines() if path.exists() else []
    for line in lines:
        e = json.loads(line)
        buckets = [out["last 7 days"]] if now - e["ts"] < 7 * 86400 else []
        if date.fromtimestamp(e["ts"]) == today:
            buckets.append(out["today"])
        for b in buckets:
            match e["event"]:
                case "session_end":
                    b["sessions"] += 1
                    b["open_min"] += e["open_s"] / 60
                    b["listen_min"] += e["skydive_mic_s"] / 60
                case "mic":
                    b["listen_min"] += e["s"] / 60
                case "guard":
                    b["guard"] += 1
                case "false_trigger":
                    b["false_triggers"] += 1
    return out
