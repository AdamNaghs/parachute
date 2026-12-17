#!/bin/sh
# Tests the keyboard helper's peer check and the decision logic of setup/uninstall_keyboard.sh, as you, without root.
# Never installs or loads anything and never looks at an installed helper: test servers listen on temp sockets
# (test-only builds with -DPARACHUTE_TEST, made here in a temp dir and never by build_keyboard.sh), setup runs
# --check-only with stub systemextensionsctl/codesign on PATH, and setup's helper and driver checks are called
# directly on fixtures. Team ABCDE12345 is a placeholder. Needs the pinned headers: run build_keyboard.sh once first.
#   scripts/test_keyboard.sh [APP_BUNDLE]
# APP_BUNDLE (read-only, optional): time the static check on that bundle, and check that a modified APFS clone fails it.
set -eu
BUNDLE=${1:-}
cd "$(dirname "$0")/.."
T=$(mktemp -d)
pids=
cleanup() {
  for p in $pids; do kill "$p" 2>/dev/null || true; done
  rm -rf "$T"
}
trap cleanup EXIT
failures=0
expect() { # name, want, got
  if [ "$3" = "$2" ]; then
    echo "ok   $1"
  else
    echo "FAIL $1: want '$2', got '$3'"
    failures=$((failures + 1))
  fi
}
count() { grep -c -e "$1" "$2" || true; } # matching lines in a file

TEAM=ABCDE12345
APP_ID=io.github.adamnaghs.parachute
TEST_REQ="identifier \"$APP_ID\"" # the test clients are ad hoc signed, so no anchor or team

# --- builds, all into $T (nothing here can reach parachute/bin or an install location) ---
SRC="$HOME/Library/Caches/parachute/vhid-v9.0.0"
[ -d "$SRC" ] || { echo "run scripts/build_keyboard.sh --team <TEAM> once first: it fetches the pinned headers"; exit 1; }
clang -c -O2 -fno-objc-arc -isystem "$SRC/vendor/vendor/include" \
  "$SRC/vendor/vendor/src/pqrs/osx/autorelease_pool/PQRSOSXAutoreleasePoolImpl.m" -o "$T/pool.o"
variant() { # name, extra flags
  out=$1
  shift
  clang++ -std=c++23 -O2 -Wall -Werror "$@" -isystem "$SRC/include" -isystem "$SRC/vendor/vendor/include" \
    helpers/keyboard.cpp "$T/pool.o" -framework Foundation -framework Security -lbsm -o "$T/$out"
}
variant kb-release-test -DPARACHUTE_TEST "-DPARACHUTE_TEAM_ID=\"$TEAM\"" # test switches
variant kb-release "-DPARACHUTE_TEAM_ID=\"$TEAM\""                       # as build_keyboard.sh makes it
for flags in "" -DPARACHUTE_TEST; do # without a team, nothing compiles, test builds included
  # shellcheck disable=SC2086 # $flags is one word or none
  out=$(clang++ -std=c++23 -fsyntax-only $flags -isystem "$SRC/include" -isystem "$SRC/vendor/vendor/include" \
    helpers/keyboard.cpp 2>&1 || true)
  expect "no team (${flags:-plain}): fails to compile with the #error" yes \
    "$(echo "$out" | grep -q 'error: "build with -DPARACHUTE_TEAM_ID' && echo yes || echo no)"
done
mkdir "$T/bin"
clang -O2 -Wall -Werror helpers/test_client.c -o "$T/bin/$APP_ID" # linker-signed: identifier = file name
clang -O2 -Wall -Werror helpers/test_client.c -o "$T/bin/other-client"
CLIENT=$(realpath "$T/bin/$APP_ID")
OTHER=$(realpath "$T/bin/other-client")
ln -s "$T/bin" "$T/link"

serve() { # name, variant, [requirement app_path]: a test server on $T/name.sock logging to $T/name.log
  name=$1 bin=$2
  shift 2
  "$T/$bin" --test-serve "$T/$name.sock" "$@" 2>"$T/$name.log" &
  pids="$pids $!"
  i=0
  until [ -S "$T/$name.sock" ]; do
    i=$((i + 1))
    [ "$i" -lt 50 ] || { echo "FAIL server $name did not start: $(cat "$T/$name.log")"; exit 1; }
    sleep 0.1
  done
}

