# Exora

*Take charge of what starts at login.*

Exora is a startup manager for GNOME. It lets you see what starts at login on Ubuntu, and
at boot, and choose what keeps starting.

![Exora: turning off an app at login, searching, and finding the service that still starts it](data/screenshots/demo.gif)

## But why build it?

I turned AnyDesk off at login, and it kept starting anyway. It also runs as a system
service, and the Startup Applications page in GNOME Tweaks only shows the apps in your own
autostart folder. Services, GNOME Shell extensions, timers and cron jobs never show up there.

So I built what I was missing: the Startup tab from Windows Task Manager, but for Ubuntu.
Exora lets you manage autostart apps, systemd services and GNOME extensions in one place,
and turn off whatever you don't want starting.

## Features

- Five tabs: Apps, Extensions, Services, Background and Scheduled.
- Switch items on or off, so you can disable startup apps and startup services in GNOME
  without editing files or typing `systemctl` commands.
- Add an installed app or your own command to start at login, and remove entries you added.
- Search all tabs at once. Each tab shows how many matches it has.
- Ubuntu's own items are marked and hidden by default. One menu item shows them.
- Shows whether each item is running now, and how long each service takes at boot.
- Warns about broken entries, such as an autostart file whose program was uninstalled.
- Warns when an app you turned off still starts through a service that runs the same
  program, and takes you to that service. For example, AnyDesk can keep starting from its
  system service after you turn off its tray app.
- Asks before a change that could break sound, input or remote access. Items
  Ubuntu needs to work can't be turned off.
- Undo right after most switches and additions.

| Services | Details |
|---|---|
| ![Services tab](data/screenshots/services.png) | ![Details of a service](data/screenshots/details.png) |
| **Scheduled** | **Search** |
| ![Scheduled tab](data/screenshots/scheduled.png) | ![Search across tabs](data/screenshots/search.png) |

## How changes are made

- **Apps:** Exora never edits files in `/etc/xdg/autostart`. To turn one of those off, it
  writes an override with the same name to `~/.config/autostart`. Turning it back on removes
  that override.
- **Services, background programs and timers:** changed through systemd's D-Bus API. System
  services and timers ask for your password with the normal GNOME prompt (polkit).
- **Extensions:** changed through GNOME Shell, the same way the Extensions app does it.
- **Cron jobs** are shown but can't be changed.
- **Nothing is deleted for good.** Entries you remove go to the Trash. Snap apps that you
  turn off have their autostart file moved to `~/.local/share/exora/disabled`, and it is
  moved back when you turn them on.

## Requirements

Ubuntu 25.10 or newer. Ubuntu 24.04 LTS is too old, because it ships libadwaita 1.5 and
Exora needs 1.8 or newer.

Tested on Ubuntu 26.04 with GNOME 50 on Wayland, Python 3.14, GTK 4.22 and libadwaita 1.9.
Other distributions with GTK 4 and libadwaita 1.8 or newer may work but are untested, and
Exora uses `dpkg` to tell Ubuntu's own items apart.

## Install

### From the .deb (recommended)

```sh
cd /tmp && wget -O exora_all.deb https://github.com/Kryx5/Exora/releases/latest/download/exora_all.deb && sudo apt install ./exora_all.deb
```

Keep the `./`, so apt installs the downloaded file. apt also pulls in the GTK and libadwaita
packages Exora needs. Then open Exora from the app grid, or run `exora`.

To uninstall:

```sh
sudo apt remove exora
```

### From source

This way Exora installs for your user only, under `~/.local`, and the install script needs no
root access. Only the packages it depends on need `sudo`:

```sh
sudo apt install git python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
```

Then:

```sh
git clone https://github.com/Kryx5/Exora.git
cd Exora
./install.sh
```

Open Exora from the app grid, or run `~/.local/bin/exora`. You can also run it from the source
folder without installing: `python3 -m exora`.

To uninstall, run this from the same folder:

```sh
./uninstall.sh
```

Use one install method at a time. If you switch from source to the .deb, run
`./uninstall.sh` first, because the copy under `~/.local` would otherwise be the one that opens.

Neither way of uninstalling touches your settings in `~/.config/exora` or the snap autostart
files you turned off, so you can still turn them back on later.

## Running the tests

```sh
python3 -m unittest discover -s tests -t .
```

Some tests write throwaway user units named `exora-test-*` into `~/.config/systemd/user`.
One is a service that is switched on and off. The other is a timer set for 2099, with its
service. It is switched on and off, and started and stopped. Its service never runs. The
tests reload the user systemd manager and delete the units again when they finish. Nothing
else on the computer is changed. These tests run only when a user session bus and that
folder exist.

To check the code against your own computer without changing anything:

```sh
EXORA_LIVE=1 python3 -m unittest tests.test_live
```

To click through every screen with sample data:

```sh
EXORA_FAKE=1 python3 -m exora --self-test
```

The screenshots are made from the same sample data. See `exora/ui/screenshots.py`.

## License

Exora is free software under the GNU General Public License, version 3 or later. See
[LICENSE](LICENSE). The AppStream metadata is under CC0-1.0.
