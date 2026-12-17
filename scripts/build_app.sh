#!/bin/sh
# Builds parachute.app (build/parachute/macos/app/) and dist/parachute-<version>.dmg: the keyboard helper for team
# TEAMID first, then Briefcase, which bundles everything in parachute/ (helper in bin/, setup and uninstall scripts
# in scripts/, the models) and signs every Mach-O in it.
#   scripts/build_app.sh --team TEAMID [--identity ID] [--print-plan]
# Briefcase signs the helper like any library: the app's entitlements and no identifier, which setup_keyboard.sh's
# check refuses. So the helper is re-signed on its own (identifier io.github.adamnaghs.parachute.keyboard, hardened
# runtime, no entitlements), the app re-sealed over it, and the dmg made here, then verified before anything ships.
# --identity: a Developer ID Application identity; the dmg is then notarized and stapled last (notarytool keychain
#   profile briefcase-macOS-TEAMID). Without it everything is signed ad hoc and nothing is notarized: fine for
#   checking the bundle's layout and signatures, but it doesn't launch, because library validation (on: see
#   pyproject's entitlements) refuses ad hoc libraries, which carry no Team ID.
# --print-plan: print the commands instead of running them.
# Needs Xcode command line tools and uv (Briefcase runs through uvx, it isn't a project dependency).
set -eu
TEAM='' IDENTITY='' PLAN=''
usage() { echo "usage: $0 --team TEAMID [--identity ID] [--print-plan]" >&2 && exit 1; }
while [ $# -gt 0 ]; do
  case $1 in
  --team) [ $# -ge 2 ] || usage; TEAM=$2 && shift ;;
  --identity) [ $# -ge 2 ] || usage; IDENTITY=$2 && shift ;;
  --print-plan) PLAN=1 ;;
  *) usage ;;
  esac
  shift
done
cd "$(dirname "$0")/.."

step() { # print the command; run it unless --print-plan
  echo "+ $*"
  [ -n "$PLAN" ] || "$@"
}
check() { # $1 = what must hold, then a test command; aborts the build if it fails (skipped with --print-plan)
  what=$1
  shift
  echo "+ check: $what"
  [ -n "$PLAN" ] || "$@" || { echo "build_app: FAILED: $what" >&2; exit 1; }
}
signature() { codesign -dv -- "$1" 2>&1; }
no_entitlements() { [ -z "$(codesign -d --entitlements - --xml -- "$1" 2>/dev/null)" ]; }
identifier_is() { signature "$1" | grep -qx "Identifier=$2"; }
hardened() { signature "$1" | grep -q "^CodeDirectory .*flags=.*runtime"; }
VERSION=$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -n 1)
APP=build/parachute/macos/app/parachute.app
ENTITLEMENTS=build/parachute/macos/app/Entitlements.plist # Briefcase writes it from pyproject's entitlement.*
HELPER=$APP/Contents/Resources/app/parachute/bin/parachute-keyboard
APP_ID=io.github.adamnaghs.parachute HELPER_ID=io.github.adamnaghs.parachute.keyboard
DMG=dist/parachute-$VERSION.dmg
SIGN=${IDENTITY:--}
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
step mkdir -p parachute/scripts
step install -m 755 scripts/setup_keyboard.sh scripts/uninstall_keyboard.sh parachute/scripts/
step scripts/fetch_models.sh # skips what's already there

step rm -rf build/parachute # create would ask before replacing an old bundle
step uvx --python 3.12 briefcase create macOS --no-input
step uvx --python 3.12 briefcase build macOS --no-input
if [ -n "$IDENTITY" ]; then # Briefcase signs every Mach-O and the app; its dmg is replaced below
  step uvx --python 3.12 briefcase package macOS --no-input --identity "$IDENTITY" --no-notarize
else
  step uvx --python 3.12 briefcase package macOS --no-input --adhoc-sign
fi

# The helper on its own, then the app over it (not --deep: Briefcase's nested signatures stay).
sign "$HELPER" --options runtime --identifier "$HELPER_ID"
sign "$APP" --options runtime --entitlements "$ENTITLEMENTS"

check "the helper has no entitlements" no_entitlements "$HELPER"
check "the helper is $HELPER_ID" identifier_is "$HELPER" "$HELPER_ID"
check "the helper has the hardened runtime" hardened "$HELPER"
check "the app is $APP_ID" identifier_is "$APP" "$APP_ID"
check "the app has the hardened runtime" hardened "$APP"
check "the app verifies (deep, strict)" codesign --verify --deep --strict -- "$APP"
if [ -n "$IDENTITY" ]; then
  check "the helper meets setup's requirement" \
    codesign --verify --strict --test-requirement="=$(requirement "$HELPER_ID")" -- "$HELPER"
  check "the app meets the helper's peer requirement" \
    codesign --verify --strict --test-requirement="=$(requirement "$APP_ID")" -- "$APP"
fi

# Our own dmg, from the re-signed app (Briefcase's has the app as it signed it).
step rm -rf build/dmg build/parachute-rw.dmg "$DMG"
step mkdir -p build/dmg dist
step ditto "$APP" build/dmg/parachute.app
step ln -s /Applications build/dmg/Applications
step hdiutil create -volname parachute -srcfolder build/dmg -format UDRW build/parachute-rw.dmg
# LZMA (macOS 10.15+), converted rather than created as ULMO: 133 MB against 202 MB that way, and 276 MB as UDZO
step hdiutil convert build/parachute-rw.dmg -format ULMO -o "$DMG"
sign "$DMG"
step rm -rf build/dmg build/parachute-rw.dmg

NOTARIZE="xcrun notarytool submit $DMG --keychain-profile briefcase-macOS-$TEAM --wait
xcrun stapler staple $DMG
spctl -a -vvv -t open --context context:primary-signature $DMG"
if [ -z "$IDENTITY" ]; then
  echo "Ad hoc: not notarizing. With --identity this runs:"
  echo "$NOTARIZE" | sed 's/^/  /'
  exit 0
fi
step xcrun notarytool submit "$DMG" --keychain-profile "briefcase-macOS-$TEAM" --wait
step xcrun stapler staple "$DMG"
step spctl -a -vvv -t open --context context:primary-signature "$DMG"
MNT=/tmp/parachute-dmg.XXXXXX
[ -n "$PLAN" ] || MNT=$(mktemp -d "$MNT")
step hdiutil attach -nobrowse -readonly -mountpoint "$MNT" "$DMG"
rc=0
step spctl -a -vvv "$MNT/parachute.app" || rc=$?
step hdiutil detach "$MNT"
step rmdir "$MNT"
[ "$rc" -eq 0 ] || { echo "build_app: FAILED: Gatekeeper refuses the app in $DMG" >&2; exit 1; }
