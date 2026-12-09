#!/bin/sh
#
# Registers the plugin with Firefox, for this user only. No root needed.
#
# Firefox finds a native messaging host by reading a manifest from a fixed
# folder, so this writes that manifest with the absolute path of the plugin.
# A snap Firefox reads a folder of its own, so when one is there the manifest
# is written to both and the snap is warned about rather than refused.

set -eu

here=$(cd "$(dirname "$0")" && pwd)

# The program if it is here, the source if it is not. A release carries the
# program and nothing else; a checkout carries the source and no build.
if [ -x "$here/cta-plugin" ]; then
  plugin="$here/cta-plugin"
elif [ -f "$here/cta_plugin.py" ]; then
  plugin="$here/cta_plugin.py"
  chmod +x "$plugin"
  if ! command -v python3 >/dev/null 2>&1; then
    echo "This copy needs Python, and python3 was not found."
    echo "Install Python, or download the program instead:"
    echo "  https://github.com/cadieuxpaquinr/cta-public/releases/latest"
    exit 1
  fi
else
  echo "Neither cta-plugin nor cta_plugin.py is beside this script."
  exit 1
fi

case "$(uname -s)" in
  Darwin) folder="$HOME/Library/Application Support/Mozilla/NativeMessagingHosts" ;;
  *) folder="$HOME/.mozilla/native-messaging-hosts" ;;
esac

install_into() {
  mkdir -p "$1"
  sed "s|__PATH__|$plugin|" "$here/cta_plugin.json" > "$1/cta_plugin.json"
  echo "Installed: $1/cta_plugin.json"
}

install_into "$folder"

# A snap Firefox reads its own folder under the snap's home, so a manifest in
# the ordinary place is invisible to it. It is written to both: whichever
# Firefox is in use then finds one.
snap="$HOME/snap/firefox/common/.mozilla/native-messaging-hosts"
if [ -d "$HOME/snap/firefox" ]; then
  install_into "$snap"
fi

echo "Plugin:    $plugin"
echo
echo "Go back to Convert Them All and press \"installation complete, reload\"."

# Warned about, not refused. Snap runs the plugin confined, so yt-dlp and
# ffmpeg outside that confinement may be out of its reach; whether they are
# depends on the snap and on where those programs live.
if [ -d "$HOME/snap/firefox" ]; then
  echo
  echo "WARNING: a snap Firefox was found, and the plugin was registered for it"
  echo "as well. Snap runs it confined, so yt-dlp and ffmpeg may not be"
  echo "reachable from there. If downloads fail with nothing found, use the"
  echo "Firefox package from Mozilla or from your distribution."
fi
