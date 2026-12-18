# SPDX-License-Identifier: GPL-3.0-or-later
"""XDG autostart entries (and the desktop-file helpers shared with app/icon lookup).

All directories are passed in explicitly (resolved from the environment by the
caller) so tests can point everything at temporary directories. We do not use
GLib.get_user_config_dir() or Gio.AppInfo: GLib caches those per process.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
from dataclasses import dataclass

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from .model import AppChoice, BackendError  # noqa: E402

GROUP = "Desktop Entry"
ENABLED_KEY = "X-GNOME-Autostart-enabled"
OVERRIDE_MARK = "X-Exora-Override"
ADDED_MARK = "X-Exora-Added"
# Marks written while the app was called Startup. Still read, so those files keep working;
# a file we write again gets the new mark instead.
LEGACY_MARKS = {"X-Startup-App-Override": OVERRIDE_MARK, "X-Startup-App-Added": ADDED_MARK}
_OVERRIDE_MARKS = (OVERRIDE_MARK, "X-Startup-App-Override")
_FLAGS = GLib.KeyFileFlags.KEEP_COMMENTS | GLib.KeyFileFlags.KEEP_TRANSLATIONS
_SHELLS = {"sh", "bash", "dash", "zsh"}
# Inside a shell script: words that are skipped, and words after which we stop guessing.
SHELL_SKIP = {"sleep", "cd", "export", "set", "unset", "umask", "source", ".", ":", "true"}
_SHELL_KEYWORDS = {"if", "for", "while", "until", "case", "[", "test", "eval", "{", "(",
                   "function", "false"}
_SHELL_SYNTAX = set("~$&|;<>`()*?")
FLATPAK_NOTE = ("Managed by the app through Flatpak. The app can turn this back on; to stop it, "
                "turn off “Run in Background” for it in Settings → Apps.")
_GENERIC_PROGRAMS = {"flatpak", "snap", "env", "sh", "bash", "dash", "python3", "python", "perl",
                     "java", "node", "gjs", "xdg-open", "true"}


@dataclass(frozen=True)
class Dirs:
    config_home: str
    config_dirs: tuple[str, ...]
    data_home: str
    data_dirs: tuple[str, ...]
    desktops: tuple[str, ...]          # XDG_CURRENT_DESKTOP split on ':', lowercase

    @classmethod
    def from_env(cls, env=os.environ) -> "Dirs":
        home = os.path.expanduser("~")
        split = lambda v: tuple(p for p in v.split(":") if p)  # noqa: E731
        return cls(
            config_home=env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"),
            config_dirs=split(env.get("XDG_CONFIG_DIRS") or "/etc/xdg"),
            data_home=env.get("XDG_DATA_HOME") or os.path.join(home, ".local/share"),
            data_dirs=split(env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"),
            desktops=tuple(d.lower() for d in split(env.get("XDG_CURRENT_DESKTOP") or "GNOME")),
        )

    @property
    def user_autostart(self) -> str:
        return os.path.join(self.config_home, "autostart")

    @property
    def system_autostart(self) -> list[str]:
        return [os.path.join(d, "autostart") for d in self.config_dirs]


# ---------------------------------------------------------------- key files

def load_keyfile(path: str) -> GLib.KeyFile | None:
    """None when the file cannot be read. Bytes that are not UTF-8 (an old Latin-1 translation)
    become U+FFFD: GLib would load them, but reading such a value raises UnicodeDecodeError."""
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    kf = GLib.KeyFile()
    try:
        kf.load_from_data(text, len(text.encode()), _FLAGS)
    except GLib.Error:
        return None
    return kf if kf.has_group(GROUP) else None


def get_value(kf: GLib.KeyFile, key: str, localized: bool = False) -> str | None:
    try:
        if localized:
            return kf.get_locale_string(GROUP, key, None)
        return kf.get_string(GROUP, key)
    except GLib.Error:
        return None


def _get_bool(kf: GLib.KeyFile, key: str, default: bool) -> bool:
    """Read like GNOME does (GLib): true/1 and false/0, anything else is the default."""
    try:
        return kf.get_boolean(GROUP, key)
    except GLib.Error:
        return default


def is_our_override(kf: GLib.KeyFile) -> bool:
    return any(_get_bool(kf, mark, False) for mark in _OVERRIDE_MARKS)


def _renew_marks(kf: GLib.KeyFile) -> None:
    """Replace legacy marks with the current ones."""
    for old, new in LEGACY_MARKS.items():
        if get_value(kf, old) is None:
            continue
        if _get_bool(kf, old, False):
            kf.set_boolean(GROUP, new, True)
        kf.remove_key(GROUP, old)


def _get_list(kf: GLib.KeyFile, key: str) -> list[str]:
    return [p.strip().lower() for p in (get_value(kf, key) or "").split(";") if p.strip()]


def save_keyfile(kf: GLib.KeyFile, path: str) -> None:
    if os.path.islink(path):
        # Keep links made by dotfile managers: write through to the user's own target.
        # A link to someone else's file ('ln -s /usr/share/applications/x.desktop') is
        # replaced by a copy holding the change; the target stays as it is.
        target = os.path.realpath(path)
        try:
            owned = os.stat(target).st_uid == os.getuid()
        except OSError:
            owned = False
        if owned:
            path = target
        else:
            try:
                os.remove(path)
            except OSError as e:
                raise BackendError(f"Could not replace the link {path}: {e.strerror}") from e
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        kf.save_to_file(path)
    except GLib.Error as e:
        raise BackendError(f"Could not write {path}: {e.message}") from e


def is_enabled(kf: GLib.KeyFile) -> bool:
    return not _get_bool(kf, "Hidden", False) and _get_bool(kf, ENABLED_KEY, True)


def session_skip_reason(kf: GLib.KeyFile) -> str | None:
    """Why GNOME's session does not launch this entry even though it is enabled, if it doesn't.
    gnome-session-service skips these keys; the program is started some other way."""
    if (_get_bool(kf, "X-systemd-skip", False) or _get_bool(kf, "X-GNOME-HiddenUnderSystemd", False)
            or get_value(kf, "X-GNOME-Autostart-Phase")):
        return "GNOME starts this another way (as a system service), so this entry is not used."
    return None


def name_of(kf: GLib.KeyFile, fallback: str) -> str:
    return get_value(kf, "Name", True) or fallback


def description_of(kf: GLib.KeyFile) -> str:
    return get_value(kf, "Comment", True) or get_value(kf, "GenericName", True) or ""


def not_for_desktop(kf: GLib.KeyFile, desktops) -> bool:
    only, never = _get_list(kf, "OnlyShowIn"), _get_list(kf, "NotShowIn")
    if only and not set(only) & set(desktops):
        return True
    return bool(set(never) & set(desktops))


def exec_argv(kf: GLib.KeyFile) -> list[str]:
    """Exec= split into argv, with %f/%U/... field codes removed and %% unescaped."""
    raw = get_value(kf, "Exec") or ""
    try:
        _, argv = GLib.shell_parse_argv(raw)
    except GLib.Error:
        return raw.split()
    out = []
    for arg in argv:
        if re.fullmatch(r"%[a-zA-Z]", arg):
            continue
        out.append(arg.replace("%%", "%"))
    return out


def _split(text: str) -> list[str]:
    try:
        return GLib.shell_parse_argv(text)[1]
    except GLib.Error:
        return text.split()


def _is_assignment(arg: str) -> bool:
    name, eq, _ = arg.partition("=")
    return bool(eq) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is not None


def _shell_c_index(argv: list[str]) -> int | None:
    """Index of the -c flag (also combined, like -lc) in 'sh -c script', else None."""
    if os.path.basename(argv[0]) not in _SHELLS:
        return None
    for i, arg in enumerate(argv[1:], 1):
        if not arg.startswith("-") or arg.startswith("--"):
            return None
        if "c" in arg[1:]:
            return i
    return None


def _env_command(args: list[str]) -> list[str]:
    """The command 'env [options] [NAME=value]... command' runs."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return args[i + 1:]
        if arg in ("-u", "--unset", "-C", "--chdir"):
            i += 2
        elif arg in ("-S", "--split-string"):
            return _split(args[i + 1]) + args[i + 2:] if i + 1 < len(args) else []
        elif arg.startswith("--split-string="):
            return _split(arg.split("=", 1)[1]) + args[i + 1:]
        elif arg.startswith("-S") and not arg.startswith("--"):
            return _split(arg[2:]) + args[i + 1:]
        elif arg.startswith("-") or _is_assignment(arg):
            i += 1
        else:
            return args[i:]
    return []


