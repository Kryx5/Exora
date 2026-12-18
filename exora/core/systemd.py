# SPDX-License-Identifier: GPL-3.0-or-later
"""systemd services: listing through systemctl, enable/disable through D-Bus."""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import threading
from dataclasses import dataclass

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .model import AuthCancelled, BackendError  # noqa: E402

log = logging.getLogger(__name__)

# "bad": the unit file is missing or invalid, e.g. links left behind by a removed package.
SHOWN_STATES = {"enabled", "disabled", "masked", "bad"}
# Templates (foo@.service) whose enabled or running instances (foo@bar.service) we list.
TEMPLATE_STATES = {"enabled", "indirect", "disabled"}
SHOW_PROPS = ("Id,Names,Description,FragmentPath,UnitFileState,ActiveState,SubState,ExecStart,"
              "TriggeredBy,Type,DropInPaths")
TRIGGER_PROPS = "Id,UnitFileState,FragmentPath,Triggers"
TRIGGER_SUFFIXES = (".path", ".timer", ".socket")
# Shown instead of unit names when a service can still be started over D-Bus while off.
ON_DEMAND_DBUS = "when a program asks for it"
SYSTEM_LINK_DIR = "/etc/systemd/system"
# Where links turn a user unit on for every user (only root can change these).
GLOBAL_USER_DIRS = ("/etc/systemd/user", "/usr/lib/systemd/user", "/lib/systemd/user")
DBUS_TIMEOUT_MS = 300_000  # the password dialog may stay open a while


@dataclass(frozen=True)
class Trigger:
    name: str             # extension-patch.path, cups.socket
    state: str            # UnitFileState: enabled / disabled / static / masked ...
    fragment: str


@dataclass
class Unit:
    name: str
    user: bool
    state: str            # enabled / disabled / masked / bad
    description: str
    fragment: str
    active: str
    sub: str
    command: str          # ExecStart argv as text, "" if unknown
    program: str          # ExecStart path, "" if unknown
    names: tuple[str, ...] = ()   # all names, aliases included (display-manager.service ...)
    triggers: tuple[Trigger, ...] = ()   # .path/.timer/.socket units that can start it
    type: str = ""        # Type=: simple / oneshot / dbus ...
    drop_ins: tuple[str, ...] = ()       # DropInPaths: files that change the unit

    @property
    def vendor_paths(self) -> list[str]:
        """Files that may tell us the owning package, most specific first."""
        if self.user:
            return [self.fragment, f"/usr/lib/systemd/user/{self.name}"]
        # Units generated from SysV scripts (or masked by a postinst) are owned via the script.
        return [self.fragment, f"/usr/lib/systemd/system/{self.name}",
                f"/etc/init.d/{self.name.removesuffix('.service')}"]


def _systemctl(user: bool) -> list[str]:
    return ["systemctl", "--user"] if user else ["systemctl"]


def _json_rows(text: str | None) -> list | None:
    try:
        rows = json.loads(text) if text else None
    except json.JSONDecodeError:
        return None
    return rows if isinstance(rows, list) else None


def parse_unit_files(text: str) -> dict[str, str]:
    """``systemctl -o json list-unit-files`` -> {name: state} for the units we show.
    Raises BackendError when the listing could not be read at all."""
    rows = _json_rows(text)
    if rows is None:
        raise BackendError("systemctl list-unit-files gave no usable output")
    return {r["unit_file"]: r["state"] for r in rows
            if r.get("state") in SHOWN_STATES and "@" not in r.get("unit_file", "@")}


def parse_templates(text: str, suffixes=(".service",)) -> list[str]:
    """Templates in a ``list-unit-files`` listing that may have instances worth listing."""
    ends = tuple(f"@{s}" for s in suffixes)
    return sorted(r["unit_file"] for r in _json_rows(text) or []
                  if r.get("unit_file", "").endswith(ends) and r.get("state") in TEMPLATE_STATES)


