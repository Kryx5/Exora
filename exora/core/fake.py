# SPDX-License-Identifier: GPL-3.0-or-later
"""FakeBackend: in-memory sample data for UI work and the self-test. Writes nothing to disk."""
from __future__ import annotations

import os
import threading
import time

from gi.repository import GLib

from . import extensions, systemd, timers
from .autostart import FLATPAK_NOTE
from .links import link_items
from .model import (AppChoice, AuthCancelled, BackendError, Kind, Origin, PartlyChanged, Risk,
                    StartupItem, make_key)

# A made-up home folder, so sample paths never show the real user name.
_HOME = "/home/alex"

_REMOTE = "You may lose remote access to this computer after the next restart."
_INPUT = "Your custom keyboard or mouse mappings will stop working."
_AUDIO = "Sound may stop working after the next login."
_REQUIRED = "Ubuntu needs this to work. It can't be turned off here."


def _item(kind, id, name, description="", *, icon=None, command="", path="", package=None,
          origin=Origin.USER, enabled=True, running=None, broken_reason=None,
          risk=Risk.NORMAL, risk_reason=None, impact_ms=None, can_remove=False,
          not_for_this_desktop=False):
    return StartupItem(
        key=make_key(kind, id), kind=kind, id=id, name=name, description=description,
        icon=icon, command=command, source_path=path, package=package, origin=origin,
        enabled=enabled, running=running, broken=broken_reason is not None,
        broken_reason=broken_reason, risk=risk, risk_reason=risk_reason,
        impact_ms=impact_ms, can_toggle=risk is not Risk.CRITICAL, can_remove=can_remove,
        needs_admin=kind is Kind.SERVICE, not_for_this_desktop=not_for_this_desktop)


def _app(id, name, description="", *, user_dir=False, **kw):
    folder = f"{_HOME}/.config/autostart" if user_dir else "/etc/xdg/autostart"
    return _item(Kind.APP, id, name, description, path=f"{folder}/{id}",
                 can_remove=user_dir, **kw)


def _svc(id, name, description="", **kw):
    return _item(Kind.SERVICE, id, name, description, path=f"/usr/lib/systemd/system/{id}", **kw)


def _bg(id, name, description="", *, user_dir=False, **kw):
    folder = f"{_HOME}/.config/systemd/user" if user_dir else "/usr/lib/systemd/user"
    return _item(Kind.BACKGROUND, id, name, description, path=f"{folder}/{id}", **kw)


def _timer(id, name, schedule, *, next_in=None, last_ago=None, **kw):
    scope, _, unit = id.partition(":")
    folder = f"{_HOME}/.config/systemd/user" if kw.get("origin") is not Origin.SYSTEM \
        else f"/usr/lib/systemd/{scope}"
    now = time.time()
    return _item(Kind.SCHEDULED, id, name, f"{unit}, runs {unit.rsplit('.', 1)[0]}.service",
                 path=f"{folder}/{unit}", **kw).with_(
        needs_admin=scope == "system", applies_now=True, schedule=schedule,
        next_run_us=int((now + next_in) * 1e6) if next_in else None,
        last_run_us=int((now - last_ago) * 1e6) if last_ago else None)


def _cron(path, schedule, package, origin=Origin.SYSTEM):
    reason = (f"Set up by the {package} package and runs as administrator. It can’t be changed "
              f"here; removing {package} removes it.")
    return _item(Kind.SCHEDULED, f"cron:{path}", os.path.basename(path), path, command=path,
                 path=path, package=package, origin=origin, risk_reason=reason).with_(
        can_toggle=False, schedule=schedule)


