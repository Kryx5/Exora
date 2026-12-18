# SPDX-License-Identifier: GPL-3.0-or-later
"""Who owns a startup item, and is it part of the base Ubuntu install?

An item is "Ubuntu system" when the dpkg package that owns its file came with
the OS. Everything else (files in $HOME, files no package owns, packages the
user installed later) is "Yours".

"Came with the OS" is read from apt's history: the base set is the
packages in ``Install:`` lines and install command lines of transactions on or
before the OS install date. Packages that later upgrade runs pulled in, and
packages of priority required/important (debootstrap installs those without
writing history), count as base too. Everything else, including ``dpkg -i``
installs, is the user's. apt rotates its history away after a year, so the base
set is saved the first time and only ever grows. When no install-time history
exists at all we fall back to package priority plus the dependency closure of
the ubuntu-* metapackages.
"""
from __future__ import annotations

import datetime as dt
import glob
import gzip
import logging
import os
import re
import zlib

from .model import Origin, Risk

log = logging.getLogger(__name__)

HISTORY_GLOB = "/var/log/apt/history.log*"
INSTALLER_DIR = "/var/log/installer"
SNAP_SEED = "/var/lib/snapd/seed/seed.yaml"

_GONE_STATES = {"not-installed", "config-files"}


# ---------------------------------------------------------------- apt history

def parse_history(text: str) -> list[tuple[dt.date, str, set[str], bool]]:
    """Return (start date, commandline, installed package names, run by a user) per transaction."""
    out = []
    for block in re.split(r"\n\s*\n", text):
        date, cmd, pkgs, by_user = None, "", set(), False
        for line in block.splitlines():
            key, _, value = line.partition(": ")
            if key == "Start-Date":
                try:
                    date = dt.date.fromisoformat(value.split()[0])
                except (ValueError, IndexError):
                    date = None
            elif key == "Commandline":
                cmd = value
            elif key == "Requested-By":
                by_user = True
            elif key == "Install":
                # "name:arch (version[, automatic]), name:arch (version), ..."
                pkgs |= {m.split(":")[0] for m in re.findall(r"(?:^|\), )([^\s(]+) \(", value)}
        if date:
            out.append((date, cmd, pkgs, by_user))
    return out


def _commandline_packages(cmd: str) -> set[str]:
    """Package names given on an ``apt install a b c`` command line."""
    tokens = cmd.split()
    if "install" not in tokens:
        return set()
    names = set()
    for tok in tokens[tokens.index("install") + 1:]:
        if tok.startswith("-") or "/" in tok:
            continue
        names.add(re.split(r"[:=]", tok)[0])
    return names


def _is_upgrade(cmd: str) -> bool:
    tokens = cmd.split()
    if not tokens:
        return False
    if os.path.basename(tokens[0]) == "unattended-upgrade":
        return True
    if {"upgrade", "dist-upgrade", "full-upgrade"} & set(tokens):
        return True
    return "role-upgrade" in cmd or "role-commit-packages" in cmd


def read_history(pattern: str = HISTORY_GLOB) -> str | None:
    texts = []
    for path in sorted(glob.glob(pattern)):
        try:
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", encoding="utf-8", errors="replace") as f:
                texts.append(f.read())
        except (OSError, EOFError, zlib.error) as e:  # e.g. a truncated rotated .gz
            log.warning("cannot read %s: %s", path, e)
    return "\n\n".join(texts) if texts else None


def install_date(installer_dir: str, transactions) -> dt.date | None:
    """Date of the oldest entry in /var/log/installer, else first transaction + 1 day."""
    try:
        with os.scandir(installer_dir) as it:
            mtimes = [e.stat(follow_symlinks=False).st_mtime for e in it]
        if mtimes:
            return dt.date.fromtimestamp(min(mtimes))
    except OSError:
        pass
    if transactions:
        return min(t[0] for t in transactions) + dt.timedelta(days=1)
    return None


def base_packages(transactions, os_date: dt.date) -> tuple[set[str], set[str]]:
    """(packages installed on or before the install date, packages later upgrade runs pulled in).
    The install date has no time of day, so what a user installed that same day is told apart
    by ``Requested-By``."""
    base, upgrades = set(), set()
    for date, cmd, pkgs, by_user in transactions:
        if date <= os_date and not by_user:
            base |= pkgs | _commandline_packages(cmd)
        elif _is_upgrade(cmd):
            upgrades |= pkgs
    return base, upgrades


# v2: v1 caches may hold packages a user installed on the install day.
_CACHE_HEADER = "exora base packages v2"


def read_base_cache(path: str | None, os_date: dt.date) -> set[str]:
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().split()
    except (OSError, TypeError):
        return set()
    header = f"{_CACHE_HEADER} {os_date.isoformat()}".split()
    return set(lines[len(header):]) if lines[:len(header)] == header else set()


