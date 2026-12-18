"""scripts/build_app.sh: notarization verdicts, the Gatekeeper check and the plan. The script's own functions run
against stub `xcrun` and `spctl` first on PATH: never the real notarytool, stapler, spctl or the keychain."""
import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "build_app.sh"
PROFILE = "briefcase-macOS-ABCDE12345"
STUB = """#!/bin/sh
case "$(basename "$0") $1 $2" in
"xcrun notarytool submit" | "spctl -a -vvv") ;;
*) echo "stub $(basename "$0"): unexpected: $*" >&2; exit 99 ;;
esac
printf '%s' "$STUB_OUT"
exit "${STUB_RC:-0}"
"""


def functions(*names: str) -> str:
    text = SCRIPT.read_text()
    return "\n".join(re.search(rf"^{name}\(\) {{.*?^}}$", text, re.M | re.S).group(0) for name in names)


def run(tmp_path, body: str, out: str = "", rc: int = 0, *names: str,
        identity: str = "") -> subprocess.CompletedProcess:
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    for tool in ("xcrun", "spctl"):
        (stubs / tool).write_text(STUB)
        (stubs / tool).chmod(0o755)
    script = "\n".join([
        "set -eu",
        f"PLAN='' IDENTITY='{identity}' PROFILE={PROFILE}",
        # the guard: the stubs, never the real tools
        f'[ "$(command -v xcrun)" = "{stubs}/xcrun" ] && [ "$(command -v spctl)" = "{stubs}/spctl" ] || exit 98',
        functions("step", "die", "json_field", "notarize", "gatekeeper", "adhoc_shows", "adhoc_done", *names),
        body,
        "echo CONTINUED",
    ])
    env = {**os.environ, "PATH": f"{stubs}:/usr/bin:/bin", "STUB_OUT": out, "STUB_RC": str(rc)}
    return subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, env=env, timeout=20)


ACCEPTED = '{"id":"2efe2717-52ef-43a5-96dc-0797e4ca1041","message":"Processing complete","status":"Accepted"}'
INVALID = ACCEPTED.replace("Accepted", "Invalid")


@pytest.mark.parametrize("out, rc, status, submission", [
    (INVALID, 0, "Invalid", "2efe2717-52ef-43a5-96dc-0797e4ca1041"),
    (INVALID, 1, "Invalid", "2efe2717-52ef-43a5-96dc-0797e4ca1041"),
    ('{"id":"abc","status":"In Progress"}', 0, "In Progress", "abc"),
    ("Error: HTTP status code: 401. Unable to authenticate.", 0, "none", "<submission id>"),  # garbage
    ("", 0, "none", "<submission id>"),  # empty
    (ACCEPTED, 1, "Accepted", "2efe2717-52ef-43a5-96dc-0797e4ca1041"),  # non-zero exit, even with Accepted
    ("", 69, "none", "<submission id>"),  # non-zero exit, nothing printed
])
def test_notarize_aborts_on_anything_but_accepted(tmp_path, out, rc, status, submission):
    r = run(tmp_path, "notarize build/parachute-app.zip", out, rc)
    assert r.returncode == 1 and "CONTINUED" not in r.stdout
    assert f"notarizing build/parachute-app.zip: exit {rc}, status {status}" in r.stderr
    assert f"see why: xcrun notarytool log {submission} --keychain-profile {PROFILE}" in r.stderr


def test_notarize_continues_on_accepted(tmp_path):
    r = run(tmp_path, "notarize build/parachute-app.zip", ACCEPTED)
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "CONTINUED" and r.stderr == ""
    assert f"+ xcrun notarytool submit build/parachute-app.zip --keychain-profile {PROFILE} --wait " \
           "--output-format json" in r.stdout


@pytest.mark.parametrize("out, rc, ok", [
    ("p.app: accepted\nsource=Notarized Developer ID\norigin=Developer ID Application: X (ABCDE12345)\n", 0, True),
    ("p.app: accepted\nsource=Developer ID\norigin=Developer ID Application: X (ABCDE12345)\n", 0, False),
    ("p.app: rejected\nsource=Unnotarized Developer ID\n", 3, False),
    ("p.app: rejected\nsource=Notarized Developer ID\n", 3, False),  # spctl's exit decides too
    ("p.app: accepted\nsource=Notarized Developer ID (stale)\n", 0, False),  # the whole line, exactly
    ("", 0, False),
])
def test_gatekeeper_needs_source_notarized_developer_id_exactly(tmp_path, out, rc, ok):
    r = run(tmp_path, 'gatekeeper p.app || die "not notarized"', out, rc)
    assert (r.returncode, "CONTINUED" in r.stdout) == ((0, True) if ok else (1, False))


