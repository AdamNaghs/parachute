import os

import pytest

from parachute import keyboard

REAL_SOCKET = "/var/run/parachute-keyboard.sock"


@pytest.fixture(autouse=True)
def no_real_keyboard(monkeypatch):
    """Once the helper is installed, its real socket types real keys into the front app: never reach it in tests."""
    monkeypatch.setattr(keyboard, "SOCKET", f"/tmp/parachute-test-{os.getpid()}-missing.sock")


def test_tests_never_use_the_real_keyboard_socket():
    assert keyboard.SOCKET != REAL_SOCKET and not os.path.exists(keyboard.SOCKET)
