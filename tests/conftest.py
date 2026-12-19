import os

import pytest

from parachute import clipboard, keyboard, skydive


@pytest.fixture(autouse=True)
def no_real_keyboard(monkeypatch):
    """Once the helper is installed, its real socket types real keys into the front app: never reach it in tests.
    The guard test is test_keyboard.py::test_tests_never_use_the_real_keyboard_socket (conftest isn't collected)."""
    monkeypatch.setattr(keyboard, "SOCKET", f"/tmp/parachute-test-{os.getpid()}-missing.sock")
    monkeypatch.setattr(keyboard, "_warm", False)  # each test starts with a helper that hasn't answered yet


class FakeItem:
    def __init__(self, data: dict):
        self.data = dict(data)

    def types(self):
        return list(self.data)

    def dataForType_(self, t):
        return self.data.get(t)


class FakePasteboard:
    """Stands in for NSPasteboard.generalPasteboard(). Values are bytes, as NSData would be. `log` records calls."""

    def __init__(self):
        self.items, self.count, self.log, self.options = [], 0, [], []

    def seed(self, *items: dict):
        self.items = [FakeItem(d) for d in items]

    def text(self):
        return (self.items[0].data.get("public.utf8-plain-text") or b"").decode() if self.items else ""

    def pasteboardItems(self):
        return list(self.items)

    def changeCount(self):
        return self.count

    def clearContents(self):
        self.items, self.count = [], self.count + 1
        self.log.append("clipboard_clear")

    def prepareForNewContentsWithOptions_(self, options):
        self.items, self.count = [], self.count + 1
        self.options.append(options)

    def setString_forType_(self, s, t):
        self._set(t, s.encode())
        self.log.append("clipboard_write")

    def setData_forType_(self, d, t):
        self._set(t, bytes(d))

    def _set(self, t, d):
        if not self.items:
            self.items.append(FakeItem({}))
        self.items[0].data[t] = d

    def writeObjects_(self, objs):  # real NSPasteboardItems built by clipboard._item
        self.items = [FakeItem({str(t): bytes(o.dataForType_(t)) for t in o.types()}) for o in objs]
        self.log.append("clipboard_restore")


@pytest.fixture(autouse=True)
def fake_pasteboard(monkeypatch):
    """The general pasteboard is the user's clipboard: tests only ever see this fake. The guard test is
    test_clipboard.py::test_tests_never_reach_the_real_pasteboard."""
    pb = FakePasteboard()
    monkeypatch.setattr(clipboard, "_pasteboard", lambda: pb)
    monkeypatch.setattr(clipboard, "NSPasteboard", None)  # any other route to generalPasteboard() fails loudly
    return pb


@pytest.fixture(autouse=True)
def no_real_skydive(monkeypatch):
    """Every Skydive lookup (AX roots, on-screen windows, is_running, quit) starts at _apps(): tests must fake
    what they read. Live Skydive state made a test flaky (T14)."""
    def real_lookup(*a):
        pytest.fail("a test reached the real Skydive (skydive._apps); fake _windows/_ax_rows/is_running instead")
    monkeypatch.setattr(skydive, "_apps", real_lookup)
    monkeypatch.setattr(skydive, "_keyboard_pid", lambda: pytest.fail("a test read the real keyboard focus (AX)"))
    monkeypatch.setattr(skydive, "_frontmost_pid", lambda: pytest.fail("a test read the real frontmost app (NSWorkspace)"))
    monkeypatch.setattr(skydive, "capturing", lambda: pytest.fail("a test read the real capture signal (micwatch)"))
    # P5: the window server and Skydive's menu bar icon (AX) too; each test fakes what it reads or presses
    monkeypatch.setattr(skydive.Quartz, "CGWindowListCopyWindowInfo",
                        lambda *a: pytest.fail("a test read the real window list (CGWindowListCopyWindowInfo)"))
    monkeypatch.setattr(skydive, "launcher_on_screen", lambda: pytest.fail("a test read the real window list"))
    monkeypatch.setattr(skydive, "_status_item", lambda: pytest.fail("a test read Skydive's real AXExtrasMenuBar"))
    monkeypatch.setattr(skydive, "_press_status_item", lambda *a: pytest.fail("a test pressed Skydive's real icon"))


@pytest.fixture(autouse=True)
def no_live_config(monkeypatch):
    """config.debug() reads the config the last Controller registered: start each test with none (debug off)."""
    from parachute import config
    monkeypatch.setattr(config, "_live", None)


@pytest.fixture
def debug_on(monkeypatch):
    """A live config with log.debug on, as the menu item sets it; returns it so a test can turn it off mid-run."""
    from parachute import config
    cfg = config.Config()
    cfg.log.debug = True
    monkeypatch.setattr(config, "_live", cfg)
    return cfg
