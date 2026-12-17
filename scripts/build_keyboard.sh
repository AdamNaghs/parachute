#!/bin/sh
# Builds the keyboard helper from helpers/keyboard.cpp against the pinned Karabiner VirtualHIDDevice client
# headers, then self-checks it. Needs Xcode command line tools.
#   scripts/build_keyboard.sh                        source build: helpers/bin/parachute-keyboard, uid check only
#   scripts/build_keyboard.sh --release --team ID    release build: parachute/bin/parachute-keyboard (bundled in
#       parachute.app), arm64, macOS 14+, also requires the peer to be parachute.app signed by Developer ID team ID.
#       Unsigned here; R4 signs it (hardened runtime, identifier io.github.adamnaghs.parachute.keyboard).
# Kept apart from build_helpers.sh, which skydive.py runs automatically and must stay offline and fast.
set -eu
RELEASE='' TEAM=''
while [ $# -gt 0 ]; do
  case $1 in
  --release) RELEASE=1 ;;
  --team) [ $# -ge 2 ] && TEAM=$2 && shift ;;
  *) TEAM=invalid ;;
  esac
  shift
done
case $RELEASE$TEAM in
"") ;;
1[A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9]) ;; # a 10-character team ID
*)
  echo "usage: $0 [--release --team TEAMID]  (TEAMID: the 10-character Apple Developer team ID)" >&2
  exit 1
  ;;
esac
cd "$(dirname "$0")/.."
SHA=361020b73710626df8bde8acd0967254ee16a068 # tag v9.0.0
SRC="$HOME/Library/Caches/parachute/vhid-v9.0.0"

if [ ! -d "$SRC" ]; then
  echo "fetching Karabiner-DriverKit-VirtualHIDDevice v9.0.0 client headers (~11 MB) into $SRC"
  rm -rf "$SRC.tmp"
  git clone -q --filter=blob:none --no-checkout --depth 1 --branch v9.0.0 \
    https://github.com/pqrs-org/Karabiner-DriverKit-VirtualHIDDevice.git "$SRC.tmp"
  [ "$(git -C "$SRC.tmp" rev-parse HEAD)" = "$SHA" ] || { echo "v9.0.0 is not commit $SHA; refusing" >&2; exit 1; }
  git -C "$SRC.tmp" sparse-checkout set --no-cone /include /vendor/vendor/include /vendor/vendor/src
  git -C "$SRC.tmp" checkout -q
  mv "$SRC.tmp" "$SRC"
fi
[ "$(git -C "$SRC" rev-parse HEAD)" = "$SHA" ] || { echo "$SRC is not commit $SHA; delete it and re-run" >&2; exit 1; }
# Build outputs go to helpers/bin/, never into $SRC, so any change there means the pinned sources were altered.
[ -z "$(git -C "$SRC" status --porcelain)" ] || { echo "$SRC has local changes; delete it and re-run" >&2; exit 1; }

mkdir -p helpers/bin
if [ -n "$RELEASE" ]; then
  mkdir -p parachute/bin
  OUT=parachute/bin/parachute-keyboard OBJ=helpers/bin/autorelease_pool-release.o # objects stay out of the bundle
  set -- -arch arm64 -mmacosx-version-min=14.0
  TEAM_FLAGS="-DPARACHUTE_TEAM_ID=\"$TEAM\""
else
  OUT=helpers/bin/parachute-keyboard OBJ=helpers/bin/autorelease_pool.o
  TEAM_FLAGS=
fi
# The pool shim is manual-retain-release Objective-C; it fails to build inside the C++23 compile.
clang -c -O2 -Wall -Werror -fno-objc-arc "$@" -isystem "$SRC/vendor/vendor/include" \
  "$SRC/vendor/vendor/src/pqrs/osx/autorelease_pool/PQRSOSXAutoreleasePoolImpl.m" -o "$OBJ"
# shellcheck disable=SC2086 # TEAM_FLAGS is one word or empty
clang++ -std=c++23 -O2 -Wall -Werror "$@" $TEAM_FLAGS -isystem "$SRC/include" -isystem "$SRC/vendor/vendor/include" \
  helpers/keyboard.cpp "$OBJ" -framework Foundation ${RELEASE:+-framework Security -lbsm} -o "$OUT"