def test_ad_hoc_prints_the_notarization_blocks_and_runs_none(tmp_path):
    body = 'adhoc_shows "notarizing the app"\nnotarize x.zip\nstep xcrun stapler staple p.app\n' \
           'gatekeeper p.app || die "no"\nadhoc_done\n[ -z "$PLAN" ] && echo PLAN_RESTORED'
    r = run(tmp_path, body, "garbage that would fail", 99)  # the stubs would fail if they ran
    assert r.returncode == 0 and "PLAN_RESTORED" in r.stdout, r.stderr
    assert "Ad hoc, skipped: notarizing the app. With --identity this runs:" in r.stdout
    assert "+ xcrun stapler staple p.app" in r.stdout and "+ spctl -a -vvv p.app" in r.stdout


def plan(*args: str) -> list[str]:
    r = subprocess.run([str(SCRIPT), "--team", "ABCDE12345", *args, "--print-plan"], capture_output=True, text=True,
                       timeout=20, check=True)
    return r.stdout.splitlines()


def test_identity_plan_staples_the_app_before_the_dmg_is_built_then_the_dmg():
    lines = plan("--identity", "Developer ID Application: Test (ABCDE12345)")
    order = ["+ ditto -c -k --keepParent", "+ xcrun notarytool submit build/parachute-app.zip",
             "+ xcrun stapler staple build/", "+ xcrun stapler validate build/", "+ spctl -a -vvv build/",
             "+ hdiutil create", "+ hdiutil convert", "(ABCDE12345) -- dist/Parachute-",
             "+ xcrun notarytool submit dist/", "+ xcrun stapler staple dist/", "+ xcrun stapler validate dist/",
             "+ spctl -a -vvv -t open", "+ hdiutil attach -nobrowse", "+ spctl -a -vvv /tmp/parachute-dmg.",
             "+ hdiutil detach"]
    at = [next(i for i, line in enumerate(lines) if step in line) for step in order]
    assert at == sorted(at)
    assert not any(line.startswith("Ad hoc") for line in lines)


def test_ad_hoc_plan_shows_both_notarization_blocks():
    lines = plan()
    assert [line for line in lines if line.startswith("Ad hoc")] == [
        "Ad hoc, skipped: notarizing the app. With --identity this runs:",
        "Ad hoc, skipped: notarizing the dmg. With --identity this runs:"]
    assert sum(line.startswith("+ xcrun notarytool submit") for line in lines) == 2


@pytest.mark.parametrize("identity", [(), ("--identity", "Developer ID Application: Test (ABCDE12345)")])
def test_micwatch_is_built_into_the_package_then_re_signed_before_the_app_and_checked(identity):
    lines = plan(*identity)
    order = ["+ swiftc -O -target arm64-apple-macos14.2 helpers/micwatch.swift -o parachute/bin/micwatch",
             "+ uvx --python 3.12 briefcase create", "+ uvx --python 3.12 briefcase package",
             "--options runtime --identifier io.github.adamnaghs.parachute.micwatch -- "
             "build/parachute/macos/app/Parachute.app/Contents/Resources/app/parachute/bin/micwatch",
             "--options runtime --entitlements build/parachute/macos/app/Entitlements.plist -- "
             "build/parachute/macos/app/Parachute.app",
             "+ check: micwatch is in the app, executable", "+ check: micwatch has no entitlements",
             "+ check: micwatch is io.github.adamnaghs.parachute.micwatch",
             "+ check: micwatch has the hardened runtime", "+ ditto -c -k --keepParent"]
    at = [next(i for i, line in enumerate(lines) if step in line) for step in order]
    assert at == sorted(at)
    resign = next(line for line in lines if "parachute.micwatch --" in line)
    assert "--entitlements" not in resign and ("--timestamp" in resign) is bool(identity)


@pytest.mark.parametrize("identity", [(), ("--identity", "Developer ID Application: Test (ABCDE12345)")])
def test_the_smoke_check_runs_on_the_signed_app_then_its_signature_is_verified_again_before_notarizing(identity):
    lines = plan(*identity)
    order = ["+ check: the app verifies (deep, strict)", "+ cc -arch arm64 ", "-o build/smoke_runner "
             "scripts/smoke_runner.c", "+ smoke: build/smoke_runner /", "+ guard: env -i HOME=<tmp> BRIEFCASE_MAIN_MODULE=this /",
             "+ check: the app still verifies after the smoke and guard checks (deep, strict)",
             "+ ditto -c -k --keepParent"]
    at = [next(i for i, line in enumerate(lines) if step in line) for step in order]
    assert at == sorted(at)
    smoke = next(line for line in lines if line.startswith("+ smoke: "))
    assert smoke.endswith("/build/parachute/macos/app/Parachute.app parachute.stt mlx_whisper.transcribe "
                          "parakeet_mlx parakeet_mlx.audio sherpa_onnx AppKit huggingface_hub parachute.__main__ "
                          "parachute.audio parachute.clipboard parachute.config parachute.keyboard parachute.ledger "
                          "parachute.menubar parachute.settings parachute.settings_window parachute.setup "
                          "parachute.skydive parachute.wake")