def script_program(script: str) -> str | None:
    """The main program of a 'sh -c' script: skips 'sleep 5;', 'cd x &&', 'exec' and NAME=value."""
    for segment in re.split(r"&&|\|\||[;&|\n]", script):
        argv = _split(segment.strip())
        while argv and (argv[0] == "exec" or _is_assignment(argv[0])):
            argv = argv[1:]
        if not argv or argv[0] in SHELL_SKIP:
            continue
        if argv[0] in _SHELL_KEYWORDS:
            return None
        program = program_of(argv)
        if not program:
            return None
        program = os.path.expandvars(os.path.expanduser(program))
        # './run.sh' is relative to the script's own 'cd', which we can't follow: don't guess.
        return None if "/" in program and not os.path.isabs(program) else program
    return None


def program_of(argv: list[str]) -> str | None:
    """The program that actually runs: unwraps env, 'sh -c "..."' and 'flatpak run --command=x'."""
    while argv:
        base = os.path.basename(argv[0])
        if base == "env":
            argv = _env_command(argv[1:])
        elif (i := _shell_c_index(argv)) is not None:
            return script_program(argv[i + 1]) if i + 1 < len(argv) else None
        elif base == "flatpak" and "run" in argv:
            cmd = [a.split("=", 1)[1] for a in argv if a.startswith("--command=")]
            return cmd[0] if cmd else None
        else:
            return argv[0]
    return None


