#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Build the Debian package: dist/exora_<version>_all.deb, plus a copy named dist/exora_all.deb
# so a download link can always point at the latest release.
# Run it from any folder: packaging/build-deb.sh   (needs bash, python3, gzip and dpkg-deb)
# The same source gives the same .deb byte for byte: file times come from the release date.
set -euo pipefail
umask 022
export LC_ALL=C.UTF-8 TZ=UTC

src="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
pkg=exora
# GitHub's numeric account ID: the part of the noreply address that stays the same on a rename.
github_id=232219473

die() { echo "build-deb: $*" >&2; exit 1; }

# The app ID comes from the name of the one desktop file template.
shopt -s nullglob
templates=("$src"/data/*.desktop.in)
shopt -u nullglob
[ ${#templates[@]} -eq 1 ] || die "expected one data/*.desktop.in, found ${#templates[@]}"
app_id="$(basename "${templates[0]}" .desktop.in)"

# Version and website come from exora/app.py, so there is one place to change each.
app_value() { sed -n "s/^$1 = \"\(.*\)\"\$/\1/p" "$src/exora/app.py"; }
version="$(app_value VERSION)"
website="$(app_value WEBSITE)"
[[ "$version" =~ ^[0-9]+(\.[0-9]+)*$ ]] || die "no usable VERSION in exora/app.py"
[[ "$website" =~ ^https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] \
    || die "no usable WEBSITE in exora/app.py"
owner="${website%/*}"
owner="${owner##*/}"
maintainer="$owner <$github_id+$owner@users.noreply.github.com>"

metainfo="$src/data/$app_id.metainfo.xml"
desktop_in="${templates[0]}"
for f in "$metainfo" "$src/data/icons/hicolor/scalable/apps/$app_id.svg" \
         "$src/data/icons/hicolor/symbolic/apps/$app_id-symbolic.svg"; do
    [ -f "$f" ] || die "missing $f"
done

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
root="$tmp/root"
doc="$root/usr/share/doc/$pkg"
mkdir -p "$root/DEBIAN" "$doc"

# The Debian changelog is made from the releases in the metainfo file. The release date of
# this version becomes the time stamp of every file, which keeps the build reproducible.
dates="$(python3 -I - "$metainfo" "$pkg" "$version" "$maintainer" "$tmp/changelog" <<'PY'
import sys, textwrap, datetime, email.utils
import xml.etree.ElementTree as ET

metainfo, pkg, version, maintainer, out = sys.argv[1:]
releases = ET.parse(metainfo).getroot().findall("./releases/release")
entries, dates = [], {}
for rel in releases:
    ver, date = rel.get("version"), rel.get("date")
    day = datetime.datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
    dates[ver] = day
    lines = []
    for p in rel.findall("./description/*"):
        text = " ".join("".join(p.itertext()).split())
        lines += textwrap.wrap(text, 76, initial_indent="  * ", subsequent_indent="    ")
    entries.append(f"{pkg} ({ver}) unstable; urgency=medium\n\n" + "\n".join(lines or ["  * Release."])
                   + f"\n\n -- {maintainer}  {email.utils.format_datetime(day)}\n")
if version not in dates:
    sys.exit(f"build-deb: the metainfo file has no <release> for version {version}")
with open(out, "w", encoding="utf-8") as f:
    f.write("\n".join(entries))
print(int(dates[version].timestamp()), min(d.year for d in dates.values()), dates[version].year)
PY
)" || exit 1
read -r epoch first_year last_year <<<"$dates"
export SOURCE_DATE_EPOCH="$epoch"
years="$first_year"
[ "$first_year" = "$last_year" ] || years="$first_year-$last_year"

# The Python package. In a git checkout only the files git tracks go in, so editor swap files,
# notes or .orig files lying in exora/ never end up in a release. Outside git, only the *.py
# files and the *.svg pictures.
if command -v git >/dev/null 2>&1 \
        && [ "$(git -C "$src" rev-parse --show-toplevel 2>/dev/null)" = "$src" ]; then
    git -C "$src" ls-files -o --exclude-standard -- exora \
        | sed 's/^/build-deb: not packaged (not in git): /' >&2
    list_package() { git -C "$src" ls-files -z -- exora; }
else
    list_package() {
        (cd "$src" && find exora -name __pycache__ -prune \
            -o -type f \( -name '*.py' -o -name '*.svg' \) -print0)
    }
fi
while IFS= read -r -d '' f; do
    install -D -m 0644 "$src/$f" "$root/usr/share/$pkg/$f"
