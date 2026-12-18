"""Setup from inside Parachute.app: Accessibility, Microphone and the keyboard helper, plus Open at login.
Setup polls what's missing in a background thread and runs the admin install/uninstall in another; the menu's
timer (main thread) reads its fields, shows the alert a finished job leaves in `done`, and does what step() returns:
open the setup window (first run, signed app only) or relaunch after Accessibility. The window (SetupWindow, main
thread) re-reads Accessibility and Microphone every second and ticks its rows off. Every macOS call goes through
`System`; tests pass a fake, and a fake window.
OWNER: tasks R2b, R6, G3."""
import ctypes
import subprocess
import threading
import time
from pathlib import Path
from typing import NamedTuple

import objc
from AppKit import (NSApplication, NSAttributedString, NSBackingStoreBuffered, NSBox, NSBoxCustom, NSButton, NSColor,
                    NSFloatingWindowLevel, NSFont, NSFontAttributeName, NSFontWeightBold, NSFontWeightMedium,
                    NSFontWeightSemibold, NSForegroundColorAttributeName, NSImage, NSImageView,
                    NSMakeRect, NSMutableAttributedString, NSNoTitle, NSNormalWindowLevel, NSSwitch,
                    NSTextAlignmentCenter, NSTextAlignmentRight, NSTextField, NSView, NSWindow,
                    NSWindowStyleMaskClosable, NSWindowStyleMaskFullSizeContentView, NSWindowStyleMaskTitled,
                    NSWindowTitleHidden, NSWorkspace)
from Foundation import NSObject, NSRunLoop, NSRunLoopCommonModes, NSTimer

from parachute import config, keyboard

HERE = Path(__file__).parent
HELPER = HERE / "bin" / "parachute-keyboard"  # scripts/build_app.sh puts the release helper and both scripts here
SETUP_SH = HERE / "scripts" / "setup_keyboard.sh"
UNINSTALL_SH = HERE / "scripts" / "uninstall_keyboard.sh"
APP_ICON = HERE / "assets" / "parachute.icns"  # Briefcase ships the whole package, assets included
PRIVACY = "x-apple.systempreferences:com.apple.preference.security?Privacy_"
DRIVER_PANE = "x-apple.systempreferences:com.apple.LoginItems-Settings.extension"  # Login Items & Extensions
NOT_DETERMINED, AUTHORIZED = 0, 3  # AVAuthorizationStatus (1 restricted, 2 denied)
LOGIN_ENABLED, LOGIN_APPROVAL = 1, 2  # SMAppServiceStatus (0 not registered, 3 not found)
CANCELLED = -128  # AppleScript's "User canceled.": the password dialog's Cancel
POLL_S, OK_PING_S = 3.0, 60.0  # a missing helper is pinged every poll, a working one every minute
RESUME_S = 600.0  # a relaunch's guide marker counts this long; older, the welcome asks again (e.g. after a crash)
RESTART_NOTICE_S = 0.9  # the Accessibility row says RESTARTING this long first: the menu's next 1 s tick relaunches
FLOAT_S = 3.0  # after a relaunch the window floats this long, or until it's key: System Settings is in front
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


# The setup window (G3), word for word from the approved mockup
TITLE = "Welcome to Parachute"
ROW_TEXT = {"mic": "Hears the wake word. Audio never leaves your Mac.",
            "ax": "Opens Skydive and presses its buttons. Parachute restarts itself once you allow it.",
            "helper": "Lets Parachute type commands you say in one breath. Asks for your admin password."}
RESTARTING = "Restarting Parachute…"  # the Accessibility row, just before the relaunch
RELAUNCHED = "Parachute restarted to finish setting up Accessibility."  # under the subtitle, in the reopened window


class Row(NamedTuple):
    """One row of the setup window. mark: "✓" done, a step number (required) or "+" (optional)."""
    key: str  # "mic", "ax", "helper" or "login" (the toggle)
    mark: str
    title: str
    badge: str | None  # "Optional"
    text: str
    status: str | None  # shown instead of the button: "Allowed", "Installed", "Installing…", …
    button: str | None
    enabled: bool = True


