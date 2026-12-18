#!/bin/sh
# Builds Parachute.app (build/parachute/macos/app/) and dist/Parachute-<version>.dmg: the keyboard helper for team
# TEAMID first, then Briefcase, which bundles everything in parachute/ (helper in bin/, setup and uninstall scripts
# in scripts/, the models) and signs every Mach-O in it.
#   scripts/build_app.sh --team TEAMID [--identity ID [--quick]] [--clean] [--print-plan]
# Briefcase signs the helper like any library: the app's entitlements and no identifier, which setup_keyboard.sh's
# check refuses. So the helper is re-signed on its own (identifier io.github.adamnaghs.parachute.keyboard, hardened
# runtime, no entitlements), as is micwatch (skydive.py's replayd check, parachute/bin/micwatch), the app re-sealed
# over both, and the dmg made here, then verified before anything ships. Before notarizing, the signed app's own
# Python (driven by build/smoke_runner, scripts/smoke_runner.c, which never ships) must import what the app uses.
# --identity: a Developer ID Application identity. The app is then notarized and stapled (so the copy in
#   /Applications carries its ticket), the dmg built from it, then the dmg notarized and stapled (notarytool keychain
#   profile briefcase-macOS-TEAMID). Without it everything is signed ad hoc and nothing is notarized: fine for
#   checking the bundle's layout and signatures, but it doesn't launch, because library validation (on: see
#   pyproject's entitlements) refuses ad hoc libraries, which carry no Team ID.
# --quick (needs --identity): a signed test build, never notarized: everything above but notarytool, stapler and the
#   Gatekeeper checks that need a ticket, into dist/Parachute-<version>-quick.dmg. Not for release: the keyboard
#   helper refuses an app that isn't notarized.
# Briefcase's create (support package, stub, dependencies) is reused when build/create-stamp still matches what
#   decides it (create_inputs) and the last build wasn't stapled; then `briefcase update` only replaces the app code.
# --clean: create from scratch anyway.
# --print-plan: print the commands instead of running them.
# Needs Xcode command line tools and uv (Briefcase runs through uvx, it isn't a project dependency).
set -eu
TEAM='' IDENTITY='' PLAN='' QUICK='' CLEAN=''
usage() { echo "usage: $0 --team TEAMID [--identity ID [--quick]] [--clean] [--print-plan]" >&2 && exit 1; }
while [ $# -gt 0 ]; do
  case $1 in
  --team) [ $# -ge 2 ] || usage; TEAM=$2 && shift ;;
  --identity) [ $# -ge 2 ] || usage; IDENTITY=$2 && shift ;;
  --print-plan) PLAN=1 ;;
  --quick) QUICK=1 ;;
  --clean) CLEAN=1 ;;
  *) usage ;;
  esac
  shift
done
[ -z "$QUICK" ] || [ -n "$IDENTITY" ] || {
  echo "build_app: --quick needs --identity: it's a signed test build (an ad hoc build is never notarized anyway)" >&2
  exit 1
}
cd "$(dirname "$0")/.."
PROFILE=briefcase-macOS-$TEAM # the notarytool keychain profile `briefcase package --identity` stores

