"""Setup from inside Parachute.app: Accessibility, Microphone and the keyboard helper, plus Open at login.
Setup polls what's missing in a background thread and runs the admin install/uninstall in another; the menu's
timer (main thread) reads its fields, shows the alert a finished job leaves in `done`, and runs the first-run guide
one step() at a time (signed app only). Every macOS call goes through `System`; tests pass a fake.
OWNER: tasks R2b, R6."""
import ctypes
import subprocess
import threading
import time
from pathlib import Path

from parachute import config, keyboard

HERE = Path(__file__).parent
HELPER = HERE / "bin" / "parachute-keyboard"  # scripts/build_app.sh puts the release helper and both scripts here
SETUP_SH = HERE / "scripts" / "setup_keyboard.sh"
UNINSTALL_SH = HERE / "scripts" / "uninstall_keyboard.sh"
PRIVACY = "x-apple.systempreferences:com.apple.preference.security?Privacy_"
DRIVER_PANE = "x-apple.systempreferences:com.apple.LoginItems-Settings.extension"  # Login Items & Extensions
NOT_DETERMINED, AUTHORIZED = 0, 3  # AVAuthorizationStatus (1 restricted, 2 denied)
LOGIN_ENABLED, LOGIN_APPROVAL = 1, 2  # SMAppServiceStatus (0 not registered, 3 not found)
CANCELLED = -128  # AppleScript's "User canceled.": the password dialog's Cancel
POLL_S, OK_PING_S = 3.0, 60.0  # a missing helper is pinged every poll, a working one every minute
RESUME_S = 600.0  # a relaunch's guide marker counts this long; older, the welcome asks again (e.g. after a crash)
RELAUNCH_SH = 'sleep 1; exec /usr/bin/open -n "$0"'  # the bundle path arrives as $0, never in this text
VHID_TEAM, VHID_ID = "G43BCU2T37", "org.pqrs.Karabiner-DriverKit-VirtualHIDDevice"  # Karabiner's driver extension
APPROVE_NEEDED = "approve the keyboard driver in System Settings; Parachute then finishes the install"

# Constant source: the prompt (item 1) and the command (the rest) arrive as argv and every command word goes through
# `quoted form of`, never into this text. 2>&1 keeps the script's whole output for the log; the shell's last line
# EXIT:<status> carries its exit code. The password dialog's Cancel is error -128, before anything runs.
ADMIN_SCRIPT = """on run argv
    set cmd to "PATH=/usr/bin:/bin:/usr/sbin:/sbin"
    repeat with i from 2 to count of argv
        set cmd to cmd & " " & quoted form of (item i of argv)
    end repeat
    try
        return do shell script cmd & " 2>&1; echo EXIT:$?" with prompt (item 1 of argv) with administrator privileges
    on error msg number n
        return msg & linefeed & "EXIT:" & n
    end try
end run"""
PROMPTS = {"install": "Parachute is installing its keyboard helper.",
           "uninstall": "Parachute is removing its keyboard helper."}
HELPER_WHY = ("Skydive only takes typing from a keyboard, so Parachute types your commands through a "
              "virtual one.")
HELPER_BULLETS = ("• Karabiner's virtual keyboard driver, signed by its developer, downloaded from GitHub and checked "
                  "against a fixed checksum\n"
                  "• a small helper that runs as root and types only for Parachute\n"
                  "• two background items that start them")
HELPER_ASKS = "macOS asks for your administrator password once, and may ask you to allow the driver."
CONFIRM = {
    "install": ("Install the keyboard helper?", f"{HELPER_WHY} This installs:\n\n{HELPER_BULLETS}\n\n{HELPER_ASKS}",
                "Install"),
    "uninstall": ("Uninstall the keyboard helper?",
                  "This removes the helper, its background items, and Karabiner's virtual keyboard driver if "
                  "Parachute installed it (macOS asks you to approve that). Parachute can't type into Skydive "
                  "until you install it again. macOS asks for your administrator password.",
                  "Uninstall"),
}
FINISHES = "Parachute then finishes the install (it asks for your password once more)."
APPROVE = ("Approve the keyboard driver",
           "In System Settings, open General → Login Items & Extensions → Driver Extensions and turn on "
           f"Karabiner-DriverKit-VirtualHIDDevice. {FINISHES}")