# --- no uid-only path: a same-uid client is never served on its uid alone ---
serve r kb-release-test
expect "no uid-only path: the built-in requirement refuses a same-uid unsigned client" "ERR peer_not_parachute" \
  "$("$CLIENT" "$T/r.sock" 1)"
expect "... logged as dynamic_check_failed" 1 "$(count 'rejected peer: dynamic_check_failed' "$T/r.log")"
expect "no uid-only path: the only build conditionals are the no-team #error and the test switches" \
  "#ifndef PARACHUTE_TEAM_ID
#ifdef PARACHUTE_TEST" "$(grep -E '^[[:space:]]*#[[:space:]]*(if|ifdef|ifndef|elif|else)' helpers/keyboard.cpp | awk '{print $1, $2}')"
expect "no uid-only path: serve() has one call, right after the signature check" "after_check" \
  "$(awk '/peer_rejection\(cfd\); !reason.empty\(\)/ { p = NR } /[^_a-z]serve\(cfd\);/ { print (p && NR - p <= 5) ? "after_check" : "UNCHECKED" }' helpers/keyboard.cpp)"

serve p kb-release-test "$TEST_REQ" "$CLIENT"
expect "matching identifier and path is served, twice" "ERR daemon_not_connected
ERR daemon_not_connected" "$("$CLIENT" "$T/p.sock" 2)"
expect "... one full check for both connections (cached by pid+pidversion)" 1 "$(count 'peer check passed in' "$T/p.log")"
"$CLIENT" "$T/p.sock" 1 >/dev/null
expect "a new process gets its own full check" 2 "$(count 'peer check passed in' "$T/p.log")"
expect "run via a symlinked dir: canonical path matches" "ERR daemon_not_connected" "$("$T/link/$APP_ID" "$T/p.sock" 1)"
expect "other identifier refused" "ERR peer_not_parachute" "$("$OTHER" "$T/p.sock" 1)"
expect "... logged as dynamic_check_failed" 1 "$(count 'rejected peer: dynamic_check_failed' "$T/p.log")"

# A passed (cached) process whose executable is then replaced on disk: only a per-connection dynamic check sees it.
mkdir "$T/swap"
cp "$CLIENT" "$T/swap/$APP_ID"
cp "$OTHER" "$T/swap/other"
SWAPPER=$(realpath "$T/swap/$APP_ID")
serve d kb-release-test "$TEST_REQ" "$SWAPPER"
expect "a cached peer still gets the dynamic check on every connection" "ERR daemon_not_connected
ERR peer_not_parachute" "$("$SWAPPER" "$T/d.sock" 2 swap "$T/swap/other")"
expect "... one pass, then dynamic_check_failed" "1 1" \
  "$(count 'peer check passed in' "$T/d.log") $(count 'rejected peer: dynamic_check_failed' "$T/d.log")"

serve w kb-release-test "$TEST_REQ" /Applications/Parachute.app
expect "right identifier, wrong path refused" "ERR peer_not_parachute" "$("$CLIENT" "$T/w.sock" 1)"
expect "... logged as wrong_path" 1 "$(count 'rejected peer: wrong_path' "$T/w.log")"
serve s kb-release-test "$TEST_REQ" "$T/link/$APP_ID"
expect "a non-canonical configured path never matches" "ERR peer_not_parachute" "$("$CLIENT" "$T/s.sock" 1)"
# The compare is exact, after realpath, which returns each name's case as stored on disk (APFS is case-insensitive by
# default): a bundle stored as parachute.app never matches /Applications/Parachute.app, whatever case launched it.
mkdir "$T/case"
cp "$CLIENT" "$T/case/$APP_ID"
RT=$(realpath "$T")
if [ -e "$RT/CASE/$APP_ID" ]; then
  serve c1 kb-release-test "$TEST_REQ" "$RT/Case/$APP_ID"
  expect "a copy stored in other case is refused, even launched by the configured case" "ERR peer_not_parachute" \
    "$("$RT/Case/$APP_ID" "$T/c1.sock" 1)"
  expect "... logged as wrong_path" 1 "$(count 'rejected peer: wrong_path' "$T/c1.log")"
  serve c2 kb-release-test "$TEST_REQ" "$RT/case/$APP_ID"
  expect "the stored name is served, whatever case launched it" "ERR daemon_not_connected" \
    "$("$RT/CASE/$APP_ID" "$T/c2.sock" 1)"