step() { # print the command; run it unless --print-plan
  echo "+ $*"
  [ -n "$PLAN" ] || "$@"
}
die() {
  echo "build_app: FAILED: $*" >&2
  exit 1
}
check() { # $1 = what must hold, then a test command; aborts the build if it fails (skipped with --print-plan)
  what=$1
  shift
  echo "+ check: $what"
  [ -n "$PLAN" ] || "$@" || die "$what"
}
json_field() { # $1 = key, $2 = notarytool's JSON output; empty if it isn't JSON or lacks the key
  printf '%s' "$2" | plutil -extract "$1" raw -o - - 2>/dev/null || true
}
notarize() { # $1 = file to submit; aborts unless notarytool's verdict is Accepted
  echo "+ xcrun notarytool submit $1 --keychain-profile $PROFILE --wait --output-format json"
  [ -z "$PLAN" ] || return 0
  rc=0
  out=$(xcrun notarytool submit "$1" --keychain-profile "$PROFILE" --wait --output-format json) || rc=$?
  printf '%s\n' "$out"
  status=$(json_field status "$out")
  id=$(json_field id "$out")
  if [ "$rc" -ne 0 ] || [ "$status" != Accepted ]; then
    echo "build_app: FAILED: notarizing $1: exit $rc, status ${status:-none}, submission ${id:-none}" >&2
    echo "build_app: see why: xcrun notarytool log ${id:-<submission id>} --keychain-profile $PROFILE" >&2
    exit 1
  fi
}
gatekeeper() { # $1 = path, then spctl options; true only if Gatekeeper accepts it as notarized
  path=$1
  shift
  echo "+ spctl -a -vvv${*:+ $*} $path"
  [ -z "$PLAN" ] || return 0
  out=$(spctl -a -vvv "$@" "$path" 2>&1) || { printf '%s\n' "$out"; return 1; }
  printf '%s\n' "$out"
  printf '%s\n' "$out" | grep -qx "source=Notarized Developer ID"
}
adhoc_shows() { # ad hoc: print the next block (it needs the real identity) instead of running it
  [ -z "$IDENTITY" ] || return 0
  SAVED_PLAN=$PLAN PLAN=1
  echo "Ad hoc, skipped: $1. With --identity this runs:"
}
adhoc_done() {
  [ -n "$IDENTITY" ] || PLAN=$SAVED_PLAN
}
signature() { codesign -dv -- "$1" 2>&1; }
no_entitlements() { [ -z "$(codesign -d --entitlements - --xml -- "$1" 2>/dev/null)" ]; }
identifier_is() { signature "$1" | grep -qx "Identifier=$2"; }
hardened() { signature "$1" | grep -q "^CodeDirectory .*flags=.*runtime"; }
listing() { # size and path of everything in $1
  (cd "$1" && find . -exec stat -f '%z %N' {} + | LC_ALL=C sort)
}
smoke() { # $1 = the app (absolute). Its own Python imports SMOKE_MODULES (scripts/smoke_runner.c, isolated) with an
  # empty HOME, no network and 60 s; any failure stops the build, naming the modules. The bundle mustn't change.
  # shellcheck disable=SC2086 # one line, one space between modules
  echo "+ smoke: $RUNNER $1" $SMOKE_MODULES
  [ -z "$PLAN" ] || return 0
  tmp=$(mktemp -d /tmp/parachute-smoke.XXXXXX)
  mkdir "$tmp/home"
  listing "$1" >"$tmp/before"
  rc=0
  # shellcheck disable=SC2086 # SMOKE_MODULES: one argument per module
  out=$(env -i HOME="$tmp/home" PATH=/usr/bin:/bin HF_HUB_OFFLINE=1 perl -e 'alarm shift; exec @ARGV' 60 \
    sandbox-exec -p '(version 1)(allow default)(deny network*)' "$RUNNER" "$1" $SMOKE_MODULES 2>&1) || rc=$?
  printf '%s\n' "$out"
  listing "$1" >"$tmp/after"
  same=1
  cmp -s "$tmp/before" "$tmp/after" || same=''
  rm -rf "$tmp"
  bad=$(printf '%s\n' "$out" | sed -n 's/^smoke: FAILED: import \([^:]*\):.*/\1/p' | paste -s -d ' ' -)
  [ -z "$bad" ] || bad="; failed to import: $bad"
  [ "$rc" -ne 142 ] || bad="; timed out after 60 s" # SIGALRM
  [ "$rc" -eq 0 ] || die "smoke check: exit $rc$bad (the app's own Python; see above)"
  [ -n "$same" ] || die "smoke check: the bundle changed while its Python ran"
}
guard() { # $1 = the app. Its launcher, told to run `this` in place of parachute, must stop in sitecustomize.py
  # (bundle/sitecustomize.py) with exit 78 before the Zen of Python prints. Never run it without that variable.
  # Ad hoc it can't load its ad hoc libraries (library validation), so only the signed build runs it.
  [ -n "$IDENTITY" ] || echo "guard check: SKIPPED (unsigned build). With --identity this runs:"
  echo "+ guard: env -i HOME=<tmp> BRIEFCASE_MAIN_MODULE=this $1/Contents/MacOS/$NAME </dev/null (10 s, expect exit 78)"
  [ -z "$PLAN" ] && [ -n "$IDENTITY" ] || return 0
  tmp=$(mktemp -d /tmp/parachute-guard.XXXXXX)
  rc=0
  out=$(perl -e 'alarm shift; exec @ARGV' 10 env -i HOME="$tmp" BRIEFCASE_MAIN_MODULE=this \
    "$1/Contents/MacOS/$NAME" </dev/null 2>&1) || rc=$?
  rm -rf "$tmp"
  printf '%s\n' "$out"
  case $out in *"Beautiful is better than ugly"*) die "guard check: the app ran BRIEFCASE_MAIN_MODULE=this" ;; esac
  [ "$rc" -ne 142 ] || die "guard check: timed out after 10 s" # SIGALRM
  [ "$rc" -eq 78 ] || die "guard check: exit $rc, not 78 (sitecustomize.py's refusal)"
}
create_inputs() { # what decides `briefcase create`'s output beyond the app code, which `briefcase update` replaces:
  # the app's config and dependencies, its icon (create-only), and Briefcase and its Python (template, support, stub)
  shasum -a 256 pyproject.toml uv.lock "$ICON"
  uvx --python 3.12 --from briefcase python -c \
    'import briefcase, platform; print("briefcase", briefcase.__version__, "python", platform.python_version())'
}
create_why() { # $1 = create_inputs' output now. Nothing if the last create can be reused, else why not
  if [ -n "$CLEAN" ]; then
    echo "--clean"
  elif [ ! -d "$APP" ]; then
    echo "no bundle"
  elif [ -e "$APP/Contents/CodeResources" ]; then
    echo "the last build was stapled" # the app's ticket; re-signing invalidates it (man stapler), it would stay
  elif [ ! -f "$STAMP" ]; then
    echo "no stamp"
  elif [ "$(cat "$STAMP")" != "$1" ]; then
    echo "changed: $(printf '%s\n' "$1" | grep -vxF -f "$STAMP" | sed 's/^[0-9a-f]\{64\}  //' | paste -s -d ' ' -)"
  fi
}
on_exit() { # every exit: Briefcase's package never stays in dist/; nor our dmg if the build died after replacing it
  rm -rf "dist/$NAME.app" "dist/$NAME-$VERSION.app.zip"
  [ "$OURS" != writing ] || rm -f "$DMG"
}
VERSION=$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -n 1)
NAME=$(sed -n 's/^formal_name = "\(.*\)"$/\1/p' pyproject.toml | head -n 1) # Briefcase's bundle name: Parachute.app
[ -n "$NAME" ] && [ -n "$VERSION" ] || die "no formal_name or version in pyproject.toml"
APP=build/parachute/macos/app/$NAME.app # Briefcase's build dir is the app's lowercase name
ENTITLEMENTS=build/parachute/macos/app/Entitlements.plist # Briefcase writes it from pyproject's entitlement.*
HELPER=$APP/Contents/Resources/app/parachute/bin/parachute-keyboard
MICWATCH=$APP/Contents/Resources/app/parachute/bin/micwatch
APP_ID=io.github.adamnaghs.parachute HELPER_ID=io.github.adamnaghs.parachute.keyboard
MICWATCH_ID=io.github.adamnaghs.parachute.micwatch
RUNNER=build/smoke_runner # scripts/smoke_runner.c; build/ only, never in the app
PYHEADERS=build/parachute/macos/app/support/Python.xcframework/macos-arm64_x86_64/Python.framework/Headers
# What the app imports at startup or on a command: stt first (its numba/scipy stub), then what cleanup_paths trims around
SMOKE_MODULES="parachute.stt mlx_whisper.transcribe parakeet_mlx parakeet_mlx.audio sherpa_onnx AppKit huggingface_hub
parachute.__main__ parachute.audio parachute.clipboard parachute.config parachute.keyboard parachute.ledger
parachute.menubar parachute.settings parachute.settings_window parachute.setup parachute.skydive parachute.wake"
ICON=parachute/assets/parachute.icns # pyproject's icon; create puts it in Contents/Resources, update doesn't
STAMP=build/create-stamp
RELEASE_DMG=dist/$NAME-$VERSION.dmg # the full build's: nothing but a notarized dmg ever sits there
FULL=''
if [ -z "$IDENTITY" ]; then
  DMG=dist/$NAME-$VERSION-adhoc.dmg