def _scheduled_items() -> list[StartupItem]:
    S, C, X = Origin.SYSTEM, Risk.CAUTION, Risk.CRITICAL
    return [
        _timer("user:notes-autosave.timer", "Save a copy of your notes every 2 minutes",
               "Every 2 min, first run 1 min after login", next_in=90, last_ago=30,
               command=f"/usr/bin/python3 -I {_HOME}/.local/bin/notes-autosave.py --quiet",
               running=False),
        _timer("user:restic-backup.timer",
               "Back up the home folder once a day (catches up at the next login if the laptop "
               "was off)",
               "Daily",
               next_in=5 * 3600, last_ago=19 * 3600, running=True,
               command=f"{_HOME}/.local/bin/restic-backup.sh"),
        _timer("user:old-sync.timer", "Old sync job", "Hourly", enabled=False,
               last_ago=9 * 86400, running=False, command=f"{_HOME}/.local/bin/old-sync"),
        # On in its file, but stopped by hand: it won't fire until the next login.
        _timer("user:photo-sync.timer", "Photo sync", "Every 6 hours, first run 1 min after login",
               last_ago=2 * 86400, running=False, command=f"{_HOME}/.local/bin/photo-sync"
               ).with_(inactive=True),
        # Its .service file was deleted: systemd won't start the timer.
        _timer("user:old-report.timer", "Old report", "Daily", running=False,
               broken_reason="The task it runs (old-report.service) is missing"),
        _cron("/etc/cron.daily/google-chrome", "Daily, through anacron", "google-chrome-stable",
              Origin.USER),
        _timer("system:apt-daily.timer", "Daily apt download activities",
               "Daily at 06:00 and 18:00", next_in=4 * 3600, last_ago=8 * 3600, package="apt",
               origin=S, running=False, risk=C, risk_reason=timers.CAUTION["apt-daily.timer"]),
        _timer("system:man-db.timer", "Daily man-db regeneration", "Daily", next_in=7 * 3600,
               last_ago=17 * 3600, package="man-db", origin=S, running=False),
        _timer("system:logrotate.timer", "Daily rotation of log files", "Daily",
               next_in=10 * 3600, last_ago=14 * 3600, package="logrotate", origin=S,
               running=False, risk=X, risk_reason=timers.HOUSEKEEPING),
        _timer("system:apport-autoreport.path", "Process error reports (file watch)",
               "When /var/crash changes", package="apport", origin=S, running=False),
        _cron("/etc/cron.daily/apport", "Daily, through anacron", "apport"),
    ]


