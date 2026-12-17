"""Setup from inside parachute.app: Accessibility, Microphone and the keyboard helper, plus Open at login.
Setup polls what's missing in a background thread and runs the admin install/uninstall in another; the menu's
timer (main thread) reads its fields and shows the alert a finished job leaves in `done`. Every macOS call goes
through `System`; tests pass a fake. OWNER: task R2b."""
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
VHID_TEAM, VHID_ID = "G43BCU2T37", "org.pqrs.Karabiner-DriverKit-VirtualHIDDevice"  # Karabiner's driver extension
APPROVE_NEEDED = "approve the keyboard driver in System Settings, then choose Install keyboard helper again"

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
PROMPTS = {"install": "parachute is installing its keyboard helper.",
           "uninstall": "parachute is removing its keyboard helper."}
CONFIRM = {
    "install": ("Install the keyboard helper?",
                "Skydive only takes typing from a keyboard, so parachute types your commands through a virtual one. "
                "This installs:\n\n"
                "• Karabiner's virtual keyboard driver, signed by its developer, downloaded from GitHub and checked "
                "against a fixed checksum\n"
                "• a small helper that runs as root and types only for parachute\n"
                "• two background items that start them\n\n"
                "macOS asks for your administrator password once, and may ask you to allow the driver.",
                "Install"),
    "uninstall": ("Uninstall the keyboard helper?",
                  "This removes the helper, its background items, and Karabiner's virtual keyboard driver if "
                  "parachute installed it (macOS asks you to approve that). parachute can't type into Skydive "
                  "until you install it again. macOS asks for your administrator password.",
                  "Uninstall"),
}
APPROVE = ("Approve the keyboard driver",
           "In System Settings, open General → Login Items & Extensions → Driver Extensions and turn on "
           "Karabiner-DriverKit-VirtualHIDDevice. Then choose Install keyboard helper… again.")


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


def outcome(job: str, code: int, reason: str) -> tuple[str, str, str, list[str]] | None:
    """The alert a finished job needs: (title, text, button, `open` args for the button), or None when it's done
    or the password dialog was cancelled. Setup exits 2 before installing the helper, so it must run again."""
    if code in (0, CANCELLED):
        return None
    if code == 2 and job == "install":
        return (*APPROVE, "Open System Settings", [DRIVER_PANE])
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
    """The Team ID in this process's own code signature: parachute.app signed with a Developer ID. None if ad hoc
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


class Setup:
    """What parachute still needs. helper=False: never ping (dry run). login=False: no Open at login item."""

    def __init__(self, system, team: str | None, user: str, helper: bool = True, login: bool = False):
        self.sys, self.team, self.user, self.check_helper, self.check_login = system, team, user, helper, login
        self.trusted, self.mic = True, AUTHORIZED
        self.helper = None  # None: not checked (yet, or never in a dry run)
        self.login = None  # SMAppServiceStatus; None hides the item
        self.job = None  # "install" or "uninstall" while osascript runs
        self.waiting = self.approved = False  # setup exited 2: the driver awaits the user's approval; approved yet?
        self.done = None  # (job, exit code, reason) for the main thread's alert
        self.pinged, self.logged = 0.0, None
        self.spawn = lambda fn, *args: threading.Thread(target=fn, args=args, daemon=True).start()

    def poll(self, now: float) -> None:
        """One round. The first ping is the warm-up: the helper's first signature check of us takes ~1.3 s, and
        this way it doesn't land on a command."""
        self.trusted, self.mic = self.sys.trusted(), self.sys.mic()
        if self.check_login:
            self.login = self.sys.login()
        if self.check_helper and self.job is None and (self.helper is not True or now - self.pinged >= OK_PING_S):
            self.pinged = now
            self.helper = self.sys.ping()
        if self.waiting and self.job is None:
            self.approved = self.sys.driver_approved()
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
                                            "keyboard helper", self.helper is False)) if missing]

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

    def install(self) -> None:
        if self.team:
            self._start("install", [SETUP_SH, "--binary", HELPER, "--team", self.team, "--user", self.user])

    def uninstall(self) -> None:
        self._start("uninstall", [UNINSTALL_SH, "--user", self.user])

    def _start(self, job: str, cmd: list) -> None:
        if self.job is None:
            self.job = job
            self.spawn(self._run, job, cmd)

    def _run(self, job: str, cmd: list) -> None:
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
        self.done, self.job = (job, code, reason), None
