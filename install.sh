#!/bin/bash
# User-level install (no root needed). Run setup-root.sh once before this.
set -e
cd "$(dirname "$(realpath "$0")")"
mkdir -p ~/.local/bin ~/.local/share/applications ~/.config/systemd/user
ln -sf "$PWD/bin/logi-control" ~/.local/bin/logi-control
ln -sf "$PWD/bin/logi-control-daemon" ~/.local/bin/logi-control-daemon
cp data/io.github.logicontrol.LogiControl.desktop ~/.local/share/applications/
cp data/logi-control.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable logi-control.service
systemctl --user restart logi-control.service
echo "Installed. Open 'Logi Control' from the app menu or run: logi-control"