def _sample_items() -> list[StartupItem]:
    S, C, X = Origin.SYSTEM, Risk.CAUTION, Risk.CRITICAL
    return [
        # Apps (XDG autostart)
        _app("com.nextcloud.desktopclient.nextcloud.desktop", "Nextcloud",
             "Nextcloud desktop sync client", icon="network-server",
             command="nextcloud --background",
             user_dir=True, running=True),
        _app("org.flameshot.Flameshot.desktop", "Flameshot", "Screenshot tool",
             icon="flameshot-does-not-exist", command="flameshot", user_dir=True,
             running=True),
        _app("com.dropbox.Client.desktop", "Dropbox", "Sync your files with Dropbox",
             icon="folder-remote",
             command="flatpak run --command=dropbox com.dropbox.Client --background",
             package="com.dropbox.Client (Flatpak)", user_dir=True,
             running=False).with_(
            started_at_login=True, notes=(FLATPAK_NOTE,),
            settings_target="com.dropbox.Client"),
        _item(Kind.APP, "snap:slack/slack.desktop", "Slack", "Team chat and calls",
              icon="audio-headset", command="env BAMF_DESKTOP_FILE_HINT=x /snap/bin/slack -u",
              path=f"{_HOME}/snap/slack/current/.config/autostart/slack.desktop",
              package="slack (snap)", running=False),
        _app("snap-userd-autostart.desktop", "Snap user application autostart helper",
             "Helper program for launching snap applications that are configured to start "
             "automatically.", command="/usr/bin/snap userd --autostart", package="snapd",
             origin=S, risk=C, risk_reason="Starts snap apps that you set to open at login: "
                                           "Slack."),
        _app("notes-sync-login.desktop", "Notes sync", "Sync your notes at login",
             command=f"{_HOME}/.local/bin/notes-sync --once", user_dir=True,
             running=False),
        # Off here, but its service runs the same program and brings it back at every boot.
        _app("anydesk_global_tray.desktop", "AnyDesk Tray", icon="anydesk",
             command="/usr/bin/anydesk --tray", enabled=False, running=True),
        _app("remmina-applet.desktop", "Remmina applet", "Remote desktop connections in the top bar",
             icon="computer", command="/usr/bin/remmina -i", running=True,
             risk=C, risk_reason=_REMOTE),
        _app("solaar.desktop", "Solaar", "Logitech keyboard and mouse settings",
             icon="input-mouse", command="solaar --window=hide",
             broken_reason="Program not installed", risk=C, risk_reason=_INPUT, running=False),
        _app("at-spi-dbus-bus.desktop", "Assistive technologies", "Screen reader support bus",
             command="/usr/libexec/at-spi-bus-launcher --launch-immediately", package="at-spi2-core",
             origin=S, risk=X, risk_reason=_REQUIRED, running=True),
        _app("gnome-keyring-ssh.desktop", "SSH key agent", "GNOME Keyring: SSH agent",
             icon="gnome-keyring", command="/usr/bin/gnome-keyring-daemon --start --components=ssh",
             package="gnome-keyring", origin=S, risk=X, risk_reason=_REQUIRED, running=True),
        _app("update-notifier.desktop", "Update notifier", "Check for available updates automatically",
             icon="update-notifier", command="update-notifier", package="update-notifier",
             origin=S, running=True),
        _app("org.gnome.Evolution-alarm-notify.desktop", "Evolution alarm notify",
             "Calendar event notifications", icon="org.gnome.Evolution",
             command="/usr/libexec/evolution-data-server/evolution-alarm-notify",
             package="evolution-data-server", origin=S, running=True),
        _app("org.kde.discover.notifier.desktop", "Discover notifier", "KDE update notifications",
             icon="plasmadiscover", command="/usr/lib/x86_64-linux-gnu/libexec/DiscoverNotifier",
             package="plasma-discover-notifier", origin=S, running=False,
             not_for_this_desktop=True),
        # Skipped by GNOME, which runs a user unit instead; two of them share a name.
        *(_app(f"{stem}.desktop", name, command=command, package=package, origin=S,
               running=None, not_for_this_desktop=True).with_(
            can_toggle=False, risk_reason=f"GNOME runs this as {stem}.service instead.")
          for stem, name, command, package in (
              ("localsearch-3", "Search engine", "/usr/libexec/localsearch-3", "localsearch"),
              ("xdg-user-dirs", "User folders update", "xdg-user-dirs-update", "xdg-user-dirs"),
              ("user-dirs-update-gtk", "User folders update", "xdg-user-dirs-gtk-update",
               "xdg-user-dirs-gtk"))),

        # Services (systemd system)
        _svc("teamviewerd.service", "TeamViewer", "TeamViewer remote control daemon",
             icon="TeamViewer", command="/opt/teamviewer/tv_bin/teamviewerd -d", running=True,
             impact_ms=640, risk=C, risk_reason=_REMOTE),
        _svc("anydesk.service", "AnyDesk", "AnyDesk", icon="anydesk",
             command="/usr/bin/anydesk --service", running=True, impact_ms=150, risk=C,
             risk_reason=_REMOTE).with_(source_path="/etc/systemd/system/anydesk.service"),
        _svc("nxserver.service", "NoMachine", "NoMachine remote desktop server",
             icon="NoMachine-icon", command="/usr/NX/bin/nxserver --daemon", running=True,
             impact_ms=1240, risk=C, risk_reason=_REMOTE),
        _svc("zerotier-one.service", "ZeroTier", "ZeroTier One network agent", icon="zerotier",
             command="/usr/sbin/zerotier-one", package="zerotier-one", running=True,
             impact_ms=310, risk=C, risk_reason=_REMOTE),
        _svc("ratbagd.service", "ratbagd", "Gaming mouse configuration daemon",
             command="/usr/libexec/ratbagd", package="ratbagd", running=True, impact_ms=45,
             risk=C, risk_reason=_INPUT),
        _svc("docker.service", "Docker", "Docker application container engine",
             icon="docker-does-not-exist",
             command="/usr/bin/dockerd -H fd:// --containerd=/run/containerd/containerd.sock",
             package="docker-ce", running=True, impact_ms=2130).with_(
            drop_ins=("/etc/systemd/system/docker.service.d/override.conf",)),
        _svc("apache2.service", "Apache web server", "The Apache HTTP Server",
             command="/usr/sbin/apachectl start", package="apache2", enabled=False,
             running=False),
        _svc("NetworkManager.service", "Network Manager", "Network connections",
             command="/usr/sbin/NetworkManager --no-daemon", package="network-manager",
             origin=S, running=True, impact_ms=420, risk=X, risk_reason=_REQUIRED),
        _svc("systemd-resolved.service", "Network name resolution", "Resolves host names",
             command="/usr/lib/systemd/systemd-resolved", package="systemd", origin=S,
             running=True, impact_ms=180, risk=X, risk_reason=_REQUIRED),
        _svc("cups.service", "Printing", "CUPS scheduler", icon="printer",
             command="/usr/sbin/cupsd -l", package="cups-daemon", origin=S, running=True,
             impact_ms=95, risk=C, risk_reason="Printing may stop working.").with_(
            on_demand="cups.path, cups.socket"),
        _svc("upower.service", "Daemon for power management", "upower.service",
             command="/usr/libexec/upowerd", package="upower", origin=S, enabled=False,
             running=True).with_(on_demand=systemd.ON_DEMAND_DBUS),
        _svc("snapd.service", "Snap daemon", "Runs and updates snap packages",
             command="/usr/lib/snapd/snapd", package="snapd", origin=S, running=True,
             impact_ms=1830, risk=C, risk_reason="Snap apps such as Firefox may stop working."),
        _svc("bluetooth.service", "Bluetooth", "Bluetooth service", icon="bluetooth",
             command="/usr/libexec/bluetooth/bluetoothd", package="bluez", origin=S,
             running=True, impact_ms=60),
        _svc("apparmor.service", "Load AppArmor profiles", "apparmor.service",
             command="/lib/apparmor/apparmor.systemd reload", package="apparmor", origin=S,
             running=False, impact_ms=210, risk=X, risk_reason=_REQUIRED).with_(ran_once=True),
        _svc("ModemManager.service", "Modem Manager", "Mobile broadband modems",
             command="/usr/sbin/ModemManager", package="modemmanager", origin=S,
             enabled=False, running=False),

        # Background (systemd user)
        _bg("screenshot-uploader.service", "screenshot-uploader",
            "Upload new screenshots and copy the link to the clipboard",
            command=f"{_HOME}/.local/bin/screenshot-uploader", user_dir=True, running=True,
            impact_ms=30),
        _bg("syncthing.service", "Syncthing", "Sync files between your devices",
            icon="syncthing", command="/usr/bin/syncthing serve --no-browser", user_dir=True,
            running=True),
        _bg("clipboard-sync.service", "clipboard-sync", "Share the clipboard with your phone",
            command=f"{_HOME}/.local/bin/clipboard-sync", user_dir=True, running=True,
            impact_ms=1100).with_(linked_units=("clipboard-sync.path",)),
        _bg("backup-on-logout.service", "backup-on-logout",
            "Back up Documents when you log out", command=f"{_HOME}/.local/bin/backup-on-logout",
            user_dir=True, running=False).with_(ran_once=True),
        _bg("wallpaper-rotate.service", "Wallpaper rotate", "Change the wallpaper every hour",
            command=f"{_HOME}/.local/bin/wallpaper-rotate", user_dir=True,
            running=False).with_(failed=True),
        _bg("rclone-mount.service", "rclone-mount", "Mount cloud storage in your home folder",
            command=f"/usr/bin/rclone mount cloud: {_HOME}/Cloud", user_dir=True, enabled=False,
            running=False),
        _bg("pipewire.service", "PipeWire", "PipeWire multimedia service",
            command="/usr/bin/pipewire", package="pipewire-bin", origin=S, running=True,
            impact_ms=120, risk=C, risk_reason=_AUDIO),
        _bg("wireplumber.service", "WirePlumber", "Multimedia service session manager",
            command="/usr/bin/wireplumber", package="wireplumber", origin=S, running=True,
            impact_ms=340, risk=C, risk_reason=_AUDIO),
        _bg("gnome-keyring-daemon.service", "GNOME Keyring", "Stores your passwords and keys",
            icon="gnome-keyring", command="/usr/bin/gnome-keyring-daemon --foreground",
            package="gnome-keyring", origin=S, running=True, risk=X, risk_reason=_REQUIRED),
        _bg("localsearch-3.service", "File indexer", "Indexes files for search",
            command="/usr/libexec/localsearch-3", package="localsearch", origin=S,
            running=True, impact_ms=760),
    ]