def find_program(program: str) -> str | None:
    if os.path.isabs(program):
        return program if os.access(program, os.X_OK) else None
    extra = [os.path.expanduser("~/.local/bin"), "/usr/local/bin", "/usr/bin", "/bin",
             "/usr/sbin", "/sbin", "/usr/games", "/snap/bin"]
    path = os.pathsep.join([os.environ.get("PATH", ""), *extra])
    return shutil.which(program, path=path)


def _flatpak_app(kf: GLib.KeyFile, argv: list[str]) -> str | None:
    if get_value(kf, "X-Flatpak"):
        return get_value(kf, "X-Flatpak")
    args = [a for a in argv[argv.index("run") + 1:] if not a.startswith("-")] if "run" in argv else []
    return args[0] if args else None


def broken_reason(kf: GLib.KeyFile, dirs: Dirs) -> str | None:
    if get_value(kf, "Type") != "Application":
        return "Not a valid startup entry (Type=Application is missing)"
    raw = (get_value(kf, "Exec") or "").strip()
    if raw:
        try:
            GLib.shell_parse_argv(raw)
        except GLib.Error:
            return "Command cannot be read (check its quotes)"
    try_exec = get_value(kf, "TryExec")
    if try_exec and not find_program(try_exec):
        return f"Program not installed: {try_exec}"
    argv = exec_argv(kf)
    if not argv:
        return "No command to run"
    if os.path.basename(argv[0]) == "flatpak":
        app = _flatpak_app(kf, argv)
        roots = [os.path.join(dirs.data_home, "flatpak"), "/var/lib/flatpak"]
        if app and not any(os.path.isdir(os.path.join(r, "app", app)) for r in roots):
            return f"Flatpak app not installed: {app}"
        return None
    program = program_of(argv)
    if program and not find_program(program):
        return f"Program not installed: {program}"
    return None


# ---------------------------------------------------------------- scanning

