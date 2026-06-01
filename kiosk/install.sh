#!/bin/bash
# Run on the Pi: deploys kiosk configuration files.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
USER_HOME="/home/dirk"

echo "--- Installing ~/.xinitrc ---"
install -m 0755 -o dirk -g dirk "$SRC/xinitrc" "$USER_HOME/.xinitrc"

echo "--- Appending kiosk autostart to ~/.bash_profile ---"
TAG="# === PIFACE-KIOSK-AUTOSTART ==="
if ! grep -qF "$TAG" "$USER_HOME/.bash_profile" 2>/dev/null; then
    {
        echo ""
        echo "$TAG"
        cat "$SRC/bash_profile_kiosk"
        echo "# === END PIFACE-KIOSK-AUTOSTART ==="
    } | sudo -u dirk tee -a "$USER_HOME/.bash_profile" >/dev/null
fi

echo "--- Enabling autologin on tty1 ---"
sudo mkdir -p /etc/systemd/system/getty@tty1.service.d
sudo install -m 0644 "$SRC/getty-autologin.conf" \
    /etc/systemd/system/getty@tty1.service.d/override.conf

echo "--- Allowing non-root X start ---"
sudo install -m 0644 "$SRC/Xwrapper.config" /etc/X11/Xwrapper.config

echo "--- Reloading systemd ---"
sudo systemctl daemon-reload

echo "--- DONE ---"
echo "Reboot now: sudo systemctl reboot"