GUIDE_APPROVE = ("Approve the keyboard driver",  # the guide opens the pane itself
                 "System Settings is open at Login Items & Extensions. Under Driver Extensions, turn on "
                 f"Karabiner-DriverKit-VirtualHIDDevice. {FINISHES}")
WELCOME_TITLE = "Set up Parachute"
WELCOME_ITEMS = {
    "Accessibility": "Accessibility: lets Parachute open Skydive and press its buttons.",
    "Microphone": "Microphone: lets Parachute hear your wake word. It's turned off for Parachute; Set Up opens "
                  "System Settings at Microphone so you can turn it on.",
    "keyboard helper": f"Keyboard helper: {HELPER_WHY} This installs:\n{HELPER_BULLETS}\n{HELPER_ASKS}",
}
WELCOME_END = "Set Up asks for each in turn. You'll also find them in Parachute's menu."
LOGIN_BOX = "Open Parachute when you log in"
ASK_LOGIN = ("Open Parachute when you log in?", "You can change this later with Open at login in Parachute's menu.")


def welcome_text(items: list[str]) -> str:
    return "\n\n".join(["Parachute needs a few things before it can work:", *map(WELCOME_ITEMS.get, items),
                         WELCOME_END])


def ready_text(word: str) -> tuple[str, str]:
    return "Parachute is ready", f'Say "{word}" and your command, e.g. "{word[:1].upper() + word[1:]}, open Safari".'


def admin_argv(prompt: str, cmd: list) -> list[str]:
    """osascript running ADMIN_SCRIPT: one -e per line, then the prompt and the command as argv."""
    return ["/usr/bin/osascript", *(a for line in ADMIN_SCRIPT.splitlines() for a in ("-e", line)),
            prompt, *map(str, cmd)]


def parse(out: str, err: str = "") -> tuple[int, str]:
    """osascript's output -> (exit code, one-line reason: the last line before EXIT). do shell script may end lines
    with \\r. No EXIT line: osascript itself failed; its stderr is the reason."""
    lines = [s.strip() for s in out.splitlines() if s.strip()]
    if not lines or not lines[-1].startswith("EXIT:") or not lines[-1][5:].lstrip("-").isdigit():
        return 1, (err.strip().splitlines() or ["osascript failed"])[-1][:200]
    return int(lines[-1][5:]), (lines[-2] if len(lines) > 1 else "")[:200]


def outcome(job: str, code: int, reason: str, guided: bool = False) -> tuple[str, str, str | None, list[str]] | None:
    """The alert a finished job needs: (title, text, button, `open` args for the button), or None when it's done
    or the password dialog was cancelled. Setup exits 2 before installing the helper, so it must run again.
    button None: open now, then an alert with just OK (the guide's exit 2)."""
    if code in (0, CANCELLED):
        return None
    if code == 2 and job == "install":
        return (*GUIDE_APPROVE, None, [DRIVER_PANE]) if guided else (*APPROVE, "Open System Settings", [DRIVER_PANE])
    return f"Keyboard helper not {job}ed", reason or f"exit code {code}", "Show log", ["-t", str(config.LOG)]


def driver_enabled(listing: str) -> bool:
    """`systemextensionsctl list` output -> Karabiner's driver is activated and enabled (the user approved it).
    Rows are tab-separated: enabled, active, teamID, bundleID (version), name, [state]. Anything else: no."""
    for row in listing.splitlines():
        cols = row.split("\t")
        if (len(cols) == 6 and cols[2] == VHID_TEAM and cols[3].split(" (")[0] == VHID_ID
                and cols[5] == "[activated enabled]"):
            return True
    return False


