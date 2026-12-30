#!/bin/bash
# Installs gpsd Manager as a service that starts at boot. Safe to run again after an update.
#   bash deploy/install.sh [python]     python: the one to use, 3.10 or newer, with requirements.txt installed
# Changes outside this folder: /etc/systemd/system/gpsd-manager.service, /etc/sudoers.d/gpsd-manager and
# /usr/local/sbin/gpsd-manager-set-clock, which sets the clock when that is asked for on the page.
# Existing ones that differ are kept in /var/backups/gpsd-manager/.
set -euo pipefail
APP=$(cd "$(dirname "$0")/.." && pwd)
[ "$(id -u)" != 0 ] || { echo "Run this as your normal user, it asks for sudo itself."; exit 1; }
[[ "$APP" != *[[:space:]\|\&\\]* ]] || { echo "The path of this folder must not contain spaces or special characters: $APP"; exit 1; }

PYTHON=${1:-}
if [ -z "$PYTHON" ]; then
    for p in "$APP/.venv/bin/python" "$APP/venv/bin/python" "$(command -v python3 || true)"; do
        [ -x "$p" ] && { PYTHON=$p; break; }
    done
fi
PYTHON=$(command -v "$PYTHON") || { echo "Python not found"; exit 1; }
[[ "$PYTHON" = /* ]] || PYTHON=$PWD/$PYTHON
(cd "$APP" && "$PYTHON" -c 'import sys; assert sys.version_info >= (3, 10); import fastapi, jinja2, serial, uvicorn') || {
    echo "$PYTHON is older than 3.10 or lacks packages. Install them with:"
    echo "  $PYTHON -m pip install -r $APP/requirements.txt"
    echo "or name another one: bash deploy/install.sh /path/to/python"
    exit 1
}
command -v gpsd >/dev/null || echo "Note: gpsd is not installed (sudo apt install gpsd gpsd-clients)"

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
for f in service sudoers; do
    sed -e "s|@USER@|$(id -un)|g" -e "s|@APP@|$APP|g" -e "s|@PYTHON@|$PYTHON|g" "$APP/deploy/gpsd-manager.$f" |
        tr -d '\r' > "$TMP/$f"
done
sudo visudo -cqf "$TMP/sudoers"  # a broken file there would disable sudo

put() {  # source, target, mode
    if sudo test -e "$2" && ! sudo cmp -s "$1" "$2"; then
        sudo install -d -m 700 /var/backups/gpsd-manager
        sudo cp -p "$2" "/var/backups/gpsd-manager/$(basename "$2").$(date +%Y%m%d-%H%M%S)"
        echo "Replaced $2, the old one is in /var/backups/gpsd-manager/"
    fi
    sudo install -m "$3" -o root -g root "$1" "$2"
}
tr -d '\r' < "$APP/deploy/set-clock.py" > "$TMP/set-clock"
put "$TMP/set-clock" /usr/local/sbin/gpsd-manager-set-clock 755
put "$TMP/sudoers" /etc/sudoers.d/gpsd-manager 440
put "$TMP/service" /etc/systemd/system/gpsd-manager.service 644
sudo systemctl daemon-reload
sudo systemctl enable gpsd-manager
sudo systemctl restart gpsd-manager
echo "gpsd Manager runs at http://$(hostname):8000"
