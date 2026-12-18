# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared data model. The UI and the backend both code against this file."""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


class Kind(Enum):
    APP = "app"                # XDG autostart entry, runs at login
    SERVICE = "service"        # systemd system service, runs at boot
    BACKGROUND = "background"  # systemd user service, runs at login
    EXTENSION = "extension"    # GNOME Shell extension, runs inside gnome-shell at login
    SCHEDULED = "scheduled"    # systemd timer / trigger-only .path unit / cron job


class Origin(Enum):
    USER = "user"      # installed or created by the user
    SYSTEM = "system"  # part of the base Ubuntu install


class Risk(Enum):
    NORMAL = "normal"
    CAUTION = "caution"    # ask before turning off
    CRITICAL = "critical"  # switch locked


@dataclass(frozen=True)
class Link:
    """Another item that runs the same program (see core/links.py)."""
    key: str
    name: str
    kind: Kind


@dataclass(frozen=True)
class StartupItem:
    key: str
    kind: Kind
    id: str
    name: str
    description: str
    icon: str | None
    command: str
    source_path: str
    package: str | None
    origin: Origin
    enabled: bool
    running: bool | None
    broken: bool
    broken_reason: str | None
    risk: Risk
    risk_reason: str | None
    impact_ms: int | None
    can_toggle: bool
    can_remove: bool
    needs_admin: bool
    not_for_this_desktop: bool = False
    applies_now: bool = False             # the switch changes the live session (extensions)
    schedule: str | None = None           # "Every 2 min, first run 1 min after login", "Daily"
    next_run_us: int | None = None        # realtime µs from list-timers "next" (0 -> None)
    last_run_us: int | None = None        # "last" (0 -> None)
    linked_units: tuple[str, ...] = ()    # user-owned triggers switched together with a service
    on_demand: str | None = None          # why it can still start while off ("cups.socket")
    started_at_login: bool | None = None  # apps: launched by gnome-session this boot
    notes: tuple[str, ...] = ()           # extra lines for Details
    settings_target: str | None = None    # Flatpak app id or extension uuid for its settings
    failed: bool = False                  # systemd: its last start failed (ActiveState=failed)
    ran_once: bool = False                # systemd Type=oneshot that ran and finished (exited)
    drop_ins: tuple[str, ...] = ()        # systemd drop-in files that change the unit
    inactive: bool = False                # a timer that is on but not started now: it won't fire
    # Items that run the same program and are on now: for an app, the services that still
    # start it while it is off (AnyDesk Tray -> anydesk.service); for a service, those apps.
    linked_starts: tuple[Link, ...] = ()
    program: str = ""                     # systemd: the ExecStart path (argv[0] may differ)

    def with_(self, **changes) -> "StartupItem":
        return replace(self, **changes)


@dataclass(frozen=True)
class AppChoice:
    id: str
    name: str
    icon: str | None
    path: str


class BackendError(Exception):
    def __init__(self, user_message: str):
        super().__init__(user_message)
        self.user_message = user_message


class AuthCancelled(BackendError):
    def __init__(self, user_message: str = "Not changed: the password prompt was cancelled."):
        super().__init__(user_message)


class PartlyChanged(BackendError):
    """The change was made, but only from the next boot or login (e.g. stopping a timer now
    was cancelled at its password prompt). Carries the item as it is now."""

    def __init__(self, item: "StartupItem", user_message: str):
        super().__init__(user_message)
        self.item = item


def make_key(kind: Kind, item_id: str) -> str:
    return f"{kind.value}:{item_id}"


def default_visible(item: StartupItem) -> bool:
    """What the UI shows with "Show system items" off: only the user's own items for this desktop."""
    return item.origin is Origin.USER and not item.not_for_this_desktop