def team_id() -> str | None:
    """The Team ID in this process's own code signature: Parachute.app signed with a Developer ID. None if ad hoc
    or unsigned. ctypes, because pyobjc-framework-Security isn't a dependency."""
    import objc
    sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ref = ctypes.POINTER(ctypes.c_void_p)
    sec.SecCodeCopySelf.argtypes = [ctypes.c_uint32, ref]
    sec.SecCodeCopySigningInformation.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ref]
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    code, info = ctypes.c_void_p(), ctypes.c_void_p()
    if sec.SecCodeCopySelf(0, ctypes.byref(code)):
        return None
    try:
        if sec.SecCodeCopySigningInformation(code, 2, ctypes.byref(info)):  # 2: kSecCSSigningInformation
            return None
        key = objc.objc_object(c_void_p=ctypes.c_void_p.in_dll(sec, "kSecCodeInfoTeamIdentifier").value)
        team = objc.objc_object(c_void_p=info.value).get(key)  # the proxy retains the dictionary
        cf.CFRelease(info)
        return str(team) if team else None
    finally:
        cf.CFRelease(code)


class System:
    """The real macOS calls. Tests pass a fake with the same methods; nothing here runs under pytest."""

    def trusted(self) -> bool:
        from ApplicationServices import AXIsProcessTrusted
        return bool(AXIsProcessTrusted())

    def ask_trust(self) -> None:
        from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt
        AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})

    def mic(self) -> int:
        from AVFoundation import AVCaptureDevice, AVMediaTypeAudio
        return int(AVCaptureDevice.authorizationStatusForMediaType_(AVMediaTypeAudio))

    def ask_mic(self) -> None:
        from AVFoundation import AVCaptureDevice, AVMediaTypeAudio
        AVCaptureDevice.requestAccessForMediaType_completionHandler_(AVMediaTypeAudio, lambda granted: None)

    def ping(self, timeout_s: float | None = None) -> bool:
        try:
            keyboard.ping(timeout_s)
            return True
        except RuntimeError:
            return False

    def driver_approved(self) -> bool:
        """Read as the user, no root; a hang or failure counts as not approved."""
        try:
            listing = subprocess.run(["/usr/bin/systemextensionsctl", "list"], capture_output=True, text=True,
                                     timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):
            return False
        return driver_enabled(listing)

    def login(self) -> int:
        from ServiceManagement import SMAppService
        return int(SMAppService.mainAppService().status())

    def set_login(self, on: bool) -> None:
        from ServiceManagement import SMAppService
        svc = SMAppService.mainAppService()
        ok, err = (svc.registerAndReturnError_ if on else svc.unregisterAndReturnError_)(None)
        if not ok:
            raise ValueError(str(err.localizedDescription()))

    def open_login_items(self) -> None:
        from ServiceManagement import SMAppService
        SMAppService.openSystemSettingsLoginItems()

    def run(self, argv: list[str]) -> tuple[str, str]:
        r = subprocess.run(argv, capture_output=True, text=True)
        return r.stdout, r.stderr

    def open(self, *args: str) -> None:
        subprocess.Popen(["open", *args])

    def relaunch(self) -> bool:
        """A new instance of this app a second after we quit (a fresh process: exec would keep its stale
        Accessibility state). False, logged, if we aren't running from an .app bundle."""
        from Foundation import NSBundle
        return relaunch(str(NSBundle.mainBundle().bundlePath()))


