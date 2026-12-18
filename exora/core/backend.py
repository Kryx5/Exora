# SPDX-License-Identifier: GPL-3.0-or-later
"""Backend: the facade the UI talks to. Every method blocks; call it off the UI thread."""
from __future__ import annotations

import glob
import logging
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from . import (autostart, classify, cron, extensions, impact, links, snaps, systemd,  # noqa: E402
               timers)
from .model import (AppChoice, BackendError, Kind, Origin, PartlyChanged, Risk,  # noqa: E402
                    StartupItem, make_key)
from .model import default_visible  # noqa: E402,F401  (re-exported for callers of the backend)

log = logging.getLogger(__name__)

TIMEOUT_S = 10
SNAP_USERD = "snap-userd-autostart.desktop"
_ENV = {**os.environ, "LC_ALL": "C.UTF-8", "SYSTEMD_COLORS": "0", "SYSTEMD_PAGER": ""}
# Non-zero exits that are a normal answer, not worth a warning: (argv, words in stderr).
NORMAL_EXITS = ((["crontab", "-l"], "no crontab"),)


def run_command(argv: list[str]) -> str | None:
    """Run argv and return stdout, even on a non-zero exit (dpkg -S exits 1 on any miss).
    Returns None when the program cannot run at all or times out."""
    try:
        res = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S, env=_ENV,
                             errors="replace")
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("%s failed: %s", argv[0:3], e)
        return None
    if res.returncode != 0 and not res.stdout and not any(
            argv == normal and words in res.stderr for normal, words in NORMAL_EXITS):
        log.warning("%s exited %d: %s", argv[0:3], res.returncode, res.stderr.strip()[:200])
    return res.stdout


def launch_detached(argv: list[str]) -> None:
    """Start a program (Settings) without waiting for it."""
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def trash_file(path: str) -> None:
    try:
        Gio.File.new_for_path(path).trash(None)
    except GLib.Error as e:
        raise BackendError(f"Could not move {os.path.basename(path)} to the Trash: {e.message}") from e


def first_upper(text: str) -> str:
    """"key remapping daemon" -> "Key remapping daemon" (a systemd Description used as a name).
    Not str.capitalize(), which would also turn "CUPS" into "Cups"."""
    return text[:1].upper() + text[1:]


def _safe(fn, default, *args, warnings=None, warning=None):
    try:
        return fn(*args)
    except Exception:  # a failing source means fewer items, never a crash
        log.warning("startup source %s failed", getattr(fn, "__name__", fn), exc_info=True)
        if warnings is not None and warning:
            warnings.append(warning)
        return default


