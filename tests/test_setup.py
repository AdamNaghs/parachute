"""parachute.setup with a fake System: never real osascript, admin prompts, TCC, SMAppService or the helper socket."""
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from parachute import config, keyboard, setup
from parachute.setup import AUTHORIZED, CANCELLED, LOGIN_APPROVAL, LOGIN_ENABLED, NOT_DETERMINED

TEAM, USER = "ABCDE12345", "adam"
RESTRICTED, DENIED = 1, 2  # AVAuthorizationStatus


@pytest.fixture(autouse=True)
def tmp_home(tmp_path, monkeypatch):
    """The login marker goes next to a temporary config.toml, never into the real ~/.parachute."""
    monkeypatch.setattr(config, "HOME_CONFIG", tmp_path / "home" / "config.toml")


HIDDEN = dict.fromkeys(["ax", "mic", "install", "installing", "unsigned", "uninstall", "uninstalling", "login"])


class FakeSystem:
    def __init__(self, trusted=True, mic=AUTHORIZED, helper=True, login=0, out="EXIT:0", err=""):
        self.is_trusted, self.mic_status, self.helper, self.status = trusted, mic, helper, login
        self.out, self.err, self.calls = out, err, []
        self.after_register, self.driver, self.spawns = LOGIN_ENABLED, False, True

    def trusted(self):
        return self.is_trusted

    def ask_trust(self):
        self.calls.append("ask_trust")

    def mic(self):
        return self.mic_status

    def ask_mic(self):
        self.calls.append("ask_mic")

    def ping(self, timeout_s=None):
        self.calls.append(("ping", timeout_s))
        return self.helper

    def driver_approved(self):
        self.calls.append("driver_approved")
        return self.driver

    def login(self):
        return self.status

    def set_login(self, on):
        self.calls.append(("set_login", on))
        self.status = self.after_register if on else 0

    def open_login_items(self):
        self.calls.append("open_login_items")

    def run(self, argv):
        self.calls.append(("run", argv))
        return self.out, self.err

    def open(self, *args):
        self.calls.append(("open", *args))

    def relaunch(self):
        self.calls.append("relaunch")
        return self.spawns


def make(team=TEAM, ping=True, login=False, relaunch=False, typed=True, **system):
    s = setup.Setup(FakeSystem(**system), team, USER, helper=ping, login=login, relaunch=relaunch,
                    typed=lambda: typed)  # tests switch delivery by replacing s.typed
    s.spawn = lambda fn, *args: fn(*args)  # jobs run inline
    s.make_window = FakeWindow  # never AppKit
    return s


def pings(s):
    return [c for c in s.sys.calls if c[0] == "ping"]


def test_items_appear_while_something_is_missing_and_go_once_fixed(capsys):
    s = make(trusted=False, mic=NOT_DETERMINED, helper=False)
    s.poll(0)
    assert s.needs() == ["Accessibility", "Microphone", "keyboard helper"]
    assert s.view() == {**HIDDEN, "ax": "Allow Accessibility…", "mic": "Allow Microphone…",
                        "install": "Install keyboard helper…"}
    s.sys.is_trusted, s.sys.mic_status, s.sys.helper = True, AUTHORIZED, True
    s.poll(3)
    assert s.needs() == []
    assert s.view() == {**HIDDEN, "uninstall": "Uninstall keyboard helper…"}
    s.poll(6)
    assert capsys.readouterr().out.splitlines() == [  # logged on change only
        "setup: needs Accessibility, Microphone, keyboard helper", "setup: needs nothing"]


def test_an_unsigned_build_never_runs_setup():
    s = make(team=None, helper=False)
    s.poll(0)
    assert s.view() == {**HIDDEN, "unsigned": "Install needs a signed build"}
    s.install()
    assert s.job is None and not [c for c in s.sys.calls if c[0] == "run"]
    s.sys.helper = True
    s.poll(3)
    assert s.view() == HIDDEN  # the scripts aren't bundled outside a signed build: no uninstall either


def test_a_dry_run_never_pings_the_helper():
    s = make(ping=False)
    s.poll(0)
    assert s.helper is None and pings(s) == [] and s.needs() == []


def test_ping_first_at_start_then_every_poll_while_missing_and_every_minute_once_working():
    s = make(helper=True)
    s.sys.helper = False
    for now in (0, 3, 6):
        s.poll(now)
    assert len(pings(s)) == 3  # the first one is the warm-up: keyboard gives a first call 5 s
    s.sys.helper = True
    s.poll(9)
    s.poll(12)
    s.poll(9 + setup.OK_PING_S)
    assert len(pings(s)) == 5


def test_accessibility_asks_then_opens_the_pane():
    s = make(trusted=False, ping=False)
    s.poll(0)
    s.allow_accessibility()
    assert s.sys.calls == ["ask_trust", ("open", setup.PRIVACY + "Accessibility")]


@pytest.mark.parametrize("status, call", [(NOT_DETERMINED, "ask_mic"), (2, ("open", setup.PRIVACY + "Microphone"))])
def test_microphone_asks_once_then_sends_you_to_settings(status, call):
    s = make(mic=status)
    s.poll(0)
    s.allow_microphone()
    assert s.sys.calls[-1] == call


