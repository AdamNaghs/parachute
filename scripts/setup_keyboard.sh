#!/bin/sh
# Installs parachute's virtual-keyboard helper: Karabiner's DriverKit virtual HID keyboard (pinned v9.0.0)
# plus helpers/keyboard.cpp as a root LaunchDaemon serving only you. Safe to re-run (e.g. after updating
# the helper). Run: sudo scripts/setup_keyboard.sh [--key-delay-ms 1-20]    Undo: sudo scripts/uninstall_keyboard.sh
# --key-delay-ms sets the helper's pause after each key report; without it a re-run keeps the installed value,
# and a fresh install uses the helper's built-in default.
set -eu

PKG_URL=https://github.com/pqrs-org/Karabiner-DriverKit-VirtualHIDDevice/releases/download/v9.0.0/Karabiner-DriverKit-VirtualHIDDevice-9.0.0.pkg
PKG_SHA256=854caad5ccd5bbcd06614bb7421b2202f328816cc3a14cb0a7fbb80c680fcc24
MANAGER_APP=/Applications/.Karabiner-VirtualHIDDevice-Manager.app
KE_APP=/Applications/Karabiner-Elements.app
VHID_DAEMON="/Library/Application Support/org.pqrs/Karabiner-DriverKit-VirtualHIDDevice/Applications/Karabiner-VirtualHIDDevice-Daemon.app/Contents/MacOS/Karabiner-VirtualHIDDevice-Daemon"
UPSTREAM_DAEMON_PLIST=/Library/LaunchDaemons/org.pqrs.service.daemon.Karabiner-VirtualHIDDevice-Daemon.plist
DIR="/Library/Application Support/parachute"
LOG=/Library/Logs/parachute-keyboard.log
SOCK=/var/run/parachute-keyboard.sock
KBTYPE=/Library/Preferences/com.apple.keyboardtype
LABEL=io.github.adamnaghs.parachute
HELPER_PLIST="/Library/LaunchDaemons/$LABEL.keyboard.plist"

valid_delay() { # digits only, 1-20 (the helper's clamp)
  case $1 in "" | *[!0-9]* | ???*) return 1 ;; esac
  [ "$1" -ge 1 ] && [ "$1" -le 20 ]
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

KEY_DELAY_MS=
if [ $# -eq 2 ] && [ "$1" = --key-delay-ms ] && valid_delay "$2"; then
  KEY_DELAY_MS=$2
elif [ $# -ne 0 ]; then
  echo "usage: sudo $0 [--key-delay-ms 1-20]" >&2
  exit 1
fi

if [ "$(id -u)" != 0 ] || [ -z "${SUDO_USER:-}" ] || [ "$SUDO_USER" = root ]; then
  echo "Run from your own account as: sudo $0" >&2
  exit 1
fi
USER_ID=$(id -u "$SUDO_USER")
cd "$(dirname "$0")/.."
install -d -o root -g wheel -m 0755 "$DIR"

# --- 1. driver package ---
if [ -e "$MANAGER_APP" ] || [ -e "$KE_APP" ]; then
  echo "1/6 Karabiner VirtualHIDDevice driver package: already installed"
else
  echo "1/6 Installing Karabiner-DriverKit-VirtualHIDDevice 9.0.0 (signed pkg from github.com/pqrs-org) ..."
  tmp=$(mktemp -d) # root-owned, 0700
  trap 'rm -rf "$tmp"' EXIT
  curl -fsSL -o "$tmp/vhid.pkg" "$PKG_URL"
  if [ "$(shasum -a 256 "$tmp/vhid.pkg" | cut -d' ' -f1)" != "$PKG_SHA256" ]; then
    echo "    sha256 mismatch: refusing to install the downloaded pkg" >&2
    exit 1
  fi
  installer -pkg "$tmp/vhid.pkg" -target /
  touch "$DIR/installed-driver" # uninstall removes the driver only if this exists
fi

# --- 2. driver extension ---
activated() {
  systemextensionsctl list 2>/dev/null | grep -F org.pqrs.Karabiner-DriverKit-VirtualHIDDevice | grep -qF '[activated enabled]'
}
if activated; then
  echo "2/6 Driver extension: activated"
else
  if [ ! -x "$MANAGER_APP/Contents/MacOS/Karabiner-VirtualHIDDevice-Manager" ]; then
    echo "2/6 Driver extension is not active. Open Karabiner-Elements to activate its driver, then re-run." >&2
    exit 1
  fi
  echo "2/6 Activating the driver extension ..."
  sudo -H -u "$SUDO_USER" "$MANAGER_APP/Contents/MacOS/Karabiner-VirtualHIDDevice-Manager" activate
  echo "    Approve it now: System Settings > General > Login Items & Extensions > Driver Extensions"
  echo "    (turn on Karabiner-DriverKit-VirtualHIDDevice). Waiting up to 2 minutes ..."
  i=0
  until activated; do
    i=$((i + 1))
    if [ "$i" -gt 60 ]; then
      echo "    Still not activated. Approve it (a restart may be needed), then re-run this script." >&2
      exit 1
    fi
    sleep 2
  done
  echo "    activated"
fi

# --- 3. helper binary ---
echo "3/6 Building the helper as $SUDO_USER and installing it to $DIR ..."
sudo -H -u "$SUDO_USER" scripts/build_keyboard.sh
# A root daemon must never run a user-writable file, so it runs a root-owned copy, swapped in atomically.
install -o root -g wheel -m 0755 helpers/bin/parachute-keyboard "$DIR/.parachute-keyboard.new"
mv -f "$DIR/.parachute-keyboard.new" "$DIR/parachute-keyboard"

# Writes stdin to /Library/LaunchDaemons/$1.plist (root:wheel 0644) and (re)loads it.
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
  launchctl bootstrap system "$plist"
}

# --- 4. keyboard type: without it every appearance of the virtual keyboard opens Keyboard Setup Assistant ---
# ProductID-VendorID-CountryCode, from the same parameters the helper creates the keyboard with.
KBTYPE_KEY=$("$DIR/parachute-keyboard" --keyboard-type-key)
case $KBTYPE_KEY in
"" | *[!0-9-]*)
  echo "4/6 Unexpected keyboard type key from the helper: '$KBTYPE_KEY'" >&2
  exit 1
  ;;
