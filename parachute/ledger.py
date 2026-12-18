"""Append-only usage ledger (JSON lines) and the `parachute report` sums. OWNER: task T4."""
import json
import os
import tempfile
import time
from datetime import date
from pathlib import Path


class Ledger:
    def __init__(self, path: str, now=time.time):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.now = now
        self.usage_path = self.path.parent / "usage.json"  # Skydive's last usage reading, kept across restarts

    def log(self, event: str, **fields) -> None:
        line = json.dumps({"ts": round(self.now(), 3), "event": event, **fields})
        with self.path.open("a") as f:
            f.write(line + "\n")
        print(line, flush=True)

    def load_usage(self) -> dict | None:
        """The last usage reading, or None if there is none or the file is bad (never raises)."""
        try:
            u = json.loads(self.usage_path.read_text())
            ok = (type(u) is dict and isinstance(u.get("window"), str) and type(u.get("used_pct")) is int
                  and 0 <= u["used_pct"] <= 100 and isinstance(u.get("resets"), (str, type(None)))
                  and type(u.get("seen_at")) in (int, float))
        except (OSError, ValueError):
            return None
        return {k: u[k] for k in ("window", "used_pct", "resets", "seen_at")} if ok else None

    def save_usage(self, usage: dict) -> None:
        """Atomic (temp file + rename), owner-only. A failed write loses nothing but this reading."""
        try:
            fd, tmp = tempfile.mkstemp(dir=self.usage_path.parent, prefix=".usage-")  # 0600
            with os.fdopen(fd, "w") as f:
                json.dump(usage, f)
            os.replace(tmp, self.usage_path)
        except OSError as e:
            print(f"ledger: couldn't save usage.json ({type(e).__name__})", flush=True)


def report(path: str, now: float | None = None) -> dict[str, dict[str, float]]:
    """Sums for 'today' (local date) and 'last 7 days'. Listening = mic seconds in and out of our sessions.
    Billed = session billed_s plus Skydive's mic outside our sessions (outside_min); saved = open_s - billed_s."""
    now = time.time() if now is None else now
    today = date.fromtimestamp(now)
    out = {k: {"sessions": 0, "open_min": 0.0, "listen_min": 0.0, "guard": 0, "false_triggers": 0,
                "commands": 0, "billed_min": 0.0, "saved_min": 0.0, "outside_min": 0.0}
           for k in ("today", "last 7 days")}
    path = Path(path).expanduser()
    lines = path.read_text().splitlines() if path.exists() else []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:  # a torn last line (crash mid-write) must not hide every stat
            continue
        buckets = [out["last 7 days"]] if now - e["ts"] < 7 * 86400 else []
        if date.fromtimestamp(e["ts"]) == today:
            buckets.append(out["today"])
        for b in buckets:
            match e["event"]:
                case "session_end":
                    b["sessions"] += 1
                    b["open_min"] += e["open_s"] / 60
                    b["listen_min"] += e["skydive_mic_s"] / 60
                    billed = e.get("billed_s", e["open_s"])  # older events lack billed_s: count nothing saved
                    b["billed_min"] += billed / 60
                    b["saved_min"] += (e["open_s"] - billed) / 60
                case "mic":
                    b["listen_min"] += e["s"] / 60
                    b["outside_min"] += e["s"] / 60
                    b["billed_min"] += e["s"] / 60
                case "command":
                    b["commands"] += 1
                case "guard":
                    b["guard"] += 1
                case "false_trigger":
                    b["false_triggers"] += 1
    return out