@dataclass
class Entry:
    id: str                    # desktop file name
    path: str                  # file that decides the effective state
    system_path: str | None    # same-named file in a system dir, if any
    kf: GLib.KeyFile           # effective contents (a stub is merged onto the system entry)
    is_user: bool              # path is in the user autostart dir
    is_override: bool          # path is our own override of system_path
    is_stub: bool = False      # path only adjusts system_path (no Exec or no Type of its own)


def _overlay(base_path: str, top: GLib.KeyFile) -> GLib.KeyFile | None:
    kf = load_keyfile(base_path)
    if kf is None:
        return None
    for group in top.get_groups()[0]:
        for key in top.get_keys(group)[0]:
            kf.set_value(group, key, top.get_value(group, key))
    return kf


def scan(dirs: Dirs) -> list[Entry]:
    """Merge user and system autostart dirs by file name; the user dir wins, then XDG order.
    A file that cannot be read is skipped in favour of the next one with that name."""
    found: dict[str, list[str]] = {}
    for d in [dirs.user_autostart, *dirs.system_autostart]:
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".desktop"))
        except OSError:
            continue
        for n in names:
            found.setdefault(n, []).append(os.path.join(d, n))
    entries = []
    for name, paths in sorted(found.items()):
        system_path = next((p for p in paths if os.path.dirname(p) != dirs.user_autostart), None)
        for path in paths:
            kf = load_keyfile(path)
            if kf is None:
                continue
            is_user = os.path.dirname(path) == dirs.user_autostart
            # e.g. a user file holding only "Hidden=true": it hides the system entry.
            is_stub = (is_user and system_path is not None
                       and not (get_value(kf, "Exec") and get_value(kf, "Type")))
            if is_stub:
                kf = _overlay(system_path, kf)
                if kf is None:
                    continue
            if (get_value(kf, "Type") or "Application") != "Application":
                continue
            entries.append(Entry(id=name, path=path, system_path=system_path, kf=kf,
                                 is_user=is_user, is_stub=is_stub,
                                 is_override=is_user and system_path is not None
                                 and is_our_override(kf)))
            break
    return entries


def find_entry(dirs: Dirs, entry_id: str) -> Entry | None:
    return next((e for e in scan(dirs) if e.id == entry_id), None)


# ---------------------------------------------------------------- changes

def _meaning(kf: GLib.KeyFile) -> dict:
    """All keys of all groups, ignoring our override marks and defaulted autostart keys."""
    values = {}
    for group in kf.get_groups()[0]:
        for key in kf.get_keys(group)[0]:
            values[(group, key)] = kf.get_value(group, key).strip()
    for mark in _OVERRIDE_MARKS:
        values.pop((GROUP, mark), None)
    if not _get_bool(kf, "Hidden", False):
        values.pop((GROUP, "Hidden"), None)
    if _get_bool(kf, ENABLED_KEY, True):
        values.pop((GROUP, ENABLED_KEY), None)
    return values


def _apply_enabled(kf: GLib.KeyFile, enabled: bool) -> None:
    kf.set_boolean(GROUP, ENABLED_KEY, enabled)
    if enabled and _get_bool(kf, "Hidden", False):
        kf.set_boolean(GROUP, "Hidden", False)


def set_entry_enabled(dirs: Dirs, entry_id: str, enabled: bool) -> None:
    """User files are edited in place. System files get an override in the user dir,
    which is deleted again once it no longer changes anything."""
    entry = find_entry(dirs, entry_id)
    if entry is None:
        raise BackendError("Not changed: this startup entry no longer exists.")
    if entry.is_user:
        kf = entry.kf
        _apply_enabled(kf, enabled)
        system_kf = (load_keyfile(entry.system_path)
                     if entry.is_override or entry.is_stub else None)
        if system_kf is not None and (
                _meaning(kf) == _meaning(system_kf)
                # Our override only ever changed the enabled keys, so the (maybe updated)
                # system entry takes over again once it is on by itself.
                or (entry.is_override and enabled and is_enabled(system_kf))):
            try:
                os.remove(entry.path)
            except OSError as e:
                raise BackendError(f"Could not remove {entry.path}: {e.strerror}") from e
            return
        _renew_marks(kf)
        if entry.is_stub:
            kf.set_boolean(GROUP, OVERRIDE_MARK, True)  # now a full copy of the system entry
        save_keyfile(kf, entry.path)
    else:
        kf = load_keyfile(entry.path)
        _apply_enabled(kf, enabled)
        kf.set_boolean(GROUP, OVERRIDE_MARK, True)
        save_keyfile(kf, _free_user_path(dirs, entry_id))