else
  echo "skip case checks: $T is on a case-sensitive volume"
fi
expect "no log line contains typed text or the request" 0 "$(cat "$T"/*.log | count PING -)"

# --- what each build contains ---
expect "kb-release-test has the test switches" yes "$(strings "$T/kb-release-test" | grep -q -e --test-serve && echo yes || echo no)"
expect "kb-release has no test switch" no "$(strings "$T/kb-release" | grep -q -e '--test-' && echo yes || echo no)"
unknown_flag() { # "yes" if the binary rejects a test-only flag with the usage line and exit 2, as build_keyboard.sh requires
  rc=0
  out=$("$@" 2>&1) || rc=$?
  case "$rc $out" in "2 usage: "*) echo yes ;; *) echo no ;; esac
}
expect "release build rejects --test-serve as an unknown flag" yes \
  "$(unknown_flag "$T/kb-release" --test-serve /nonexistent-parachute/s.sock)"
expect "release build rejects --test-static as an unknown flag" yes \
  "$(unknown_flag "$T/kb-release" --test-static /nonexistent-parachute x)"
expect "... and that check catches a test build" no \
  "$(unknown_flag "$T/kb-release-test" --test-serve /nonexistent-parachute/s.sock)"
expect "build_keyboard.sh never defines PARACHUTE_TEST" 0 "$(count PARACHUTE_TEST scripts/build_keyboard.sh)"
REQ_WANT="anchor apple generic and identifier \"$APP_ID\" and certificate leaf[subject.OU] = \"$TEAM\" and certificate 1[field.1.2.840.113635.100.6.2.6] and notarized"
expect "release peer requirement" "$REQ_WANT" "$("$T/kb-release" --peer-requirement)"
expect "release peer path" "/Applications/Parachute.app" "$(strings "$T/kb-release" | grep '^/Applications/' || true)"

# --- setup --check-only and uninstall, with stubs on PATH ---
mkdir "$T/stub"
cat >"$T/stub/systemextensionsctl" <<'EOF'
#!/bin/sh
[ "$1" = list ] || exit 64
[ -z "${STUB_RC:-}" ] || exit "$STUB_RC"
printf '%s\n' "2 extension(s)" "--- com.apple.system_extension.driver_extension (...)" \
  "enabled	active	teamID	bundleID (version)	name	[state]"
for state in $STUB_STATES; do
  printf '*\t*\tG43BCU2T37\torg.pqrs.Karabiner-DriverKit-VirtualHIDDevice (1.8.0/1.8.0)\torg.pqrs.Karabiner-DriverKit-VirtualHIDDevice\t[%s]\n' "$(echo "$state" | tr _ ' ')"
done
EOF
cat >"$T/stub/codesign" <<EOF
#!/bin/sh
printf '%s\n' "\$@" >"$T/codesign.args"
echo "stub codesign diagnostics" >&2
exit "\${STUB_CODESIGN_RC:-0}"
EOF
chmod +x "$T/stub/systemextensionsctl" "$T/stub/codesign"
: >"$T/helper"
setup() { # expected exit code, name, then setup's arguments; also checks stderr is one line (or empty on 0)
  want=$1 name=$2
  shift 2
  rc=0
  PATH="$T/stub:$PATH" scripts/setup_keyboard.sh "$@" >"$T/out" 2>"$T/err" || rc=$?
  lines=$(wc -l <"$T/err" | tr -d ' ')
  wl=1
  if [ "$want" = 0 ]; then wl=0; fi
  expect "setup $name -> exit $want, $wl stderr line(s)" "$want $wl" "$rc $lines"
}
# Stub behaviour: driver states (_ = space), systemextensionsctl's exit code, codesign's exit code. Set as globals:
# sh keeps a "VAR=x function" assignment after the call.
stubs() { STUB_STATES=$1 STUB_RC=${2:-} STUB_CODESIGN_RC=${3:-}; }
export STUB_STATES STUB_RC STUB_CODESIGN_RC
# End to end only up to the driver decision: with the driver enabled, --check-only goes on to inspect the installed
# helper, which these tests never touch (installed_helper is tested on fixtures below).
B="--binary $T/helper --team $TEAM" # $T has no spaces (mktemp)
# shellcheck disable=SC2086 # $B is the --binary and --team options
{
  stubs activated_waiting_for_user
  setup 2 "--check-only, waiting for approval" --check-only $B
  stubs terminated_waiting_to_uninstall_on_reboot
  setup 1 "--check-only, not active" --check-only $B
  stubs ""
  setup 1 "--check-only, no driver" --check-only $B
  stubs activated_enabled 2
  setup 1 "--check-only, systemextensionsctl exits 2 (never passed through as 2)" --check-only $B
  stubs activated_waiting_for_user
  setup 2 "--check-only, signature ok (stub)" --check-only $B
}
REQ_HELPER="anchor apple generic and identifier \"$APP_ID.keyboard\" and certificate leaf[subject.OU] = \"$TEAM\" and certificate 1[field.1.2.840.113635.100.6.2.6] and notarized"
expect "setup verifies the helper's Developer ID requirement" "--verify
--strict
--test-requirement==$REQ_HELPER
--
$T/helper" "$(cat "$T/codesign.args")"
expect "setup's requirement text = the helper's, identifier aside" "$REQ_WANT" \
  "$(sed -n 's/^--test-requirement==//p' "$T/codesign.args" | sed "s/\"$APP_ID.keyboard\"/\"$APP_ID\"/")"