def list_instances(runner, user: bool, templates, types: str) -> list[str]:
    """Loaded instances (foo@bar.service) of these templates, from ``list-units``."""
    if not templates:
        return []
    return parse_instances(runner(
        [*_systemctl(user), "-o", "json", "list-units", "--all", f"--type={types}",
         "--no-pager", "--", *(t.replace("@.", "@*.") for t in templates)]), templates)


class UnitFiles:
    """``systemctl [--user] list-unit-files`` read once and shared by every listing of one load
    (services, their triggers, timers). Untyped on purpose: a listing costs about 0.4 s inside
    systemd whatever --type says."""

    def __init__(self, runner, user: bool):
        self._runner, self._user = runner, user
        self._lock = threading.Lock()
        self._done = False
        self._text: str | None = None

    def text(self, suffixes) -> str | None:
        """The listing as JSON text, cut down to these unit types. Output that is no JSON list
        is passed on as it is, so the parser reports it."""
        with self._lock:  # a second caller waits for the first one's listing
            if not self._done:
                self._text = self._runner([*_systemctl(self._user), "-o", "json",
                                           "list-unit-files", "--no-pager"])
                self._done = True
        rows = _json_rows(self._text)
        if rows is None:
            return self._text
        return json.dumps([r for r in rows if r.get("unit_file", "").endswith(tuple(suffixes))])


def parse_instances(text: str | None, templates) -> list[str]:
    """``list-units -o json`` -> loaded instances (foo@bar.service) of these templates.
    list-unit-files shows only the template, so this is how wg-quick@wg0 gets listed."""
    out = []
    for r in _json_rows(text) or []:
        prefix, at, rest = r.get("unit", "").partition("@")
        instance, _, suffix = rest.rpartition(".")
        if at and instance and f"{prefix}@.{suffix}" in templates:
            out.append(r["unit"])
    return sorted(out)


def parse_show(text: str) -> dict[str, dict[str, str]]:
    """Blank-line separated ``Key=Value`` blocks -> {Id: props}. First ExecStart wins."""
    units = {}
    for block in re.split(r"\n\s*\n", text or ""):
        props: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep and key not in props:
                props[key] = value
        if props.get("Id"):
            units[props["Id"]] = props
    return units


def parse_exec(value: str) -> tuple[str, str]:
    """'{ path=/usr/bin/x ; argv[]=/usr/bin/x --y ; ... }' -> ('/usr/bin/x', '/usr/bin/x --y')."""
    path = re.search(r"path=(.*?) ;", value or "")
    argv = re.search(r"argv\[\]=(.*?) ; ignore_errors", value or "")
    return (path.group(1) if path else "", argv.group(1) if argv else "")


def list_units(runner, user: bool, link_dir: str = SYSTEM_LINK_DIR,
               files: UnitFiles | None = None) -> list[Unit]:
    files = files or UnitFiles(runner, user)
    listing = files.text((".service",))
    states = parse_unit_files(listing)
    instances = list_instances(runner, user, parse_templates(listing), "service")
    if not states and not instances:
        return []
    shown = parse_show(runner([*_systemctl(user), "show", "-p", SHOW_PROPS, "--",
                               *sorted(states), *instances]))
    for name in instances:  # an instance has no row of its own in list-unit-files
        if (state := shown.get(name, {}).get("UnitFileState")) in SHOWN_STATES - {"bad"}:
            states[name] = state
    # TriggeredBy= lists a trigger only while it is loaded, and a disabled, inactive one is not
    # after a new login. So the trigger files on disk are asked too, through their Triggers=.
    trigger_names = sorted({t for p in shown.values() for t in p.get("TriggeredBy", "").split()
                            if t.endswith(TRIGGER_SUFFIXES)} | set(_trigger_files(files)))
    triggers = parse_show(runner([*_systemctl(user), "show", "-p", TRIGGER_PROPS, "--",
                                  *trigger_names])) if trigger_names else {}
    triggered_by: dict[str, list[str]] = {}
    for t, props in sorted(triggers.items()):
        for target in props.get("Triggers", "").split():
            triggered_by.setdefault(target, []).append(t)
    units = []
    for name, state in sorted(states.items()):
        p = shown.get(name, {})
        program, command = parse_exec(p.get("ExecStart", ""))
        # gdm.service says "disabled" but starts every boot through its display-manager.service
        # alias link. A unit enabled only through an alias link counts as enabled.
        if not user and state == "disabled" and any(
                os.path.islink(os.path.join(link_dir, n)) for n in p.get("Names", "").split()
                if n != name):
            state = "enabled"
        units.append(Unit(name=name, user=user, state=state,
                          description=p.get("Description", "") if p.get("Description") != name else "",
                          fragment=p.get("FragmentPath", ""), active=p.get("ActiveState", ""),
                          sub=p.get("SubState", ""), command=command, program=program,
                          names=tuple(p.get("Names", "").split()) or (name,),
                          triggers=tuple(
                              Trigger(t, triggers[t].get("UnitFileState", ""),
                                      triggers[t].get("FragmentPath", ""))
                              for t in dict.fromkeys([*p.get("TriggeredBy", "").split(),
                                                      *triggered_by.get(name, ())])
                              if t in triggers),
                          type=p.get("Type", ""),
                          drop_ins=tuple(p.get("DropInPaths", "").split())))
    return units


