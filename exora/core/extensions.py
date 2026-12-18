# SPDX-License-Identifier: GPL-3.0-or-later
"""GNOME Shell extensions: listing and on/off through the Shell's own D-Bus API.

The Shell answers on the session bus as ``org.gnome.Shell`` at ``/org/gnome/Shell``,
interface ``org.gnome.Shell.Extensions``. (The name ``org.gnome.Shell.Extensions`` belongs to
a D-Bus activated helper process; calling it would start that process.) When the Shell does
not answer, extensions are read from disk and gsettings instead, read-only.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .model import BackendError  # noqa: E402

log = logging.getLogger(__name__)

BUS_NAME = "org.gnome.Shell"
OBJECT_PATH = "/org/gnome/Shell"
IFACE = "org.gnome.Shell.Extensions"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
TIMEOUT_MS = 5000

# ExtensionType and ExtensionState from the Shell's misc/extensionUtils.js.
SYSTEM, PER_USER = 1, 2
ACTIVE, ERROR, OUT_OF_DATE, UNINSTALLED = 1, 3, 4, 99

ICON = "application-x-addon-symbolic"
ALL_OFF = "Off: all your extensions are turned off"
LOCKED = "Locked by an administrator setting."
NO_SHELL = "GNOME Shell isn’t answering, so extensions can’t be changed right now."
UPDATE_NOTE = "An update is downloaded and applies at next login."
NO_START_TIME = "Runs inside GNOME Shell, so it has no separate start time"

# Exact uuids only: the prefix tables in classify are made for unit and desktop file names.
CAUTION = {
    "ubuntu-appindicators@ubuntu.com":
        "Tray icons disappear, including Tailscale, RustDesk and AnyDesk.",
    "ubuntu-dock@ubuntu.com": "The dock disappears. You can still open apps with the Super key.",
    "snapd-prompting@canonical.com": "Snap apps can’t ask you for permissions.",
}


@dataclass(frozen=True)
class Extension:
    uuid: str
    name: str
    description: str
    path: str                      # the extension's folder
    type: int                      # SYSTEM or PER_USER
    state: int | None              # None when read from disk (Shell not answering)
    enabled: bool
    error: str = ""
    has_prefs: bool = False
    has_update: bool = False
    can_change: bool = True
    shell_versions: tuple[str, ...] = ()

    @property
    def metadata_path(self) -> str:
        return os.path.join(self.path, "metadata.json")


def from_info(uuid: str, info: dict) -> Extension:
    """One entry of ListExtensions / GetExtensionInfo (unpacked a{sv}). Numbers come as doubles."""
    return Extension(
        uuid=uuid, name=str(info.get("name") or uuid),
        description=str(info.get("description") or "").strip().split("\n")[0],
        path=str(info.get("path") or ""), type=int(info.get("type") or 0),
        state=int(info.get("state") or 0), enabled=bool(info.get("enabled")),
        error=str(info.get("error") or ""), has_prefs=bool(info.get("hasPrefs")),
        has_update=bool(info.get("hasUpdate")), can_change=bool(info.get("canChange", True)),
        shell_versions=tuple(str(v) for v in info.get("shell-version") or ()))


def broken_reason(ext: Extension, shell_version: str, errors=None) -> str | None:
    """errors() -> list of the Shell's error lines, asked only when the state has no text."""
    if ext.state == ERROR:
        lines = [ext.error] if ext.error else (errors() if errors else [])
        return (lines[0] if lines and lines[0] else "GNOME Shell could not start it").strip()
    if ext.state == OUT_OF_DATE:
        made_for = ", ".join(ext.shell_versions) or "an unknown version"
        return f"Not made for GNOME {shell_version or 'this version'} (made for {made_for})"
    return None


# ---------------------------------------------------------------- D-Bus

