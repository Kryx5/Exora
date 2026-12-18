# SPDX-License-Identifier: GPL-3.0-or-later
"""Test helpers: a fake command runner and temporary XDG directories."""
import os
import tempfile
import textwrap

from exora.core.autostart import Dirs

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


class FakeRunner:
    """Answers argv by longest matching prefix. Unknown commands return None (= failed)."""

    def __init__(self, answers: dict[tuple, object] | None = None):
        self.answers = answers or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        best = None
        for prefix, answer in self.answers.items():
            if tuple(argv[:len(prefix)]) == prefix and (best is None or len(prefix) > len(best[0])):
                best = (prefix, answer)
        if best is None:
            return None
        answer = best[1]
        if isinstance(answer, Exception):
            raise answer
        return answer(argv) if callable(answer) else answer


class TempXdg:
    """A throwaway home with user/system autostart and application dirs."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="exora-test-")
        root = self._tmp.name
        self.root = root
        self.home = os.path.join(root, "home")
        self.config_home = os.path.join(self.home, ".config")
        self.sys_config = os.path.join(root, "etc", "xdg")
        self.data_home = os.path.join(self.home, ".local", "share")
        self.sys_data = os.path.join(root, "usr", "share")
        for d in (self.user_autostart, self.system_autostart,
                  os.path.join(self.data_home, "applications"),
                  os.path.join(self.sys_data, "applications")):
            os.makedirs(d)
        self.dirs = Dirs(config_home=self.config_home,
                         config_dirs=(os.path.join(root, "etc", "xdg", "missing"), self.sys_config),
                         data_home=self.data_home, data_dirs=(self.sys_data,),
                         desktops=("ubuntu", "gnome"))

    @property
    def user_autostart(self):
        return os.path.join(self.config_home, "autostart")

    @property
    def system_autostart(self):
        return os.path.join(self.sys_config, "autostart")

    def write(self, directory: str, name: str, body: str) -> str:
        path = os.path.join(directory, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(body).lstrip())
        return path

    def read(self, directory: str, name: str) -> str:
        with open(os.path.join(directory, name), encoding="utf-8") as f:
            return f.read()

    def cleanup(self):
        self._tmp.cleanup()


def packed(d: dict) -> dict:
    """A python dict as {key: GLib.Variant} for an a{sv}, typed like GNOME Shell packs it."""
    from gi.repository import GLib

    def pack(v):
        if isinstance(v, bool):
            return GLib.Variant("b", v)
        if isinstance(v, (int, float)):
            return GLib.Variant("d", float(v))
        if isinstance(v, str):
            return GLib.Variant("s", v)
        if isinstance(v, (list, tuple)):
            return GLib.Variant("av", [pack(x) for x in v])
        return GLib.Variant("a{sv}", packed(v))
    return {k: pack(v) for k, v in d.items()}


class FakeShell:
    """GNOME Shell's extensions D-Bus API in memory, seeded from ListExtensions output captured
    with gdbus. Records every call as (method, unpacked args, interface)."""

    def __init__(self, text: str | None = None, user_enabled: bool = True, version: str = "50.1"):
        from gi.repository import GLib
        (self.exts,) = GLib.Variant.parse(None, (text or fixture("shell-extensions.txt")).strip(),
                                          None, None).unpack()
        self.user_enabled = user_enabled
        self.version = version
        self.errors: dict[str, list[str]] = {}
        self.reply = True        # what EnableExtension/DisableExtension answer
        self.error = None        # raised by every call when set
        self.calls: list[tuple] = []

    def __call__(self, method, params=None, reply_type=None, interface="org.gnome.Shell.Extensions"):
        from gi.repository import GLib
        args = params.unpack() if params is not None else ()
        self.calls.append((method, args, interface))
        if self.error:
            raise self.error
        if method == "ListExtensions":
            return GLib.Variant("(a{sa{sv}})", ({u: packed(i) for u, i in self.exts.items()},))
        if method == "GetAll":
            return GLib.Variant("(a{sv})", (packed({"ShellVersion": self.version,
                                                    "UserExtensionsEnabled": self.user_enabled}),))
        if method == "GetExtensionInfo":
            return GLib.Variant("(a{sv})", (packed(self.exts.get(args[0], {})),))
        if method == "GetExtensionErrors":
            return GLib.Variant("(as)", (self.errors.get(args[0], []),))
        if method in ("EnableExtension", "DisableExtension"):
            on = method == "EnableExtension"
            if self.reply and args[0] in self.exts:
                self.exts[args[0]].update(enabled=on, state=1.0 if on else 2.0)
            return GLib.Variant("(b)", (self.reply and args[0] in self.exts,))
        if method == "Set":
            self.user_enabled = args[2]
            return None
        if method == "OpenExtensionPrefs":
            return None
        raise AssertionError(f"unexpected Shell call {method}")


class FakeSubscribe:
    """Stands in for extensions.subscribe: keeps the callbacks so a test can fire them."""

    def __init__(self):
        self.on_state = self.on_user_enabled = None
        self.stopped = False

    def __call__(self, on_state, on_user_enabled):
        self.on_state, self.on_user_enabled = on_state, on_user_enabled
        return lambda: setattr(self, "stopped", True)