# Self-checks of the reports the daemon would send: "key <char hex> <HID usage> <shift>" or "release" (all keys up).
check() { # $1 = name, $2 = expected output, then the helper's arguments
  name=$1 want=$2
  shift 2
  [ "$("$OUT" "$@")" = "$want" ] || { echo "self-check failed: $name" >&2; exit 1; }
}
# Rollover: a release only between two presses of the same key (the l's) and at the end.
check "Hello" 'key_delay_ms 12
key 48 0x0b 1
key 65 0x08 0
key 6c 0x0f 0
release
key 6c 0x0f 0
key 6f 0x12 0
release' --map "Hello"
check "Hello, World?" 'key_delay_ms 12
key 48 0x0b 1
key 65 0x08 0
key 6c 0x0f 0
release
key 6c 0x0f 0
key 6f 0x12 0
key 2c 0x36 0
key 20 0x2c 0
key 57 0x1a 1
key 6f 0x12 0
key 72 0x15 0
key 6c 0x0f 0
key 64 0x07 0
key 3f 0x38 1
release' --map "Hello, World?"
check "same key, shift differs" 'key_delay_ms 12
key 31 0x1e 0
release
key 21 0x1e 1
release' --map "1!"
check "shift-only change, different keys" 'key_delay_ms 12
key 61 0x04 0
key 42 0x05 1
release' --map "aB"
check "single char" 'key_delay_ms 12
key 61 0x04 0
release' --map "a"
check "empty text types nothing" 'key_delay_ms 12' --map ""
# --key-delay-ms is clamped to 1-20 and must be digits only.
check "delay 15" "key_delay_ms 15" --map "" --key-delay-ms 15
check "delay clamp low" "key_delay_ms 1" --map "" --key-delay-ms 0
check "delay clamp high" "key_delay_ms 20" --map "" --key-delay-ms 21
check "delay clamp huge" "key_delay_ms 20" --map "" --key-delay-ms 999
# KEY names: paste is Command+V in one report, then the empty report that releases both V and Command.
check "KEY paste" 'key_delay_ms 12
key paste 0x19 0 cmd
release' --map-key paste
check "KEY return" 'key_delay_ms 12
key return 0x28 0
release' --map-key return
check "KEY backspace" 'key_delay_ms 12
key backspace 0x2a 0
release' --map-key backspace
for bad in tab v cmd+v "paste " Paste ""; do # only the whitelist; never other keys or modifier combos
  check "KEY '$bad' refused" "ERR bad_request" --map-key "$bad"
done
for bad in -5 " 5" 5x ""; do
  if "$OUT" --map "" --key-delay-ms "$bad" >/dev/null 2>&1; then
    echo "self-check failed: --key-delay-ms '$bad' was accepted" >&2
    exit 1
  fi
done
# Every printable ASCII char gets its own (usage, shift); the only same-key ASCII neighbours are ':' and ';' ...
all=$(awk 'BEGIN { for (i = 32; i < 127; i++) printf "%c", i }')
[ "$("$OUT" --map "$all" | grep '^key ' | cut -d' ' -f3- | sort -u | wc -l)" -eq 95 ] &&
  [ "$("$OUT" --map "$all" | grep -c '^release$')" -eq 2 ] ||
  { echo "self-check failed: printable ASCII map" >&2; exit 1; }
# ... and anything else is refused.
if "$OUT" --map "$(printf 'a\tb')" >/dev/null; then
  echo "self-check failed: tab was accepted" >&2
  exit 1
fi
# The keyboard type key setup registers (vendor 0x16c0, product 0x27db, country us = 33 in the pinned pqrs headers).
[ "$("$OUT" --keyboard-type-key)" = 10203-5824-33 ] ||
  { echo "self-check failed: --keyboard-type-key" >&2; exit 1; }
if [ -n "$RELEASE" ]; then
  # The peer requirement is compiled in and valid; the binary is arm64; and no test-only switch made it in.
  want="anchor apple generic and identifier \"io.github.adamnaghs.parachute\" and certificate leaf[subject.OU] = \"$TEAM\" and certificate 1[field.1.2.840.113635.100.6.2.6] and notarized"
  [ "$("$OUT" --peer-requirement)" = "$want" ] || { echo "self-check failed: --peer-requirement" >&2; exit 1; }
  [ "$(lipo -archs "$OUT")" = arm64 ] || { echo "self-check failed: not arm64-only" >&2; exit 1; }
  if strings "$OUT" | grep -q -e '--test-'; then
    echo "self-check failed: test-only switches in a release build" >&2
    exit 1
  fi
  # Not only by its strings: each test-only flag must be unknown (usage line, exit 2). main() rejects unknown flags
  # before any socket or HID setup, and even a test build could not bind this path.
  for args in "--test-serve /nonexistent-parachute/s.sock" "--test-static /nonexistent-parachute x"; do
    rc=0
    # shellcheck disable=SC2086 # split into the flag and its arguments
    out=$("$OUT" $args 2>&1) || rc=$?
    case "$rc $out" in
    "2 usage: "*) ;;
    *) echo "self-check failed: a release build accepts ${args%% *}" >&2 && exit 1 ;;
    esac
  done
fi
echo "built $OUT (self-checks passed)"