def write_base_cache(path: str, os_date: dt.date, packages: set[str]) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"{_CACHE_HEADER} {os_date.isoformat()}\n" + "\n".join(sorted(packages)) + "\n")
        os.replace(tmp, path)
    except OSError as e:
        log.warning("cannot save %s: %s", path, e)


# ---------------------------------------------------------------- dpkg

def parse_dpkg_query(text: str) -> dict[str, dict]:
    """Lines of Package\\tStatus\\tPriority\\tPre-Depends\\tDepends\\tRecommends."""
    pkgs: dict[str, dict] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        name, status, priority = parts[0], parts[1], parts[2]
        deps = set()
        for field in parts[3:6]:
            for alt in re.split(r"[,|]", field):
                dep = re.split(r"[\s(:]", alt.strip())[0]
                if dep:
                    deps.add(dep)
        info = pkgs.setdefault(name, {"state": "", "priority": priority, "deps": set()})
        state = status.split()[-1] if status.split() else ""
        if info["state"] != "installed":  # any installed arch wins
            info["state"] = state
        info["deps"] |= deps
    return pkgs


def parse_dpkg_search(text: str) -> dict[str, str]:
    """``dpkg -S`` output -> {path: first owning package}."""
    owners = {}
    for line in text.splitlines():
        if line.startswith("diversion ") or ": " not in line:
            continue
        pkgs, path = line.rsplit(": ", 1)
        owners[path.strip()] = pkgs.split(",")[0].strip().split(":")[0]
    return owners


def path_variants(path: str) -> list[str]:
    """usrmerge: dpkg may know a file as /lib/... or /usr/lib/... only."""
    for top in ("/lib/", "/bin/", "/sbin/", "/lib64/"):
        if path.startswith("/usr" + top):
            return [path, path[4:]]
        if path.startswith(top):
            return [path, "/usr" + path]
    return [path]


def core_priority(pkgs: dict[str, dict]) -> set[str]:
    return {n for n, i in pkgs.items() if i["priority"] in ("required", "important")}


def fallback_base(pkgs: dict[str, dict]) -> set[str]:
    """Priority required/important/standard plus the closure of ubuntu-* metapackages."""
    todo = [n for n, i in pkgs.items()
            if i["state"] == "installed"
            and (i["priority"] in ("required", "important", "standard") or n.startswith("ubuntu-"))]
    seen = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo.extend(d for d in pkgs.get(name, {}).get("deps", ()) if d not in seen)
    return seen


# ---------------------------------------------------------------- snaps

