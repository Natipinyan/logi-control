#!/bin/bash
# One-time root setup for Logi Control
set -e
cd "$(dirname "$0")"
echo "[1/4] udev rules"
install -m 644 data/70-logi-control.rules /etc/udev/rules.d/70-logi-control.rules
echo uinput > /etc/modules-load.d/logi-control.conf
modprobe uinput
echo "[2/4] reload udev"
udevadm control --reload
udevadm trigger --subsystem-match=hidraw --action=change
udevadm trigger --subsystem-match=misc --action=change
echo "[3/4] stop conflicting services (logid, input-remapper)"
systemctl disable --now logid.service 2>/dev/null || true
systemctl disable --now input-remapper.service 2>/dev/null || true
echo "[4/4] check"
ls -l /dev/hidraw* /dev/uinput
echo "Done."