elif [ -n "$QUICK" ]; then
  DMG=dist/$NAME-$VERSION-quick.dmg
else
  DMG=$RELEASE_DMG FULL=1
fi
[ -n "$FULL" ] || [ "$DMG" != "$RELEASE_DMG" ] || die "only a notarized build may write $RELEASE_DMG"
SIGN=${IDENTITY:--}
OURS='' # "writing" once $DMG is being replaced, "checked" when every check passed (on_exit keeps it only then)
[ -n "$PLAN" ] || {
  trap on_exit EXIT
  trap 'exit 1' INT TERM HUP
}
# setup_keyboard.sh's and the helper's requirements, minus "and notarized" (that holds only after notarizing)
requirement() {
  printf 'anchor apple generic and identifier "%s" and certificate leaf[subject.OU] = "%s" and certificate 1[field.1.2.840.113635.100.6.2.6]' "$1" "$TEAM"
}
sign() { # $1 = path, then codesign options; a real identity adds a secure timestamp (notarization needs it)
  path=$1
  shift
  if [ -n "$IDENTITY" ]; then
    step codesign --force --timestamp --sign "$SIGN" "$@" -- "$path"
  else
    step codesign --force --sign "$SIGN" "$@" -- "$path"
  fi
}

step scripts/build_keyboard.sh --team "$TEAM" # checks TEAM; -> parachute/bin/parachute-keyboard
# build_helpers.sh's swiftc -O, but into the package and for the app's macOS 14.2 (swiftc's default is this Mac's macOS)
step swiftc -O -target arm64-apple-macos14.2 helpers/micwatch.swift -o parachute/bin/micwatch
step mkdir -p parachute/scripts
step install -m 755 scripts/setup_keyboard.sh scripts/uninstall_keyboard.sh parachute/scripts/
step scripts/fetch_models.sh # skips what's already there