def _free_user_path(dirs: Dirs, entry_id: str) -> str:
    """Where a new file for entry_id goes. A file already there that scan() could not use
    (unreadable, or not an application) is the user's: never write over it."""
    path = os.path.join(dirs.user_autostart, entry_id)
    if os.path.lexists(path):
        raise BackendError(f"Not changed: {path} exists but can’t be read as a startup entry. "
                           "Fix or remove that file first.")
    return path


def add_app(dirs: Dirs, choice: AppChoice) -> str:
    """Copy an installed app's desktop file into the user autostart dir. Returns the entry id.
    If a startup entry with that name exists already (yours or the system's), turn it on."""
    entry_id = os.path.basename(choice.path)
    existing = find_entry(dirs, entry_id)
    if existing is not None:
        if is_enabled(existing.kf):
            raise BackendError(f"{choice.name} already starts at login.")
        set_entry_enabled(dirs, entry_id, True)
        return entry_id
    kf = load_keyfile(choice.path)
    if kf is None:
        raise BackendError(f"Could not read {choice.path}.")
    _apply_enabled(kf, True)
    kf.set_boolean(GROUP, ADDED_MARK, True)
    save_keyfile(kf, _free_user_path(dirs, entry_id))
    return entry_id


def command_exec(command: str) -> str:
    """Exec= value for a command the user typed. GNOME runs Exec without a shell, so a
    command using shell syntax (~, $VAR, &&, >, NAME=value ...) is wrapped in 'sh -c'.
    Raises BackendError with a message for the user when the command cannot run."""
    command = command.strip()
    try:
        argv = GLib.shell_parse_argv(command)[1] if command else []
    except GLib.Error:
        argv = []
    if not argv:
        raise BackendError("Please enter a valid command.")
    exec_value = command
    if _shell_c_index(argv) is None and (set(command) & _SHELL_SYNTAX or _is_assignment(argv[0])):
        argv = ["sh", "-c", command]
        exec_value = "sh -c " + GLib.shell_quote(command)
    program = program_of(argv)
    if program and not find_program(program):
        raise BackendError(f"Program not found: {program}")
    return exec_value.replace("%", "%%")


def add_command(dirs: Dirs, name: str, command: str, comment: str = "") -> str:
    name = name.strip()
    if not name:
        raise BackendError("Please enter a name.")
    exec_value = command_exec(command)
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "command"
    entry_id, n = f"{slug}.desktop", 2
    # A same-named file would replace a system entry, so avoid those names too.
    while any(os.path.lexists(os.path.join(d, entry_id))
              for d in [dirs.user_autostart, *dirs.system_autostart]):
        entry_id, n = f"{slug}-{n}.desktop", n + 1
    kf = GLib.KeyFile()
    kf.set_string(GROUP, "Type", "Application")
    kf.set_string(GROUP, "Name", name)
    if comment.strip():
        kf.set_string(GROUP, "Comment", comment.strip())
    kf.set_string(GROUP, "Exec", exec_value)
    kf.set_boolean(GROUP, ENABLED_KEY, True)
    kf.set_boolean(GROUP, ADDED_MARK, True)
    save_keyfile(kf, os.path.join(dirs.user_autostart, entry_id))
    return entry_id


# ---------------------------------------------------------------- installed apps and icons

