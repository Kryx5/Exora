# SPDX-License-Identifier: GPL-3.0-or-later
"""Linked starts: an app at login and a service that run the same program.

Turning off "AnyDesk Tray" in Apps does not stop AnyDesk when anydesk.service (same
/usr/bin/anydesk) is still on and brings it into the session. Each item gets linked_starts:
the items it is linked to that are on now. Pure functions of the items, so the window can
run them again after every change.
"""
from __future__ import annotations

import fnmatch
import os
import re

from . import autostart
from .model import Kind, Link, Origin, StartupItem

UNITS = (Kind.SERVICE, Kind.BACKGROUND)
# Generic launchers and interpreters: two items that run one of these run different programs.
LAUNCHERS = {"sh", "bash", "dash", "zsh", "env", "perl", "node", "java", "flatpak", "snap",
             "gjs", "dbus-launch", "gio", "nohup", "setsid", "sudo", "pkexec", "busybox",
             "true", "false",
             # Wrappers that run another program given after their own options.
             "nice", "ionice", "chrt", "taskset", "timeout", "stdbuf", "runuser", "su",
             "dbus-run-session", "gtk-launch", "gapplication", "gdbus", "xargs", "sleep"
             } | autostart._GENERIC_PROGRAMS
LAUNCHER_PATTERNS = ("python*", "systemd-*", "xdg-*")
SYSTEMD_PREFIXES = "-@:+!"
_SUBCOMMAND = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
# Package names that tell nothing about what runs: added by Exora for snaps and Flatpaks.
_NOT_A_PACKAGE = " (Flatpak)"


def is_launcher(program: str) -> bool:
    base = os.path.basename(program)
    return base in LAUNCHERS or any(fnmatch.fnmatchcase(base, p) for p in LAUNCHER_PATTERNS)


def _program(command: str, program: str = "") -> tuple[str | None, list[str]]:
    """(real path of the program a command line runs, its arguments), or (None, ...) for a
    launcher, an interpreter or a program that can't be found. Skips NAME=value, systemd's
    - @ : + ! and env. program, when given, is the path systemd runs (an @ prefix makes
    argv[0] only the name the program sees)."""
    argv = [a for a in autostart._split(command or "") if not re.fullmatch(r"%[a-zA-Z]", a)]
    if program:
        argv = [program, *argv[1:]]
    while argv:
        first = argv[0].lstrip(SYSTEMD_PREFIXES)
        if not first or autostart._is_assignment(first):
            argv = argv[1:]
        elif os.path.basename(first) == "env":
            argv = autostart._env_command(argv[1:])
        else:
            break
    if not argv:
        return None, []
    name = argv[0].lstrip(SYSTEMD_PREFIXES)
    if is_launcher(name):
        return None, []
    found = name if os.path.isabs(name) else autostart.find_program(name)
    if not found:
        return None, []
    real = os.path.realpath(found)   # /snap/bin/x -> /usr/bin/snap, sh -> dash
    return (None if is_launcher(real) else real), argv[1:]


def main_executable(command: str, program: str = "") -> str | None:
    """The real path of the program a command line (Exec= or ExecStart=) runs, or None."""
    return _program(command, program)[0]


def identity(item: StartupItem) -> tuple[str, str | None] | None:
    """(program, subcommand) of an item, or None. A first argument that is a plain word is a
    subcommand: "tailscale wait" and "tailscale systray" are different jobs of one program."""
    real, args = _program(item.command, item.program)
    if real is None:
        return None
    sub = args[0] if args and _SUBCOMMAND.fullmatch(args[0]) else None
    return real, sub


def same_program(a: tuple[str, str | None] | None, b: tuple[str, str | None] | None) -> bool:
    """Same program, and not two different subcommands of it (one side may have none)."""
    if a is None or b is None or a[0] != b[0]:
        return False
    return a[1] is None or b[1] is None or a[1] == b[1]


def _package(item: StartupItem) -> str | None:
    """A package of the user's own that both items can share; never one of Ubuntu's (a base
    package such as snapd or gnome-keyring ships many unrelated programs)."""
    if not item.package or item.origin is not Origin.USER or item.package.endswith(_NOT_A_PACKAGE):
        return None
    return item.package


def is_on(item: StartupItem) -> bool:
    return item.enabled and not item.not_for_this_desktop


def link_items(items: list[StartupItem]) -> list[StartupItem]:
    """The items with linked_starts set: for an app, the services or background programs that
    run the same program and are on; for those, the apps at login that do. Apps GNOME skips
    are left out."""
    apps = [i for i in items if i.kind is Kind.APP and not i.not_for_this_desktop]
    units = [i for i in items if i.kind in UNITS]
    exe = {i.key: identity(i) for i in apps + units}
    links: dict[str, list[StartupItem]] = {}
    for app in apps:
        for unit in units:
            same_exe = same_program(exe[app.key], exe[unit.key])
            same_pkg = _package(app) is not None and _package(app) == _package(unit)
            if same_exe or same_pkg:
                links.setdefault(app.key, []).append(unit)
                links.setdefault(unit.key, []).append(app)
    out = []
    for item in items:
        starts = tuple(Link(o.key, o.name, o.kind) for o in links.get(item.key, ()) if is_on(o))
        out.append(item if starts == item.linked_starts else item.with_(linked_starts=starts))
    return out
