#!/bin/sh
# Removes what scripts/setup_keyboard.sh installed. Run: sudo scripts/uninstall_keyboard.sh
# Removes the Karabiner driver only if setup installed it, and never touches Karabiner-Elements.
set -eu

DIR="/Library/Application Support/parachute"
PQRS_UNINSTALL="/Library/Application Support/org.pqrs/Karabiner-DriverKit-VirtualHIDDevice/scripts/uninstall"
LABEL=io.github.adamnaghs.parachute

if [ "$(id -u)" != 0 ] || [ -z "${SUDO_USER:-}" ] || [ "$SUDO_USER" = root ]; then
  echo "Run from your own account as: sudo $0" >&2
  exit 1
fi

for job in keyboard karabiner-daemon; do # a karabiner-daemon plist exists only if setup added it
  plist="/Library/LaunchDaemons/$LABEL.$job.plist"
  if [ -e "$plist" ]; then
    echo "Stopping and removing $LABEL.$job"
    launchctl bootout "system/$LABEL.$job" 2>/dev/null || true
    rm -f "$plist"
  fi
done
rm -f /var/run/parachute-keyboard.sock /Library/Logs/parachute-keyboard.log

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

if [ -e "$DIR/installed-driver" ]; then
  if [ -e /Applications/Karabiner-Elements.app ]; then
    echo "Keeping the Karabiner driver parachute installed: Karabiner-Elements now uses it"
  else
    # Upstream's uninstaller: deactivate as the console user (shows dialogs), then remove files as root.
    echo "Removing the Karabiner VirtualHIDDevice driver parachute installed (approve the prompts) ..."
    sudo -H -u "$SUDO_USER" /bin/bash "$PQRS_UNINSTALL/deactivate_driver.sh"
    /bin/bash "$PQRS_UNINSTALL/remove_files.sh"
  fi
fi

echo "Removing $DIR"
rm -rf "$DIR"
echo "Done."
