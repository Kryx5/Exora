# SPDX-License-Identifier: GPL-3.0-or-later
"""Snap apps that start at login: ~/snap/<snap>/current/.config/autostart/*.desktop.

``snap userd --autostart`` (run by /etc/xdg/autostart/snap-userd-autostart.desktop) starts
each such file whose name the snap declares as ``autostart:`` in its snap.yaml. Whether it
honours Hidden= or X-GNOME-Autostart-enabled= is not known, so turning one off moves the file
out to a folder of ours, and turning it on moves it back. Both places are in the home folder.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
from dataclasses import dataclass

from .model import BackendError

SNAP_ROOT = "/snap"


@dataclass(frozen=True)
class SnapEntry:
    snap: str
    file: str          # discord-stable.desktop
    path: str          # where the file is now
    enabled: bool      # in the snap's autostart folder (else parked in ours)

    @property
    def id(self) -> str:
        return f"snap:{self.snap}/{self.file}"


def autostart_dir(home: str, snap: str) -> str:
    return os.path.join(home, "snap", snap, "current", ".config", "autostart")


# Where files are parked. The app was called Startup before, and used the second folder: files
# parked there are still listed and can be turned back on. New ones go to the first.
PARKED_ROOTS = (("exora", "disabled", "snap"), ("startup-app", "disabled", "snap"))


def parked_dir(data_home: str, snap: str) -> str:
    return os.path.join(data_home, *PARKED_ROOTS[0], snap)


def parked_paths(data_home: str, snap: str, file: str) -> list[str]:
    """Where a parked copy of file can be, current folder first."""
    return [os.path.join(data_home, *root, snap, file) for root in PARKED_ROOTS]


def split_id(item_id: str) -> tuple[str, str]:
    """'snap:discord/discord-stable.desktop' -> ('discord', 'discord-stable.desktop')."""
    snap, _, file = item_id.removeprefix("snap:").partition("/")
    if not item_id.startswith("snap:") or not _safe_name(snap) or not _safe_name(file) \
            or not file.endswith(".desktop"):
        raise BackendError("Not changed: this is not a snap startup entry.")
    return snap, file


def _safe_name(name: str) -> bool:
    return bool(name) and "/" not in name and name not in (".", "..")


def scan(home: str, data_home: str) -> list[SnapEntry]:
    """Files that start at login, then files we parked (those read as off)."""
    found: dict[tuple[str, str], SnapEntry] = {}
    pattern = os.path.join(glob.escape(home), "snap", "*", "current", ".config", "autostart",
                           "*.desktop")
    for path in sorted(glob.glob(pattern)):
        snap = path.split(os.sep)[-5]
        found[(snap, os.path.basename(path))] = SnapEntry(snap, os.path.basename(path), path, True)
    for root in PARKED_ROOTS:
        for path in sorted(glob.glob(os.path.join(glob.escape(data_home), *root, "*",
                                                  "*.desktop"))):
            key = (os.path.basename(os.path.dirname(path)), os.path.basename(path))
            found.setdefault(key, SnapEntry(*key, path, False))
    return list(found.values())


def snap_meta(snap: str, snap_root: str = SNAP_ROOT) -> tuple[str | None, set[str]] | None:
    """(title, file names declared as autostart) from the snap's snap.yaml; None when the snap
    is not installed. Read line by line: only two plain keys are needed."""
    try:
        with open(os.path.join(snap_root, snap, "current", "meta", "snap.yaml"),
                  encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    title = re.search(r"(?m)^title:\s*['\"]?(.+?)['\"]?\s*$", text)
    files = set(re.findall(r"(?m)^\s+autostart:\s*['\"]?([^'\"\s]+)", text))
    return (title.group(1) if title else None), files


def autostart_snaps(snap_root: str = SNAP_ROOT) -> list[str]:
    """Titles of the installed snaps that can start at login (Discord, Telegram)."""
    titles = []
    for path in sorted(glob.glob(os.path.join(glob.escape(snap_root), "*", "current", "meta",
                                              "snap.yaml"))):
        snap = path.split(os.sep)[-4]
        if (meta := snap_meta(snap, snap_root)) and meta[1]:
            titles.append(meta[0] or snap)
    return titles


def set_enabled(home: str, data_home: str, item_id: str, enabled: bool,
                trash=None) -> str:
    """Move the file into the snap's autostart folder (on) or out to ours (off). Never
    overwrites a file. Returns the new path.
    The snap app may write its file again while an older copy is parked: turning off then
    moves that older copy (in either parked folder) to the Trash first (with trash(path)), or
    the switch would be stuck."""
    snap, file = split_id(item_id)
    live = os.path.join(autostart_dir(home, snap), file)
    parked_copies = parked_paths(data_home, snap, file)
    if enabled:
        # Same order as scan(), so the copy turned on is the one that was listed.
        src = next((p for p in parked_copies if os.path.isfile(p)), parked_copies[0])
        dst = live
    else:
        src, dst = live, parked_copies[0]
    if not os.path.isfile(src):
        raise BackendError("Not changed: this startup entry no longer exists.")
    if enabled and not os.path.isdir(os.path.join(home, "snap", snap, "current")):
        raise BackendError(f"Not changed: the {snap} snap isn’t installed for you.")
    if not enabled and trash:
        for old in parked_copies:
            if os.path.isfile(old) and not os.path.islink(old):
                trash(old)  # the live file is the newer one; the Trash keeps the old one
    if os.path.lexists(dst):
        raise BackendError(f"Not changed: {dst} already exists. Remove one of the two copies "
                           "first.")
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
    except OSError as e:
        raise BackendError(f"Not changed: could not move {file}: {e.strerror}") from e
    return dst