expect "setup's requirement compiles" 0 "$(csreq -r="$(sed -n 's/^--test-requirement==//p' "$T/codesign.args")" -t >/dev/null 2>&1 && echo 0 || echo 1)"
stubs activated_waiting_for_user "" 3
setup 1 "--check-only, signature fails" --check-only --binary "$T/helper" --team "$TEAM"
expect "... and says why in one line" "$T/helper is not Parachute's keyboard helper signed by team $TEAM" "$(cat "$T/err")"
stubs activated_waiting_for_user
for f in kb-release-test kb-release; do # the real codesign: test and unsigned builds never pass as --binary
  rc=0
  scripts/setup_keyboard.sh --check-only --binary "$T/$f" --team "$TEAM" >"$T/out" 2>"$T/err" || rc=$?
  expect "real codesign refuses $f as --binary" "1 $T/$f is not Parachute's keyboard helper signed by team $TEAM" "$rc $(cat "$T/err")"
done
FROM_APP="Parachute's keyboard helper installs from Parachute.app (Setup menu). From source, build and sign the app first: scripts/build_app.sh --team <your team>."
setup 1 "no arguments (never builds from source)"
expect "... says to install from the app" "$FROM_APP" "$(cat "$T/err")"
setup 1 "--binary without --team" --check-only --binary "$T/helper"
expect "... says to install from the app" "$FROM_APP" "$(cat "$T/err")"
setup 1 "--team without --binary" --check-only --team "$TEAM"
setup 1 "--check-only alone" --check-only
setup 1 "lowercase team" --check-only --binary "$T/helper" --team abcde12345
setup 1 "9-character team" --check-only --binary "$T/helper" --team ABCDE1234
setup 1 "missing binary" --check-only --binary "$T/nope" --team "$TEAM"
setup 1 "relative --binary (even an existing file)" --check-only --binary scripts/setup_keyboard.sh --team "$TEAM"
expect "... says so" "--binary must be an absolute path" "$(cat "$T/err")"
setup 1 "--binary -x" --check-only --binary -x --team "$TEAM"
expect "... says so" "--binary must be an absolute path" "$(cat "$T/err")"
setup 1 "unknown option" --check-only --bogus
setup 1 "option without value" --check-only --team
# shellcheck disable=SC2086 # $B is the --binary and --team options
{
  setup 1 "--key-delay-ms 21" --check-only --key-delay-ms 21 $B
  setup 1 "--key-delay-ms 0" --check-only --key-delay-ms 0 $B
  setup 2 "--key-delay-ms 20 accepted (then waiting)" --check-only --key-delay-ms 20 $B
}
setup 1 "not root, not --check-only" --binary "$T/helper" --team "$TEAM" --user nobody
expect "... says so" "run as root: sudo scripts/setup_keyboard.sh (or use --check-only)" "$(cat "$T/err")"

# --- setup's helper and driver checks, called directly on fixtures (never the installed helper) ---
fns="$T/setup_functions.sh" # extracted, so setup itself needs no test hook a root run could reach
for f in fail requirement verify_helper installed_helper read_driver_state; do
  sed -n "/^$f() {/,/^}/p" scripts/setup_keyboard.sh