# Extensions: uuid -> fields. "on" is what the user chose; while all of the user's
# extensions are turned off, theirs read off and locked, as in GNOME Shell.
_EXT_DIR = f"{_HOME}/.local/share/gnome-shell/extensions"
_SYS_EXT_DIR = "/usr/share/gnome-shell/extensions"


def _extension_specs() -> dict[str, dict]:
    S = Origin.SYSTEM
    return {
        "pano@elhan.io": dict(
            name="Pano", description="Next-gen clipboard manager", prefs=True),
        "caffeine@patapon.info": dict(
            name="Caffeine", description="Turn off the screen saver and automatic suspend"),
        "blur-my-shell@aunetx": dict(
            name="Blur my Shell", description="Adds a blur look to parts of GNOME Shell",
            prefs=True, notes=(extensions.UPDATE_NOTE,)),
        "old-weather@example.com": dict(
            name="Old Weather", description="Weather in the top bar", on=False,
            broken_reason="Not made for GNOME 50.1 (made for 44, 45)"),
        "ubuntu-dock@ubuntu.com": dict(
            name="Ubuntu Dock", description="A dock for the Gnome Shell", origin=S, prefs=True,
            risk_reason=extensions.CAUTION["ubuntu-dock@ubuntu.com"]),
        "ubuntu-appindicators@ubuntu.com": dict(
            name="Ubuntu AppIndicators", description="Adds AppIndicator support", origin=S,
            prefs=True, risk_reason=extensions.CAUTION["ubuntu-appindicators@ubuntu.com"]),
        "ding@rastersoft.com": dict(
            name="Desktop Icons NG (DING)", description="Adds icons to the desktop", origin=S,
            prefs=True),
        "web-search-provider@ubuntu.com": dict(
            name="Web Search Provider", description="Search the web from the Activities overview",
            origin=S),
    }


