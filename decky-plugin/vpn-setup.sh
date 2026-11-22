#!/usr/bin/env bash
# One-time setup so the SaveSync Decky plugin can switch your EXISTING VPN connection.
# Only needed if the plugin reports "SaveSync isn't allowed to switch networks".
#
#   sudo ./vpn-setup.sh                 allow it
#   sudo ./vpn-setup.sh home            allow it, then test with your connection named "home"
#   sudo ./vpn-setup.sh --remove        undo (your VPN connection itself is never touched)
#
# Why: SteamOS manages VPNs with NetworkManager (the connections you see in Desktop
# Mode's network settings). Decky plugins run outside your desktop session, so
# NetworkManager refuses them by default. This installs a polkit rule letting your
# user bring connections up/down, which it can already do from the desktop.
# The rule lives in /etc, which SteamOS keeps across updates; if an update drops it,
# run this again.
set -euo pipefail

RULE=/etc/polkit-1/rules.d/49-savesync-networkmanager.rules
USER_NAME="${SUDO_USER:-deck}"

die() { echo "Error: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run this with sudo:  sudo $0 $*"

if [ "${1:-}" = "--remove" ]; then
  rm -f "$RULE" && echo "Removed $RULE. Your VPN connections are untouched."
  exit 0
fi

mkdir -p "$(dirname "$RULE")"
cat > "$RULE" <<RULES
// Installed by SaveSync's vpn-setup.sh. Lets $USER_NAME bring network connections up/down,
// which the SaveSync Decky plugin needs to switch your VPN around syncs.
// Remove with: sudo vpn-setup.sh --remove
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.NetworkManager.network-control" &&
        subject.user == "$USER_NAME") {
        return polkit.Result.YES;
    }
});
RULES
chmod 644 "$RULE"
echo "Installed $RULE"

echo
echo "VPN connections NetworkManager knows about:"
nmcli -t -f NAME,TYPE connection show | awk -F: '$2=="wireguard" || $2=="vpn" {print "  " $1 "  (" $2 ")"}' || true

name="${1:-}"
if [ -n "$name" ]; then
  sleep 1
  was_active=$(nmcli -t -f NAME connection show --active | grep -cxF "$name" || true)
  if [ "$was_active" != "0" ]; then
    echo "'$name' is already connected; skipping the test so it isn't disconnected."
  elif sudo -u "$USER_NAME" nmcli connection up id "$name" >/dev/null 2>&1; then
    sudo -u "$USER_NAME" nmcli connection down id "$name" >/dev/null 2>&1 || true
    echo "Test: $USER_NAME connected and disconnected '$name' successfully."
  else
    echo "Warning: couldn't bring up '$name' as $USER_NAME. Check the name, and that it connects from the network icon." >&2
  fi
fi
echo
echo "Now in the SaveSync panel: Server settings -> Connect VPN for syncs -> pick your connection."