def scan_applications(dirs: Dirs) -> list[tuple[str, str, GLib.KeyFile]]:
    """(desktop id, path, keyfile) for every application desktop file; earlier dirs win."""
    seen, out = set(), []
    for base in [dirs.data_home, *dirs.data_dirs]:
        root = os.path.join(base, "applications")
        for path in sorted(glob.glob(os.path.join(root, "**", "*.desktop"), recursive=True)):
            app_id = os.path.relpath(path, root).replace(os.sep, "-")
            if app_id in seen:
                continue
            seen.add(app_id)
            kf = load_keyfile(path)
            if kf is not None and (get_value(kf, "Type") or "") == "Application":
                out.append((app_id, path, kf))
    return out


def list_installed_apps(dirs: Dirs, apps=None) -> list[AppChoice]:
    choices = []
    for app_id, path, kf in apps if apps is not None else scan_applications(dirs):
        if _get_bool(kf, "NoDisplay", False) or _get_bool(kf, "Hidden", False):
            continue
        if not_for_desktop(kf, dirs.desktops):
            continue
        try_exec = get_value(kf, "TryExec")
        if try_exec and not find_program(try_exec):
            continue
        choices.append(AppChoice(id=app_id, name=name_of(kf, app_id), icon=get_value(kf, "Icon"),
                                 path=path))
    return sorted(choices, key=lambda c: c.name.casefold())


class IconIndex:
    """Find an installed app's icon for something that has none (services, bare entries)."""

    def __init__(self, dirs: Dirs, desktop_files):
        self.dirs = dirs
        self.icons: dict[str, str] = {}
        for app_id, _path, kf in desktop_files:
            icon = get_value(kf, "Icon")
            if not icon:
                continue
            stem = app_id.removesuffix(".desktop").lower()
            keys = [stem, stem.split(".")[-1], stem.split("_")[0]]
            program = program_of(exec_argv(kf))
            if program and os.path.basename(program) not in _GENERIC_PROGRAMS:
                keys.append(os.path.basename(program).lower())
            for key in keys:
                self.icons.setdefault(key, icon)

    def _installed(self, icon: str) -> bool:
        if os.path.isabs(icon):
            return os.path.exists(icon)
        for base in [self.dirs.data_home, *self.dirs.data_dirs]:
            if glob.glob(os.path.join(base, "icons", "hicolor", "*", "apps", icon + ".*")) or \
               glob.glob(os.path.join(base, "pixmaps", icon + ".*")):
                return True
        return False

    def lookup(self, name: str, program: str | None = None) -> str | None:
        stem = re.sub(r"\.(service|desktop)$", "", name.lower())
        if stem.startswith("snap."):
            stem = stem.split(".")[1]
        candidates = [stem]
        if stem.endswith("d"):
            candidates.append(stem[:-1])           # tailscaled -> tailscale
        if program and os.path.basename(program) not in _GENERIC_PROGRAMS:
            base = os.path.basename(program).lower()
            candidates += [base, base[:-1]] if base.endswith("d") else [base]
        head = re.split(r"[-_.]", stem)[0]
        if len(head) >= 4:
            candidates.append(head)                # notes-sync -> notes
        for c in candidates:
            icon = self.icons.get(c)
            if icon and self._installed(icon):
                return icon
        return None


# ---------------------------------------------------------------- running processes

@dataclass
class Processes:
    programs: set[str]     # comm names and argv[0] basenames
    units: set[str]        # the systemd unit each runs in (app-gnome-shottool-5587.scope)


def _leaf_unit(cgroup: str) -> str | None:
    """'0::/user.slice/.../app.slice/app-gnome-x-5563.scope' -> 'app-gnome-x-5563.scope'."""
    for line in cgroup.splitlines():
        if line.startswith("0::"):
            for part in reversed(line[3:].split("/")):
                if part.endswith((".scope", ".service")):
                    return part
    return None


