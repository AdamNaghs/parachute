"""parachute.setup with a fake System: never real osascript, admin prompts, TCC, SMAppService or the helper socket."""
import subprocess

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


def tick(s, answer=None):
    """One main-thread tick: the action step() returned, after doing it. answer: what the alert returns."""
    action = s.step()
    if action:
        s.do(action)
        if action == "welcome":
            s.answer_welcome(*answer)
        elif action == "ask_login":
            s.answer_login(answer)
    return action


@pytest.mark.parametrize("system, items", [
    (dict(trusted=False, mic=NOT_DETERMINED, helper=False), ["Accessibility", "keyboard helper"]),
    (dict(mic=DENIED), ["Microphone"]),
    (dict(mic=RESTRICTED, helper=False), ["Microphone", "keyboard helper"]),
    (dict(trusted=False), ["Accessibility"]),
])
def test_the_welcome_lists_only_whats_missing(system, items):
    s = make(**system)
    assert s.step() is None  # nothing before the first poll
    s.poll(0)
    assert s.step() == "welcome" and s.welcome_items() == items
    text = setup.welcome_text(items)
    assert all((line in text) is (name in items) for name, line in setup.WELCOME_ITEMS.items())


@pytest.mark.parametrize("team, ping", [(None, True), (TEAM, False)])
def test_an_unsigned_build_or_a_dry_run_never_offers_or_guides(team, ping):
    s = make(team=team, ping=ping, login=ping, trusted=False, mic=DENIED, helper=False)
    for now in (0, 3, 6):
        s.poll(now)
        assert s.step() is None
    assert runs(s) == [] and not {"ask_trust", "ask_mic"} & set(s.sys.calls) and not s.marker.exists()


@pytest.mark.parametrize("box", [True, False])
def test_later_neither_registers_nor_records_and_the_welcome_with_its_box_returns_next_launch(box):
    s = make(login=True, trusted=False, helper=False)
    s.poll(0)
    assert s.login_question()
    assert tick(s, (False, box)) == "welcome"  # Later
    assert not [c for c in s.sys.calls if c[0] == "set_login"] and not s.marker.exists()
    for now in (3, 6):  # nothing more this launch
        s.poll(now)
        assert tick(s) is None and "ask_trust" not in s.sys.calls and runs(s) == []
    again = make(login=True, trusted=False, helper=False)  # the next launch, same HOME
    again.poll(0)
    assert again.step() == "welcome" and again.login_question()


def test_set_up_with_the_box_unchecked_remembers_no_and_never_registers():
    s = make(login=True, trusted=False)
    s.poll(0)
    tick(s, (True, False))  # Set Up
    assert config.HOME_CONFIG.parent.joinpath("login-asked").read_text() == "no\n"
    assert ("set_login", True) not in s.sys.calls and not make(login=True).login_question()


@pytest.mark.parametrize("yes", [True, False])
def test_login_alone_is_one_small_question_asked_once_ever(yes):
    s = make(login=True)
    s.poll(0)
    assert tick(s, yes) == "ask_login"
    assert (("set_login", True) in s.sys.calls) is yes and tick(s) is None
    again = make(login=True)
    again.poll(0)
    assert again.step() is None


def test_login_already_on_is_never_asked():
    s = make(login=True)
    s.sys.status = LOGIN_ENABLED
    s.poll(0)
    assert s.step() is None


def test_set_up_runs_one_step_at_a_time(capsys):
    s = make(login=True, trusted=False, mic=NOT_DETERMINED, helper=False, out="Done.\nEXIT:0")
    s.poll(0)
    assert tick(s, (True, True)) == "welcome" and ("set_login", True) in s.sys.calls
    assert s.marker.read_text() == "yes\n"  # Set Up applies and records the box
    assert tick(s) == "mic" and s.sys.calls[-1] == "ask_mic"
    assert tick(s) is None  # the mic prompt is up: nothing else yet
    s.sys.mic_status = DENIED
    s.poll(3)  # denied: the guide goes on
    assert tick(s) == "ax" and s.sys.calls[-1] == "ask_trust"
    s.poll(6)
    assert tick(s) is None and tick(s) is None and runs(s) == []  # waits for Accessibility
    s.sys.is_trusted = True
    s.poll(9)
    s.sys.helper = True  # what the install brings up
    assert tick(s) == "helper" and len(runs(s)) == 1  # no second confirm
    assert s.done[::3] == ("install", True) and s.done[1] == 0 and tick(s) is None  # Microphone still off: not ready
    s.sys.mic_status = AUTHORIZED
    s.poll(12)
    assert tick(s) == "ready" and tick(s) is None
    assert s.sys.calls.count("ask_trust") == 1 and s.sys.calls.count("ask_mic") == 1


