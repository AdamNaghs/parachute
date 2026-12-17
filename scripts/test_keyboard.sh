#!/bin/sh
# Tests the keyboard helper's peer check and the decision logic of setup/uninstall_keyboard.sh, as you, without root.
# Never installs or loads anything and never talks to an installed helper: test servers listen on temp sockets
# (test-only builds with -DPARACHUTE_TEST, made here and never by build_keyboard.sh), and setup runs --check-only
# with stub systemextensionsctl/codesign on PATH. Team ABCDE12345 is a placeholder.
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

# --- builds: build_keyboard.sh fetches the pinned headers and makes the pool object; the variants go to $T ---
scripts/build_keyboard.sh >/dev/null
SRC="$HOME/Library/Caches/parachute/vhid-v9.0.0"
variant() { # name, extra flags
  out=$1
  shift
  clang++ -std=c++23 -O2 -Wall -Werror "$@" -isystem "$SRC/include" -isystem "$SRC/vendor/vendor/include" \
    helpers/keyboard.cpp helpers/bin/autorelease_pool.o -framework Foundation -framework Security -lbsm -o "$T/$out"
}
variant kb-test -DPARACHUTE_TEST                                             # source build + test switches
variant kb-release-test -DPARACHUTE_TEST "-DPARACHUTE_TEAM_ID=\"$TEAM\""     # release + test switches
variant kb-release "-DPARACHUTE_TEAM_ID=\"$TEAM\""                           # release, as build_keyboard.sh makes it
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

# --- peer checks ---
serve u kb-test
expect "uid-only build serves any same-uid client" "ERR daemon_not_connected" "$("$OTHER" "$T/u.sock" 1)"

serve r kb-release-test
expect "release requirement refuses an unsigned client" "ERR peer_not_parachute" "$("$CLIENT" "$T/r.sock" 1)"
expect "... logged as dynamic_check_failed" 1 "$(count 'rejected peer: dynamic_check_failed' "$T/r.log")"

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

serve w kb-release-test "$TEST_REQ" /Applications/parachute.app
expect "right identifier, wrong path refused" "ERR peer_not_parachute" "$("$CLIENT" "$T/w.sock" 1)"
expect "... logged as wrong_path" 1 "$(count 'rejected peer: wrong_path' "$T/w.log")"
serve s kb-release-test "$TEST_REQ" "$T/link/$APP_ID"
expect "a non-canonical configured path never matches" "ERR peer_not_parachute" "$("$CLIENT" "$T/s.sock" 1)"
expect "no log line contains typed text or the request" 0 "$(cat "$T"/*.log | count PING -)"

# --- what each build contains ---
for v in kb-test kb-release-test; do
  expect "$v has the test switches" yes "$(strings "$T/$v" | grep -q -e --test-serve && echo yes || echo no)"
done
for v in "$T/kb-release" helpers/bin/parachute-keyboard; do
  expect "$v has no test switch" no "$(strings "$v" | grep -q -e '--test-' && echo yes || echo no)"
done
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
expect "source build has no --peer-requirement" 2 "$(helpers/bin/parachute-keyboard --peer-requirement >/dev/null 2>&1 || echo $?)"
REQ_WANT="anchor apple generic and identifier \"$APP_ID\" and certificate leaf[subject.OU] = \"$TEAM\" and certificate 1[field.1.2.840.113635.100.6.2.6] and notarized"
expect "release peer requirement" "$REQ_WANT" "$("$T/kb-release" --peer-requirement)"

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
stubs activated_enabled
setup 0 "--check-only, driver enabled" --check-only
stubs activated_waiting_for_user
setup 2 "--check-only, waiting for approval" --check-only
stubs "terminated_waiting_to_uninstall_on_reboot activated_enabled"
setup 0 "--check-only, old + enabled" --check-only
stubs terminated_waiting_to_uninstall_on_reboot
setup 1 "--check-only, not active" --check-only
stubs ""
setup 1 "--check-only, no driver" --check-only
stubs activated_enabled 2
setup 1 "--check-only, systemextensionsctl exits 2 (never passed through as 2)" --check-only
stubs activated_enabled
setup 0 "--check-only --binary, signature ok" --check-only --binary "$T/helper" --team "$TEAM"
expect "setup verifies the helper's Developer ID requirement" "--verify
--strict
--test-requirement==anchor apple generic and identifier \"$APP_ID.keyboard\" and certificate leaf[subject.OU] = \"$TEAM\" and certificate 1[field.1.2.840.113635.100.6.2.6] and notarized
--
$T/helper" "$(cat "$T/codesign.args")"
expect "setup's requirement text = the helper's, identifier aside" "$REQ_WANT" \
  "$(sed -n 's/^--test-requirement==//p' "$T/codesign.args" | sed "s/\"$APP_ID.keyboard\"/\"$APP_ID\"/")"
expect "setup's requirement compiles" 0 "$(csreq -r="$(sed -n 's/^--test-requirement==//p' "$T/codesign.args")" -t >/dev/null 2>&1 && echo 0 || echo 1)"
stubs activated_enabled "" 3
setup 1 "--check-only --binary, signature fails" --check-only --binary "$T/helper" --team "$TEAM"
expect "... and says why in one line" "$T/helper is not parachute's keyboard helper signed by team $TEAM" "$(cat "$T/err")"
stubs activated_waiting_for_user
setup 2 "--binary ok, waiting" --check-only --binary "$T/helper" --team "$TEAM"
stubs activated_enabled
setup 1 "--binary without --team" --check-only --binary "$T/helper"
setup 1 "--team without --binary" --check-only --team "$TEAM"
setup 1 "lowercase team" --check-only --binary "$T/helper" --team abcde12345
setup 1 "9-character team" --check-only --binary "$T/helper" --team ABCDE1234
setup 1 "missing binary" --check-only --binary "$T/nope" --team "$TEAM"
setup 1 "relative --binary (even an existing file)" --check-only --binary scripts/setup_keyboard.sh --team "$TEAM"
expect "... says so" "--binary must be an absolute path" "$(cat "$T/err")"
setup 1 "--binary -x" --check-only --binary -x --team "$TEAM"
expect "... says so" "--binary must be an absolute path" "$(cat "$T/err")"
setup 1 "unknown option" --check-only --bogus
setup 1 "option without value" --check-only --team
setup 1 "--key-delay-ms 21" --check-only --key-delay-ms 21
setup 1 "--key-delay-ms 0" --check-only --key-delay-ms 0
setup 0 "--key-delay-ms 20" --check-only --key-delay-ms 20
setup 1 "not root, not --check-only" --binary "$T/helper" --team "$TEAM" --user nobody
expect "... says so" "run as root: sudo scripts/setup_keyboard.sh (or use --check-only)" "$(cat "$T/err")"

rc=0
scripts/uninstall_keyboard.sh --user nobody >"$T/out" 2>"$T/err" || rc=$?
expect "uninstall not as root -> exit 1, one stderr line" "1 1" "$rc $(wc -l <"$T/err" | tr -d ' ')"
rc=0
scripts/uninstall_keyboard.sh --bogus >"$T/out" 2>"$T/err" || rc=$?
expect "uninstall unknown option -> exit 1, one stderr line" "1 1" "$rc $(wc -l <"$T/err" | tr -d ' ')"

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