# Reuse the last create (update: the app code only, then cleanup_paths again), or create from scratch.
INPUTS='' WHY=${CLEAN:+--clean}
if [ -z "$PLAN" ]; then
  INPUTS=$(create_inputs) || die "can't read Briefcase's version (uvx)"
  WHY=$(create_why "$INPUTS")
fi
if [ -n "$PLAN" ] && [ -z "$CLEAN" ]; then
  echo "create: reuse if $STAMP matches, else clean (decided when it runs). Reuse:"
  step uvx --python 3.12 briefcase update macOS --no-input
  echo "Clean:"
elif [ -z "$WHY" ]; then
  echo "create: reuse (stamp match)"
  step uvx --python 3.12 briefcase update macOS --no-input
else
  echo "create: clean ($WHY)"
fi
if [ -n "$WHY" ] || [ -n "$PLAN" ]; then
  step rm -rf "$STAMP" build/parachute # create would ask before replacing an old bundle
  step uvx --python 3.12 briefcase create macOS --no-input
  [ -n "$PLAN" ] || printf '%s\n' "$INPUTS" >"$STAMP"
fi
step uvx --python 3.12 briefcase build macOS --no-input
# Briefcase signs every Mach-O and the app (why package runs at all); the dmg is ours, below. Its zip format writes
# dist/Parachute.app and dist/Parachute-<version>.app.zip, never a dmg's name; neither is kept (on_exit, too).
if [ -n "$IDENTITY" ]; then
  step uvx --python 3.12 briefcase package macOS --no-input --packaging-format zip --identity "$IDENTITY" --no-notarize
else
  step uvx --python 3.12 briefcase package macOS --no-input --packaging-format zip --adhoc-sign
fi
step rm -rf "dist/$NAME.app" "dist/$NAME-$VERSION.app.zip"

# The helpers on their own, then the app over them (not --deep: Briefcase's nested signatures stay).
sign "$HELPER" --options runtime --identifier "$HELPER_ID"
sign "$MICWATCH" --options runtime --identifier "$MICWATCH_ID"
sign "$APP" --options runtime --entitlements "$ENTITLEMENTS"

