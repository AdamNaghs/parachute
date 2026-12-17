#!/bin/sh
# Installs Parachute's virtual-keyboard helper: Karabiner's DriverKit virtual HID keyboard (pinned v9.0.0)
# plus the helper (helpers/keyboard.cpp) as a root LaunchDaemon serving one user. Safe to re-run (e.g. after updating
# the helper). Never prompts, so Parachute.app can run it via `do shell script ... with administrator privileges`.
#   setup_keyboard.sh --binary PATH --team TEAMID --user NAME [--key-delay-ms 1-20]
#       as root, from Parachute.app's Setup menu: installs the app's helper, only after codesign verifies that it is
#       Parachute's keyboard helper, notarized and signed by Developer ID team TEAMID. --user defaults to $SUDO_USER.
#       It never builds from source, and an installed helper that isn't such a strict build is replaced.
#   setup_keyboard.sh --check-only --binary PATH --team TEAMID
#       changes nothing and needs no root: checks the arguments and the binary, the driver state, and whether the
#       installed helper is a strict build ("old helper, replace it" if not).
# --key-delay-ms sets the helper's pause after each key report; without it a re-run keeps the installed value,
# and a fresh install uses the helper's built-in default.
# Exit codes: 0 done (with --check-only: all checks pass); 2 the driver extension waits for the user's approval
# in System Settings (run setup again once approved); anything else is 1 with a one-line reason on stderr.
# All other output goes to stdout.   Undo: sudo scripts/uninstall_keyboard.sh
set -eu
exec 3>&2 2>&1 # fd 3 = the caller's stderr, reserved for the one-line reason
LC_ALL=C       # so [A-Z] in patterns means ASCII capitals
export LC_ALL

PKG_URL=https://github.com/pqrs-org/Karabiner-DriverKit-VirtualHIDDevice/releases/download/v9.0.0/Karabiner-DriverKit-VirtualHIDDevice-9.0.0.pkg
PKG_SHA256=854caad5ccd5bbcd06614bb7421b2202f328816cc3a14cb0a7fbb80c680fcc24
MANAGER_APP=/Applications/.Karabiner-VirtualHIDDevice-Manager.app
MANAGER="$MANAGER_APP/Contents/MacOS/Karabiner-VirtualHIDDevice-Manager"
KE_APP=/Applications/Karabiner-Elements.app
VHID_DAEMON="/Library/Application Support/org.pqrs/Karabiner-DriverKit-VirtualHIDDevice/Applications/Karabiner-VirtualHIDDevice-Daemon.app/Contents/MacOS/Karabiner-VirtualHIDDevice-Daemon"
UPSTREAM_DAEMON_PLIST=/Library/LaunchDaemons/org.pqrs.service.daemon.Karabiner-VirtualHIDDevice-Daemon.plist
DIR="/Library/Application Support/parachute"
LOG=/Library/Logs/parachute-keyboard.log
SOCK=/var/run/parachute-keyboard.sock
KBTYPE=/Library/Preferences/com.apple.keyboardtype
LABEL=io.github.adamnaghs.parachute
HELPER_PLIST="/Library/LaunchDaemons/$LABEL.keyboard.plist"
HELPER_ID=io.github.adamnaghs.parachute.keyboard # the release helper's signing identifier
USAGE="usage: $0 --binary PATH --team TEAMID [--user NAME] [--key-delay-ms 1-20] [--check-only]"
FROM_APP="Parachute's keyboard helper installs from Parachute.app (Setup menu). From source, build and sign the app first: scripts/build_app.sh --team <your team>."

STEP="checking the arguments" # named in the one-line reason if a command fails unexpectedly
EXITING=                      # set by fail and pending; any other non-zero exit is unexpected
tmp=
on_exit() {
  rc=$?
  if [ -n "$tmp" ]; then rm -rf "$tmp"; fi
  if [ "$rc" -ne 0 ] && [ -z "$EXITING" ]; then
    echo "keyboard setup failed while $STEP (exit $rc)" >&3
    exit 1 # never 2: that code means only "waiting for approval"
  fi
}
trap on_exit EXIT
fail() {
  EXITING=1
  echo "$*" >&3
  exit 1
}
pending() {
  EXITING=1
  echo "Approve Karabiner-DriverKit-VirtualHIDDevice in System Settings > General > Login Items & Extensions > Driver Extensions, then run setup again" >&3
  exit 2
}

