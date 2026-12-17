"""parachute.setup with a fake System: never real osascript, admin prompts, TCC, SMAppService or the helper socket."""
import subprocess

import pytest

from parachute import config, keyboard, setup
from parachute.setup import AUTHORIZED, CANCELLED, LOGIN_APPROVAL, LOGIN_ENABLED, NOT_DETERMINED

TEAM, USER = "ABCDE12345", "adam"
HIDDEN = dict.fromkeys(["ax", "mic", "install", "installing", "unsigned", "uninstall", "uninstalling", "login"])


class FakeSystem:
    def __init__(self, trusted=True, mic=AUTHORIZED, helper=True, login=0, out="EXIT:0", err=""):
        self.is_trusted, self.mic_status, self.helper, self.status = trusted, mic, helper, login
        self.out, self.err, self.calls = out, err, []
        self.after_register, self.driver = LOGIN_ENABLED, False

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


def make(team=TEAM, ping=True, login=False, **system):
    s = setup.Setup(FakeSystem(**system), team, USER, helper=ping, login=login)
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
    path = "/Users/a b/Adam's Apps/parachute.app/x $(touch pwned)"
    argv = setup.admin_argv("parachute is installing its keyboard helper.", [path, "--user", "o'neil"])
    assert argv[0] == "/usr/bin/osascript"
    script = argv[1:-4]
    assert script[::2] == ["-e"] * (len(script) // 2) and "\n".join(script[1::2]) == setup.ADMIN_SCRIPT
    assert argv[-4:] == ["parachute is installing its keyboard helper.", path, "--user", "o'neil"]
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
    assert s.done == ("install", 1, "[Errno 2] No such file or directory") and s.job is None


def test_one_job_at_a_time_and_no_ping_meanwhile():
    s = make(helper=True)
    s.helper, started = False, []
    s.spawn = lambda fn, *args: started.append(args)
    s.install()
    s.install()
    s.uninstall()
    s.poll(0)
    assert started == [("install", started[0][1])] and pings(s) == []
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


def test_after_exit_2_the_menu_waits_for_approval_then_offers_to_finish(capsys):
    s = make(out="2/6 driver\nApprove it, then run setup again\nEXIT:2", helper=False)
    s.poll(0)
    s.install()
    assert s.waiting and s.needs() == [setup.APPROVE_NEEDED]
    assert s.view()["install"] == "Install keyboard helper…"
    s.poll(3)  # not approved yet
    s.sys.driver = True
    s.poll(6)
    assert s.needs() == ["keyboard helper"] and s.view()["install"] == "Finish installing keyboard helper…"
    assert s.sys.calls.count("driver_approved") == 2  # only while waiting, once per poll
    s.sys.out, s.sys.helper = "Done.\nEXIT:0", True
    s.install()
    s.poll(9)
    assert not s.waiting and s.needs() == [] and s.sys.calls.count("driver_approved") == 2


def test_cancel_keeps_waiting_for_approval():
    s = make(out="EXIT:2", helper=False)
    s.poll(0)
    s.install()
    s.sys.out = "User canceled.\nEXIT:-128"
    s.install()
    assert s.waiting and s.needs() == [setup.APPROVE_NEEDED]