def _extension(uuid, spec, user_extensions_enabled: bool) -> StartupItem:
    origin = spec.get("origin", Origin.USER)
    all_off = origin is Origin.USER and not user_extensions_enabled
    on = spec.get("on", True) and not all_off
    broken = spec.get("broken_reason")
    folder = _EXT_DIR if origin is Origin.USER else _SYS_EXT_DIR
    return _item(Kind.EXTENSION, uuid, spec["name"], spec["description"],
                 icon=extensions.ICON, path=f"{folder}/{uuid}/metadata.json",
                 package="gnome-shell-ubuntu-extensions" if origin is Origin.SYSTEM else None,
                 origin=origin, enabled=on, running=on and not broken, broken_reason=broken,
                 risk=Risk.CAUTION if spec.get("risk_reason") else Risk.NORMAL,
                 risk_reason=extensions.ALL_OFF if all_off else spec.get("risk_reason")).with_(
        can_toggle=not all_off, applies_now=True, notes=spec.get("notes", ()),
        settings_target=uuid if spec.get("prefs") else None)


_INSTALLED = [
    AppChoice("firefox_firefox.desktop", "Firefox", "firefox",
              "/var/lib/snapd/desktop/applications/firefox_firefox.desktop"),
    AppChoice("org.gnome.Nautilus.desktop", "Files", "org.gnome.Nautilus",
              "/usr/share/applications/org.gnome.Nautilus.desktop"),
    AppChoice("org.gnome.TextEditor.desktop", "Text Editor", "org.gnome.TextEditor",
              "/usr/share/applications/org.gnome.TextEditor.desktop"),
    AppChoice("org.gnome.Ptyxis.desktop", "Terminal", "org.gnome.Ptyxis",
              "/usr/share/applications/org.gnome.Ptyxis.desktop"),
    AppChoice("thunderbird_thunderbird.desktop", "Thunderbird", "thunderbird",
              "/var/lib/snapd/desktop/applications/thunderbird_thunderbird.desktop"),
    AppChoice("google-chrome.desktop", "Google Chrome", "google-chrome",
              "/usr/share/applications/google-chrome.desktop"),
    AppChoice("org.gimp.GIMP.desktop", "GIMP", "org.gimp.GIMP",
              "/var/lib/flatpak/exports/share/applications/org.gimp.GIMP.desktop"),
    AppChoice("com.dropbox.Client.desktop", "Dropbox", "com.dropbox.Client",
              "/var/lib/flatpak/exports/share/applications/com.dropbox.Client.desktop"),
    AppChoice("com.nextcloud.desktopclient.nextcloud.desktop", "Nextcloud", "Nextcloud",
              "/usr/share/applications/com.nextcloud.desktopclient.nextcloud.desktop"),
    AppChoice("org.gnome.Calendar.desktop", "Calendar", "org.gnome.Calendar",
              "/usr/share/applications/org.gnome.Calendar.desktop"),
]


