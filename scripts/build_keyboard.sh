#!/bin/sh
# Builds helpers/bin/parachute-keyboard from helpers/keyboard.cpp against the pinned Karabiner
# VirtualHIDDevice client headers, then self-checks its key map. Needs Xcode command line tools.
# Kept apart from build_helpers.sh, which skydive.py runs automatically and must stay offline and fast.
set -eu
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
# The pool shim is manual-retain-release Objective-C; it fails to build inside the C++23 compile.
clang -c -O2 -Wall -Werror -fno-objc-arc -isystem "$SRC/vendor/vendor/include" \
  "$SRC/vendor/vendor/src/pqrs/osx/autorelease_pool/PQRSOSXAutoreleasePoolImpl.m" -o helpers/bin/autorelease_pool.o
clang++ -std=c++23 -O2 -Wall -Werror -isystem "$SRC/include" -isystem "$SRC/vendor/vendor/include" \
  helpers/keyboard.cpp helpers/bin/autorelease_pool.o -framework Foundation -o helpers/bin/parachute-keyboard

# Self-check: (char hex, HID usage, shift) for a known string ...
expected='48 0x0b 1
65 0x08 0
6c 0x0f 0
6c 0x0f 0
6f 0x12 0
2c 0x36 0
20 0x2c 0
57 0x1a 1
6f 0x12 0
72 0x15 0
6c 0x0f 0
64 0x07 0
3f 0x38 1'
[ "$(helpers/bin/parachute-keyboard --map "Hello, World?")" = "$expected" ] || { echo "self-check failed: Hello, World?" >&2; exit 1; }
# ... every printable ASCII char gets its own (usage, shift) ...
all=$(awk 'BEGIN { for (i = 32; i < 127; i++) printf "%c", i }')
[ "$(helpers/bin/parachute-keyboard --map "$all" | cut -d' ' -f2- | sort -u | wc -l)" -eq 95 ] ||
  { echo "self-check failed: printable ASCII map" >&2; exit 1; }
# ... and anything else is refused.
if helpers/bin/parachute-keyboard --map "$(printf 'a\tb')" >/dev/null; then
  echo "self-check failed: tab was accepted" >&2
  exit 1
fi
# The keyboard type key setup registers (vendor 0x16c0, product 0x27db, country us = 33 in the pinned pqrs headers).
[ "$(helpers/bin/parachute-keyboard --keyboard-type-key)" = 10203-5824-33 ] ||
  { echo "self-check failed: --keyboard-type-key" >&2; exit 1; }
echo "built helpers/bin/parachute-keyboard (key map and keyboard type self-checks passed)"
