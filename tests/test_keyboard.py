"""parachute.keyboard against a fake helper on a temporary Unix socket (never the real one)."""
import os
import shutil
import socket
import tempfile
import threading

import pytest

from parachute import keyboard

REAL_SOCKET = "/var/run/parachute-keyboard.sock"


def test_tests_never_use_the_real_keyboard_socket():
    """The helper is live on the dev Mac: a connection types real keys into the front app."""
    assert keyboard.SOCKET != REAL_SOCKET and not os.path.exists(keyboard.SOCKET)


@pytest.fixture
def server(monkeypatch):
    """A fake helper: replies from `replies` (request line -> reply line, None = never reply); records requests."""
    d = tempfile.mkdtemp(dir="/tmp")  # short path: macOS Unix socket paths max ~104 bytes
    path = os.path.join(d, "kb.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen()
    state = {"requests": [], "replies": {}, "stop": threading.Event()}

    def serve():
        while not state["stop"].is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                line = conn.makefile("r", encoding="utf-8").readline().rstrip("\n")
                state["requests"].append(line)
                reply = state["replies"].get(line, "OK")
                if reply is None:
                    state["stop"].wait(2)  # hold the connection open without replying
                else:
                    conn.sendall(reply.encode() + b"\n")
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    monkeypatch.setattr(keyboard, "SOCKET", path)
    yield state
    state["stop"].set()
    srv.close()
    shutil.rmtree(d, ignore_errors=True)


def test_ping_type_key(server):
    server["replies"]["PING"] = "OK ready"
    assert keyboard.ping() == "OK ready"
    keyboard.type_text("open Safari")
    keyboard.key("return")
    assert server["requests"] == ["PING", "TYPE open Safari", "KEY return"]


def test_long_text_is_sent_in_500_char_requests(server):
    keyboard.type_text("a" * 1001)
    assert [len(r) - len("TYPE ") for r in server["requests"]] == [500, 500, 1]


def test_err_reply_raises(server):
    server["replies"]["PING"] = "ERR driver_not_activated"
    with pytest.raises(RuntimeError, match="driver_not_activated"):
        keyboard.ping()


def test_timeout_raises(server, monkeypatch):
    monkeypatch.setattr(keyboard, "BASE_TIMEOUT_S", 0.2)
    server["replies"]["KEY return"] = None
    with pytest.raises(RuntimeError, match="didn't reply"):
        keyboard.key("return")


def test_missing_helper_says_how_to_install():
    with pytest.raises(RuntimeError, match="setup_keyboard.sh"):
        keyboard.ping()


def test_type_text_refuses_non_ascii_before_sending(server):
    for bad in ("line1\nKEY return", "café"):
        with pytest.raises(ValueError):
            keyboard.type_text(bad)
    assert server["requests"] == []


@pytest.mark.parametrize("raw, clean", [
    ("café", "cafe"),
    ("“Open” it’s", '"Open" it\'s'),
    ("Safari — then Mail – now", "Safari - then Mail - now"),
    ("wait…", "wait..."),
    ("open Safari \U0001F680", "open Safari"),
    ("  open\nSafari\t now \n", "open Safari now"),
    ("naïve résumé", "naive resume"),
    ("\U0001F680", ""),
])
def test_normalize(raw, clean):
    assert keyboard.normalize(raw) == clean