def dbus_call(method: str, params: GLib.Variant | None = None, reply_type: str | None = None,
              interface: str = IFACE):
    """Call <interface>.<method> on the Shell. Raises BackendError when it does not answer."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return bus.call_sync(BUS_NAME, OBJECT_PATH, interface, method, params,
                             GLib.VariantType.new(reply_type) if reply_type else None,
                             Gio.DBusCallFlags.NO_AUTO_START, TIMEOUT_MS, None)
    except GLib.Error as e:
        if Gio.DBusError.is_remote_error(e):
            Gio.DBusError.strip_remote_error(e)
        raise BackendError(f"GNOME Shell did not answer: {e.message}") from e


def list_extensions(ext_call) -> list[Extension]:
    (exts,) = ext_call("ListExtensions", None, "(a{sa{sv}})").unpack()
    return [from_info(uuid, info) for uuid, info in sorted(exts.items())]


def shell_properties(ext_call) -> tuple[str, bool]:
    """(ShellVersion, UserExtensionsEnabled)."""
    (props,) = ext_call("GetAll", GLib.Variant("(s)", (IFACE,)), "(a{sv})",
                        interface=PROPS_IFACE).unpack()
    return str(props.get("ShellVersion", "")), bool(props.get("UserExtensionsEnabled", True))


def get_info(ext_call, uuid: str) -> Extension | None:
    (info,) = ext_call("GetExtensionInfo", GLib.Variant("(s)", (uuid,)), "(a{sv})").unpack()
    ext = from_info(uuid, info)
    return ext if info.get("uuid") and ext.state != UNINSTALLED else None


def get_errors(ext_call, uuid: str) -> list[str]:
    try:
        (errors,) = ext_call("GetExtensionErrors", GLib.Variant("(s)", (uuid,)), "(as)").unpack()
    except BackendError:
        return []
    return list(errors)


def set_extension_enabled(ext_call, uuid: str, enabled: bool) -> bool:
    """The Shell's own EnableExtension/DisableExtension: they edit enabled-extensions and
    disabled-extensions in dconf, which is per user and can be undone. Applies right away."""
    (ok,) = ext_call("EnableExtension" if enabled else "DisableExtension",
                     GLib.Variant("(s)", (uuid,)), "(b)").unpack()
    return bool(ok)


def set_user_extensions_enabled(ext_call, enabled: bool) -> None:
    ext_call("Set", GLib.Variant("(ssv)", (IFACE, "UserExtensionsEnabled",
                                           GLib.Variant("b", enabled))), None,
             interface=PROPS_IFACE)


def open_prefs(ext_call, uuid: str) -> None:
    ext_call("OpenExtensionPrefs", GLib.Variant("(ssa{sv})", (uuid, "", {})), None)


def subscribe(on_state, on_user_enabled):
    """Watch the Shell from the calling thread's main context: on_state(uuid, info dict) for
    ExtensionStateChanged, on_user_enabled(bool) when UserExtensionsEnabled changes.
    Returns a function that stops watching."""
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def state_changed(_conn, _sender, _path, _iface, _signal, params):
        uuid, info = params.unpack()
        on_state(uuid, info)

    def props_changed(_conn, _sender, _path, _iface, _signal, params):
        _name, changed, _invalidated = params.unpack()
        if "UserExtensionsEnabled" in changed:
            on_user_enabled(bool(changed["UserExtensionsEnabled"]))

    ids = [bus.signal_subscribe(BUS_NAME, IFACE, "ExtensionStateChanged", OBJECT_PATH, None,
                                Gio.DBusSignalFlags.NONE, state_changed),
           bus.signal_subscribe(BUS_NAME, PROPS_IFACE, "PropertiesChanged", OBJECT_PATH, IFACE,
                                Gio.DBusSignalFlags.NONE, props_changed)]
    return lambda: [bus.signal_unsubscribe(i) for i in ids]


# ---------------------------------------------------------------- fallback: read from disk

def read_shell_settings(runner) -> tuple[list[str], list[str], bool]:
    """(enabled-extensions, disabled-extensions, disable-user-extensions) through gsettings."""
    def get(key, vtype):
        out = runner(["gsettings", "get", "org.gnome.shell", key])
        try:
            return GLib.Variant.parse(GLib.VariantType.new(vtype), out.strip(), None, None).unpack()
        except (AttributeError, GLib.Error):
            raise BackendError(f"Could not read the GNOME Shell setting {key}") from None
    return (get("enabled-extensions", "as"), get("disabled-extensions", "as"),
            get("disable-user-extensions", "b"))


def _mode_file(data_dirs, mode: str) -> dict | None:
    for d in data_dirs:
        try:
            with open(os.path.join(d, "gnome-shell", "modes", f"{mode}.json"), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        return data if isinstance(data, dict) else None
    return None


def session_mode(data_dirs, env=os.environ) -> str:
    """The Shell's session mode. GNOME_SHELL_SESSION_MODE is often unset in the session (the
    Shell gets --mode=ubuntu instead), so fall back to the session name when such a mode exists."""
    for mode in (env.get("GNOME_SHELL_SESSION_MODE"), env.get("XDG_SESSION_DESKTOP"),
                 env.get("DESKTOP_SESSION")):
        if mode and "/" not in mode and _mode_file(data_dirs, mode) is not None:
            return mode
    return "user"


def mode_extensions(data_dirs, mode: str) -> list[str]:
    """enabledExtensions of the mode, or of the nearest parent that sets it ("user" sets none)."""
    seen = set()
    while mode and mode not in seen:
        seen.add(mode)
        data = _mode_file(data_dirs, mode)
        if data is None:
            return []
        if isinstance(data.get("enabledExtensions"), list):
            return [str(u) for u in data["enabledExtensions"]]
        mode = data.get("parentMode")
    return []


def scan_installed(data_home: str, data_dirs, settings, mode_exts) -> list[Extension]:
    """Extensions on disk; a user's copy wins over a system one with the same uuid.
    enabled follows the Shell's rule: mode extensions + enabled-extensions (unless user
    extensions are turned off), minus disabled-extensions, which always wins."""
    enabled_list, disabled_list, user_off = settings
    enabled = set(mode_exts) | (set() if user_off else set(enabled_list))
    found: dict[str, Extension] = {}
    for kind, base in ((PER_USER, data_home), *((SYSTEM, d) for d in data_dirs)):
        root = os.path.join(base, "gnome-shell", "extensions")
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for uuid in names:
            if uuid in found:
                continue
            path = os.path.join(root, uuid)
            try:
                with open(os.path.join(path, "metadata.json"), encoding="utf-8") as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            found[uuid] = Extension(
                uuid=uuid, name=str(meta.get("name") or uuid),
                description=str(meta.get("description") or "").strip().split("\n")[0],
                path=path, type=kind, state=None,
                enabled=uuid in enabled and uuid not in disabled_list,
                shell_versions=tuple(str(v) for v in meta.get("shell-version") or ()))
    return list(found.values())