done >"$fns"
grep '^HELPER_ID=' scripts/setup_keyboard.sh >>"$fns"
expect "setup's functions extracted" 5 "$(count '^[a-z_]*() {' "$fns")"
# shellcheck source=/dev/null # the functions extracted above
state() { (. "$fns" && installed_helper "$1"); } # real codesign unless PATH has the stub
expect "installed_helper: no file -> missing" missing "$(state "$T/nope")"
expect "installed_helper: ad hoc build (the old kind) -> old" old "$(state "$T/kb-release")"
expect "installed_helper: unsigned file -> old" old "$(state "$T/helper")"
expect "installed_helper: test build -> old" old "$(state "$T/kb-release-test")"
stubs "" "" 0
expect "installed_helper: passes the requirement (stub) -> strict" strict "$(PATH="$T/stub:$PATH" state "$T/kb-release")"
expect "... checked against the --binary requirement" "--test-requirement==$REQ_HELPER
$T/kb-release" "$(sed -n '3p;5p' "$T/codesign.args")"
stubs "" "" 3
expect "installed_helper: fails the requirement (stub) -> old" old "$(PATH="$T/stub:$PATH" state "$T/kb-release")"
# shellcheck source=/dev/null # the functions extracted above
driver() { (STUB_STATES=$1 && PATH="$T/stub:$PATH" && . "$fns" && read_driver_state && echo "$DRIVER"); }
expect "read_driver_state: enabled" enabled "$(driver activated_enabled)"
expect "read_driver_state: old version + enabled" enabled "$(driver "terminated_waiting_to_uninstall_on_reboot activated_enabled")"
expect "read_driver_state: waiting" waiting "$(driver activated_waiting_for_user)"

# load_daemon with a stub launchctl that records its calls; the extracted copy writes plists to $T, not /Library.
mkdir "$T/ld" "$T/LaunchDaemons"
cat >"$T/ld/launchctl" <<EOF
#!/bin/sh
echo "\$*" >>"$T/launchctl.log"
case \$1 in print) exit 1 ;; enable) exit "\${STUB_ENABLE_RC:-0}" ;; esac
EOF
printf '#!/bin/sh\n' >"$T/ld/chown" # root:wheel needs root; the rest of load_daemon runs for real on $T
chmod +x "$T/ld/launchctl" "$T/ld/chown"
{
  grep '^LABEL=' scripts/setup_keyboard.sh
  sed -n '/^load_daemon() {/,/^}/p' scripts/setup_keyboard.sh | sed "s|/Library/LaunchDaemons|$T/LaunchDaemons|"
} >"$T/load_daemon.sh"
LABEL=$(sed -n 's/^LABEL=//p' scripts/setup_keyboard.sh)
# The labels exactly as setup passes them to load_daemon ($LABEL.<job>).
# shellcheck disable=SC2016 # matches the literal text $LABEL in setup
jobs=$(sed -n 's/^ *load_daemon "\$LABEL\.\([a-z-]*\)".*/\1/p' scripts/setup_keyboard.sh)
expect "setup loads two launchd labels" "karabiner-daemon
keyboard" "$jobs"
plist='<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict/></plist>'
load() { # job [enable exit code]: runs the extracted load_daemon for $LABEL.job with set -e, as setup does
  echo "$plist" | STUB_ENABLE_RC=${2:-0} PATH="$T/ld:$PATH" sh -ec '. "$1"; load_daemon "$LABEL.$2"' _ \
    "$T/load_daemon.sh" "$1"
}
for job in $jobs; do
  : >"$T/launchctl.log"
  load "$job"
  expect "launchctl enable: before bootstrap for $LABEL.$job" "enable system/$LABEL.$job
bootstrap system $T/LaunchDaemons/$LABEL.$job.plist" "$(grep -E '^(enable|bootstrap) ' "$T/launchctl.log")"
  : >"$T/launchctl.log"
  rc=0
  load "$job" 1 || rc=$?
  expect "launchctl enable: a failed enable stops before bootstrap ($LABEL.$job)" "1 0" \
    "$rc $(grep -c '^bootstrap ' "$T/launchctl.log")"
done

