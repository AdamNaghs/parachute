#!/bin/sh
# Removes what scripts/setup_keyboard.sh installed. Run: sudo scripts/uninstall_keyboard.sh [--user NAME]
# Never prompts in a terminal, so parachute.app can run it as root via `do shell script ... with administrator
# privileges`, passing --user (default: $SUDO_USER). Removes the Karabiner driver only if setup installed it, and
# never touches Karabiner-Elements; deactivating that driver shows macOS's own approval dialog.
# Exit 0 done; otherwise 1 with a one-line reason on stderr. All other output goes to stdout.
set -eu
exec 3>&2 2>&1 # fd 3 = the caller's stderr, reserved for the one-line reason

DIR="/Library/Application Support/parachute"
PQRS_UNINSTALL="/Library/Application Support/org.pqrs/Karabiner-DriverKit-VirtualHIDDevice/scripts/uninstall"
MANAGER=/Applications/.Karabiner-VirtualHIDDevice-Manager.app/Contents/MacOS/Karabiner-VirtualHIDDevice-Manager
LABEL=io.github.adamnaghs.parachute

STEP="checking the arguments"
EXITING=
on_exit() {
  rc=$?
  if [ "$rc" -ne 0 ] && [ -z "$EXITING" ]; then
    echo "keyboard uninstall failed while $STEP (exit $rc)" >&3
    exit 1
  fi
}
trap on_exit EXIT
fail() {
  EXITING=1
  echo "$*" >&3
  exit 1
}

USER_NAME=${SUDO_USER:-}
if [ $# -eq 2 ] && [ "$1" = --user ]; then
  USER_NAME=$2
elif [ $# -ne 0 ]; then
  fail "usage: $0 [--user NAME]"
fi
[ "$(id -u)" = 0 ] || fail "run as root: sudo $0"
PATH=/usr/bin:/bin:/usr/sbin:/sbin # root runs only system tools
export PATH
case $USER_NAME in "" | root | -*) fail "say which user setup served: --user NAME, or run via sudo from that account" ;; esac
USER_ID=$(id -u "$USER_NAME" 2>/dev/null) || fail "unknown user '$USER_NAME'"

STEP="stopping the helper"
for job in keyboard karabiner-daemon; do # a karabiner-daemon plist exists only if setup added it
  plist="/Library/LaunchDaemons/$LABEL.$job.plist"
  if [ -e "$plist" ]; then
    echo "Stopping and removing $LABEL.$job"
    launchctl bootout "system/$LABEL.$job" 2>/dev/null || true
    rm -f "$plist"
  fi
done
rm -f /var/run/parachute-keyboard.sock /Library/Logs/parachute-keyboard.log

STEP="removing the keyboard type entry"
KBTYPE_PLIST=/Library/Preferences/com.apple.keyboardtype.plist
if [ -e "$DIR/added-keyboardtype" ]; then
  key=$(cat "$DIR/added-keyboardtype") # the exact key setup added
  case $key in
  "" | *[!0-9-]*) echo "Skipping the keyboard type entry: unreadable marker" ;;
  *)
    echo "Removing the keyboard type entry $key that setup added"
    if [ -e "$KBTYPE_PLIST" ]; then # PlistBuddy would create a missing file
      /usr/libexec/PlistBuddy -c "Delete :keyboardtype:$key" "$KBTYPE_PLIST" 2>/dev/null || true
    fi
    ;;
  esac
  rm -f "$DIR/added-keyboardtype"
fi

STEP="removing the driver"
if [ -e "$DIR/installed-driver" ]; then
  if [ -e /Applications/Karabiner-Elements.app ]; then
    echo "Keeping the Karabiner driver parachute installed: Karabiner-Elements now uses it"
  else
    # Upstream's uninstaller without its dialog: deactivate as the user in their GUI session, then remove files.
    echo "Removing the Karabiner VirtualHIDDevice driver parachute installed (approve macOS's prompt) ..."
    if [ -x "$MANAGER" ]; then
      launchctl asuser "$USER_ID" sudo -H -u "$USER_NAME" "$MANAGER" deactivate </dev/null 3>&- ||
        fail "the Karabiner driver extension was not deactivated (prompt declined?); run uninstall again"
    fi
    /bin/bash "$PQRS_UNINSTALL/remove_files.sh"
    # Karabiner's daemon, which setup's launch daemon ran, leaves tmp/rootonly behind; org.pqrs goes only if empty.
    rm -rf "/Library/Application Support/org.pqrs/tmp"
    rmdir "/Library/Application Support/org.pqrs" 2>/dev/null || true
  fi
fi

echo "Removing $DIR"
rm -rf "$DIR"
echo "Done."