valid_delay() { # digits only, 1-20 (the helper's clamp)
  case $1 in "" | *[!0-9]* | ???*) return 1 ;; esac
  [ "$1" -ge 1 ] && [ "$1" -le 20 ]
}
valid_team() { # a 10-character Apple Developer team ID
  case $1 in [A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9][A-Z0-9]) ;; *) return 1 ;; esac
}
# Code requirement for a notarized Developer ID build of identifier $1 by team $2; the same text as keyboard.cpp's
# requirement_text(), which the release helper applies to Parachute.app.
requirement() {
  printf 'anchor apple generic and identifier "%s" and certificate leaf[subject.OU] = "%s" and certificate 1[field.1.2.840.113635.100.6.2.6] and notarized' "$1" "$2"
}
verify_helper() { # $1 is Parachute's keyboard helper, signed by our team (strict: no unsealed extras)
  codesign --verify --strict --test-requirement="=$(requirement "$HELPER_ID" "$TEAM")" -- "$1"
}
installed_helper() { # prints the state of the installed helper $1: strict | old (any other build) | missing
  if [ ! -e "$1" ]; then
    echo missing
  elif verify_helper "$1" >/dev/null 2>&1; then
    echo strict
  else
    echo old
  fi
}
read_driver_state() { # sets DRIVER: enabled | waiting | inactive
  sysext=$(systemextensionsctl list) || fail "can't read the driver extension state (systemextensionsctl list failed)"
  ours=$(printf '%s\n' "$sysext" | grep -F org.pqrs.Karabiner-DriverKit-VirtualHIDDevice || true)
  case $ours in
  *"[activated enabled]"*) DRIVER=enabled ;;
  *"[activated waiting for user]"*) DRIVER=waiting ;;
  *) DRIVER=inactive ;;
  esac
}
# Prints the --key-delay-ms value from the installed helper plist $1, if it has one.
installed_key_delay() {
  i=0
  while arg=$(/usr/libexec/PlistBuddy -c "Print :ProgramArguments:$i" "$1" 2>/dev/null); do
    if [ "$arg" = --key-delay-ms ]; then
      /usr/libexec/PlistBuddy -c "Print :ProgramArguments:$((i + 1))" "$1" 2>/dev/null || echo invalid
      return
    fi
    i=$((i + 1))
  done
}

KEY_DELAY_MS='' BINARY='' TEAM='' USER_NAME=${SUDO_USER:-} CHECK_ONLY=''
while [ $# -gt 0 ]; do
  case $1 in
  --check-only)
    CHECK_ONLY=1
    shift
    continue
    ;;
  --key-delay-ms | --binary | --team | --user) [ $# -ge 2 ] || fail "$1 needs a value; $USAGE" ;;
  *) fail "unknown option '$1'; $USAGE" ;;
  esac
  case $1 in
  --key-delay-ms) KEY_DELAY_MS=$2 ;;
  --binary) BINARY=$2 ;;
  --team) TEAM=$2 ;;
  --user) USER_NAME=$2 ;;
  esac
  shift 2