def test_a_denied_microphone_opens_its_pane_and_the_guide_goes_on():
    s = make(mic=DENIED, helper=False, out="EXIT:0")
    s.poll(0)
    tick(s, (True, None))
    assert tick(s) == "mic" and s.sys.calls[-1] == ("open", setup.PRIVACY + "Microphone")
    assert tick(s) == "helper"


@pytest.mark.parametrize("out, reason", [("User canceled.\nEXIT:-128", None), ("no network\nEXIT:1", "no network")])
def test_cancel_or_a_failed_install_stops_the_guide(out, reason):
    s = make(helper=False, out=out)
    s.poll(0)
    tick(s, (True, None))
    assert tick(s) == "helper" and not s.guiding
    shown = setup.outcome(*s.done)
    assert (shown is None) if reason is None else shown[:2] == ("Keyboard helper not installed", reason)
    for now in (3, 6):
        s.poll(now)
        assert tick(s) is None
    assert len(runs(s)) == 1


def test_exit_2_in_the_guide_opens_the_pane_and_the_approval_finishes_by_itself():
    s = make(helper=False, out="2/6 driver\nApprove it, then run setup again\nEXIT:2")
    s.poll(0)
    tick(s, (True, None))
    assert tick(s) == "helper"
    title, text, button, open_args = setup.outcome(*s.done)
    assert (title, text, button, open_args) == (*setup.GUIDE_APPROVE, None, [setup.DRIVER_PANE])
    s.poll(3)
    assert tick(s) is None and len(runs(s)) == 1
    s.sys.driver, s.sys.out, s.sys.helper = True, "Done.\nEXIT:0", True
    s.poll(6)
    assert len(runs(s)) == 2 and s.done[::3] == ("install", False) and s.done[1] == 0
    assert tick(s) == "ready" and tick(s) is None


def test_ready_shows_once_and_only_after_set_up():
    s = make(trusted=False)
    s.poll(0)
    tick(s, (False, None))  # Later
    s.sys.is_trusted = True
    s.poll(3)
    assert tick(s) is None  # fixed by hand without the guide: no ready alert
    t = make(trusted=False)
    t.poll(0)
    tick(t, (True, None))
    assert tick(t) == "ax"
    t.sys.is_trusted = True
    t.poll(3)
    assert [tick(t) for _ in range(3)] == ["ready", None, None]


def test_open_at_login_failing_or_waiting_logs_and_never_opens_settings(capsys):
    s = make(login=True, trusted=False)
    s.sys.after_register = LOGIN_APPROVAL
    s.poll(0)
    tick(s, (True, True))
    assert "open_login_items" not in s.sys.calls and "waits for approval" in capsys.readouterr().out

    def broken(on):
        raise ValueError("Operation not permitted")
    t = make(login=True, trusted=False)
    t.sys.set_login = broken
    t.poll(0)
    tick(t, (True, True))
    assert "Open at login failed: Operation not permitted" in capsys.readouterr().out and tick(t) == "ax"


# P1c: a process that gains Accessibility stays blind to other apps until relaunched


def app(**system):
    """The signed app, not a dry run: it may relaunch."""
    return make(relaunch=True, **system)


def test_gaining_accessibility_relaunches_once_and_never_again_in_this_process(capsys):
    s = app(trusted=False)
    s.poll(0)
    assert s.step() == "welcome"
    s.do("welcome")
    s.answer_welcome(False, None)  # Later: the menu's Allow Accessibility… counts the same
    s.sys.is_trusted = True
    s.poll(3)
    assert tick(s) == "relaunch" and s.relaunch_now() and s.sys.calls.count("relaunch") == 1
    assert "setup: relaunching to apply Accessibility" in capsys.readouterr().out
    for now in (6, 9):
        s.poll(now)
        assert s.step() is None
    s.sys.is_trusted = False  # revoked and granted again: still never a second relaunch in this process
    s.poll(12)
    s.sys.is_trusted = True
    s.poll(15)
    assert s.step() is None and s.sys.calls.count("relaunch") == 1


def test_a_process_that_starts_trusted_never_relaunches():
    s = app(helper=False)
    for now in (0, 3, 6):
        s.poll(now)
    tick(s, (False, None))
    assert s.step() is None and "relaunch" not in s.sys.calls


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
    assert s.step() == "relaunch"


