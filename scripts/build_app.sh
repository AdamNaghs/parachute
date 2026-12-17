#!/bin/sh
# Builds parachute.app and its .dmg (dist/): the keyboard helper for team TEAMID first, then Briefcase, which bundles
# everything in parachute/ (helper in bin/, setup and uninstall scripts in scripts/, the models).
#   scripts/build_app.sh --team TEAMID [--identity ID]
# --identity: a Developer ID Application identity (Briefcase signs, and notarizes, with it). Without it the app is
# signed ad hoc: fine for checking the bundle, but its Setup menu shows "Install needs a signed build".
# Needs Xcode command line tools and uv (Briefcase runs through uvx, it isn't a project dependency).
set -eu
TEAM='' IDENTITY=''
usage() { echo "usage: $0 --team TEAMID [--identity ID]" >&2 && exit 1; }
while [ $# -gt 0 ]; do
  case $1 in
  --team) [ $# -ge 2 ] || usage; TEAM=$2 && shift ;;
  --identity) [ $# -ge 2 ] || usage; IDENTITY=$2 && shift ;;
  *) usage ;;
  esac
  shift
done
cd "$(dirname "$0")/.."

scripts/build_keyboard.sh --team "$TEAM" # checks TEAM; -> parachute/bin/parachute-keyboard
mkdir -p parachute/scripts
install -m 755 scripts/setup_keyboard.sh scripts/uninstall_keyboard.sh parachute/scripts/
scripts/fetch_models.sh >/dev/null # skips what's already there

briefcase() { uvx --python 3.12 briefcase "$@"; }
rm -rf build/parachute # create would ask before replacing an old bundle
briefcase create macOS --no-input
briefcase build macOS --no-input
if [ -n "$IDENTITY" ]; then
  briefcase package macOS --no-input --identity "$IDENTITY"
else
  briefcase package macOS --no-input --adhoc-sign
fi
