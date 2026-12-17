#!/bin/sh
# Usage: scripts/make_clips.sh OUT_DIR "Voice Name" "text to speak" [file_stem]
# Writes OUT_DIR/<stem>.wav as 16 kHz mono 16-bit PCM using macOS `say`.
# List English voices/accents with: say -v '?' | grep -E 'en_(US|GB|IN|AU|IE|ZA)'
set -e
out="$1"; voice="$2"; text="$3"
stem="${4:-$(printf '%s_%s' "$voice" "$text" | tr -c 'A-Za-z0-9' '_' | cut -c1-80)}"
mkdir -p "$out"
say -v "$voice" --data-format=LEI16@16000 -o "$out/$stem.wav" "$text"
echo "$out/$stem.wav"