esac
if /usr/libexec/PlistBuddy -c "Print :keyboardtype:$KBTYPE_KEY" "$KBTYPE.plist" >/dev/null 2>&1; then
  echo "4/6 Keyboard type for the virtual keyboard ($KBTYPE_KEY): already registered"
else
  echo "4/6 Registering the virtual keyboard ($KBTYPE_KEY) as ANSI (stops Keyboard Setup Assistant popping up) ..."
  defaults write "$KBTYPE" keyboardtype -dict-add "$KBTYPE_KEY" -int 40
  echo "$KBTYPE_KEY" >"$DIR/added-keyboardtype" # uninstall removes exactly this entry, and only if this file exists
fi

# --- 5. Karabiner's daemon (mediates between clients and the driver) ---
if [ -e "$KE_APP" ]; then
  echo "5/6 Karabiner-Elements runs its own VirtualHIDDevice daemon; not adding one"
elif [ -e "$UPSTREAM_DAEMON_PLIST" ]; then
  echo "5/6 Karabiner VirtualHIDDevice daemon: already managed by $UPSTREAM_DAEMON_PLIST"
else
  if ! launchctl print "system/$LABEL.karabiner-daemon" >/dev/null 2>&1 && pgrep -qf "$VHID_DAEMON"; then
    echo "5/6 A Karabiner-VirtualHIDDevice-Daemon is already running outside launchd (started by hand?)." >&2
    echo "    Stop it (Ctrl-C in its Terminal, or: sudo killall Karabiner-VirtualHIDDevice-Daemon), then re-run." >&2
    exit 1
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

# --- check: PING as the user, like parachute will ---
i=0
until [ -S "$SOCK" ]; do
  i=$((i + 1))
  if [ "$i" -gt 20 ]; then
    echo "No socket at $SOCK after 10 s; see $LOG" >&2
    exit 1
  fi
  sleep 0.5
done
ping_helper() {
  sudo -u "$SUDO_USER" /usr/bin/python3 -I -c '
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(3)
s.connect(sys.argv[1])
s.sendall(b"PING\n")
print(s.makefile().readline().strip())' "$SOCK" 2>&1 | tail -n 1
}
i=0
while :; do # the helper needs a moment to reach Karabiner's daemon and set up the keyboard
  reply=$(ping_helper)
  case $reply in "ERR not_ready" | "ERR daemon_not_connected") ;; *) break ;; esac
  i=$((i + 1))
  [ "$i" -lt 20 ] || break
  sleep 0.5
done
echo "PING -> $reply"
case $reply in
"OK ready")
  echo "Done. If macOS shows Keyboard Setup Assistant (\"pqrs.org device cannot be identified\"), click Quit."
  ;;
*driver_version_mismatched*)
  echo "Karabiner-Elements' VirtualHIDDevice driver differs from v9.0.0, the version the helper is built for." >&2
  echo "Update Karabiner-Elements (or quit and uninstall it) so the versions match, then re-run." >&2
  exit 1
  ;;
*)
  echo "The helper is installed but can't type yet; see $LOG" >&2
  exit 1
  ;;
esac