def guide_at_ax(**system):
    s = app(trusted=False, helper=False, **system)
    s.poll(0)
    tick(s, (True, None))  # Set Up
    assert tick(s) == "ax"
    s.sys.is_trusted = True
    s.poll(3)
    assert tick(s) == "relaunch"
    return s


def test_a_relaunch_mid_guide_continues_it_without_the_welcome():
    s = guide_at_ax(out="Done.\nEXIT:0")
    assert s.relaunch_now() and float(s.guide_marker.read_text()) > 0
    new = app(helper=False, out="Done.\nEXIT:0")  # the new process: same HOME, trusted from the start
    new.poll(0)
    assert new.offer is None and new.guiding and tick(new) == "helper"  # no welcome, no second relaunch
    new.sys.helper = True
    new.poll(3)
    assert tick(new) == "ready" and not new.guide_marker.exists()  # the guide's end deletes the marker


def test_a_relaunch_outside_the_guide_leaves_no_marker():
    s = app(trusted=False, helper=False)
    s.poll(0)
    tick(s, (False, None))  # Later
    s.sys.is_trusted = True
    s.poll(3)
    assert tick(s) == "relaunch" and s.relaunch_now() and not s.guide_marker.exists()
    new = app(helper=False)
    new.poll(0)
    assert new.step() == "welcome"


@pytest.mark.parametrize("content", ["{old}\n", "not a time\n", "{future}\n"])
def test_a_stale_or_unreadable_marker_is_deleted_and_the_welcome_asks_again(content):
    s = app(helper=False)
    s.guide_marker.parent.mkdir(parents=True, exist_ok=True)
    now = setup.time.time()
    s.guide_marker.write_text(content.format(old=now - setup.RESUME_S - 1, future=now + 3600))
    s.poll(0)
    assert s.step() == "welcome" and not s.guiding and not s.guide_marker.exists()


def resumed(**system):
    s = app(helper=False, **system)
    s.guide_marker.parent.mkdir(parents=True, exist_ok=True)
    s.guide_marker.write_text(f"{setup.time.time()}\n")
    s.poll(0)
    assert s.guiding and s.offer is None
    return s


@pytest.mark.parametrize("out", ["User canceled.\nEXIT:-128", "no network\nEXIT:1"])
def test_cancel_or_a_failure_in_a_resumed_guide_deletes_the_marker(out):
    s = resumed(out=out)
    assert tick(s) == "helper" and not s.guiding and not s.guide_marker.exists()


def test_later_deletes_the_marker():
    s = app(trusted=False)
    s.poll(0)
    s.guide_marker.parent.mkdir(parents=True, exist_ok=True)
    s.guide_marker.write_text(f"{setup.time.time()}\n")
    tick(s, (False, None))  # Later
    assert not s.guide_marker.exists()


def test_when_the_relaunch_cant_start_the_status_line_asks_for_a_restart():
    s = guide_at_ax()
    s.sys.spawns = False
    assert not s.relaunch_now() and s.restart_hint and not s.guide_marker.exists()
    assert s.step() == "helper"  # the guide goes on here; still at most one relaunch per process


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


def test_voice_needs_and_the_welcome_leave_out_the_keyboard_helper():
    s = voice(trusted=False, mic=DENIED, helper=False)
    s.poll(0)
    assert s.needs() == ["Accessibility", "Microphone"] and s.welcome_items() == ["Accessibility", "Microphone"]
    text = setup.welcome_text(s.welcome_items())
    assert "Keyboard helper" not in text and "Karabiner" not in text and "administrator password" not in text
    s.waiting = True  # even mid-install (exit 2) the approval isn't something voice needs
    assert s.needs() == ["Accessibility", "Microphone"]
    s.typed = lambda: True  # Typed: the helper is listed exactly as before
    assert s.needs() == ["Accessibility", "Microphone", setup.APPROVE_NEEDED]


def test_voice_with_only_the_helper_missing_shows_no_welcome():
    s = voice(helper=False)
    s.poll(0)
    assert s.step() is None and s.needs() == []


def test_the_voice_guide_skips_the_helper_step_and_is_ready_after_accessibility_and_microphone():
    s = voice(trusted=False, mic=NOT_DETERMINED, helper=False)
    s.poll(0)
    assert tick(s, (True, None)) == "welcome" and tick(s) == "mic"
    s.sys.mic_status = AUTHORIZED
    s.poll(3)
    assert tick(s) == "ax"
    s.sys.is_trusted = True
    s.poll(6)
    assert [tick(s) for _ in range(3)] == ["ready", None, None] and runs(s) == []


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