class FakeBackend:
    """Implements the Backend contract with sample data and small delays.

    Turning "Printing" (cups.service) on or off simulates a cancelled password
    prompt; turning "Bluetooth" on or off simulates a failure. All of the user's
    extensions start turned off, so the Extensions tab shows its banner. Turning
    man-db.timer on or off changes it only from the next boot (stopping or starting
    it now is "cancelled").
    """

    delay = 0.4

    def __init__(self):
        self._items = {i.key: i for i in _sample_items() + _scheduled_items()}
        self._lock = threading.Lock()
        self.warnings: list[str] = []
        self.user_extensions_enabled = False
        self._ext_specs = _extension_specs()
        self._watchers = None
        self._update_extensions()

    def _update_extensions(self):
        for uuid, spec in self._ext_specs.items():
            item = _extension(uuid, spec, self.user_extensions_enabled)
            self._items[item.key] = item

    def load(self) -> list[StartupItem]:
        time.sleep(self.delay * 2)
        with self._lock:
            return link_items(list(self._items.values()))

    def set_enabled(self, item: StartupItem, enabled: bool) -> StartupItem:
        time.sleep(self.delay)
        if item.id == "cups.service":
            raise AuthCancelled()
        if item.id == "bluetooth.service":
            raise BackendError("Could not change Bluetooth: the service manager did not respond.")
        if not item.can_toggle:
            raise BackendError(f"{item.name} can't be changed.")
        with self._lock:
            if item.kind is Kind.EXTENSION:
                self._ext_specs[item.id]["on"] = enabled
                self._update_extensions()
                return self._items[item.key]
            new = self._items[item.key].with_(enabled=enabled)
            # man-db.timer: the file changes but the timer isn't stopped or started (see below).
            if item.kind is Kind.SCHEDULED and item.id != "system:man-db.timer":
                new = new.with_(next_run_us=int((time.time() + 3600) * 1e6) if enabled else None,
                                inactive=False)
            self._items[item.key] = new
        if item.id == "system:man-db.timer":
            raise PartlyChanged(new, f"{new.name} {'will' if enabled else 'won’t'} run from next "
                                     f"boot, but it wasn’t {'started' if enabled else 'stopped'} now")
        return new

    def add_app(self, choice: AppChoice) -> StartupItem:
        time.sleep(self.delay)
        new = _app(choice.id, choice.name, icon=choice.icon, command=choice.id.removesuffix(".desktop"),
                   user_dir=True, running=False)
        with self._lock:
            if old := self._items.get(new.key):  # like the real backend: turn it on again
                if old.enabled:
                    raise BackendError(f"{choice.name} already starts at login.")
                new = old.with_(enabled=True)
            self._items[new.key] = new
        return new

    def add_command(self, name: str, command: str, comment: str = "") -> StartupItem:
        time.sleep(self.delay)
        if not command.strip():
            raise BackendError("Enter a command.")
        file_id = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-") or "custom"
        new = _app(f"{file_id}.desktop", name, comment, command=command, user_dir=True,
                   running=False)
        with self._lock:
            self._items[new.key] = new
        return new

    def remove(self, item: StartupItem) -> None:
        time.sleep(self.delay)
        if not item.can_remove:
            raise BackendError(f"{item.name} can't be removed.")
        with self._lock:
            self._items.pop(item.key, None)

    def list_installed_apps(self) -> list[AppChoice]:
        time.sleep(self.delay)
        return list(_INSTALLED)

    # Extensions

    def load_extensions(self) -> list[StartupItem]:
        with self._lock:  # read first, like a D-Bus reply already on its way
            items = [i for i in self._items.values() if i.kind is Kind.EXTENSION]
        time.sleep(self.delay)
        return items

    def set_user_extensions_enabled(self, enabled: bool) -> None:
        time.sleep(self.delay)
        with self._lock:
            self.user_extensions_enabled = enabled
            self._update_extensions()

    def open_extension_prefs(self, uuid: str) -> None:
        time.sleep(self.delay)

    def open_app_settings(self, app_id: str) -> None:
        time.sleep(self.delay)

    def watch_extensions(self, on_item, on_reset):
        self._watchers = (on_item, on_reset)
        return lambda: setattr(self, "_watchers", None)

    def simulate_extension_change(self, uuid: str, running: bool) -> None:
        """What GNOME Shell's ExtensionStateChanged does, e.g. after a change in Extension
        Manager: the item changes and the window is told on the main loop."""
        with self._lock:
            key = make_key(Kind.EXTENSION, uuid)
            item = self._items[key] = self._items[key].with_(running=running)
        if self._watchers:
            GLib.idle_add(lambda: self._watchers[0](key, item) and False)
