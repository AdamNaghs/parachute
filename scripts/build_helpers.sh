#!/bin/sh
# Compiles the Swift helpers into helpers/bin/ (gitignored). Needs Xcode command line tools.
set -e
cd "$(dirname "$0")/.."
mkdir -p helpers/bin
swiftc -O helpers/micwatch.swift -o helpers/bin/micwatch
echo "built helpers/bin/micwatch"