def relaunch(bundle: str) -> bool:
    if not bundle.endswith(".app"):
        print(f"setup: not relaunching: {bundle!r} is not an app bundle", flush=True)
        return False
    subprocess.Popen(["/bin/sh", "-c", RELAUNCH_SH, bundle], start_new_session=True, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


class Setup:
    """What parachute still needs. helper=False: never ping (dry run). login=False: no Open at login item."""

    def __init__(self, system, team: str | None, user: str, helper: bool = True, login: bool = False,
                 relaunch: bool = False, typed=lambda: True):
        self.sys, self.team, self.user, self.check_helper, self.check_login = system, team, user, helper, login
        self.trusted, self.mic = True, AUTHORIZED
        self.helper = None  # None: not checked (yet, or never in a dry run)
        self.login = None  # SMAppServiceStatus; None hides the item
        self.job = None  # "install" or "uninstall" while osascript runs
        self.waiting = self.approved = False  # setup exited 2: the driver awaits the user's approval; approved yet?
        self.armed = False  # waiting: an approval re-runs setup by itself, once (then the menu item)
        self.done = None  # (job, exit code, reason, guided) for the main thread's alert
        self.pinged, self.logged = 0.0, None
        # the first-run guide (signed app, not a dry run): offered once after the first poll
        self.marker = config.HOME_CONFIG.parent / "login-asked"  # Open at login asked: once ever
        self.polled = False
        self.offer = None  # "welcome" or "ask_login" until the main thread shows it
        self.guiding = self.guided = False  # Set Up chosen: steps run now; it ran this launch (for "ready")
        self.did = set()  # guide steps started this launch
        self.ready_shown = False
        self.typed = typed  # () -> bool, read live: delivery is "text", so the keyboard helper is needed
        self.typed_wanted = self.switch_typed = False  # Typed chosen: its install runs; it succeeded: switch now
        # relaunch: the signed app, not a dry run (open -n starts it with no arguments, so live)
        self.can_relaunch, self.relaunch_due, self.restart_hint = relaunch, False, False
        self.guide_marker = config.HOME_CONFIG.parent / "guide-running"  # a relaunch mid-guide: continue it
        self.spawn = lambda fn, *args: threading.Thread(target=fn, args=args, daemon=True).start()

    def poll(self, now: float) -> None:
        """One round. The first ping is the warm-up: the helper's first signature check of us takes ~1.3 s, and
        this way it doesn't land on a command."""
        trusted = self.sys.trusted()
        if self.polled and trusted and not self.trusted and self.can_relaunch:
            self.relaunch_due = True  # this process stays blind to other apps' AX until it's relaunched
        self.trusted, self.mic = trusted, self.sys.mic()
        if self.check_login:
            self.login = self.sys.login()
        if (self.check_helper and self.job is None and (self.typed() or self.helper is None)  # voice: once, for the menu
                and (self.helper is not True or now - self.pinged >= OK_PING_S)):
            self.pinged = now
            self.helper = self.sys.ping()
        if self.waiting and self.job is None:
            self.approved = self.sys.driver_approved()
            if not self.approved:
                self.armed = True  # so a later approval is a new one
            elif self.armed and self.team:
                self.armed = False  # never a second password prompt for the same approval
                print("setup: keyboard driver approved; finishing the install", flush=True)
                self.install(auto=True)
        if not self.polled:
            self.polled, self.offer = True, self.first_offer()
        if (needs := self.needs()) != self.logged:
            self.logged = needs
            print(f"setup: needs {', '.join(needs) or 'nothing'}", flush=True)

    def start(self) -> None:
        def loop():
            while True:
                try:
                    self.poll(time.monotonic())
                except Exception as e:  # never kill the poller; log and retry next round
                    print(f"setup: {type(e).__name__}: {e}", flush=True)
                time.sleep(POLL_S)
        threading.Thread(target=loop, name="parachute-setup", daemon=True).start()

    def needs(self) -> list[str]:
        return [name for name, missing in (("Accessibility", not self.trusted), ("Microphone", self.mic != AUTHORIZED),
                                           (APPROVE_NEEDED if self.waiting and not self.approved else
                                            "keyboard helper", self.helper is False and self.typed())) if missing]

    def welcome_items(self) -> list[str]:
        """What the welcome lists: a Microphone that's never been asked isn't (the guide's step, or the first
        listen, asks)."""
        return [name for name, missing in (("Accessibility", not self.trusted),
                                           ("Microphone", self.mic not in (AUTHORIZED, NOT_DETERMINED)),
                                           ("keyboard helper", self.helper is False and self.typed())) if missing]

    def login_question(self) -> bool:
        return self.check_login and self.login != LOGIN_ENABLED and not self.marker.exists()

    def resuming(self) -> bool:
        """A relaunch mid-guide left a fresh marker. A stale or unreadable one is deleted: the welcome asks again."""
        try:
            age = time.time() - float(self.guide_marker.read_text())
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            age = -1.0
        if 0 <= age < RESUME_S:
            return True
        self.guide_marker.unlink(missing_ok=True)
        return False

    def relaunch_now(self) -> bool:
        """The "relaunch" step (main thread, no alert up): mark a running guide so the new process continues it,
        then start that process; the caller quits. If it can't, the status line asks for a restart instead."""
        if self.guiding:
            self.guide_marker.parent.mkdir(parents=True, exist_ok=True)
            self.guide_marker.write_text(f"{time.time()}\n")
        print("setup: relaunching to apply Accessibility", flush=True)
        if self.sys.relaunch():
            return True
        self.guide_marker.unlink(missing_ok=True)
        self.restart_hint = True
        return False

    def first_offer(self) -> str | None:
        """After the first poll: the welcome if anything's missing, else maybe just the login question. Only in the
        signed app (a team) and not in a dry run (it never checks the helper)."""
        if not (self.team and self.check_helper):
            return None
        if self.resuming():
            print("setup: continuing the guide after the relaunch", flush=True)
            self.guiding = self.guided = True
            return None
        return "welcome" if self.welcome_items() else "ask_login" if self.login_question() else None

    def step(self) -> str | None:
        """The guide's next action for the main thread, or None: an alert ("welcome", "ask_login", "ready") or a
        step ("mic", "ax", "helper"). Each step starts once, and only after the one before it is resolved, so
        system dialogs never stack."""
        if self.offer:
            return self.offer
        if self.relaunch_due and "relaunch" not in self.did and self.job is None:  # once per process
            return "relaunch"
        if not self.guided:
            return None
        if not self.needs():
            return None if self.ready_shown else "ready"
        if not self.guiding or self.job:
            return None
        if self.mic != AUTHORIZED and "mic" not in self.did:
            return "mic"
        if self.mic == NOT_DETERMINED:  # its prompt is up: wait for the answer, granted or not
            return None
        if not self.trusted:
            return None if "ax" in self.did else "ax"  # denied: wait; the menu item still works
        if self.helper is False and self.typed() and not self.waiting and "helper" not in self.did:
            return "helper"
        return None

    def do(self, action: str) -> None:
        """Mark `action` done first (the menu's timer keeps ticking while an alert is up), then run a step."""
        self.did.add(action)
        if action in ("welcome", "ask_login"):
            self.offer = None
        elif action == "ready":
            self.ready_shown = True
            self.guide_marker.unlink(missing_ok=True)  # the guide is done
        elif action == "mic":
            self.allow_microphone()  # not asked yet: its prompt; denied: its pane, and the guide goes on
        elif action == "ax":
            self.sys.ask_trust()  # its prompt has its own "Open System Settings" button
        elif action == "helper":
            self.install()  # no second confirm: Set Up was the consent

    def answer_welcome(self, set_up: bool, login: bool | None) -> None:
        """login: the welcome's checkbox, None if it wasn't shown. Only Set Up applies and records it; Later does
        nothing, so the welcome comes back next launch, box included."""
        if set_up and login is not None:
            self.answer_login(login)
        self.guiding = self.guided = set_up
        if not set_up:
            self.guide_marker.unlink(missing_ok=True)

    def answer_login(self, yes: bool) -> None:
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text("yes\n" if yes else "no\n")
        if yes:
            self.register_login()

    def register_login(self) -> None:
        """The guide's Open at login: failures and a pending approval are logged, never a settings window."""
        try:
            self.sys.set_login(True)
            self.login = self.sys.login()
        except ValueError as e:
            print(f"setup: Open at login failed: {e}", flush=True)
            return
        if self.login == LOGIN_APPROVAL:
            print("setup: Open at login waits for approval in System Settings → Login Items", flush=True)

    def view(self) -> dict:
        """Menu item key -> title, or None to hide it; "login" is a check mark."""
        missing, idle = self.helper is False, self.job is None
        return {
            "ax": "Allow Accessibility…" if not self.trusted else None,
            "mic": "Allow Microphone…" if self.mic != AUTHORIZED else None,
            "install": (("Finish installing keyboard helper…" if self.approved else "Install keyboard helper…")
                        if missing and idle and self.team else None),
            "installing": "Installing keyboard helper…" if self.job == "install" else None,
            "unsigned": "Install needs a signed build" if missing and idle and not self.team else None,
            "uninstall": "Uninstall keyboard helper…" if self.helper and idle and self.team else None,
            "uninstalling": "Uninstalling keyboard helper…" if self.job == "uninstall" else None,
            "login": None if self.login is None else self.login == LOGIN_ENABLED,
        }

    def allow_accessibility(self) -> None:
        self.sys.ask_trust()
        self.sys.open(PRIVACY + "Accessibility")

    def allow_microphone(self) -> None:
        if self.mic == NOT_DETERMINED:
            self.sys.ask_mic()
        else:  # denied: only the user can turn it on
            self.sys.open(PRIVACY + "Microphone")

    def toggle_login(self) -> None:
        self.sys.set_login(self.login != LOGIN_ENABLED)  # waiting for approval counts as off: registering is harmless
        self.login = self.sys.login()
        if self.login == LOGIN_APPROVAL:
            self.sys.open_login_items()

    def install(self, auto: bool = False) -> None:
        """auto: the driver was just approved after an exit 2 (the poller starts it)."""
        if self.team:
            self._start("install", [SETUP_SH, "--binary", HELPER, "--team", self.team, "--user", self.user], auto)

    def install_for_typed(self) -> None:
        """The Typed delivery item's install: delivery becomes "text" only if this run succeeds."""
        if self.job is None:
            self.typed_wanted = True
            self.install()

    def uninstall(self) -> None:
        self._start("uninstall", [UNINSTALL_SH, "--user", self.user])

    def _start(self, job: str, cmd: list, auto: bool = False) -> None:
        if self.job is None:
            self.job = job
            self.spawn(self._run, job, cmd, auto)

    def _run(self, job: str, cmd: list, auto: bool = False) -> None:
        try:
            out, err = self.sys.run(admin_argv(PROMPTS[job], cmd))
        except OSError as e:
            out, err = "", str(e)
        code, reason = parse(out, err)
        print(f"setup: {job} exit {code}", *(out + "\n" + err).strip().splitlines(), sep="\n", flush=True)  # Show log
        if code == 0:  # setup restarted the helper: its first check of us is slow again
            self.helper = self.sys.ping(keyboard.FIRST_TIMEOUT_S) if job == "install" else False
        if job == "install" and code in (0, 2):  # 2: setup stopped before the helper, so it must run again
            self.waiting, self.approved = code == 2, False
            self.armed = code == 2 and not auto  # an automatic run that exits 2 again leaves it to the menu
        if job == "install":  # Typed waits on this run; exit 2 clears it, so the automatic finish never switches
            self.switch_typed, self.typed_wanted = self.typed_wanted and code == 0 and self.helper is True, False
        if job == "install" and code not in (0, 2):
            self.guiding = False  # Cancel or a failure stops the guide; the menu items still work
            self.guide_marker.unlink(missing_ok=True)
        self.done, self.job = (job, code, reason, self.guiding and not auto), None