def test_admin_argv_keeps_the_script_constant_and_every_word_in_argv():
    path = "/Users/a b/Adam's Apps/Parachute.app/x $(touch pwned)"
    argv = setup.admin_argv(setup.PROMPTS["install"], [path, "--user", "o'neil"])
    assert argv[0] == "/usr/bin/osascript"
    script = argv[1:-4]
    assert script[::2] == ["-e"] * (len(script) // 2) and "\n".join(script[1::2]) == setup.ADMIN_SCRIPT
    assert argv[-4:] == [setup.PROMPTS["install"], path, "--user", "o'neil"]
    assert "quoted form of (item i of argv)" in setup.ADMIN_SCRIPT and "repeat with i from 2" in setup.ADMIN_SCRIPT


def test_quoted_words_reach_the_command_unchanged():
    """What ADMIN_SCRIPT hands /bin/sh: the PATH prefix, then each word in AppleScript's `quoted form of`
    ('…' with each ' as '\\'')."""
    words = ["/usr/bin/printf", r"[%s]\n", "/Users/a b/Adam's dir/x $(touch pwned)", "--user", "o'neil"]
    quoted = ["'" + w.replace("'", "'\\''") + "'" for w in words]
    out = subprocess.run(["/bin/sh", "-c", " ".join(["PATH=/usr/bin:/bin:/usr/sbin:/sbin", *quoted])],
                         capture_output=True, text=True, check=True).stdout
    assert out.splitlines() == [f"[{w}]" for w in words[2:]]


@pytest.mark.parametrize("out, err, parsed", [
    ("EXIT:0\n", "", (0, "")),
    ("1/6 checking\r2/6 driver\rApprove it in System Settings\rEXIT:2\n", "", (2, "Approve it in System Settings")),
    ("step\nthe binary is not parachute's helper\nEXIT:1", "", (1, "the binary is not parachute's helper")),
    ("User canceled.\nEXIT:-128\n", "", (CANCELLED, "User canceled.")),
    ("", "0:12: syntax error: A identifier can't go after this identifier. (-2740)\n",
     (1, "0:12: syntax error: A identifier can't go after this identifier. (-2740)")),
    ("EXIT:zero\n", "", (1, "osascript failed")),
    ("", "", (1, "osascript failed")),
])
def test_parse(out, err, parsed):
    assert setup.parse(out, err) == parsed


@pytest.mark.parametrize("job, out, helper, shown", [
    ("install", "1/6 …\nDone.\nEXIT:0", True, None),
    ("install", "User canceled.\nEXIT:-128", False, None),
    ("install", "2/6 …\nApprove it, then run setup again\nEXIT:2", False,
     (*setup.APPROVE, "Open System Settings", [setup.DRIVER_PANE])),
    ("install", "curl: (6) Could not resolve host\nkeyboard setup failed while downloading (exit 6)\nEXIT:1", False,
     ("Keyboard helper not installed", "keyboard setup failed while downloading (exit 6)", "Show log",
      ["-t", str(config.LOG)])),
    ("uninstall", "Removing …\nDone.\nEXIT:0", False, None),
    ("uninstall", "User canceled.\nEXIT:-128", True, None),
    ("uninstall", "the Karabiner driver extension was not deactivated\nEXIT:1", True,
     ("Keyboard helper not uninstalled", "the Karabiner driver extension was not deactivated", "Show log",
      ["-t", str(config.LOG)])),
])
def test_every_exit_code_and_cancel(job, out, helper, shown, capsys):
    s = make(helper=True, out=out)
    s.helper = job == "uninstall"  # install is offered only while the helper is missing, uninstall once it works
    seen = []
    s.spawn = lambda fn, *args: seen.append(s.view()[f"{job}ing"]) or fn(*args)
    s.sys.helper = True  # the warm-up ping after a good install answers
    (s.install if job == "install" else s.uninstall)()
    run = [c for c in s.sys.calls if c[0] == "run"]
    script = [setup.SETUP_SH, "--binary", setup.HELPER, "--team", TEAM, "--user", USER] if job == "install" \
        else [setup.UNINSTALL_SH, "--user", USER]
    assert run == [("run", setup.admin_argv(setup.PROMPTS[job], script))]
    assert seen == [f"{job.capitalize()}ing keyboard helper…"]  # the menu says so while osascript runs
    assert s.job is None and s.helper is helper
    assert setup.outcome(*s.done) == shown
    if job == "install" and helper:
        assert pings(s) == [("ping", keyboard.FIRST_TIMEOUT_S)]  # setup restarted the helper: a cold check again
    assert f"setup: {job} exit" in capsys.readouterr().out  # the whole output goes to the log for Show log
    view = s.view()
    assert (view["install"], view["uninstall"]) == (
        (None, "Uninstall keyboard helper…") if helper else ("Install keyboard helper…", None))


def test_osascript_missing_is_a_reason_not_a_crash():
    s = make(helper=True)
    s.helper = False

    def run(argv):
        raise FileNotFoundError(2, "No such file or directory")
    s.sys.run = run
    s.install()
    assert s.done == ("install", 1, "[Errno 2] No such file or directory", False) and s.job is None


def test_one_job_at_a_time_and_no_ping_meanwhile():
    s = make(helper=True)
    s.helper, started = False, []
    s.spawn = lambda fn, *args: started.append(args)
    s.install()
    s.install()
    s.uninstall()
    s.poll(0)
    assert started == [("install", started[0][1], False)] and pings(s) == []
    assert s.view()["installing"] == "Installing keyboard helper…" and s.view()["install"] is None


@pytest.mark.parametrize("before, after_register, checked, calls", [
    (0, LOGIN_ENABLED, True, [("set_login", True)]),
    (LOGIN_ENABLED, None, False, [("set_login", False)]),
    (0, LOGIN_APPROVAL, False, [("set_login", True), "open_login_items"]),
    (LOGIN_APPROVAL, LOGIN_APPROVAL, False, [("set_login", True), "open_login_items"]),  # still waiting: settings
])
def test_open_at_login(before, after_register, checked, calls):
    s = make(login=True)
    s.sys.status, s.sys.after_register = before, after_register
    s.poll(0)
    assert s.view()["login"] is (before == LOGIN_ENABLED)
    s.sys.calls.clear()
    s.toggle_login()
    assert s.sys.calls == calls and s.view()["login"] is checked


def test_open_at_login_is_hidden_outside_the_bundle_and_in_a_dry_run():
    s = make(login=False)
    s.poll(0)
    assert s.view()["login"] is None and s.login is None


HEADER = ("--- com.apple.system_extension.driver_extension (Go to 'System Settings > General > Login Items & "
          "Extensions > Driver Extensions' to modify these system extension(s))\n"
          "enabled\tactive\tteamID\tbundleID (version)\tname\t[state]\n")
KARABINER = ("*\t*\tG43BCU2T37\torg.pqrs.Karabiner-DriverKit-VirtualHIDDevice (1.8.0/1.8.0)\t"
             "org.pqrs.Karabiner-DriverKit-VirtualHIDDevice\t[activated enabled]")  # captured on the dev Mac


@pytest.mark.parametrize("listing, enabled", [
    ("1 extension(s)\n" + HEADER + KARABINER + "\n", True),
    (HEADER + KARABINER.replace("*\t*", "\t*").replace("[activated enabled]", "[activated waiting for user]"), False),
    (HEADER + KARABINER.replace("[activated enabled]", "[activated disabled]"), False),
    (HEADER + KARABINER.replace("[activated enabled]", "[terminated waiting to uninstall on reboot]") + "\n"
     + KARABINER, True),  # an old copy on its way out, and the approved one
    ("0 extension(s)\n", False),  # absent
    (HEADER + KARABINER.replace("G43BCU2T37", "ABCDE12345"), False),  # the same bundle ID from another team
    (HEADER + KARABINER.replace("\t", " "), False),  # garbled: no tabs
    (KARABINER[:60], False),  # truncated
    ("", False),
])
def test_driver_enabled_reads_only_karabiners_activated_enabled_row(listing, enabled):
    assert setup.driver_enabled(listing) is enabled


def runs(s):
    return [c for c in s.sys.calls if c[0] == "run"]


def test_approval_after_exit_2_finishes_the_install_by_itself(capsys):
    s = make(out="2/6 driver\nApprove it, then run setup again\nEXIT:2", helper=False)
    s.poll(0)
    s.install()  # from the menu
    assert s.waiting and s.needs() == [setup.APPROVE_NEEDED] and s.armed
    s.poll(3)  # not approved yet
    assert len(runs(s)) == 1
    s.sys.driver, s.sys.out, s.sys.helper = True, "Done.\nEXIT:0", True
    s.poll(6)  # approved: the poller runs setup again; its password prompt is the confirmation
    assert len(runs(s)) == 2 and s.done[:2] == ("install", 0) and not s.waiting
    assert s.needs() == [] and "finishing the install" in capsys.readouterr().out


def test_the_automatic_finish_runs_once_per_approval():
    s = make(out="EXIT:2", helper=False)
    s.poll(0)
    s.install()
    s.sys.driver = True
    s.poll(3)  # approved: one automatic run, which exits 2 again
    assert len(runs(s)) == 2 and s.waiting and not s.armed
    for now in (6, 9, 12):
        s.poll(now)
    assert len(runs(s)) == 2  # no second password prompt for the same approval
    assert s.needs() == ["keyboard helper"] and s.view()["install"] == "Finish installing keyboard helper…"
    s.sys.driver = False
    s.poll(15)  # the driver turned off again ...
    s.sys.driver, s.sys.out, s.sys.helper = True, "Done.\nEXIT:0", True
    s.poll(18)  # ... and on: a new approval, so one more automatic run
    assert len(runs(s)) == 3 and not s.waiting and s.needs() == []


@pytest.mark.parametrize("out", ["User canceled.\nEXIT:-128", "no network\nEXIT:1"])
def test_a_failed_automatic_finish_leaves_it_to_the_menu(out):
    s = make(out="EXIT:2", helper=False)
    s.poll(0)
    s.install()
    s.sys.driver, s.sys.out = True, out
    s.poll(3)
    for now in (6, 9):
        s.poll(now)
    assert len(runs(s)) == 2 and s.waiting and s.view()["install"] == "Finish installing keyboard helper…"


def test_cancel_keeps_waiting_for_approval():
    s = make(out="EXIT:2", helper=False)
    s.poll(0)
    s.install()
    s.sys.out = "User canceled.\nEXIT:-128"
    s.install()
    assert s.waiting and s.needs() == [setup.APPROVE_NEEDED]


# the first-run guide: the menubar's timer calls step() and do(); these drive them the same way


class FakeWindow:
    """Stands in for setup.SetupWindow, never AppKit. Closing it tells Setup, as windowWillClose_ does."""

    def __init__(self, s):
        self.s, self.shown, self.open, self.relaunched, self.updates = s, 0, True, [], 0

    def show(self, relaunched=False):
        self.shown += 1
        self.relaunched.append(relaunched)

    def update(self):
        self.updates += 1

    def close(self):
        self.open = False
        self.s.closed()


def tick(s):
    """One menu timer tick: the action step() returned, after doing it (the menu itself does "relaunch")."""
    action = s.step()
    if action:
        s.do(action)
    return action


def notice(s):
    """Accessibility was just granted: a tick that only says RESTARTING, then the one RESTART_NOTICE_S later."""
    s.clock = lambda: 100.0
    assert s.step() is None and {r.key: r.status for r in s.rows()}["ax"] == setup.RESTARTING
    s.clock = lambda: 100.0 + setup.RESTART_NOTICE_S
    return tick(s)


def set_logins(s):
    return [c for c in s.sys.calls if c[0] == "set_login"]


@pytest.mark.parametrize("system", [dict(trusted=False), dict(mic=NOT_DETERMINED), dict(mic=DENIED),
                                    dict(helper=False)])
def test_the_first_run_opens_the_window_once_after_the_first_poll(system):
    s = make(**system)
    assert s.step() is None  # nothing before the first poll
    s.poll(0)
    assert tick(s) == "window" and s.win.shown == 1 and tick(s) is None
    s.poll(3)
    assert tick(s) is None and s.win.shown == 1


def test_nothing_missing_opens_no_window_unless_open_at_login_was_never_answered():
    s = make()
    s.poll(0)
    assert s.step() is None
    t = make(login=True)
    t.poll(0)
    assert tick(t) == "window" and t.login_default()  # the toggle: on by default
    u = make(login=True)
    u.sys.status = LOGIN_ENABLED
    u.poll(0)
    assert u.step() is None


@pytest.mark.parametrize("team, ping", [(None, True), (TEAM, False)])
def test_an_unsigned_build_or_a_dry_run_never_opens_the_window_by_itself(team, ping):
    s = make(team=team, ping=ping, login=ping, trusted=False, mic=DENIED, helper=False)
    for now in (0, 3, 6):
        s.poll(now)
        assert s.step() is None
    assert s.win is None and runs(s) == [] and not {"ask_trust", "ask_mic"} & set(s.sys.calls)
    install = s.rows()[2]
    assert (install.button, install.enabled) == ("Install…", False)  # from the menu too: as the menu, never


def test_the_window_texts_are_the_mockups_with_the_wake_word(monkeypatch):
    assert setup.subtitle("jarvis") == ("Parachute keeps Skydive off until you say “Jarvis”.\n"
                                        "Two permissions and you're done.")
    assert setup.tip("jarvis") == ("How to talk to it:", " say “Jarvis”, wait for the chime, then say your command.")
    s = make(login=True)
    assert [(r.title, r.text) for r in s.rows()] == [
        ("Microphone", "Hears the wake word. Audio never leaves your Mac."),
        ("Accessibility", "Opens Skydive and presses its buttons. Parachute restarts itself once you allow it."),
        ("Keyboard helper", "Lets Parachute type commands you say in one breath. Asks for your admin password."),
        ("Open at login", "")]
    cfg = config.Config()
    cfg.wake.word = "hey jarvis"
    monkeypatch.setattr(config, "_live", cfg)  # the running config, renamed from the menu
    assert s.word() == "hey jarvis"


def marks(s):
    return [(r.key, r.mark, r.status, r.button) for r in s.rows()]


def test_rows_tick_off_as_permissions_come_in_and_done_needs_microphone_and_accessibility():
    s = make(login=True, trusted=False, mic=NOT_DETERMINED, helper=False)
    s.poll(0)
    assert marks(s) == [("mic", "1", None, "Allow…"), ("ax", "2", None, "Allow…"),
                        ("helper", "3", None, "Install…"), ("login", "+", None, None)]
    assert not s.can_finish() and s.default_button() == "mic" and s.steps_left() == 3
    s.sys.mic_status = AUTHORIZED
    s.tick()  # the window's 1 s timer
    assert marks(s)[0] == ("mic", "✓", "Allowed", None) and not s.can_finish() and s.default_button() == "ax"
    s.sys.is_trusted = True
    s.tick()
    assert marks(s)[1] == ("ax", "✓", "Allowed", None) and s.can_finish() and s.default_button() == "helper"
    assert s.steps_left() == 1  # Typed: the helper is still the next step, but Done works
    s.helper = True
    assert marks(s)[2] == ("helper", "✓", "Installed", None) and s.steps_left() == 0


def test_the_keyboard_helper_row_is_optional_in_voice_and_a_required_step_in_typed():
    s = voice(trusted=False, mic=DENIED, helper=False)
    s.poll(0)
    helper = s.rows()[2]
    assert (helper.mark, helper.badge, helper.button) == ("+", "Optional", "Install…") and s.steps_left() == 2
    s.typed = lambda: True
    helper = s.rows()[2]
    assert (helper.mark, helper.badge) == ("3", None) and s.steps_left() == 3
    s.typed = lambda: False
    s.sys.mic_status, s.sys.is_trusted = AUTHORIZED, True
    s.tick()
    assert s.steps_left() == 0 and s.can_finish() and s.default_button() == "done"  # never the optional Install…


def returns(s):
    """The one button Return presses; Escape stays on Later."""
    keys = s.key_equivalents()
    assert list(keys.values()).count("\r") == 1 and keys["later"] == "\x1b"
    return next(key for key, k in keys.items() if k == "\r")


@pytest.mark.parametrize("typed", [True, False])
def test_return_presses_the_next_step_then_done(typed):
    s = make(trusted=False, mic=DENIED, helper=False, typed=typed)
    s.poll(0)
    assert returns(s) == "mic"
    s.sys.mic_status = AUTHORIZED
    s.tick()
    assert returns(s) == "ax"  # Allow… while Accessibility is missing
    s.sys.is_trusted = True
    s.tick()
    assert returns(s) == ("helper" if typed else "done")  # Voice: the optional Install… never takes Return
    s.job = "install"  # Typed: no Install… button while it runs, so Done
    assert returns(s) == "done"
    s.job, s.helper = None, True
    assert returns(s) == "done"


def test_an_unsigned_typed_build_gives_return_to_done():
    s = make(team=None, helper=False)
    s.poll(0)
    assert not s.rows()[2].enabled and returns(s) == "done"


def test_the_window_icon_is_the_packages_icns(monkeypatch):
    assert setup.APP_ICON == Path(setup.__file__).parent / "assets" / "parachute.icns" and setup.APP_ICON.exists()
    asked = []

    class Spy:
        @classmethod
        def alloc(cls):
            return cls()

        def initWithContentsOfFile_(self, path):
            asked.append(path)
            return "icon"
    monkeypatch.setattr(setup, "NSImage", Spy)
    assert setup.app_icon() == "icon" and asked == [str(setup.APP_ICON)]


def test_the_window_timer_reads_accessibility_and_microphone_without_prompting():
    s = make(trusted=False, mic=DENIED, helper=False)
    s.poll(0)
    before = list(s.sys.calls)
    for _ in range(5):
        s.tick()
    assert s.sys.calls == before  # no prompt, pane, ping, driver check or osascript


@pytest.mark.parametrize("key, mic, calls", [
    ("mic", NOT_DETERMINED, ["ask_mic"]), ("mic", DENIED, [("open", setup.PRIVACY + "Microphone")]),
    ("ax", AUTHORIZED, ["ask_trust", ("open", setup.PRIVACY + "Accessibility")])])
def test_allow_runs_todays_prompt_and_pane(key, mic, calls):
    s = make(trusted=False, mic=mic)
    s.poll(0)
    n = len(s.sys.calls)
    s.press(key)
    assert s.sys.calls[n:] == calls


def test_install_runs_todays_install_and_its_row_follows_it_to_the_approval_and_back():
    s = make(helper=False, out="2/6 driver\nApprove it, then run setup again\nEXIT:2")
    s.poll(0)
    tick(s)  # the window
    s.press("helper")
    assert runs(s) == [("run", setup.admin_argv(setup.PROMPTS["install"], [
        setup.SETUP_SH, "--binary", setup.HELPER, "--team", TEAM, "--user", USER]))]
    assert setup.outcome(*s.done) == (*setup.GUIDE_APPROVE, None, [setup.DRIVER_PANE])  # the pane opens first
    assert marks(s)[2] == ("helper", "3", "Waiting for approval", None)
    s.job = "install"
    assert marks(s)[2] == ("helper", "3", "Installing…", None)
    s.job = None
    s.sys.driver, s.sys.out, s.sys.helper = True, "Done.\nEXIT:0", True
    s.poll(3)  # approved: the install finishes by itself
    assert len(runs(s)) == 2 and marks(s)[2] == ("helper", "✓", "Installed", None)


@pytest.mark.parametrize("out", ["User canceled.\nEXIT:-128", "no network\nEXIT:1"])
def test_a_cancelled_or_failed_install_leaves_the_window_open_with_install_again(out):
    s = make(helper=False, out=out)
    s.poll(0)
    tick(s)
    s.press("helper")
    install = s.rows()[2]
    assert s.win.open and (install.status, install.button, install.enabled) == (None, "Install…", True)


def test_later_only_closes_and_the_window_returns_next_launch():
    s = make(login=True, trusted=False, helper=False)
    s.poll(0)
    tick(s)
    win = s.win
    s.later()
    assert not win.open and s.win is None and set_logins(s) == [] and not s.marker.exists()
    for now in (3, 6):  # nothing more this launch
        s.poll(now)
        assert tick(s) is None
    assert runs(s) == [] and not {"ask_trust", "ask_mic"} & set(s.sys.calls)
    again = make(login=True, trusted=False, helper=False)  # the next launch, same HOME
    again.poll(0)
    assert tick(again) == "window" and again.login_default()


@pytest.mark.parametrize("on", [True, False])
def test_done_applies_and_records_the_login_toggle_then_closes(on):
    s = make(login=True)
    s.poll(0)
    tick(s)
    win = s.win
    s.finish(on)
    assert s.marker.read_text() == ("yes\n" if on else "no\n") and set_logins(s) == ([("set_login", True)] if on else [])
    assert not win.open and s.win is None
    again = make(login=True)  # the next launch: asked once ever, and the toggle shows it as it is
    again.sys.status = LOGIN_ENABLED if on else 0
    again.poll(0)
    assert again.step() is None and again.login_default() is on


def test_done_turns_open_at_login_off_and_never_registers_twice():
    s = make(login=True)
    s.sys.status = LOGIN_ENABLED
    s.poll(0)
    s.show_window()
    s.finish(True)
    assert set_logins(s) == []  # already on: nothing to apply
    t = make(login=True)
    t.sys.status = LOGIN_ENABLED
    t.poll(0)
    t.show_window()
    t.finish(False)
    assert set_logins(t) == [("set_login", False)] and t.marker.read_text() == "no\n"


def test_done_does_nothing_until_microphone_and_accessibility_are_allowed():
    s = make(login=True, mic=DENIED)
    s.poll(0)
    tick(s)
    s.finish(True)
    assert s.win.open and not s.marker.exists() and set_logins(s) == []


def test_without_the_login_toggle_done_records_nothing():
    s = make(trusted=False)
    s.poll(0)
    tick(s)
    assert [r.key for r in s.rows()] == ["mic", "ax", "helper"]
    s.sys.is_trusted = True
    s.tick()
    s.finish(None)
    assert s.win is None and not s.marker.exists() and set_logins(s) == []


def test_open_at_login_failing_or_waiting_logs_and_never_opens_settings(capsys):
    s = make(login=True)
    s.sys.after_register = LOGIN_APPROVAL
    s.poll(0)
    tick(s)
    s.finish(True)
    assert "open_login_items" not in s.sys.calls and "waits for approval" in capsys.readouterr().out

    def broken(on):
        raise ValueError("Operation not permitted")
    t = make(login=True)
    t.sys.set_login = broken
    t.poll(0)
    tick(t)
    t.finish(True)
    assert "Open at login failed: Operation not permitted" in capsys.readouterr().out and t.win is None


def test_show_window_opens_one_window_then_brings_it_to_the_front():
    s = make()  # nothing missing: only the menu's Finish Setup… opens it
    s.poll(0)
    assert s.step() is None
    s.show_window()
    first = s.win
    s.show_window()
    assert s.win is first and first.shown == 2
    s.later()
    s.show_window()
    assert s.win is not first and not first.open and s.win.shown == 1


# P1c: a process that gains Accessibility stays blind to other apps until relaunched


def app(**system):
    """The signed app, not a dry run: it may relaunch."""
    return make(relaunch=True, **system)


def test_gaining_accessibility_relaunches_once_and_never_again_in_this_process(capsys):
    s = app(trusted=False)
    s.poll(0)
    assert tick(s) == "window"
    s.later()  # the menu's Allow Accessibility… counts the same
    s.sys.is_trusted = True
    s.poll(3)
    assert notice(s) == "relaunch" and s.relaunch_now() and s.sys.calls.count("relaunch") == 1
    assert "setup: relaunching to apply Accessibility" in capsys.readouterr().out
    for now in (6, 9):
        s.poll(now)
        assert s.step() is None
    s.sys.is_trusted = False  # revoked and granted again: still never a second relaunch in this process
    s.poll(12)
    s.sys.is_trusted = True
    s.poll(15)
    assert s.step() is None and s.sys.calls.count("relaunch") == 1


def test_the_window_sees_accessibility_first_and_the_relaunch_reopens_it():
    s = app(trusted=False, helper=False)
    s.poll(0)
    tick(s)
    s.press("ax")
    s.sys.is_trusted = True
    s.tick()  # the window's timer, before the next poll
    assert notice(s) == "relaunch" and s.relaunch_now() and float(s.guide_marker.read_text()) > 0
    s.win.close()  # the window closing as the app quits keeps the marker for the new process
    assert s.guide_marker.exists()
    new = app(helper=False)  # the new process: same HOME, trusted from the start
    new.poll(0)
    assert tick(new) == "window" and marks(new)[:2] == [("mic", "✓", "Allowed", None), ("ax", "✓", "Allowed", None)]
    assert new.step() is None  # no second relaunch
    new.later()
    assert not new.guide_marker.exists()


def test_a_process_that_starts_trusted_never_relaunches():
    s = app(helper=False)
    for now in (0, 3, 6):
        s.poll(now)
    assert tick(s) == "window" and s.step() is None and "relaunch" not in s.sys.calls


@pytest.mark.parametrize("team, ping, relaunch", [(TEAM, False, False), (None, True, False), (TEAM, True, False)])
def test_a_dry_run_or_source_run_never_relaunches(team, ping, relaunch):
    s = make(team=team, ping=ping, relaunch=relaunch, trusted=False)
    s.poll(0)
    s.offer = None
    s.sys.is_trusted = True
    s.poll(3)
    assert s.step() is None and not s.relaunch_due


def test_relaunch_waits_for_a_running_install():
    s = app(trusted=False)
    s.poll(0)
    s.offer = None
    s.job = "install"
    s.sys.is_trusted = True
    s.poll(3)
    assert s.step() is None
    s.job = None
    assert notice(s) == "relaunch"


def test_a_relaunch_with_the_window_closed_leaves_no_marker():
    s = app(trusted=False)
    s.poll(0)
    tick(s)
    s.later()
    s.sys.is_trusted = True
    s.poll(3)
    assert notice(s) == "relaunch" and s.relaunch_now() and not s.guide_marker.exists()
    new = app()  # nothing missing now
    new.poll(0)
    assert new.step() is None


@pytest.mark.parametrize("content", ["{old}\n", "not a time\n", "{future}\n"])
def test_a_stale_or_unreadable_marker_is_deleted_and_opens_nothing(content):
    s = app()  # nothing missing: only a fresh marker would open the window
    s.guide_marker.parent.mkdir(parents=True, exist_ok=True)
    now = setup.time.time()
    s.guide_marker.write_text(content.format(old=now - setup.RESUME_S - 1, future=now + 3600))
    s.poll(0)
    assert s.step() is None and not s.guide_marker.exists()


def test_closing_the_window_deletes_its_marker():
    s = app(trusted=False)
    s.poll(0)
    tick(s)
    s.guide_marker.parent.mkdir(parents=True, exist_ok=True)
    s.guide_marker.write_text(f"{setup.time.time()}\n")
    s.later()
    assert not s.guide_marker.exists()


def test_when_the_relaunch_cant_start_the_status_line_asks_for_a_restart():
    s = app(trusted=False)
    s.poll(0)
    tick(s)
    s.sys.is_trusted = True
    s.tick()
    assert notice(s) == "relaunch"
    s.sys.spawns = False
    assert not s.relaunch_now() and s.restart_hint and not s.guide_marker.exists()
    assert s.win.open and s.step() is None  # the window stays; still at most one relaunch per process


def test_relaunch_passes_the_bundle_as_an_argument_and_detaches(monkeypatch, capsys):
    spawned = []
    monkeypatch.setattr(setup.subprocess, "Popen", lambda argv, **kw: spawned.append((argv, kw)))
    bundle = "/Applications/Parachute.app"
    assert setup.relaunch(bundle)
    (argv, kw), = spawned
    assert argv == ["/bin/sh", "-c", 'sleep 1; exec /usr/bin/open -n "$0"', bundle]
    assert kw["start_new_session"] and kw["close_fds"]
    assert kw["stdin"] == kw["stdout"] == kw["stderr"] == subprocess.DEVNULL
    for odd in ("/usr/local/bin", "/Applications/Parachute.app/Contents/MacOS", ""):
        assert not setup.relaunch(odd)
    assert len(spawned) == 1 and "not relaunching" in capsys.readouterr().out


# N2b: voice delivery (the branch default) needs no keyboard helper


def voice(**system):
    return make(typed=False, **system)


def test_voice_needs_and_steps_left_leave_out_the_keyboard_helper():
    s = voice(trusted=False, mic=DENIED, helper=False)
    s.poll(0)
    assert s.needs() == ["Accessibility", "Microphone"] and s.steps_left() == 2
    s.waiting = True  # even mid-install (exit 2) the approval isn't something voice needs
    assert s.needs() == ["Accessibility", "Microphone"]
    s.typed = lambda: True  # Typed: the helper is listed exactly as before
    assert s.needs() == ["Accessibility", "Microphone", setup.APPROVE_NEEDED] and s.steps_left() == 3


def test_voice_with_only_the_helper_missing_opens_no_window():
    s = voice(helper=False)
    s.poll(0)
    assert s.step() is None and s.needs() == [] and s.steps_left() == 0


def test_voice_pings_the_helper_once_for_the_menu_and_typed_keeps_pinging():
    s = voice(helper=False)
    for now in (0, 3, 6, 9):
        s.poll(now)
    assert len(pings(s)) == 1 and s.view()["install"] == "Install keyboard helper…"  # the item stays
    s.typed = lambda: True
    s.poll(12)
    assert len(pings(s)) == 2


@pytest.mark.parametrize("out, switch", [
    ("Done.\nEXIT:0", True), ("User canceled.\nEXIT:-128", False), ("no network\nEXIT:1", False),
    ("2/6 driver\nApprove it, then run setup again\nEXIT:2", False)])
def test_typed_switches_only_when_its_install_succeeds(out, switch):
    s = voice(helper=False, out=out)
    s.poll(0)
    s.sys.helper = out.endswith("EXIT:0")  # what the install brings up
    s.install_for_typed()
    assert s.switch_typed is switch and not s.typed_wanted


def test_after_exit_2_the_automatic_finish_never_switches_to_typed():
    s = voice(helper=False, out="EXIT:2")
    s.poll(0)
    s.install_for_typed()
    s.sys.driver, s.sys.out, s.sys.helper = True, "Done.\nEXIT:0", True
    s.poll(3)  # approved: the automatic finish succeeds
    assert s.helper is True and len(runs(s)) == 2 and not s.switch_typed  # the user picks Typed again


def test_a_menu_install_never_switches_delivery():
    s = voice(helper=False)
    s.poll(0)
    s.sys.helper = True
    s.install()
    assert s.helper is True and not s.switch_typed


def test_the_window_says_the_running_wake_word_never_computah(monkeypatch):
    cfg = config.Config()
    cfg.wake.word = "jarvis"
    monkeypatch.setattr(config, "_live", cfg)
    s = make(login=True)
    texts = [setup.subtitle(s.word()), *setup.tip(s.word()), *(f"{r.title} {r.text}" for r in s.rows())]
    assert "“Jarvis”" in texts[0] and "“Jarvis”" in texts[2]
    assert not [t for t in texts if "computah" in t.casefold()]


# G3c: the Accessibility relaunch, said before and after, and a reopened window that shows over System Settings


def granted(s):
    """The window is open and Accessibility was just granted (the window's own 1 s timer saw it first)."""
    s.poll(0)
    assert tick(s) == "window"
    s.sys.is_trusted = True
    s.tick()


def test_the_accessibility_row_says_restarting_for_about_a_second_before_the_relaunch():
    s = app(trusted=False)
    granted(s)
    assert marks(s)[1] == ("ax", "✓", "Allowed", None)  # not before the menu's tick starts the notice
    s.clock = lambda: 100.0
    assert s.step() is None and marks(s)[1] == ("ax", "✓", setup.RESTARTING, None) and s.win.updates == 1
    s.clock = lambda: 100.5
    assert s.step() is None and s.sys.calls.count("relaunch") == 0 and s.win.updates == 1
    s.clock = lambda: 100.0 + setup.RESTART_NOTICE_S
    assert tick(s) == "relaunch" and s.relaunch_now() and s.guide_marker.exists()


def test_closing_the_window_during_the_notice_still_relaunches():
    s = app(trusted=False)
    granted(s)
    s.clock = lambda: 100.0
    assert s.step() is None
    s.later()
    s.clock = lambda: 101.0
    assert tick(s) == "relaunch" and s.relaunch_now() and not s.guide_marker.exists()


def test_a_relaunch_that_cant_start_says_allowed_again():
    s = app(trusted=False)
    granted(s)
    assert notice(s) == "relaunch"
    s.sys.spawns = False
    assert not s.relaunch_now() and marks(s)[1] == ("ax", "✓", "Allowed", None)


def test_the_reopened_window_says_parachute_restarted_only_after_a_relaunch(capsys):
    first = app(trusted=False)
    first.poll(0)
    assert tick(first) == "window" and first.note() is None and first.win.relaunched == [False]
    first.sys.is_trusted = True
    first.tick()
    assert notice(first) == "relaunch" and first.relaunch_now()
    first.win.close()
    new = app()  # the relaunched process: the marker reopens the window
    new.poll(0)
    assert tick(new) == "window" and new.note() == setup.RELAUNCHED
    assert new.win.relaunched == [True]  # floats over System Settings
    new.show_window()  # Finish Setup… while it's open: just to the front
    assert new.win.relaunched == [True, False] and new.note() == setup.RELAUNCHED
    new.later()
    assert new.note() is None
    new.show_window()  # reopened from the menu: an ordinary window
    assert new.win.relaunched == [False] and new.note() is None
    assert "setup: reopening the setup window after the relaunch" in capsys.readouterr().out


class FakeNSWindow:
    def __init__(self, calls):
        self.calls, self.level = calls, setup.NSNormalWindowLevel

    def setLevel_(self, level):
        self.level = level
        self.calls.append(("level", level))

    def makeKeyAndOrderFront_(self, sender):
        self.calls.append("makeKeyAndOrderFront")

    def orderFrontRegardless(self):
        self.calls.append("orderFrontRegardless")


class FakeApp:
    """NSApp. Activation is only requested: macOS 14 may refuse it, and nothing here comes to the front."""

    def __init__(self, calls, modern):
        self.calls, self.modern = calls, modern

    def respondsToSelector_(self, selector):
        return self.modern and selector == "activate"

    def activate(self):
        self.calls.append("activate")

    def activateIgnoringOtherApps_(self, flag):
        self.calls.append(("activateIgnoringOtherApps", flag))


class FakeWorkspace:
    def __init__(self, front):
        self.front = front

    def frontmostApplication(self):
        return None if self.front is None else SimpleNamespace(bundleIdentifier=lambda: self.front,
                                                               localizedName=lambda: "System Settings")


def present(relaunched, modern=True, front="com.apple.systempreferences"):
    calls, timers = [], []
    win = FakeNSWindow(calls)

    def after(seconds, fn):  # the fake timer: the test fires them
        timers.append((seconds, fn))
    setup.present(win, FakeApp(calls, modern), FakeWorkspace(front), relaunched, after)
    return win, calls, timers


@pytest.mark.parametrize("modern, activation", [(True, "activate"), (False, ("activateIgnoringOtherApps", True))])
def test_the_window_is_ordered_front_regardless_even_if_activation_is_refused(modern, activation, capsys):
    win, calls, timers = present(False, modern)
    assert calls == [activation, "makeKeyAndOrderFront", "orderFrontRegardless"] and timers == []
    assert win.level == setup.NSNormalWindowLevel and capsys.readouterr().out == ""


def test_after_a_relaunch_it_floats_for_a_few_seconds_then_logs_the_frontmost_bundle_id(capsys):
    win, calls, timers = present(True)
    assert calls == [("level", setup.NSFloatingWindowLevel), "activate", "makeKeyAndOrderFront",
                     "orderFrontRegardless"]
    assert [s for s, _ in timers] == [setup.FLOAT_S, 0.5] and setup.FLOAT_S == 3.0
    for _, fire in sorted(timers, key=lambda t: t[0]):  # the fake clock runs out
        fire()
    assert win.level == setup.NSNormalWindowLevel
    assert capsys.readouterr().out == "setup: window shown after relaunch (frontmost: com.apple.systempreferences)\n"


def test_the_frontmost_log_line_survives_no_frontmost_app(capsys):
    _, _, timers = present(True, front=None)
    timers[1][1]()
    assert capsys.readouterr().out == "setup: window shown after relaunch (frontmost: None)\n"


def test_the_window_stops_floating_as_soon_as_it_is_key():
    win, _, timers = present(True)
    w = setup.SetupWindow.alloc().init()  # no build(): no AppKit window, only its delegate method
    w.win = win
    w.windowDidBecomeKey_(None)  # clicked into, or activated after all
    assert win.level == setup.NSNormalWindowLevel and len(timers) == 2  # the timer's revert is then a no-op