def _trigger_files(files: UnitFiles) -> list[str]:
    """Enabled or disabled .path/.timer/.socket unit files (templates skipped)."""
    rows = _json_rows(files.text(TRIGGER_SUFFIXES)) or []
    return [r["unit_file"] for r in rows if r.get("state") in ("enabled", "disabled")
            and r.get("unit_file", "").endswith(TRIGGER_SUFFIXES) and "@" not in r["unit_file"]]


def dbus_activated(service_dirs) -> set[str]:
    """Units that D-Bus starts when a program asks for their bus name: the SystemdService=
    of every *.service file in these D-Bus service dirs."""
    units = set()
    for d in service_dirs:
        for path in glob.glob(os.path.join(glob.escape(d), "*.service")):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    units.update(m.group(1) for m in re.finditer(r"(?m)^SystemdService=(\S+)",
                                                                 f.read()))
            except OSError:
                continue
    return units


def has_wants_link(dirs, name: str) -> bool:
    """Is there a *.wants/ or *.requires/ link to this unit in any of these unit dirs?"""
    return any(glob.glob(os.path.join(glob.escape(d), f"*.{kind}", glob.escape(name)))
               for d in dirs for kind in ("wants", "requires"))


def has_any_link(dirs, name: str) -> bool:
    """has_wants_link, or an alias link (dbus-org.bluez.obex.service -> obex.service)."""
    if has_wants_link(dirs, name):
        return True
    for d in dirs:
        try:
            with os.scandir(d) as it:
                links = [e.path for e in it if e.is_symlink()]
        except OSError:
            continue
        for path in links:
            target = os.readlink(path)
            if target != "/dev/null" and os.path.basename(target) == name:
                return True
    return False


def linked_by_hand(config_dir: str, name: str) -> bool:
    """The unit file itself is a link from outside the unit dirs ('systemctl link /path/x').
    DisableUnitFiles deletes that link and EnableUnitFiles cannot bring it back."""
    path = os.path.join(config_dir, name)
    if not os.path.islink(path):
        return False
    target = os.path.realpath(path)
    vendor = ("/usr/lib/systemd/", "/lib/systemd/", "/usr/local/lib/systemd/", "/etc/systemd/")
    return target != "/dev/null" and not target.startswith(vendor)