def subtitle(word: str) -> str:
    return f"Parachute keeps Skydive off until you say “{word[:1].upper() + word[1:]}”.\nTwo permissions and you're done."


def tip(word: str) -> tuple[str, str]:
    """The how-to-talk tip: its bold start, then the rest."""
    return "How to talk to it:", f" say “{word[:1].upper() + word[1:]}”, wait for the chime, then say your command."


def wake_word() -> str:
    return (config._live or config.Config()).wake.word  # the running config: the menu may have renamed it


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
        # the setup window: offered once after the first poll (signed app, not a dry run), or from the menu
        self.marker = config.HOME_CONFIG.parent / "login-asked"  # Open at login answered (Done): once ever
        self.polled = False
        self.offer = None  # "window" until the main thread opens it
        self.did = set()  # step() actions done this launch ("window", "relaunch")
        self.win = None  # the open window (main thread), else None
        self.make_window = lambda setup: SetupWindow.alloc().init().build(setup)  # tests pass a fake
        self.word = wake_word
        self.typed = typed  # () -> bool, read live: delivery is "text", so the keyboard helper is needed
        self.typed_wanted = self.switch_typed = False  # Typed chosen: its install runs; it succeeded: switch now
        # relaunch: the signed app, not a dry run (open -n starts it with no arguments, so live)
        self.can_relaunch, self.relaunch_due, self.restart_hint = relaunch, False, False
        self.guide_marker = config.HOME_CONFIG.parent / "guide-running"  # relaunched with the window open: reopen it
        self.restarting = None  # step()'s clock time when the row started saying RESTARTING
        self.relaunched = False  # this process reopened the window a relaunch left open (until it closes)
        self.clock = time.monotonic
        self.spawn = lambda fn, *args: threading.Thread(target=fn, args=args, daemon=True).start()

    def poll(self, now: float) -> None:
        """One round. The first ping is the warm-up: the helper's first signature check of us takes ~1.3 s, and
        this way it doesn't land on a command."""
        self.tick()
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

    def tick(self) -> None:
        """Accessibility and Microphone, no prompts: each poll, and every second while the window is open."""
        trusted = self.sys.trusted()
        if self.polled and trusted and not self.trusted and self.can_relaunch:
            self.relaunch_due = True  # this process stays blind to other apps' AX until it's relaunched
        self.trusted, self.mic = trusted, self.sys.mic()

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

    def steps_left(self) -> int:
        """Required rows not done: Microphone, Accessibility, and the keyboard helper only in Typed. No UI."""
        return len(self.needs())

    def login_question(self) -> bool:
        return self.check_login and self.login != LOGIN_ENABLED and not self.marker.exists()

    def login_on(self) -> bool:
        return self.login in (LOGIN_ENABLED, LOGIN_APPROVAL)

    def login_default(self) -> bool:
        """The window's Open at login toggle: on by default, else as it is now once Done has recorded an answer."""
        return self.login_on() or not self.marker.exists()

    def rows(self) -> list[Row]:
        mic, ax, typed = self.mic == AUTHORIZED, self.trusted, self.typed()
        helper = ("Installed" if self.helper else "Installing…" if self.job == "install" else
                  "Waiting for approval" if self.waiting and not self.approved else None)
        return [Row("mic", "✓" if mic else "1", "Microphone", None, ROW_TEXT["mic"], "Allowed" if mic else None,
                    None if mic else "Allow…"),
                Row("ax", "✓" if ax else "2", "Accessibility", None, ROW_TEXT["ax"],
                    (RESTARTING if self.restarting is not None and not self.restart_hint else "Allowed") if ax else
                    None, None if ax else "Allow…"),
                Row("helper", "✓" if self.helper else "3" if typed else "+", "Keyboard helper",
                    None if typed else "Optional", ROW_TEXT["helper"], helper, None if helper else "Install…",
                    bool(self.team) and self.check_helper and self.job is None),  # as the menu: never in a dry run
                *([Row("login", "+", "Open at login", None, "", None, None)] if self.check_login else [])]

    def can_finish(self) -> bool:
        """Done: once Microphone and Accessibility are allowed (in Typed too; the menu keeps Finish Setup…)."""
        return self.mic == AUTHORIZED and self.trusted

    def default_button(self) -> str:
        """What Return presses: the next step's button, the first required row still missing (Microphone,
        Accessibility, then the helper in Typed), else Done. A helper installing or waiting for approval: Done."""
        missing = next((r for r in self.rows() if r.mark.isdigit()), None)  # a number: required and not done
        return missing.key if missing and missing.button and missing.enabled else "done"

    def key_equivalents(self) -> dict[str, str]:
        """Each button's key: Return on the default one only (the blue one), Escape on Later."""
        default = self.default_button()
        return {**{key: "\r" if key == default else "" for key in ("mic", "ax", "helper", "done")}, "later": "\x1b"}

    def press(self, key: str) -> None:
        """A row's button: the menu's own Allow…/Install paths (Accessibility: its prompt and its pane)."""
        {"mic": self.allow_microphone, "ax": self.allow_accessibility, "helper": self.install}[key]()

    def show_window(self) -> None:
        """Open the setup window, or bring it to the front (main thread): the first run, a relaunch mid-setup and the
        menu's Finish Setup…"""
        fresh = self.win is None
        if fresh:
            print("setup: showing the setup window", flush=True)
            self.win = self.make_window(self)
        self.win.show(fresh and self.relaunched)  # the reopened window: over System Settings (present)

    def note(self) -> str | None:
        """The line under the subtitle: only in the window a relaunch reopened."""
        return RELAUNCHED if self.relaunched else None

    def finish(self, login_on: bool | None) -> None:
        """Done: apply and record the Open at login toggle (None: no toggle), then close. Later only closes."""
        if not self.can_finish():
            return
        if login_on is not None:
            self.answer_login(login_on)
        if self.win is not None:
            self.win.close()

    def later(self) -> None:
        """Later: only closes the window. It records and applies nothing, not even the login toggle."""
        if self.win is not None:
            self.win.close()

    def closed(self) -> None:
        """The window closed (Later, Done or its close button): the relaunch marker goes too, unless it's for the
        relaunch under way."""
        self.win, self.relaunched = None, False
        if "relaunch" not in self.did:
            self.guide_marker.unlink(missing_ok=True)

    def resuming(self) -> bool:
        """A relaunch with the window open left a fresh marker. A stale or unreadable one is deleted."""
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
        """The "relaunch" step (main thread, no alert up): with the window open, mark it so the new process reopens it,
        then start that process; the caller quits. If it can't, the status line asks for a restart instead."""
        if self.win is not None:
            self.guide_marker.parent.mkdir(parents=True, exist_ok=True)
            self.guide_marker.write_text(f"{time.time()}\n")
        print("setup: relaunching to apply Accessibility", flush=True)
        if self.sys.relaunch():
            return True
        self.guide_marker.unlink(missing_ok=True)
        self.restart_hint = True
        return False

    def first_offer(self) -> str | None:
        """After the first poll: the window if a required step or the login question is open, or if a relaunch left
        it open. Only in the signed app (a team) and not in a dry run (it never checks the helper)."""
        if not (self.team and self.check_helper):
            return None
        if self.resuming():
            print("setup: reopening the setup window after the relaunch", flush=True)
            self.relaunched = True
            return "window"
        return "window" if self.needs() or self.login_question() else None

    def step(self) -> str | None:
        """The menu timer's next action, or None: "window" (open it, once) or "relaunch" (Accessibility was just
        granted: once per process, never during an install). The relaunch waits RESTART_NOTICE_S while the row says
        RESTARTING, so the window doesn't just vanish; closing it meanwhile doesn't stop the relaunch."""
        if self.offer:
            return self.offer
        if self.relaunch_due and "relaunch" not in self.did and self.job is None:
            if self.restarting is None:
                self.restarting = self.clock()
                if self.win is not None:
                    self.win.update()  # now, not on the window's next tick
            elif self.clock() - self.restarting >= RESTART_NOTICE_S:
                return "relaunch"
        return None

    def do(self, action: str) -> None:
        """Mark `action` done, then open the window; the caller does "relaunch" (relaunch_now, then quit)."""
        self.did.add(action)
        if action == "window":
            self.offer = None
            self.show_window()

    def answer_login(self, yes: bool) -> None:
        """Done's Open at login: recorded (once ever), applied if it changes anything. Failures and a pending
        approval are logged, never a settings window."""
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text("yes\n" if yes else "no\n")
        if yes == self.login_on():
            return
        try:
            self.sys.set_login(yes)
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
        self.done, self.job = (job, code, reason, self.win is not None and not auto), None  # the window guides