def scan_processes(proc_root: str = "/proc", uid: int | None = None) -> Processes:
    """Names and cgroup units of this user's processes, in one pass over /proc."""
    uid = os.getuid() if uid is None else uid
    found = Processes(set(), set())
    try:
        pids = [p for p in os.listdir(proc_root) if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        d = os.path.join(proc_root, pid)
        try:
            if os.stat(d).st_uid != uid:
                continue
            with open(os.path.join(d, "comm"), encoding="utf-8", errors="replace") as f:
                found.programs.add(f.read().strip())
            with open(os.path.join(d, "cmdline"), "rb") as f:
                argv0 = f.read().split(b"\0")[0].decode("utf-8", "replace")
            if parts := argv0.split():  # a process can set argv[0] to " "
                found.programs.add(os.path.basename(parts[0]))
        except OSError:
            continue
        try:
            with open(os.path.join(d, "cgroup"), encoding="utf-8", errors="replace") as f:
                if unit := _leaf_unit(f.read()):
                    found.units.add(unit)
        except OSError:
            pass
    return found


def is_running(argv: list[str], running: set[str]) -> bool | None:
    program = program_of(argv)
    if not program or os.path.basename(program) in _GENERIC_PROGRAMS:
        return None  # 'python3' or 'bash' is always running; that says nothing about this entry
    base = os.path.basename(program)
    return base in running or base[:15] in running


def unit_escape(text: str) -> str:
    """Escape a name like systemd-escape does inside unit names ('tailscale-systray' ->
    'tailscale\\x2dsystray')."""
    return "".join(c if c.isascii() and (c.isalnum() or c in ":_.")
                   else "".join(f"\\x{b:02x}" for b in c.encode()) for c in text)


def flatpak_id(kf: GLib.KeyFile) -> str | None:
    """The Flatpak app an entry runs (X-Flatpak=, or 'flatpak run <id>')."""
    argv = exec_argv(kf)
    if get_value(kf, "X-Flatpak") or (argv and os.path.basename(argv[0]) == "flatpak"):
        return _flatpak_app(kf, argv)
    return None


def runs_in_units(entry_id: str, flatpak: str | None, units: set[str]) -> bool:
    """Is a process running in a unit started for this entry? GNOME starts apps in
    app-gnome-<id>-<pid>.scope, systemd-run and the autostart generator in app-<id>@<x>.service,
    Flatpak in app-flatpak-<app id>-<n>.scope."""
    stem = re.escape(unit_escape(entry_id.removesuffix(".desktop")))
    patterns = [rf"app-gnome-{stem}-\d+\.scope", rf"app-{stem}@.+\.service"]
    if flatpak:
        patterns.append(rf"app-flatpak-{re.escape(unit_escape(flatpak))}-\d+\.scope")
    pattern = re.compile("|".join(patterns))
    return any(pattern.fullmatch(u) for u in units)


def app_running(entry_id: str, kf: GLib.KeyFile, procs: Processes) -> bool | None:
    """Running if a process runs in the entry's own unit, else by program name (v1)."""
    if runs_in_units(entry_id, flatpak_id(kf), procs.units):
        return True
    return is_running(exec_argv(kf), procs.programs)


# ---------------------------------------------------------------- started at login

SESSION_LAUNCH = "launched by gnome-session-service."
# systemd's "unit started" journal message.
_STARTED_MESSAGE_ID = "39f53479d3a045ac8e11786248231fbf"


def parse_session_launches(text: str) -> set[str]:
    """journalctl JSON lines -> escaped desktop ids that gnome-session started this boot."""
    stems = set()
    for line in (text or "").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        message = record.get("MESSAGE")
        unit = record.get("USER_UNIT") or record.get("UNIT") or ""
        if isinstance(message, str) and message.endswith(SESSION_LAUNCH) and isinstance(unit, str):
            if m := re.fullmatch(r"app-gnome-(.+)-\d+\.scope", unit):
                stems.add(m.group(1))
    return stems


def session_launches(runner) -> set[str] | None:
    """What gnome-session launched at this login, or None when the journal can't be read."""
    out = runner(["journalctl", "--user", "-b", "-o", "json", "--no-pager",
                  f"MESSAGE_ID={_STARTED_MESSAGE_ID}", "--output-fields=MESSAGE,USER_UNIT,UNIT"])
    return None if out is None else parse_session_launches(out)


def started_at_login(entry_id: str, launches: set[str] | None) -> bool | None:
    if launches is None:
        return None
    return unit_escape(entry_id.removesuffix(".desktop")) in launches
