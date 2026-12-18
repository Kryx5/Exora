#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Remove what install.sh put under ~/.local. Settings in ~/.config/exora are kept.
set -euo pipefail

data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
app_id="io.github.Kryx5.Exora"

# Keep disabled/: snap apps you turned off in Exora are parked there, not deleted.
app_dir="$data_home/exora"
if [ -d "$app_dir" ]; then
    find "$app_dir" -mindepth 1 -maxdepth 1 ! -name disabled -exec rm -rf {} +
    # Folders left empty after a snap entry was turned back on hold nothing to keep.
    find "$app_dir" -depth -mindepth 1 -type d -empty -delete
    rmdir "$app_dir" 2>/dev/null || echo "Kept the snap startup entries you turned off in $app_dir/disabled."
fi
# Entries parked by the app when it was called Startup stay too.
old_dir="$data_home/startup-app"
if [ -d "$old_dir" ]; then
    find "$old_dir" -depth -mindepth 1 -type d -empty -delete
    rmdir "$old_dir" 2>/dev/null || true
fi
if [ -d "$old_dir/disabled" ]; then
    echo "Kept the snap startup entries you turned off in $old_dir/disabled."
fi
rm -f "$HOME/.local/bin/exora"
rm -f "$data_home/applications/$app_id.desktop"
rm -f "$data_home/metainfo/$app_id.metainfo.xml"
rm -f "$data_home/icons/hicolor/scalable/apps/$app_id.svg"
rm -f "$data_home/icons/hicolor/symbolic/apps/$app_id-symbolic.svg"

if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$data_home/applications" || true
fi
if command -v gtk4-update-icon-cache >/dev/null; then
    gtk4-update-icon-cache -f -t "$data_home/icons/hicolor" || true
elif command -v gtk-update-icon-cache >/dev/null; then
    gtk-update-icon-cache -f -t "$data_home/icons/hicolor" || true
fi

echo "Exora was removed. Your settings in ~/.config/exora were kept."