done
if [ -n "$KEY_DELAY_MS" ] && ! valid_delay "$KEY_DELAY_MS"; then fail "--key-delay-ms must be 1-20"; fi
[ -n "$BINARY" ] && [ -n "$TEAM" ] || fail "$FROM_APP"
valid_team "$TEAM" || fail "--team must be a 10-character Apple Developer team ID (A-Z, 0-9)"
case $BINARY in /*) ;; *) fail "--binary must be an absolute path" ;; esac # so it can never be read as an option
[ -f "$BINARY" ] || fail "no helper binary at $BINARY"

if [ -n "$CHECK_ONLY" ]; then
  STEP="checking"
  verify_helper "$BINARY" || fail "$BINARY is not Parachute's keyboard helper signed by team $TEAM"
  echo "helper signature: ok"
  read_driver_state
  case $DRIVER in
  enabled) echo "driver extension: enabled" ;;
  waiting) pending ;;
  *) fail "the Karabiner driver extension is not active; run setup" ;;
  esac
  case $(installed_helper "$DIR/parachute-keyboard") in
  strict) echo "installed helper: strict build" ;;
  old) fail "old helper, replace it: the installed keyboard helper is not a strict build; run setup" ;;
  *) fail "Parachute's keyboard helper is not installed; run setup" ;;
  esac
  exit 0
fi

[ "$(id -u)" = 0 ] || fail "run as root: sudo $0 (or use --check-only)"
PATH=/usr/bin:/bin:/usr/sbin:/sbin # root runs only system tools from here on
export PATH
case $USER_NAME in "" | root | -*) fail "say which user the helper serves: --user NAME, or run via sudo from that account" ;; esac
USER_ID=$(id -u "$USER_NAME" 2>/dev/null) || fail "unknown user '$USER_NAME'"
[ "$USER_ID" != 0 ] || fail "the helper serves one ordinary user account, never root"
# Refuse a bad binary before changing anything; step 3 verifies the root-owned copy again.
if ! verify_helper "$BINARY"; then
  fail "$BINARY is not Parachute's keyboard helper signed by team $TEAM; not installing it"
fi
install -d -o root -g wheel -m 0755 "$DIR"

# --- 1. driver package ---
STEP="installing the driver package"
if [ -e "$MANAGER_APP" ] || [ -e "$KE_APP" ]; then
  echo "1/6 Karabiner VirtualHIDDevice driver package: already installed"
else
  echo "1/6 Installing Karabiner-DriverKit-VirtualHIDDevice 9.0.0 (signed pkg from github.com/pqrs-org) ..."
  tmp=$(mktemp -d) # root-owned, 0700; on_exit removes it
  curl -fsSL -o "$tmp/vhid.pkg" "$PKG_URL"
  if [ "$(shasum -a 256 "$tmp/vhid.pkg" | cut -d' ' -f1)" != "$PKG_SHA256" ]; then
    fail "the downloaded driver pkg failed its sha256 check; not installing it"
  fi
  installer -pkg "$tmp/vhid.pkg" -target /
  touch "$DIR/installed-driver" # uninstall removes the driver only if this exists
fi

# --- 2. driver extension ---
STEP="activating the driver extension"
read_driver_state
case $DRIVER in
enabled) echo "2/6 Driver extension: activated" ;;
waiting) pending ;;
*)
  [ -x "$MANAGER" ] || fail "the Karabiner driver extension is not active; open Karabiner-Elements to activate its driver, then run setup again"
  echo "2/6 Activating the driver extension ..."
  # The Manager must run as the user in their GUI session, and it waits until the user approves, so it runs
  # detached (fds closed, or `do shell script` would wait for it) while we poll the state for 10 s.
  launchctl asuser "$USER_ID" sudo -H -u "$USER_NAME" "$MANAGER" activate </dev/null >/dev/null 2>&1 3>&- &
  i=0
  while :; do
    read_driver_state
    if [ "$DRIVER" != inactive ] || [ "$i" -ge 20 ]; then break; fi
    sleep 0.5
    i=$((i + 1))
  done
  case $DRIVER in
  enabled) echo "    activated" ;;
  waiting) pending ;;
  *) fail "the Karabiner driver extension did not activate within 10 s; open Karabiner-Elements or see Console (sysextd)" ;;
  esac
  ;;
esac

# --- 3. helper binary: a root daemon must never run a user-writable file, so it runs a root-owned copy ---
NEW="$DIR/.parachute-keyboard.new"
STEP="installing the helper"
if [ "$(installed_helper "$DIR/parachute-keyboard")" = old ]; then
  echo "3/6 Old helper, replace it: the installed helper is not a strict build; replacing it"
fi
echo "3/6 Verifying the app's helper and installing it to $DIR ..."
install -o root -g wheel -m 0755 -- "$BINARY" "$NEW"
# Verify the root-owned copy, not $BINARY, so the file can't be swapped between the check and the install.
if ! verify_helper "$NEW"; then
  rm -f "$NEW"
  fail "$BINARY is not Parachute's keyboard helper signed by team $TEAM; not installing it"
fi
mv -f "$NEW" "$DIR/parachute-keyboard" # atomic swap

# Writes stdin to /Library/LaunchDaemons/$1.plist (root:wheel 0644) and (re)loads it, re-enabling the label first.
load_daemon() {
  plist="/Library/LaunchDaemons/$1.plist"
  cat >"$plist.new"
  plutil -lint -s "$plist.new"
  chown root:wheel "$plist.new"
  chmod 0644 "$plist.new"
  mv -f "$plist.new" "$plist"
  launchctl bootout "system/$1" 2>/dev/null || true
  i=0
  while launchctl print "system/$1" >/dev/null 2>&1 && [ "$i" -lt 20 ]; do # bootout can lag; bootstrap would fail
    sleep 0.5
    i=$((i + 1))
  done
  launchctl enable "system/$1" # a label left disabled (launchctl disable) would make bootstrap fail
  launchctl bootstrap system "$plist"
}

# --- 4. keyboard type: without it every appearance of the virtual keyboard opens Keyboard Setup Assistant ---
# ProductID-VendorID-CountryCode, from the same parameters the helper creates the keyboard with.
STEP="registering the keyboard type"
KBTYPE_KEY=$("$DIR/parachute-keyboard" --keyboard-type-key)
case $KBTYPE_KEY in "" | *[!0-9-]*) fail "unexpected keyboard type key from the helper: '$KBTYPE_KEY'" ;; esac
if /usr/libexec/PlistBuddy -c "Print :keyboardtype:$KBTYPE_KEY" "$KBTYPE.plist" >/dev/null 2>&1; then
  echo "4/6 Keyboard type for the virtual keyboard ($KBTYPE_KEY): already registered"
else
  echo "4/6 Registering the virtual keyboard ($KBTYPE_KEY) as ANSI (stops Keyboard Setup Assistant popping up) ..."
  defaults write "$KBTYPE" keyboardtype -dict-add "$KBTYPE_KEY" -int 40
  echo "$KBTYPE_KEY" >"$DIR/added-keyboardtype" # uninstall removes exactly this entry, and only if this file exists
fi

# --- 5. Karabiner's daemon (mediates between clients and the driver) ---
STEP="loading Karabiner's daemon"
if [ -e "$KE_APP" ]; then
  echo "5/6 Karabiner-Elements runs its own VirtualHIDDevice daemon; not adding one"
elif [ -e "$UPSTREAM_DAEMON_PLIST" ]; then
  echo "5/6 Karabiner VirtualHIDDevice daemon: already managed by $UPSTREAM_DAEMON_PLIST"
else
  if ! launchctl print "system/$LABEL.karabiner-daemon" >/dev/null 2>&1 && pgrep -qf "$VHID_DAEMON"; then
    fail "a Karabiner-VirtualHIDDevice-Daemon is already running outside launchd; stop it (sudo killall Karabiner-VirtualHIDDevice-Daemon), then run setup again"
  fi
  echo "5/6 Loading the Karabiner VirtualHIDDevice daemon ($LABEL.karabiner-daemon) ..."
  load_daemon "$LABEL.karabiner-daemon" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL.karabiner-daemon</string>
  <key>KeepAlive</key>
  <true/>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>ProgramArguments</key>
  <array>
    <string>$VHID_DAEMON</string>
  </array>
</dict>
</plist>
EOF
fi

# --- 6. our helper ---
STEP="loading the keyboard helper"
if [ -z "$KEY_DELAY_MS" ]; then
  KEY_DELAY_MS=$(installed_key_delay "$HELPER_PLIST")
  if [ -n "$KEY_DELAY_MS" ] && ! valid_delay "$KEY_DELAY_MS"; then
    echo "6/6 The installed plist has an invalid --key-delay-ms ($KEY_DELAY_MS); using the helper's default"
    KEY_DELAY_MS=
  fi
fi
DELAY_ARGS= # ProgramArguments gets "--key-delay-ms" and the number as two strings, or nothing (helper default)
if [ -n "$KEY_DELAY_MS" ]; then
  DELAY_ARGS="
    <string>--key-delay-ms</string>
    <string>$KEY_DELAY_MS</string>"
fi
echo "6/6 Loading the keyboard helper ($LABEL.keyboard), serving only uid $USER_ID, key delay ${KEY_DELAY_MS:-default} ms ..."
rm -f "$SOCK" # so the wait below can't see a stale socket
load_daemon "$LABEL.keyboard" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL.keyboard</string>
  <key>ProgramArguments</key>
  <array>
    <string>$DIR/parachute-keyboard</string>
    <string>--uid</string>
    <string>$USER_ID</string>$DELAY_ARGS
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>StandardErrorPath</key>
  <string>$LOG</string>
</dict>
</plist>
EOF

# --- check: PING as the user ---
STEP="checking the helper"
i=0
until [ -S "$SOCK" ]; do
  i=$((i + 1))
  [ "$i" -le 20 ] || fail "the helper made no socket at $SOCK within 10 s; see $LOG"
  sleep 0.5
done
# The helper answers only Parachute.app, so refusing this PING means it is up and enforcing; the app checks readiness.
ping_helper() { printf 'PING\n' | sudo -u "$USER_NAME" nc -U -w 3 "$SOCK" 2>&1 | tail -n 1; }
i=0
until reply=$(ping_helper) && [ "$reply" = "ERR peer_not_parachute" ]; do # it may still be starting to listen
  i=$((i + 1))
  [ "$i" -lt 10 ] || fail "the helper is installed but did not answer as expected (PING -> $reply); see $LOG"
  sleep 0.5
done
echo "Done. The helper is running and serves only Parachute.app. If macOS shows Keyboard Setup Assistant (\"pqrs.org device cannot be identified\"), click Quit."