rc=0
scripts/uninstall_keyboard.sh --user nobody >"$T/out" 2>"$T/err" || rc=$?
expect "uninstall not as root -> exit 1, one stderr line" "1 1" "$rc $(wc -l <"$T/err" | tr -d ' ')"
rc=0
scripts/uninstall_keyboard.sh --bogus >"$T/out" 2>"$T/err" || rc=$?
expect "uninstall unknown option -> exit 1, one stderr line" "1 1" "$rc $(wc -l <"$T/err" | tr -d ' ')"

# uninstall's driver-removal branch, extracted with every /Library and /Applications path moved under $T/u
u="$T/u"
sed -n '/^STEP="removing the driver"/,/^fi$/p' scripts/uninstall_keyboard.sh |
  sed "s|/Library/|$u/Library/|g; s|/Applications/|$u/Applications/|g" >"$T/uninstall_driver.sh"
grep -q 'rm -rf "/Library/Application Support/org.pqrs/tmp"$' scripts/uninstall_keyboard.sh &&
  [ "$(grep -v "$u" "$T/uninstall_driver.sh" | grep -c -e /Library -e /Applications)" = 0 ] ||
  { echo "FAIL uninstall's driver branch: unexpected paths; not running it"; exit 1; }
driver_branch() { # [ke | other]: Karabiner-Elements installed / another entry in org.pqrs; prints what is left
  pqrs="$u/Library/Application Support/org.pqrs"
  rm -rf "$u"
  mkdir -p "$u/dir" "$pqrs/tmp/rootonly" "$u/Applications" "$u/stub"
  : >"$u/dir/installed-driver"
  printf ': >"%s"\n' "$u/removed" >"$u/stub/remove_files.sh"
  if [ "${1:-}" = ke ]; then mkdir "$u/Applications/Karabiner-Elements.app"; fi
  if [ "${1:-}" = other ]; then mkdir "$pqrs/other"; fi
  DIR="$u/dir" PQRS_UNINSTALL="$u/stub" MANAGER=/nonexistent sh -e "$T/uninstall_driver.sh" >/dev/null
  for f in "$u/removed" "$pqrs/tmp" "$pqrs"; do if [ -e "$f" ]; then echo "${f#"$u/"}"; fi; done
}
expect "uninstall driver branch: removes org.pqrs/tmp, then the empty org.pqrs" "removed" "$(driver_branch)"
expect "uninstall driver branch: keeps a non-empty org.pqrs" "removed
Library/Application Support/org.pqrs" "$(driver_branch other)"
expect "uninstall driver branch: Karabiner-Elements installed -> org.pqrs untouched" \
  "Library/Application Support/org.pqrs/tmp
Library/Application Support/org.pqrs" "$(driver_branch ke)"

# --- shellcheck ---
if command -v shellcheck >/dev/null; then
  set -- shellcheck
elif command -v uvx >/dev/null; then
  set -- uvx --quiet --from shellcheck-py shellcheck
else
  set --
fi
if [ $# -gt 0 ]; then
  expect "shellcheck" "" "$("$@" scripts/build_keyboard.sh scripts/setup_keyboard.sh scripts/uninstall_keyboard.sh \
    scripts/test_keyboard.sh 2>&1)"
else
  echo "skip shellcheck: neither shellcheck nor uvx found"
fi

# --- optional: the static check on a real app bundle ---
if [ -n "$BUNDLE" ]; then
  APP=$(realpath "$BUNDLE")
  echo "bundle: $APP ($(du -sh "$APP" | cut -f1), $(find "$APP" -type f | wc -l | tr -d ' ') files)"
  for run in 1 2 3; do echo "static check run $run: $("$T/kb-release-test" --test-static "$APP" "$TEST_REQ")"; done
  cp -Rc "$APP" "$T/clone.app" # APFS clone: instant, and the original is never written
  py=$(find "$T/clone.app/Contents/Resources" -name '*.py' -type f | head -n 1)
  echo "# modified" >>"$py"
  rc=0
  "$T/kb-release-test" --test-static "$T/clone.app" "$TEST_REQ" >"$T/out" || rc=$?
  expect "a clone with one modified .py fails the static check" 1 "$rc"
  echo "  ($(cat "$T/out"); modified ${py#"$T/clone.app/"})"
fi

[ "$failures" -eq 0 ] || { echo "$failures test(s) failed"; exit 1; }
echo "all keyboard tests passed"