def read_seeded_snaps(path: str = SNAP_SEED) -> set[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return set(re.findall(r"^\s*-?\s*name:\s*(\S+)", f.read(), re.M))
    except OSError:
        return set()


def _snap_family(name: str) -> str:
    return re.sub(r"-\d+$", "", name)  # mesa-2604 belongs to the seeded mesa-2404 family


# ---------------------------------------------------------------- classifier

# Where package-owned files live. Used only when dpkg could not be asked at all.
_SYSTEM_PREFIXES = ("/usr/", "/lib/", "/etc/xdg/")


class Classifier:
    """Package ownership and origin for one load(). Build it, call prepare(), then query."""

    def __init__(self, runner, home: str | None = None, history_glob: str = HISTORY_GLOB,
                 installer_dir: str = INSTALLER_DIR, snap_seed: str = SNAP_SEED,
                 base_cache: str | None = None):
        self.runner = runner
        self.home = os.path.realpath(home or os.path.expanduser("~"))
        self.history_glob = history_glob
        self.installer_dir = installer_dir
        self.snap_seed = snap_seed
        self.base_cache = base_cache             # None: do not persist the base set
        self.packages: dict[str, dict] = {}
        self.base: set[str] = set()
        self.seeded: set[str] = set()
        self.owners: dict[str, str] = {}
        self.owners_failed = False               # dpkg -S could not run: guess from paths

    def prepare_packages(self) -> None:
        """Package states and the base set. Independent of the items; run it early."""
        out = self.runner(["dpkg-query", "-W", "-f=${Package}\t${Status}\t${Priority}\t"
                           "${Pre-Depends}\t${Depends}\t${Recommends}\n"])
        self.packages = parse_dpkg_query(out or "")
        text = read_history(self.history_glob)
        transactions = parse_history(text) if text else []
        os_date = install_date(self.installer_dir, transactions)
        base, upgrades = base_packages(transactions, os_date) if os_date else (set(), set())
        cached = read_base_cache(self.base_cache, os_date) if os_date else set()
        if self.base_cache and base and not base <= cached:
            write_base_cache(self.base_cache, os_date, base | cached)
        base |= cached
        if base:
            self.base = base | upgrades | core_priority(self.packages)
        else:
            log.warning("no install-time apt history; using package priority to find base packages")
            self.base = fallback_base(self.packages)
        self.seeded = {_snap_family(s) for s in read_seeded_snaps(self.snap_seed)}

    def prepare_owners(self, paths) -> None:
        """One batched ``dpkg -S`` for every file we will ask about."""
        query = sorted({v for p in paths if p and not self.in_home(p) for v in path_variants(p)})
        if not query:
            return
        out = self.runner(["dpkg", "-S", *query])
        self.owners_failed = out is None
        self.owners.update(parse_dpkg_search(out or ""))

    def in_home(self, path: str) -> bool:
        return os.path.realpath(path).startswith(self.home + os.sep)

    def owner(self, *paths: str | None) -> str | None:
        for p in paths:
            if not p or self.in_home(p):
                continue
            for v in path_variants(p):
                if v in self.owners:
                    return self.owners[v]
        return None

    def package_gone(self, package: str | None) -> bool:
        info = self.packages.get(package or "")
        return bool(info) and info["state"] in _GONE_STATES

    @property
    def unsure(self) -> bool:
        """Ownership or the base set could not be worked out, so origins are guesses."""
        return self.owners_failed or not self.base

    def is_base(self, package: str) -> bool:
        return package in self.base or not self.base

    def origin(self, path: str | None, package: str | None) -> Origin:
        # When dpkg or the history fails we fail closed (system), so the default view does
        # not turn into a wall of Ubuntu internals. The UI says the split is a guess.
        if path and self.in_home(path):
            return Origin.USER
        if package:
            return Origin.SYSTEM if self.is_base(package) else Origin.USER
        if self.owners_failed and path and path.startswith(_SYSTEM_PREFIXES):
            return Origin.SYSTEM
        return Origin.USER

    def snap_origin(self, snap: str) -> Origin:
        return Origin.SYSTEM if _snap_family(snap) in self.seeded else Origin.USER


# ---------------------------------------------------------------- risk

_CRITICAL = (
    ("dbus", "Core system message bus. Turning it off breaks the desktop."),
    ("systemd-", "Part of systemd itself."),
    ("networkmanager", "Manages all network connections."),
    ("gdm", "The login screen."),
    ("display-manager", "The login screen."),
    ("polkit", "Handles password prompts and permissions."),
    ("udisks2", "Mounts disks and USB drives."),
    ("accounts-daemon", "Manages user accounts; the login screen needs it."),
    ("wpa_supplicant", "Needed for Wi-Fi."),
    ("apparmor", "Security confinement for apps."),
    ("gnome-session", "Part of the GNOME session."),
    ("gnome-shell", "Part of the GNOME session."),
    ("org.gnome.shell", "Part of the GNOME session."),
    ("org.gnome.settingsdaemon", "Part of the GNOME session."),
    ("gnome-keyring", "Stores your passwords and keys."),
    ("at-spi", "Accessibility bus; many apps expect it."),
)

_CAUTION = (
    (("tailscale", "rustdesk", "anydesk", "ssh", "openvpn", "wg-quick", "gnome-remote-desktop",
      "nxserver", "teamviewerd", "zerotier", "xrdp", "x11vnc"),
     "Remote access or VPN. If you turn this off you may lose remote access to this computer."),
    (("ufw",), "Firewall. Turning it off leaves network ports unprotected."),
    (("keyd", "input-remapper"), "Keyboard and mouse remapping. Your custom key layout stops working."),
    (("pipewire", "wireplumber"), "Sound. Turning this off can leave you with no audio."),
    (("bluetooth",), "Bluetooth keyboards, mice and headphones stop working."),
    (("snapd",), "Snap apps (including Firefox) will not start."),
    (("cups",), "Printing may stop working."),
    (("getty@", "serial-getty@"), "Text console login. Without it you can’t log in on a text "
                                  "console (Ctrl+Alt+F3) if the desktop stops working."),
)


def risk_for(item_id: str) -> tuple[Risk, str | None]:
    name = item_id.lower()
    for prefix, reason in _CRITICAL:
        if name.startswith(prefix):
            return Risk.CRITICAL, reason
    for prefixes, reason in _CAUTION:
        if name.startswith(prefixes):
            return Risk.CAUTION, reason
    return Risk.NORMAL, None


# Units that must not be switched on from here: one flip would open a hole at every boot.
_NEVER_TURN_ON = (
    ("debug-shell", "Opens a root shell without a password on the 9th text console. "
                    "Only for debugging; it can’t be turned on here."),
)


def turn_on_blocked(item_id: str) -> str | None:
    name = item_id.lower()
    return next((reason for prefix, reason in _NEVER_TURN_ON if name.startswith(prefix)), None)