# The setup window's AppKit glue (main thread only; tests use a fake window). Setup decides every text and state.

W = 500  # the mockup's width


class _Flipped(NSView):
    def isFlipped(self):
        return True  # lay out from the top, like the mockup


def _label(parent, text, frame, size=13.0, weight=None, color=None, align=None, wrap=False):
    field = (NSTextField.wrappingLabelWithString_ if wrap else NSTextField.labelWithString_)(text)
    field.setFont_(NSFont.systemFontOfSize_(size) if weight is None else NSFont.systemFontOfSize_weight_(size, weight))
    field.setFrame_(frame)
    if color is not None:
        field.setTextColor_(color)
    if align is not None:
        field.setAlignment_(align)
    parent.addSubview_(field)
    return field


def _fill(parent, frame, radius, color, border=None):
    """A filled rounded rectangle; NSBox's colors follow light and dark mode."""
    box = NSBox.alloc().initWithFrame_(frame)
    box.setBoxType_(NSBoxCustom)
    box.setTitlePosition_(NSNoTitle)
    box.setCornerRadius_(radius)
    box.setFillColor_(color)
    box.setBorderWidth_(1.0 if border else 0.0)
    if border:
        box.setBorderColor_(border)
    parent.addSubview_(box)
    return box


def app_icon() -> NSImage:
    """Parachute's icon from the package, so source runs and offscreen renders show it too; the app's own icon only
    if the file is missing."""
    icon = NSImage.alloc().initWithContentsOfFile_(str(APP_ICON))
    return icon if icon is not None else NSApplication.sharedApplication().applicationIconImage()


