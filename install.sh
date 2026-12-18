#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Install Exora for the current user only (everything goes under ~/.local).
set -euo pipefail

src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
app_dir="$data_home/exora"
bin_dir="$HOME/.local/bin"
launcher="$bin_dir/exora"
app_id="io.github.Kryx5.Exora"

# The launcher path goes into a shell script and a desktop file's Exec= line; refuse the few
# characters that would need escaping there instead of getting the quoting subtly wrong.
case "$launcher$app_dir" in
    *[\"\$\`\\]*)
        echo "Cannot install: the path $launcher contains \", \$, \` or \\." >&2
        exit 1 ;;
esac

# Exora needs GTK 4 and libadwaita 1.8 or newer (Ubuntu 25.10 or newer). Check before
# installing, so an older system gets a clear message instead of an app that won't open.
if ! /usr/bin/python3 -c 'import gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1"); from gi.repository import Adw; raise SystemExit(Adw.get_minor_version() < 8)' 2>/dev/null; then
    echo "Cannot install: Exora needs GTK 4 and libadwaita 1.8 or newer (Ubuntu 25.10 or newer)." >&2
    echo "On Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1" >&2
    exit 1
fi

# The app was called Startup before. Remove that install, but keep the snap startup entries
# it turned off: they are parked in its disabled/ folder, and Exora still finds them there.
old_dir="$data_home/startup-app"
old_id="io.github.startupapp.Startup"
rm -f "$bin_dir/startup-app"
rm -f "$data_home/applications/$old_id.desktop"
rm -f "$data_home/icons/hicolor/scalable/apps/$old_id.svg"
rm -f "$data_home/icons/hicolor/symbolic/apps/$old_id-symbolic.svg"
if [ -d "$old_dir" ]; then
    rm -rf "$old_dir/startup_app"
    find "$old_dir" -depth -mindepth 1 -type d -empty -delete
    rmdir "$old_dir" 2>/dev/null || true
fi
old_cache="${XDG_CACHE_HOME:-$HOME/.cache}/startup-app"
rm -f "$old_cache/base-packages"
rmdir "$old_cache" 2>/dev/null || true

echo "Installing Exora to $app_dir"
mkdir -p "$app_dir" "$bin_dir" "$data_home/applications"
rm -rf "$app_dir/exora"
cp -r "$src/exora" "$app_dir/exora"
find "$app_dir/exora" -name __pycache__ -type d -prune -exec rm -rf {} +

cat > "$launcher" <<LAUNCHER
#!/bin/sh
export PYTHONPATH="$app_dir\${PYTHONPATH:+:\$PYTHONPATH}"
exec /usr/bin/python3 -P -m exora "\$@"
LAUNCHER
chmod +x "$launcher"

# Quoted, so a path with spaces stays one argument. Plain bash substitution, not sed, so
# characters like & or | in the path are taken literally.
desktop_in="$(<"$src/data/$app_id.desktop.in")"
exec_value="\"$launcher\""
printf '%s\n' "${desktop_in//@LAUNCHER@/"$exec_value"}" > "$data_home/applications/$app_id.desktop"

mkdir -p "$data_home/metainfo"
cp "$src/data/$app_id.metainfo.xml" "$data_home/metainfo/$app_id.metainfo.xml"

for icon in scalable/apps/$app_id.svg symbolic/apps/$app_id-symbolic.svg; do
    mkdir -p "$data_home/icons/hicolor/${icon%/*}"
    cp "$src/data/icons/hicolor/$icon" "$data_home/icons/hicolor/$icon"
done

if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$data_home/applications" || true
fi
if command -v gtk4-update-icon-cache >/dev/null; then
    gtk4-update-icon-cache -f -t "$data_home/icons/hicolor" || true
elif command -v gtk-update-icon-cache >/dev/null; then
    gtk-update-icon-cache -f -t "$data_home/icons/hicolor" || true
fi

echo "Done. Open “Exora” from the app grid, or run: $launcher"