def _install_lines(fragment: str) -> list[tuple[str, str]] | None:
    """(key, value) lines of the unit file's [Install] section; None when it cannot be read."""
    try:
        with open(fragment, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    section, out = "", []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[Install]" and (m := re.match(r"(\w+)\s*=\s*(.*)", line)):
            out.append((m.group(1), m.group(2).strip()))
    return out


def has_install_section(fragment: str) -> bool | None:
    """Does the unit file say how to enable it? None when it cannot be read.
    A unit without one is turned on only by links made by hand, which disabling deletes."""
    lines = _install_lines(fragment)
    if lines is None:
        return None
    return any(key in ("WantedBy", "RequiredBy", "UpheldBy", "Alias", "Also") and value
               for key, value in lines)


def install_also(fragment: str) -> tuple[str, ...]:
    """The units named in [Install] Also=: systemd enables and disables them together with
    this one (cups.service: cups.socket, cups.path)."""
    return tuple(name for key, value in _install_lines(fragment) or [] if key == "Also"
                 for name in value.split())


def unit_file_state(runner, name: str, user: bool) -> str:
    """The state on disk now. 'systemctl show -p UnitFileState' can lag until a daemon reload,
    which matters when that reload was cancelled at its own password prompt."""
    out = runner([*_systemctl(user), "is-enabled", "--", name])
    return (out or "").strip()


# ---------------------------------------------------------------- D-Bus

def map_dbus_error(name: str | None, message: str) -> BackendError:
    if name == "org.freedesktop.DBus.Error.AccessDenied":
        return AuthCancelled()
    if name == "org.freedesktop.DBus.Error.InteractiveAuthorizationRequired":
        return BackendError("Not changed: no password prompt could be shown.")
    if name == "org.freedesktop.systemd1.NoSuchUnit":
        return BackendError("Not changed: this service no longer exists.")
    return BackendError(f"Not changed: {message}")


def dbus_call(user: bool, method: str, params: GLib.Variant | None, reply_type: str | None):
    """Call org.freedesktop.systemd1.Manager.<method> on the session (user) or system bus."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION if user else Gio.BusType.SYSTEM, None)
        return bus.call_sync(
            "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", method, params,
            GLib.VariantType.new(reply_type) if reply_type else None,
            Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION, DBUS_TIMEOUT_MS, None)
    except GLib.Error as e:
        name = Gio.DBusError.get_remote_error(e)
        if name:
            Gio.DBusError.strip_remote_error(e)
        raise map_dbus_error(name, e.message) from e


def _switch_files(bus_call, user: bool, names, enabled: bool) -> tuple[bool, list]:
    """EnableUnitFiles/DisableUnitFiles -> (carries install info, [(type, file, dest)])."""
    if enabled:
        return bus_call(user, "EnableUnitFiles", GLib.Variant("(asbb)", (names, False, False)),
                        "(ba(sss))").unpack()
    return True, bus_call(user, "DisableUnitFiles", GLib.Variant("(asb)", (names, False)),
                          "(a(sss))").unpack()[0]


def set_unit_enabled(bus_call, name: str, user: bool, enabled: bool, also=(),
                     keep=()) -> tuple[str, ...]:
    """Enable/disable the unit file (from next boot/login), together with the units in also
    (its own triggers) in the same call. Never starts or stops anything.
    systemd also switches the units named in the unit's [Install] Also=. Those in keep (the
    Ubuntu triggers of cups.service: cups.socket, cups.path) are put back as they were right
    away; returns the ones that could not be."""
    names = [name, *also]
    carries_install_info, changes = _switch_files(bus_call, user, names, enabled)
    if not carries_install_info and not changes:
        raise BackendError("Not changed: this service has no install section, so it cannot "
                           "be set to start automatically.")
    touched = sorted({os.path.basename(path) for _type, path, _dest in changes}
                     & (set(keep) - set(names)))
    not_back: tuple[str, ...] = ()
    if touched:
        try:
            _switch_files(bus_call, user, touched, not enabled)
        except BackendError as e:
            log.warning("could not put back %s: %s", ", ".join(touched), e.user_message)
            not_back = tuple(touched)
    # The unit file change is already on disk; a failed or cancelled reload (it is a separate
    # polkit action on the system bus) must not report the change as "Not changed".
    try:
        bus_call(user, "Reload", None, None)
    except BackendError as e:
        log.warning("daemon reload after changing %s failed: %s", name, e.user_message)
    return not_back