def present(win, app, workspace, relaunched: bool, after) -> None:
    """Bring the setup window forward (main thread). macOS 14+ may refuse a background app's activation (cooperative
    activation), so the window is also ordered front regardless. After a relaunch System Settings is in front: the
    window floats over it for FLOAT_S (after: (seconds, fn), a one-shot timer), or until it's key
    (SetupWindow.windowDidBecomeKey_), and the frontmost app is logged once activation had a moment."""
    if relaunched:
        win.setLevel_(NSFloatingWindowLevel)  # first: becoming key during the calls below drops it at once
        after(FLOAT_S, lambda: win.setLevel_(NSNormalWindowLevel))
    if app.respondsToSelector_("activate"):
        app.activate()  # macOS 14+
    else:
        app.activateIgnoringOtherApps_(True)
    win.makeKeyAndOrderFront_(None)
    win.orderFrontRegardless()
    if relaunched:
        def frontmost():
            front = workspace.frontmostApplication()
            print(f"setup: window shown after relaunch (frontmost: {front and front.bundleIdentifier()})", flush=True)
        after(0.5, frontmost)


def _text(part: str, weight) -> NSAttributedString:
    return NSAttributedString.alloc().initWithString_attributes_(part, {
        NSFontAttributeName: NSFont.systemFontOfSize_weight_(12.5, weight),
        NSForegroundColorAttributeName: NSColor.labelColor()})