class Backend:
    def __init__(self, runner=run_command, bus_call=systemd.dbus_call, trash=trash_file,
                 dirs: autostart.Dirs | None = None, proc_root: str = "/proc",
                 history_glob: str = classify.HISTORY_GLOB,
                 installer_dir: str = classify.INSTALLER_DIR,
                 snap_seed: str = classify.SNAP_SEED, home: str | None = None,
                 base_cache: str | None = None,
                 global_unit_dirs=systemd.GLOBAL_USER_DIRS,
                 ext_call=extensions.dbus_call, ext_subscribe=extensions.subscribe,
                 env=os.environ, cron_root: str = "/", snap_root: str = snaps.SNAP_ROOT,
                 launch=launch_detached):
        self.runner = runner
        self.bus_call = bus_call
        self.ext_call = ext_call
        self.ext_subscribe = ext_subscribe
        self.env = env
        self.trash = trash
        self.dirs = dirs or autostart.Dirs.from_env()
        self.proc_root = proc_root
        self.global_unit_dirs = global_unit_dirs
        self.cron_root = cron_root
        self.snap_root = snap_root
        self.launch = launch
        self.home = home or os.path.expanduser("~")
        self._classifier_args = dict(home=home, history_glob=history_glob,
                                     installer_dir=installer_dir, snap_seed=snap_seed,
                                     base_cache=base_cache)
        self.classifier = classify.Classifier(runner, **self._classifier_args)
        self.icons = autostart.IconIndex(self.dirs, [])
        self.warnings: list[str] = []   # what the last load() could not read, for the UI
        self.shell_version = ""
        # False: GNOME turned all the user's extensions off. None: not known.
        self.user_extensions_enabled: bool | None = None
        self._app_files: dict[str, object] = {}       # desktop id -> key file, from load()
        self._dbus_units: dict[bool, set[str]] = {False: set(), True: set()}
        self._autostart_snaps: list[str] = []
        # Service rows turned off here: key -> (units that were on, timers/paths stopped), so
        # turning back on (Undo) restores just that.
        self._turned_off: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}

    # ------------------------------------------------------------ load

    def load(self) -> list[StartupItem]:
        cls = classify.Classifier(self.runner, **self._classifier_args)
        warnings: list[str] = []
        # One list-unit-files per scope for the services, their triggers and the timers.
        files = {user: systemd.UnitFiles(self.runner, user) for user in (False, True)}
        with ThreadPoolExecutor(max_workers=6) as pool:
            f_sys = pool.submit(_safe, systemd.list_units, [], self.runner, False,
                                systemd.SYSTEM_LINK_DIR, files[False],
                                warnings=warnings, warning="Could not read the services.")
            f_user = pool.submit(_safe, systemd.list_units, [], self.runner, True,
                                 systemd.SYSTEM_LINK_DIR, files[True],
                                 warnings=warnings, warning="Could not read the background programs.")
            f_blame_sys = pool.submit(_safe, impact.load_blame, {}, self.runner, False)
            f_blame_user = pool.submit(_safe, impact.load_blame, {}, self.runner, True)
            f_pkgs = pool.submit(_safe, cls.prepare_packages, None)
            f_apps = pool.submit(_safe, autostart.scan_applications, [], self.dirs)
            f_ext = pool.submit(_safe, self._read_extensions, ([], False), warnings,
                                warnings=warnings, warning="Could not read the extensions.")
            f_timers = [pool.submit(_safe, timers.list_timers, [], self.runner, user, files[user],
                                    warnings=warnings, warning="Could not read the scheduled tasks.")
                        for user in (False, True)]
            f_cron = pool.submit(_safe, cron.scan_system, [], self.cron_root)
            f_launches = pool.submit(_safe, autostart.session_launches, None, self.runner)
            f_snap_titles = pool.submit(_safe, snaps.autostart_snaps, [], self.snap_root)
            user_cron = _safe(cron.scan_user, [], self.runner)
            entries = _safe(autostart.scan, [], self.dirs, warnings=warnings,
                            warning="Could not read the apps that start at login.")
            snap_entries = _safe(snaps.scan, [], self.home, self.dirs.data_home)
            running = _safe(autostart.scan_processes, autostart.Processes(set(), set()),
                            self.proc_root)
            dbus_units = {user: _safe(systemd.dbus_activated, set(), self._dbus_dirs(user))
                          for user in (False, True)}
            units = f_sys.result() + f_user.result()
            paths = [p for e in entries for p in (e.system_path, e.path)]
            paths += [p for u in units for p in u.vendor_paths]
            paths += [p for u in units for t in u.triggers
                      for p in self._vendor_paths(t.name, u.user, t.fragment)]
            exts, live = f_ext.result()
            paths += [e.metadata_path for e in exts if e.type != extensions.PER_USER]
            timer_list = f_timers[0].result() + f_timers[1].result()
            paths += [p for t in timer_list for p in self._vendor_paths(t.name, t.user, t.fragment)]
            jobs = f_cron.result() + user_cron
            paths += [p for j in jobs for p in (j.path, j.target)]
            _safe(cls.prepare_owners, None, paths)
            f_pkgs.result()
            blame = {False: f_blame_sys.result(), True: f_blame_user.result()}
            app_files = f_apps.result()
            launches = f_launches.result()
            self._autostart_snaps = f_snap_titles.result()
        if cls.unsure:
            warnings.append("Could not tell Ubuntu’s own items from yours, so some of yours "
                            "may be listed under “Show system items”.")
        autostart_files = [(e.id, e.path, e.kf) for e in entries]
        self.icons = autostart.IconIndex(self.dirs, app_files + autostart_files)
        self.classifier = cls
        self.warnings = warnings
        self._app_files = {app_id: kf for app_id, _path, kf in app_files}
        self._dbus_units = dbus_units

        items = []
        for e in entries:
            item = _safe(self._app_item, None, e, running, launches)
            if item:
                items.append(item)
        for entry in snap_entries:
            if item := _safe(self._snap_item, None, entry, running):
                items.append(item)
        for u in units:
            item = _safe(self._unit_item, None, u, blame[u.user])
            if item:
                items.append(item)
        for ext in exts:
            item = _safe(self._extension_item, None, ext, live)
            if item:
                items.append(item)
        # One row per job: a timer or path unit whose service has a row of its own is part of
        # that row, not a second switch for the same thing.
        listed = {(u.user, u.name) for u in units}
        for t in timer_list:
            if (t.user, t.service) not in listed and (item := _safe(self._timer_item, None, t)):
                items.append(item)
        for job in jobs:
            if item := _safe(self._cron_item, None, job):
                items.append(item)
        return _safe(links.link_items, items, items)

    # ------------------------------------------------------------ extensions

    def _read_extensions(self, warnings: list[str]) -> tuple[list[extensions.Extension], bool]:
        """(extensions, read from the live Shell). Falls back to a read-only scan of the disk."""
        try:
            exts = extensions.list_extensions(self.ext_call)
            self.shell_version, self.user_extensions_enabled = \
                extensions.shell_properties(self.ext_call)
            return exts, True
        except BackendError as e:
            log.warning("listing extensions through GNOME Shell failed: %s", e.user_message)
        warnings.append(extensions.NO_SHELL)
        self.user_extensions_enabled = None
        data_dirs = self.dirs.data_dirs
        settings = extensions.read_shell_settings(self.runner)
        mode = extensions.session_mode(data_dirs, self.env)
        return extensions.scan_installed(self.dirs.data_home, data_dirs, settings,
                                         extensions.mode_extensions(data_dirs, mode)), False

    def _extension_item(self, ext: extensions.Extension, live: bool,
                        ask_errors: bool = True) -> StartupItem:
        cls = self.classifier
        source = ext.metadata_path
        package = None if ext.type == extensions.PER_USER else cls.owner(source)
        origin = Origin.USER if ext.type == extensions.PER_USER else cls.origin(source, package)
        errors = (lambda: extensions.get_errors(self.ext_call, ext.uuid)) if ask_errors else None
        reason = extensions.broken_reason(ext, self.shell_version, errors)
        locked = None
        if not live:
            locked = extensions.NO_SHELL
        elif not ext.can_change:
            # The Shell locks every non-mode extension while user extensions are turned off.
            locked = (extensions.ALL_OFF if self.user_extensions_enabled is False
                      else extensions.LOCKED)
        risk_reason = extensions.CAUTION.get(ext.uuid)
        return StartupItem(
            key=make_key(Kind.EXTENSION, ext.uuid), kind=Kind.EXTENSION, id=ext.uuid,
            name=ext.name, description=ext.description, icon=extensions.ICON, command="",
            source_path=source, package=package, origin=origin, enabled=ext.enabled,
            running=ext.state == extensions.ACTIVE if live else None,
            broken=reason is not None, broken_reason=reason,
            risk=Risk.CAUTION if risk_reason else Risk.NORMAL,
            risk_reason=locked or risk_reason, impact_ms=None, can_toggle=locked is None,
            can_remove=False, needs_admin=False, applies_now=True,
            notes=(extensions.UPDATE_NOTE,) if ext.has_update else (),
            settings_target=ext.uuid if ext.has_prefs and live else None)

    def load_extensions(self) -> list[StartupItem]:
        """Only the extensions, read again (after user extensions were turned on or off)."""
        warnings: list[str] = []
        exts, live = self._read_extensions(warnings)
        new = [e.metadata_path for e in exts
               if e.type != extensions.PER_USER and e.metadata_path not in self.classifier.owners]
        _safe(self.classifier.prepare_owners, None, new)
        return [item for e in exts if (item := _safe(self._extension_item, None, e, live))]

    def watch_extensions(self, on_item, on_reset):
        """Call from the UI thread; the callbacks run there. on_item(key, item) for every state
        change GNOME Shell reports (item None: uninstalled); on_reset() when all the user's
        extensions were turned on or off (then call load_extensions). Returns a stop function,
        or None when the Shell can't be watched."""
        def state_changed(uuid, info):
            key = make_key(Kind.EXTENSION, uuid)
            ext = extensions.from_info(uuid, info)
            if ext.state == extensions.UNINSTALLED:
                on_item(key, None)
            elif item := _safe(self._extension_item, None, ext, True, False):
                on_item(key, item)

        def user_enabled_changed(value):
            self.user_extensions_enabled = value
            on_reset()

        return _safe(self.ext_subscribe, None, state_changed, user_enabled_changed)

    def set_user_extensions_enabled(self, enabled: bool) -> None:
        extensions.set_user_extensions_enabled(self.ext_call, enabled)
        self.user_extensions_enabled = enabled

    def open_extension_prefs(self, uuid: str) -> None:
        extensions.open_prefs(self.ext_call, uuid)

    def open_app_settings(self, app_id: str) -> None:
        """Settings → Apps → this app, where its "Run in Background" switch is."""
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", app_id or ""):
            raise BackendError("Could not open Settings for this app.")
        try:
            self.launch(["gnome-control-center", "applications", app_id])
        except OSError as e:
            raise BackendError(f"Could not open Settings: {e.strerror}") from e

    def _app_item(self, e: autostart.Entry, procs: autostart.Processes,
                  launches: set[str] | None = None) -> StartupItem:
        cls = self.classifier
        # A user file that shadows a system entry (our override, a stub, or a copy made by
        # another tool) is a change to that system entry: keep its origin and package.
        source = e.system_path or e.path
        package = cls.owner(source)
        origin = cls.origin(source, package)
        reason = autostart.broken_reason(e.kf, self.dirs)
        if cls.package_gone(package):
            reason = f"Program was uninstalled (package {package})"
        risk, risk_reason = classify.risk_for(e.id)
        if e.id == SNAP_USERD:
            snaps_text = ", ".join(self._autostart_snaps)
            risk, risk_reason = Risk.CAUTION, ("Starts snap apps that you set to open at login"
                                               + (f": {snaps_text}." if snaps_text else "."))
        argv = autostart.exec_argv(e.kf)
        icon = autostart.get_value(e.kf, "Icon") or self.icons.lookup(e.id, autostart.program_of(argv))
        skipped = autostart.session_skip_reason(e.kf)
        if skipped and (unit := self._user_unit_for(e.id)):
            skipped = f"GNOME runs this as {unit} instead."
        # The Flatpak portal writes this file when the app asks to start at login.
        flatpak = autostart.flatpak_id(e.kf)
        portal = bool(flatpak and autostart.get_value(e.kf, "X-XDP-Autostart"))
        description = autostart.description_of(e.kf)
        if not description and flatpak and (app := self._app_files.get(f"{flatpak}.desktop")):
            description = autostart.description_of(app)
        return StartupItem(
            key=make_key(Kind.APP, e.id), kind=Kind.APP, id=e.id,
            name=autostart.name_of(e.kf, e.id.removesuffix(".desktop")),
            description=description, icon=icon,
            command=autostart.get_value(e.kf, "Exec") or "", source_path=source,
            package=package or (f"{flatpak} (Flatpak)" if flatpak else None),
            origin=origin, enabled=autostart.is_enabled(e.kf) and not skipped,
            running=None if skipped else autostart.app_running(e.id, e.kf, procs),
            started_at_login=autostart.started_at_login(e.id, launches),
            notes=(autostart.FLATPAK_NOTE,) if portal else (),
            settings_target=flatpak if portal else None,
            broken=reason is not None, broken_reason=reason, risk=risk,
            risk_reason=skipped or risk_reason, impact_ms=None,
            can_toggle=risk is not Risk.CRITICAL and not skipped,
            # Removing a file that shadows a system entry would bring that entry back.
            can_remove=e.is_user and e.system_path is None, needs_admin=False,
            not_for_this_desktop=bool(skipped)
            or autostart.not_for_desktop(e.kf, self.dirs.desktops))

    def _user_unit_for(self, desktop_id: str) -> str | None:
        """The user unit that GNOME starts in place of an autostart entry it skips
        (localsearch-3.desktop -> localsearch-3.service), if that unit file exists."""
        unit = desktop_id.removesuffix(".desktop") + ".service"
        dirs = (self._config_dir(True), *self.global_unit_dirs)
        return unit if any(os.path.exists(os.path.join(d, unit)) for d in dirs) else None

    def _snap_item(self, entry: snaps.SnapEntry, procs: autostart.Processes) -> StartupItem:
        kf = autostart.load_keyfile(entry.path)
        snap_dir = os.path.join(self.snap_root, entry.snap, "current")
        gui = next((g for p in sorted(glob.glob(os.path.join(glob.escape(snap_dir), "meta", "gui",
                                                             "*.desktop")))
                    if (g := autostart.load_keyfile(p))), None)
        name = next((autostart.name_of(k, "") for k in (kf, gui)
                     if k and autostart.name_of(k, "")), entry.file.removesuffix(".desktop"))
        icon = next((v for k in (kf, gui) if k and (v := autostart.get_value(k, "Icon"))), None)
        meta = snaps.snap_meta(entry.snap, self.snap_root)
        if meta is None:
            reason = f"Snap not installed: {entry.snap}"
        elif entry.file not in meta[1]:
            reason = (f"The {entry.snap} snap doesn’t list {entry.file} as an app to start at "
                      "login, so it doesn’t start.")
        elif kf is None or autostart.get_value(kf, "Type") != "Application":
            reason = "Not a valid startup entry (Type=Application is missing)"
        else:
            reason = None
        risk, risk_reason = classify.risk_for(entry.file)
        return StartupItem(
            key=make_key(Kind.APP, entry.id), kind=Kind.APP, id=entry.id, name=name,
            description=next((d for k in (kf, gui) if k and (d := autostart.description_of(k))),
                             ""),
            icon=icon.replace("${SNAP}", snap_dir) if icon else None,
            command=(kf and autostart.get_value(kf, "Exec")) or "", source_path=entry.path,
            package=f"{entry.snap} (snap)", origin=self.classifier.snap_origin(entry.snap),
            enabled=entry.enabled,
            running=any(u.startswith(f"snap.{entry.snap}.") for u in procs.units),
            broken=reason is not None, broken_reason=reason, risk=risk, risk_reason=risk_reason,
            impact_ms=None, can_toggle=risk is not Risk.CRITICAL, can_remove=False,
            needs_admin=False)

    def _unit_item(self, u: systemd.Unit, blame: dict[str, int]) -> StartupItem:
        cls = self.classifier
        kind = Kind.BACKGROUND if u.user else Kind.SERVICE
        fragment = u.fragment
        if u.state == "bad" and not fragment:  # show the leftover link itself
            fragment = os.path.join(self._config_dir(u.user), u.name)
        package, snap, origin = self._unit_origin(u.name, fragment, u.vendor_paths)
        reason = None
        if u.state == "bad":
            reason = "Service file is missing or invalid (was its program uninstalled?)"
        elif cls.package_gone(package):
            reason = f"Program was uninstalled (package {package})"
        elif u.program and not autostart.find_program(u.program):
            reason = f"Program not installed: {u.program}"
        risk, risk_reason = classify.risk_for(u.name)
        if "display-manager.service" in u.names:  # lightdm, sddm ... whichever is the login screen
            risk, risk_reason = Risk.CRITICAL, "The login screen."
        linked, others = self._split_triggers(u)
        # Its own triggers start it too, so the row is on while any of them is.
        enabled = u.state in ("enabled", "bad") or any(
            t.state == "enabled" for t in u.triggers if t.name in linked)
        on_demand = ", ".join(sorted(others)) or (
            # Only the unit's own name: an alias (dbus-org.bluez.service) goes away when it
            # is turned off, and D-Bus can't start it any more then.
            systemd.ON_DEMAND_DBUS if u.name in self._dbus_units[u.user] else None)
        locked = self._unit_lock(u.name, u.user, u.state, u.fragment)
        return StartupItem(
            key=make_key(kind, u.name), kind=kind, id=u.name,
            name=first_upper(u.description) or u.name.removesuffix(".service"), description=u.name,
            icon=self.icons.lookup(u.name, u.program), command=u.command, program=u.program,
            source_path=fragment, package=package or (f"{snap} (snap)" if snap else None),
            origin=origin, enabled=enabled, running=u.sub == "running",
            broken=reason is not None, broken_reason=reason, risk=risk,
            risk_reason=locked or risk_reason, impact_ms=blame.get(u.name),
            can_toggle=not locked and risk is not Risk.CRITICAL,
            can_remove=False, needs_admin=not u.user, linked_units=linked, on_demand=on_demand,
            failed=u.active == "failed",
            ran_once=u.type == "oneshot" and u.active == "active" and u.sub == "exited",
            drop_ins=u.drop_ins)

    def _unit_origin(self, name: str, fragment: str, vendor_paths) -> tuple:
        """(package, snap name or None, origin) of a systemd unit."""
        cls = self.classifier
        package = cls.owner(*vendor_paths)
        snap = name.split(".")[1] if name.startswith("snap.") and package is None else None
        return package, snap, cls.snap_origin(snap) if snap else cls.origin(fragment, package)

    def _split_triggers(self, u: systemd.Unit) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """(the user's own triggers, switched together with the service; the other triggers
        that are on and can still start it, which are never switched here)."""
        linked, others = [], []
        for t in u.triggers:
            _package, _snap, origin = self._unit_origin(
                t.name, t.fragment, self._vendor_paths(t.name, u.user, t.fragment))
            if (t.state in ("enabled", "disabled") and origin is Origin.USER
                    and systemd.has_install_section(t.fragment) is True
                    and self._unit_lock(t.name, u.user, t.state, t.fragment) is None):
                linked.append(t.name)
            elif t.state not in ("disabled", "masked"):
                others.append(t.name)
        return tuple(linked), tuple(others)

    def _dbus_dirs(self, user: bool) -> list[str]:
        if user:
            return [os.path.join(d, "dbus-1", "services")
                    for d in (self.dirs.data_home, *self.dirs.data_dirs)]
        return [os.path.join(d, "dbus-1", "system-services") for d in self.dirs.data_dirs]

    def _config_dir(self, user: bool) -> str:
        return (os.path.join(self.dirs.config_home, "systemd", "user") if user
                else systemd.SYSTEM_LINK_DIR)

    def _unit_lock(self, name: str, user: bool, state: str, fragment: str) -> str | None:
        """Why a unit's switch must stay as it is, or None. Shared by services and timers."""
        enabled = state in ("enabled", "bad")
        if state == "masked":
            return "Masked: Ubuntu or an administrator blocked it from starting."
        if state == "bad":
            return ("Its service file is missing or invalid, so it can’t start. The links "
                    "left behind can’t be changed here.")
        if not enabled and (blocked := classify.turn_on_blocked(name)):
            return blocked
        if user and enabled and self._enabled_for_all_users(name):
            return "Turned on for all users by Ubuntu, so it can’t be turned off just for you."
        if enabled and (systemd.linked_by_hand(self._config_dir(user), name)
                        or systemd.has_install_section(fragment) is False):
            # Turning it off would delete links that can't be made again from here.
            return ("Turned on by hand with links this app can’t make again, so turning it off "
                    "here couldn’t be undone. Use systemctl to change it.")
        return None

    # ------------------------------------------------------------ scheduled

    @staticmethod
    def _vendor_paths(name: str, user: bool, fragment: str) -> list[str]:
        """Files that may tell us the owning package of a timer, path or socket unit."""
        return [fragment, f"/usr/lib/systemd/{'user' if user else 'system'}/{name}"]

    def _timer_item(self, t: timers.Timer) -> StartupItem:
        cls = self.classifier
        package, snap, origin = self._unit_origin(
            t.name, t.fragment, self._vendor_paths(t.name, t.user, t.fragment))
        reason = None
        if cls.package_gone(package):
            reason = f"Program was uninstalled (package {package})"
        elif t.service_missing:  # systemd refuses to start a timer whose job has no unit file
            reason = (f"The task it runs ({t.service}) is missing" if t.service
                      else "It runs no task")
        elif t.program and not autostart.find_program(t.program):
            reason = f"Program not installed: {t.program}"
        risk, risk_reason = timers.risk_for(t.name, t.service)
        locked = self._unit_lock(t.name, t.user, t.state, t.fragment)
        item_id = f"{'user' if t.user else 'system'}:{t.name}"
        return StartupItem(
            key=make_key(Kind.SCHEDULED, item_id), kind=Kind.SCHEDULED, id=item_id,
            name=first_upper(t.description) or t.name.rsplit(".", 1)[0],
            description=f"{t.name}, runs {t.service}" if t.service else t.name,
            icon=None, command=t.command, source_path=t.fragment,
            package=package or (f"{snap} (snap)" if snap else None), origin=origin,
            enabled=t.state == "enabled", running=t.running,
            broken=reason is not None, broken_reason=reason, risk=risk,
            risk_reason=locked or risk_reason, impact_ms=None,
            can_toggle=not locked and risk is not Risk.CRITICAL, can_remove=False,
            needs_admin=not t.user, applies_now=True, schedule=t.schedule,
            next_run_us=t.next_us, last_run_us=t.last_us, drop_ins=t.drop_ins,
            inactive=t.state == "enabled" and not t.active)

    def _cron_item(self, job: cron.Job) -> StartupItem:
        cls = self.classifier
        package = None if job.user_crontab else cls.owner(job.path, job.target)
        origin = Origin.USER if job.user_crontab else cls.origin(job.path, package)
        if job.user_crontab:
            reason = "Edit with crontab -e."
        elif package:
            reason = (f"Set up by the {package} package and runs as administrator. It can’t be "
                      f"changed here; removing {package} removes it.")
        else:
            reason = f"Runs as administrator from {job.path}. It can’t be changed here."
        return StartupItem(
            key=make_key(Kind.SCHEDULED, job.id), kind=Kind.SCHEDULED, id=job.id,
            name=job.name, description=job.path or "Your crontab", icon=None,
            command=job.command, source_path=job.path, package=package, origin=origin,
            enabled=True, running=None, broken=False, broken_reason=None, risk=Risk.NORMAL,
            risk_reason=reason, impact_ms=None, can_toggle=False, can_remove=False,
            needs_admin=False, schedule=job.schedule)

    def _enabled_for_all_users(self, name: str) -> bool:
        """Enabled through a link in /etc/systemd/user (or the vendor dir): a user-scope
        DisableUnitFiles cannot remove that link (a wants link or an alias), so the unit stays
        on even when the user has a link of their own too."""
        return systemd.has_any_link(self.global_unit_dirs, name)

    # ------------------------------------------------------------ changes

    def set_enabled(self, item: StartupItem, enabled: bool) -> StartupItem:
        if not item.can_toggle:
            raise BackendError(item.risk_reason or "This item cannot be changed here.")
        if item.kind is Kind.APP and item.id.startswith("snap:"):
            path = snaps.set_enabled(self.home, self.dirs.data_home, item.id, enabled,
                                     self.trash)
            return item.with_(enabled=enabled, source_path=path)
        if item.kind is Kind.APP:
            autostart.set_entry_enabled(self.dirs, item.id, enabled)
            entry = autostart.find_entry(self.dirs, item.id)
            return item.with_(enabled=entry is not None and autostart.is_enabled(entry.kf))
        if item.kind is Kind.EXTENSION:
            return self._set_extension_enabled(item, enabled)
        if item.kind is Kind.SCHEDULED:
            return self._set_timer_enabled(item, enabled)
        if item.kind not in (Kind.SERVICE, Kind.BACKGROUND):
            raise BackendError("This item cannot be changed here.")
        user = item.kind is Kind.BACKGROUND
        if not all(n.endswith(systemd.TRIGGER_SUFFIXES) for n in item.linked_units):
            raise BackendError("This item cannot be changed here.")
        names = (item.id, *item.linked_units)
        if enabled:  # after a turn-off here, only what was on then; else all of them
            units, stopped = self._turned_off.get(item.key, (names, ()))
            units = tuple(n for n in units if n in names) or names
        else:
            units = names
            was_on = tuple(n for n in names if systemd.unit_file_state(self.runner, n, user)
                           == "enabled") if item.linked_units else names
        # The service and its own triggers in one call, so a .path can't start it again. The
        # units its Also= switches along (cups.socket) are put back: never switched here.
        not_back = systemd.set_unit_enabled(self.bus_call, units[0], user, enabled, units[1:],
                                            keep=systemd.install_also(item.source_path))
        states = {n: systemd.unit_file_state(self.runner, n, user) for n in names}
        still_on = [n for n, state in states.items() if state == "enabled"]
        if not enabled and still_on:
            if still_on == [item.id]:
                raise BackendError("Not changed: it is turned on for all users, so it can’t be "
                                   "turned off here.")
            raise BackendError(f"Not changed: {', '.join(still_on)} is still on.")
        new = item.with_(enabled=bool(still_on) if states[item.id] else enabled)
        if enabled:
            if new.enabled:
                self._turned_off.pop(item.key, None)
            self._set_triggers_active(new, [n for n in stopped if states.get(n) == "enabled"],
                                      True)
        else:
            # Its own timers and paths would keep starting it all session: stop them now (never
            # the service itself, and never a socket).
            stopped = tuple(n for n in item.linked_units
                            if n.endswith((".timer", ".path")) and n in was_on)
            self._turned_off[item.key] = (was_on or names, stopped)
            self._set_triggers_active(new, stopped, False)
        self._check_put_back(new, not_back)
        return new

    @staticmethod
    def _check_put_back(item: StartupItem, not_back) -> None:
        """Units that systemd switched along through Also= and that could not be put back."""
        if not_back:
            many = len(not_back) > 1
            raise PartlyChanged(item, f"{item.name} is {'on' if item.enabled else 'off'}, and so "
                                      f"{'are' if many else 'is'} {', '.join(not_back)}: "
                                      f"{'they' if many else 'it'} couldn’t be put back")

    def _set_triggers_active(self, item: StartupItem, names, active: bool) -> None:
        user = item.kind is Kind.BACKGROUND
        for name in names:
            try:
                timers.set_timer_active(self.bus_call, name, user, active)
            except BackendError as e:
                log.warning("could not %s %s now: %s", "start" if active else "stop", name,
                            e.user_message)
                later = "next login" if user else "next boot"
                raise PartlyChanged(item, f"{item.name} {'will' if active else 'won’t'} start "
                                          f"from {later}, but {name} wasn’t "
                                          f"{'started' if active else 'stopped'} now") from e

    def _set_timer_enabled(self, item: StartupItem, enabled: bool) -> StartupItem:
        """Change the unit file, then stop or start the timer itself so the change applies now.
        Never stops or starts the job it runs."""
        user = not item.needs_admin
        scope, _, unit = item.id.partition(":")
        if scope != ("user" if user else "system") or not unit.endswith((".timer", ".path")):
            raise BackendError("This item cannot be changed here.")
        not_back = systemd.set_unit_enabled(self.bus_call, unit, user, enabled,
                                            keep=systemd.install_also(item.source_path))
        state = systemd.unit_file_state(self.runner, unit, user)
        if not enabled and state == "enabled":  # checked before anything is stopped
            raise BackendError("Not changed: it is turned on for all users, so it can’t be "
                               "turned off here.")
        new = item.with_(enabled=state == "enabled" if state else enabled)
        if new.enabled != enabled:  # the file change did not take: start or stop nothing
            return new
        try:
            timers.set_timer_active(self.bus_call, unit, user, enabled)
        except BackendError as e:
            log.warning("could not %s %s now: %s", "start" if enabled else "stop", unit,
                        e.user_message)
            later = "next login" if user else "next boot"
            # On in its file but not started: it won't fire until then.
            raise PartlyChanged(new.with_(inactive=enabled),
                                f"{item.name} {'will' if enabled else 'won’t'} run from {later}, "
                                f"but it wasn’t {'started' if enabled else 'stopped'} now") from e
        next_us, last_us = _safe(timers.load_times, {}, self.runner, user).get(
            unit, (None, item.last_run_us))
        new = new.with_(next_run_us=next_us, last_run_us=last_us, inactive=False)
        self._check_put_back(new, not_back)
        return new

    def _set_extension_enabled(self, item: StartupItem, enabled: bool) -> StartupItem:
        ok = extensions.set_extension_enabled(self.ext_call, item.id, enabled)
        ext = extensions.get_info(self.ext_call, item.id)
        if ext is None:
            raise BackendError("Not changed: this extension is no longer installed.")
        if not ok:
            raise BackendError("Not changed: GNOME Shell refused the change.")
        return self._extension_item(ext, True)

    def _new_app_item(self, entry_id: str) -> StartupItem:
        entry = autostart.find_entry(self.dirs, entry_id)
        if entry is None:
            raise BackendError("The new startup entry could not be read back.")
        # The entry is already written: a failing process scan must not fail the add.
        running = _safe(autostart.scan_processes, autostart.Processes(set(), set()),
                        self.proc_root)
        return self._app_item(entry, running)

    def add_app(self, choice: AppChoice) -> StartupItem:
        return self._new_app_item(autostart.add_app(self.dirs, choice))

    def add_command(self, name: str, command: str, comment: str = "") -> StartupItem:
        return self._new_app_item(autostart.add_command(self.dirs, name, command, comment))

    def remove(self, item: StartupItem) -> None:
        if not item.can_remove or item.kind is not Kind.APP:
            raise BackendError("Only entries you added can be removed.")
        path = os.path.join(self.dirs.user_autostart, item.id)
        if not os.path.exists(path):
            raise BackendError("This entry was already removed.")
        self.trash(path)

    def list_installed_apps(self) -> list[AppChoice]:
        return autostart.list_installed_apps(self.dirs)