done < <(list_package | sort -z)
[ -f "$root/usr/share/$pkg/exora/__main__.py" ] || die "exora/__main__.py was not packaged"

# The launcher. -P keeps the current folder out of the import path, so a stray exora/ or
# gi.py wherever the command is run cannot replace the installed code.
install -d "$root/usr/bin"
cat > "$root/usr/bin/$pkg" <<LAUNCHER
#!/bin/sh
PYTHONPATH=/usr/share/$pkg exec /usr/bin/python3 -P -m $pkg "\$@"
LAUNCHER
chmod 0755 "$root/usr/bin/$pkg"

template="$(<"$desktop_in")"
install -d "$root/usr/share/applications"
printf '%s\n' "${template//@LAUNCHER@/$pkg}" > "$root/usr/share/applications/$app_id.desktop"
install -D -m 0644 "$metainfo" "$root/usr/share/metainfo/$app_id.metainfo.xml"
for icon in scalable/apps/$app_id.svg symbolic/apps/$app_id-symbolic.svg; do
    install -D -m 0644 "$src/data/icons/hicolor/$icon" "$root/usr/share/icons/hicolor/$icon"
done

gzip -9n < "$tmp/changelog" > "$doc/changelog.gz"
cat > "$doc/copyright" <<COPYRIGHT
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: Exora
Upstream-Contact: $maintainer
Source: $website

Files: *
Copyright: $years $owner
License: GPL-3.0-or-later

Files: data/*.metainfo.xml
Copyright: $years $owner
License: CC0-1.0

License: GPL-3.0-or-later
 This program is free software: you can redistribute it and/or modify
 it under the terms of the GNU General Public License as published by
 the Free Software Foundation, either version 3 of the License, or
 (at your option) any later version.
 .
 This program is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 GNU General Public License for more details.
 .
 On Debian systems, the complete text of the GNU General Public License
 version 3 can be found in "/usr/share/common-licenses/GPL-3".

License: CC0-1.0
 To the extent possible under law, the author has waived all copyright
 and related or neighboring rights to this file.
 .
 On Debian systems, the complete text of the CC0 1.0 Universal license
 can be found in "/usr/share/common-licenses/CC0-1.0".
COPYRIGHT
chmod 0644 "$doc/copyright"

# Installed-Size in KiB, counted the way dpkg-gencontrol does: each file rounded up to a
# whole KiB, and 1 for each folder.
installed_size="$(cd "$root" && find . -path ./DEBIAN -prune -o \( -type f -printf '%s\n' \) \
    -o \( -type d -printf 'd\n' \) | awk '$1 == "d" { k += 1; next } { k += int(($1 + 1023) / 1024) }
    END { print k }')"

# No maintainer scripts: dpkg triggers from hicolor-icon-theme (/usr/share/icons/hicolor) and
# desktop-file-utils (/usr/share/applications) refresh the icon cache and the desktop database,
# and AppStream reads /usr/share/metainfo directly.
cat > "$root/DEBIAN/control" <<CONTROL
Package: $pkg
Version: $version
Architecture: all
Maintainer: $maintainer
Installed-Size: $installed_size
Depends: python3 (>= 3.11), python3-gi, gir1.2-glib-2.0, gir1.2-gtk-4.0, gir1.2-adw-1 (>= 1.8), systemd
Recommends: polkitd, libglib2.0-bin
Section: utils
Priority: optional
Homepage: $website
Description: see and manage what starts at login on GNOME
 Exora shows everything that starts on its own when you log in or turn on
 the computer, in one window: apps that open at login, systemd services,
 background user services, GNOME Shell extensions, timers and cron jobs.
 .
 Use it to see what starts at login on Ubuntu, disable startup apps and
 services, and manage autostart apps, systemd services and GNOME extensions
 in one place. Switch items on and off, add an app or a command to start at
 login, and search every tab at once. Exora asks before a change that could
 break sound, input or remote access, and warns when an app you turned off
 still starts through a service.
 .
 Needs libadwaita 1.8 or newer (Ubuntu 25.10 or later).
CONTROL
chmod 0644 "$root/DEBIAN/control"

find "$root" -exec touch -h -d "@$epoch" {} +

dist="$src/dist"
mkdir -p "$dist"
deb="$dist/${pkg}_${version}_all.deb"
dpkg-deb --root-owner-group -Zxz --build "$root" "$deb" >/dev/null
cp -f "$deb" "$dist/${pkg}_all.deb"
echo "Built $deb"
echo "Copied to $dist/${pkg}_all.deb"
