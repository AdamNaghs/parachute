"""Client for parachute's virtual-keyboard helper (root, Karabiner DriverKit virtual HID; see helpers/keyboard.cpp).

Skydive's composer ignores synthetic CGEvents; only hardware-level key reports reach it (docs/DEVELOPMENT.md, Skydive facts).
Protocol: one request line per Unix-socket connection, one reply line back:
    PING -> OK ready | ERR <reason>
    TYPE <printable ASCII, max 500> -> OK | ERR unsupported_char <hex>
    KEY return|backspace -> OK
"""
import socket
import threading
import unicodedata

SOCKET = "/var/run/parachute-keyboard.sock"
MAX_CHARS = 500
BASE_TIMEOUT_S, PER_CHAR_S = 2.0, 0.04  # typing takes time on the helper's side
FIRST_TIMEOUT_S = 5.0  # the release helper checks a new client's signature once, ~1.3 s cold
NOT_RUNNING = "keyboard helper not running — choose Install keyboard helper… in Parachute's menu"
# Characters Whisper emits that NFKD doesn't fold to ASCII.
_FOLD = str.maketrans({"‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
                       "“": '"', "”": '"', "„": '"', "″": '"',
                       "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-",
                       "…": "..."})


def normalize(text: str) -> str:
    """Fold to the printable ASCII the helper can type: smart punctuation mapped, accents stripped,
    whitespace (including newlines) collapsed to single spaces, anything else dropped."""
    text = unicodedata.normalize("NFKD", text.translate(_FOLD))
    text = "".join(c if " " <= c <= "~" else " " if c.isspace() else "" for c in text)
    return " ".join(text.split())


_lock = threading.Lock()  # one request at a time: the menu's PING mustn't time out queued behind a long TYPE
_warm = False  # the helper has answered OK: its one slow signature check of this process is done


def _request(line: str, timeout_s: float) -> str:
    global _warm
    with _lock:
        timeout_s = timeout_s if _warm else max(timeout_s, FIRST_TIMEOUT_S)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout_s)
                s.connect(SOCKET)
                s.sendall(line.encode("ascii") + b"\n")
                reply = s.makefile("r", encoding="utf-8").readline().strip()
        except (FileNotFoundError, ConnectionRefusedError):
            raise RuntimeError(NOT_RUNNING) from None
        except TimeoutError:
            raise RuntimeError(f"keyboard helper didn't reply within {timeout_s:.1f} s") from None
        except OSError as e:  # incl. PermissionError on the socket: not an Accessibility problem
            raise RuntimeError(f"keyboard helper: {e.strerror or e}") from None
        if not reply.startswith("OK"):
            raise RuntimeError(f"keyboard helper: {reply or 'no reply'}")
        _warm = True
        return reply


def ping(timeout_s: float | None = None) -> str:
    """'OK ready' if the helper can type; RuntimeError otherwise."""
    return _request("PING", timeout_s or BASE_TIMEOUT_S)


def type_text(text: str) -> None:
    """Type printable ASCII (use normalize() first). A newline here would split the request, so it's refused."""
    if any(not " " <= c <= "~" for c in text):
        raise ValueError("type_text takes printable ASCII only; call keyboard.normalize() first")
    for i in range(0, len(text), MAX_CHARS):
        chunk = text[i:i + MAX_CHARS]
        _request(f"TYPE {chunk}", BASE_TIMEOUT_S + PER_CHAR_S * len(chunk))


def key(name: str) -> None:
    """Press a named key: "return", "backspace", or "paste" (Command-V, at the US V-key position)."""
    _request(f"KEY {name}", BASE_TIMEOUT_S)
