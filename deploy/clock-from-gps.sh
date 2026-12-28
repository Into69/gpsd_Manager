#!/bin/bash
# Lets chrony set the computer's clock from gpsd while there is no network time.
#   bash deploy/clock-from-gps.sh on|off|status
# on:  installs chrony, which replaces systemd-timesyncd, adds /etc/chrony/gpsd-manager.conf and an include line in
#      /etc/chrony/chrony.conf, and switches the service krakensdr-clock off if there is one: only one may set the clock.
# off: takes the GPS out of chrony again and switches krakensdr-clock back on if "on" had switched it off. chrony stays.
set -euo pipefail
APP=$(cd "$(dirname "$0")/.." && pwd)
MAIN=/etc/chrony/chrony.conf
CONF=/etc/chrony/gpsd-manager.conf
INCLUDE="include $CONF"
MARK=/etc/chrony/gpsd-manager.krakensdr-clock-was-on
[ "$(id -u)" != 0 ] || { echo "Run this as your normal user, it asks for sudo itself."; exit 1; }

case ${1:-} in
on)
    command -v chronyd >/dev/null || [ -x /usr/sbin/chronyd ] || sudo apt-get install -y chrony
    tr -d '\r' < "$APP/deploy/chrony-gps.conf" | sudo tee "$CONF" >/dev/null
    grep -qxF "$INCLUDE" "$MAIN" || echo "$INCLUDE" | sudo tee -a "$MAIN" >/dev/null
    if systemctl is-enabled -q krakensdr-clock 2>/dev/null; then
        sudo touch "$MARK"
        sudo systemctl disable --now krakensdr-clock
        echo "krakensdr-clock is off now. The KrakenSDR install script switches it on again: then run this again too."
    fi
    sudo systemctl enable chrony
    sudo systemctl restart chrony
    echo "Done. After a minute or two, 'bash deploy/clock-from-gps.sh status' lists GPS among the sources."
    ;;
off)
    if [ -f "$MAIN" ] && grep -qxF "$INCLUDE" "$MAIN"; then
        sudo sed -i "\|^$INCLUDE\$|d" "$MAIN"
        sudo rm -f "$CONF"
        sudo systemctl restart chrony
    fi
    if [ -e "$MARK" ]; then
        sudo systemctl enable --now krakensdr-clock
        sudo rm -f "$MARK"
        echo "krakensdr-clock is on again."
    fi
    echo "chrony no longer uses the GPS."
    ;;
status)
    chronyc -n sources
    chronyc -n tracking
    ;;
*)
    sed -n '2,7s/^# \{0,1\}//p' "$0"
    exit 1
    ;;
esac