def smoke(tmp_path, runner: str) -> subprocess.CompletedProcess:
    """smoke() on a fake app with a stub runner (its body below), never the real one or a real bundle."""
    app = tmp_path / "Parachute.app"
    (app / "Contents" / "Resources").mkdir(parents=True)
    (app / "Contents" / "Resources" / "x.py").write_text("x = 1\n")
    (tmp_path / "runner").write_text(f"#!/bin/sh\n{runner}\n")
    (tmp_path / "runner").chmod(0o755)
    return run(tmp_path, f"RUNNER={tmp_path}/runner SMOKE_MODULES='parachute.stt AppKit'\nsmoke {app}", "", 0,
               "listing", "smoke")


def test_smoke_passes_with_an_empty_temp_home_that_is_removed_after(tmp_path):
    r = smoke(tmp_path, 'echo "smoke: 2/2 imports ok with the app\'s own Python $*"\n'
                        'echo "home=$HOME entries=$(ls -A "$HOME" | wc -l | tr -d " ") path=$PATH"')
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "CONTINUED", r.stderr
    assert f"smoke: 2/2 imports ok with the app's own Python {tmp_path}/Parachute.app parachute.stt AppKit" in r.stdout
    home = re.search(r"^home=(\S+) entries=0 path=/usr/bin:/bin$", r.stdout, re.M).group(1)
    assert home.startswith("/tmp/parachute-smoke.") and not Path(home).exists()


@pytest.mark.parametrize("runner, why", [
    ('echo "smoke: FAILED: import parachute.stt: ModuleNotFoundError: No module named \'numba\'"\n'
     'echo "smoke: FAILED: import AppKit: ImportError: x"\necho "smoke: 0/2 imports ok"\nexit 1',
     "smoke check: exit 1; failed to import: parachute.stt AppKit (the app's own Python; see above)"),
    ('echo "smoke: FAILED: libpython is /usr/lib/x, not the app\'s"\nexit 2', "smoke check: exit 2 (the app's own"),
    ('mkdir "$1/Contents/Resources/__pycache__"', "smoke check: the bundle changed while its Python ran"),
    ('echo z >>"$1/Contents/Resources/x.py"', "smoke check: the bundle changed while its Python ran"),
])
def test_smoke_stops_the_build_when_an_import_fails_or_the_bundle_changes(tmp_path, runner, why):
    r = smoke(tmp_path, runner)
    assert r.returncode == 1 and "CONTINUED" not in r.stdout
    assert f"build_app: FAILED: {why}" in r.stderr


GUARD_STUB = """#!/bin/sh
touch "$(dirname "$0")/ran"
if read -r line; then stdin=data; else stdin=eof; fi
echo "args=$# mm=$BRIEFCASE_MAIN_MODULE home=$HOME stdin=$stdin stub_out=${STUB_OUT-unset}"
"""


def guard(tmp_path, launcher: str, identity: str) -> tuple[subprocess.CompletedProcess, Path]:
    """guard() on a fake app whose launcher is a stub (GUARD_STUB, then the given lines): never the real one."""
    macos = tmp_path / "Parachute.app" / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    (macos / "Parachute").write_text(GUARD_STUB + launcher + "\n")
    (macos / "Parachute").chmod(0o755)
    return run(tmp_path, f"NAME=Parachute\nguard {tmp_path}/Parachute.app", "", 0, "guard", identity=identity), macos


def test_guard_is_skipped_unsigned_and_never_runs_the_launcher(tmp_path):
    r, macos = guard(tmp_path, "exit 0", "")
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "CONTINUED", r.stderr
    assert "guard check: SKIPPED (unsigned build). With --identity this runs:" in r.stdout
    assert not (macos / "ran").exists()


def test_guard_passes_signed_on_exit_78_with_only_the_variable_and_no_stdin(tmp_path):
    r, macos = guard(tmp_path, 'echo "Parachute: refusing to start" >&2\nexit 78', "Developer ID Application: T")
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "CONTINUED", r.stderr
    assert "SKIPPED" not in r.stdout and (macos / "ran").exists()
    line = re.search(r"^args=0 mm=this home=(\S+) stdin=eof stub_out=unset$", r.stdout, re.M)
    assert line and line.group(1).startswith("/tmp/parachute-guard.") and not Path(line.group(1)).exists()


@pytest.mark.parametrize("launcher, why", [
    ('echo "Beautiful is better than ugly."\nexit 0', "guard check: the app ran BRIEFCASE_MAIN_MODULE=this"),
    ('echo "Beautiful is better than ugly." >&2\nexit 78', "guard check: the app ran BRIEFCASE_MAIN_MODULE=this"),
    ("exit 0", "guard check: exit 0, not 78 (sitecustomize.py's refusal)"),
    ("exit 1", "guard check: exit 1, not 78 (sitecustomize.py's refusal)"),
    ("kill -9 $$", "guard check: exit 137, not 78"),
])
def test_guard_stops_the_signed_build_unless_the_launcher_refused(tmp_path, launcher, why):
    r, _ = guard(tmp_path, launcher, "Developer ID Application: T")
    assert r.returncode == 1 and "CONTINUED" not in r.stdout
    assert f"build_app: FAILED: {why}" in r.stderr