class SetupWindow(NSObject):
    """The setup window. Its buttons and toggle call Setup; a 1 s timer re-reads Accessibility and Microphone (no
    prompts) and redraws. Closing it, any way, stops the timer and tells Setup (closed)."""

    @objc.python_method
    def build(self, setup):
        self.setup, self.actions, self.widgets, self.switch, self.last_err = setup, [], {}, None, None
        secondary, word = NSColor.secondaryLabelColor(), setup.word()
        view = _Flipped.alloc().initWithFrame_(NSMakeRect(0, 0, W, 1000))
        icon = NSImageView.imageViewWithImage_(app_icon())
        icon.setFrame_(NSMakeRect((W - 90) / 2, 25, 90, 90))  # Apple's grid: a 72 pt square, as in the mockup
        view.addSubview_(icon)
        _label(view, TITLE, NSMakeRect(20, 116, W - 40, 26), 20, NSFontWeightBold, align=NSTextAlignmentCenter)
        _label(view, subtitle(word), NSMakeRect(30, 146, W - 60, 36), color=secondary, align=NSTextAlignmentCenter,
               wrap=True)
        rows, y = setup.rows(), 196
        if note := setup.note():
            _label(view, note, NSMakeRect(30, 188, W - 60, 17), 12, NSFontWeightMedium, align=NSTextAlignmentCenter)
            y += 24
        _fill(view, NSMakeRect(22, y, W - 44, sum(62 if r.text else 46 for r in rows)), 10,
              NSColor.controlBackgroundColor(), NSColor.separatorColor())
        for i, r in enumerate(rows):
            h = 62 if r.text else 46
            if i:
                _fill(view, NSMakeRect(22, y, W - 44, 1), 0, NSColor.separatorColor())
            w = self.widgets[r.key] = {"circle": _fill(view, NSMakeRect(36, y + (h - 26) / 2, 26, 26), 13,
                                                       NSColor.clearColor())}
            w["mark"] = _label(view, "", NSMakeRect(36, y + (h - 16) / 2, 26, 16), 12, NSFontWeightSemibold,
                               align=NSTextAlignmentCenter)
            title = _label(view, r.title, NSMakeRect(74, y + (11 if r.text else 15), 200, 17), 13, NSFontWeightSemibold)
            title.sizeToFit()
            if r.key == "helper":  # its "Optional" badge, hidden in Typed
                x = 74 + title.frame().size.width + 6
                w["badge"] = (_fill(view, NSMakeRect(x, y + 12, 58, 16), 8, NSColor.quaternaryLabelColor()),
                              _label(view, "Optional", NSMakeRect(x, y + 13, 58, 14), 10.5, NSFontWeightSemibold,
                                     secondary, NSTextAlignmentCenter))
            if r.text:
                _label(view, r.text, NSMakeRect(74, y + 29, 288, 30), 11.5, color=secondary, wrap=True)
            if r.key == "login":
                self.switch = NSSwitch.alloc().initWithFrame_(NSMakeRect(W - 76, y + (h - 22) / 2, 40, 22))
                self.switch.setState_(int(setup.login_default()))
                view.addSubview_(self.switch)
            else:
                w["status"] = _label(view, "", NSMakeRect(W - 176, y + (h - 17) / 2, 140, 17), 12, NSFontWeightMedium,
                                     align=NSTextAlignmentRight)
                # RESTARTING is too long beside the row's text: on the title's line instead
                w["frames"] = (w["status"].frame(), NSMakeRect(W - 236, y + (11 if r.text else 15), 200, 17))
                w["button"] = self.button(view, NSMakeRect(W - 132, y + (h - 28) / 2, 96, 28),
                                          lambda key=r.key: setup.press(key))
            y += h
        y += 14
        _fill(view, NSMakeRect(22, y, W - 44, 48), 9, NSColor.systemBlueColor().colorWithAlphaComponent_(0.1))
        mic = NSImageView.imageViewWithImage_(NSImage.imageWithSystemSymbolName_accessibilityDescription_("mic", None))
        mic.setContentTintColor_(NSColor.systemBlueColor())
        mic.setFrame_(NSMakeRect(34, y + 14, 20, 20))
        view.addSubview_(mic)
        bold, rest = tip(word)
        text = NSMutableAttributedString.alloc().initWithAttributedString_(_text(bold, NSFontWeightSemibold))
        text.appendAttributedString_(_text(rest, 0.0))  # 0.0: NSFontWeightRegular
        _label(view, "", NSMakeRect(62, y + 7, W - 98, 34), wrap=True).setAttributedStringValue_(text)
        y += 48 + 18
        self.later = self.button(view, NSMakeRect(W - 198, y, 84, 28), setup.later, "Later")
        self.done = self.button(view, NSMakeRect(W - 106, y, 84, 28), lambda: setup.finish(
            None if self.switch is None else bool(self.switch.state())), "Done")
        height = y + 28 + 20
        view.setFrame_(NSMakeRect(0, 0, W, height))
        style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskFullSizeContentView
        self.win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(NSMakeRect(0, 0, W, height), style,
                                                                                 NSBackingStoreBuffered, False)
        self.win.setTitle_(TITLE)  # hidden, but VoiceOver and Mission Control read it
        self.win.setTitleVisibility_(NSWindowTitleHidden)
        self.win.setTitlebarAppearsTransparent_(True)
        self.win.setReleasedWhenClosed_(False)
        self.win.setContentView_(view)
        self.win.setDelegate_(self)
        self.win.center()
        self.update()
        self.timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(1.0, self, "tick:", None, True)
        NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSRunLoopCommonModes)  # ticks under menus, too
        return self

    @objc.python_method
    def button(self, view, frame, action, title=""):
        b = NSButton.buttonWithTitle_target_action_(title, self, "act:")
        b.setFrame_(frame)
        b.setTag_(len(self.actions))
        self.actions.append(action)
        view.addSubview_(b)
        return b

    @objc.python_method
    def update(self):
        s, green, blue, secondary = self.setup, NSColor.systemGreenColor(), NSColor.systemBlueColor(), \
            NSColor.secondaryLabelColor()
        keys = s.key_equivalents()
        for r in s.rows():
            w = self.widgets[r.key]
            done, step = r.mark == "✓", r.mark.isdigit()
            w["circle"].setFillColor_(green if done else blue.colorWithAlphaComponent_(0.12) if step else
                                      NSColor.quaternaryLabelColor())
            w["mark"].setStringValue_(r.mark)
            w["mark"].setTextColor_(NSColor.whiteColor() if done else blue if step else secondary)
            for v in w.get("badge", ()):
                v.setHidden_(r.badge is None)
            if "button" in w:
                w["status"].setStringValue_(r.status or "")
                w["status"].setTextColor_(green if done and r.status != RESTARTING else secondary)
                w["status"].setFrame_(w["frames"][r.status == RESTARTING])
                w["button"].setHidden_(r.button is None)
                w["button"].setTitle_(r.button or "")
                w["button"].setEnabled_(r.enabled)
                w["button"].setKeyEquivalent_(keys[r.key])
        self.done.setEnabled_(s.can_finish())
        self.done.setKeyEquivalent_(keys["done"])
        self.later.setKeyEquivalent_(keys["later"])

    @objc.python_method
    def show(self, relaunched=False):
        present(self.win, NSApplication.sharedApplication(), NSWorkspace.sharedWorkspace(), relaunched, self.after)

    @objc.python_method
    def after(self, seconds, fn):
        """fn once, on the main thread, after `seconds` (never a sleep)."""
        NSTimer.scheduledTimerWithTimeInterval_repeats_block_(seconds, False, lambda timer: self.safely(fn))

    def windowDidBecomeKey_(self, note):
        self.win.setLevel_(NSNormalWindowLevel)  # clicked into or activated: no longer floats

    @objc.python_method
    def close(self):
        self.win.close()  # windowWillClose_ does the rest

    @objc.python_method
    def safely(self, fn):
        """An exception escaping a button or the timer would take the app down: log it (once) instead."""
        try:
            fn()
        except Exception as e:
            if repr(e) != self.last_err:
                self.last_err = repr(e)
                print(f"setup: {type(e).__name__} in the setup window: {e}", flush=True)

    def act_(self, sender):
        self.safely(self.actions[sender.tag()])
        self.safely(self.update)

    def tick_(self, timer):
        self.safely(self.setup.tick)
        self.safely(self.update)

    def windowWillClose_(self, note):
        self.timer.invalidate()
        self.setup.closed()
