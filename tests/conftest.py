import os

import pytest

from parachute import keyboard


@pytest.fixture(autouse=True)
def no_real_keyboard(monkeypatch):
    """Once the helper is installed, its real socket types real keys into the front app: never reach it in tests.
    The guard test is test_keyboard.py::test_tests_never_use_the_real_keyboard_socket (conftest isn't collected)."""
    monkeypatch.setattr(keyboard, "SOCKET", f"/tmp/parachute-test-{os.getpid()}-missing.sock")