check "the helper has no entitlements" no_entitlements "$HELPER"
check "the helper is $HELPER_ID" identifier_is "$HELPER" "$HELPER_ID"
check "the helper has the hardened runtime" hardened "$HELPER"
check "micwatch is in the app, executable" test -x "$MICWATCH"
check "micwatch has no entitlements" no_entitlements "$MICWATCH"
check "micwatch is $MICWATCH_ID" identifier_is "$MICWATCH" "$MICWATCH_ID"
check "micwatch has the hardened runtime" hardened "$MICWATCH"
check "the app is $APP_ID" identifier_is "$APP" "$APP_ID"
check "the app has the hardened runtime" hardened "$APP"
check "the app verifies (deep, strict)" codesign --verify --deep --strict -- "$APP"
if [ -n "$IDENTITY" ]; then
  check "the helper meets setup's requirement" \
    codesign --verify --strict --test-requirement="=$(requirement "$HELPER_ID")" -- "$HELPER"
  check "the app meets the helper's peer requirement" \
    codesign --verify --strict --test-requirement="=$(requirement "$APP_ID")" -- "$APP"
fi

# The signed app's own Python imports what the app uses (cleanup_paths must not have cut any of it), its launcher
# refuses another main module, then the signature is checked again: the checks may not leave anything behind.
step cc -arch arm64 -O2 -Wall -I"$PYHEADERS" -F"$APP/Contents/Frameworks" -framework Python \
  -Wl,-rpath,"$PWD/$APP/Contents/Frameworks" -o "$RUNNER" scripts/smoke_runner.c
smoke "$PWD/$APP"
guard "$PWD/$APP"
check "the app still verifies after the smoke and guard checks (deep, strict)" codesign --verify --deep --strict -- "$APP"

# Notarize and staple the app itself: setup's requirement for the helper ends in "and notarized", and with the
# ticket stapled neither it nor Gatekeeper depends on an online lookup. Never in a quick build.
if [ -n "$QUICK" ]; then
  echo "Quick, skipped: notarizing and stapling the app"
else
  adhoc_shows "notarizing the app"
  step rm -f build/parachute-app.zip
  step ditto -c -k --keepParent "$APP" build/parachute-app.zip
  notarize build/parachute-app.zip
  step xcrun stapler staple "$APP"
  step xcrun stapler validate "$APP"
  gatekeeper "$APP" || die "Gatekeeper doesn't accept $APP as notarized"
  step rm -f build/parachute-app.zip
  adhoc_done
fi

# Our own dmg, from the re-signed (and with --identity, stapled) app; Briefcase's has the app as it signed it.
OURS=writing
step rm -rf build/dmg build/parachute-rw.dmg "$DMG"
step mkdir -p build/dmg dist
step ditto "$APP" "build/dmg/$NAME.app"
step ln -s /Applications build/dmg/Applications
step hdiutil create -volname "$NAME" -srcfolder build/dmg -format UDRW build/parachute-rw.dmg
# LZMA (macOS 10.15+), converted rather than created as ULMO: 133 MB against 202 MB that way, and 276 MB as UDZO
step hdiutil convert build/parachute-rw.dmg -format ULMO -o "$DMG"
sign "$DMG"
step rm -rf build/dmg build/parachute-rw.dmg

if [ -n "$QUICK" ]; then
  echo "Quick, skipped: notarizing, stapling and Gatekeeper-checking the dmg"
  check "the dmg's signature verifies" codesign --verify --strict -- "$DMG"
  OURS=checked
  echo "quick build: NOT notarized, not for release; the keyboard helper refuses it"
  exit 0
fi
adhoc_shows "notarizing the dmg"
notarize "$DMG"
step xcrun stapler staple "$DMG"
step xcrun stapler validate "$DMG"
gatekeeper "$DMG" -t open --context context:primary-signature || die "Gatekeeper doesn't accept $DMG as notarized"
MNT=/tmp/parachute-dmg.XXXXXX
[ -n "$PLAN" ] || MNT=$(mktemp -d "$MNT")
step hdiutil attach -nobrowse -readonly -mountpoint "$MNT" "$DMG"
rc=0
gatekeeper "$MNT/$NAME.app" || rc=1
step hdiutil detach "$MNT"
step rmdir "$MNT"
[ "$rc" -eq 0 ] || die "Gatekeeper doesn't accept the app in $DMG as notarized"
adhoc_done
OURS=checked
[ -n "$IDENTITY" ] || echo "adhoc build: NOT signed for distribution, not for release; it won't launch"
