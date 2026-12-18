# SPDX-License-Identifier: GPL-3.0-or-later
"""Adw.Application for Exora."""
import os
import sys
import traceback

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk  # noqa: E402

APP_ID = "io.github.Kryx5.Exora"
VERSION = "1.2.0"
WEBSITE = "https://github.com/Kryx5/Exora"

CSS = """
.icon-tile {
  background-color: alpha(currentColor, 0.08);
  border-radius: 9px;
}
row.highlight {
  background-color: alpha(var(--accent-bg-color), 0.25);
  transition: background-color 300ms;
}
"""


class _UnavailableBackend:
    """Stands in when the real backend can't be imported: every call explains why, so the
    window shows its error page instead of sample data that looks real."""

    warnings: list = []

    def __init__(self, exc: Exception):
        from .core.model import BackendError
        self._error = BackendError(f"The app is not installed correctly ({exc}). "
                                   "Run install.sh again.")

    def __getattr__(self, _name):
        def fail(*_args):
            raise self._error
        return fail


def base_cache_path() -> str:
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(cache, "exora", "base-packages")


def pick_backend():
    """Return (backend, banner text or None). Sample data only with EXORA_FAKE=1."""
    if os.environ.get("EXORA_FAKE") == "1":
        from .core.fake import FakeBackend
        return FakeBackend(), "Showing sample data"
    try:
        from .core.backend import Backend
        return Backend(base_cache=base_cache_path()), None
    except Exception as exc:  # e.g. a half-copied install or a gi version mismatch
        traceback.print_exc()
        return _UnavailableBackend(exc), None


class ExoraApp(Adw.Application):
    def __init__(self, self_test=False, screenshot_dir=None):
        flags = Gio.ApplicationFlags.DEFAULT_FLAGS
        if self_test or screenshot_dir:
            flags |= Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id=APP_ID, flags=flags)
        self.self_test = self_test
        self.screenshot_dir = screenshot_dir
        self.exit_code = 0
        self.window = None

        for name, callback, accels in (
                ("about", self._on_about, []),
                ("shortcuts", self._on_shortcuts, ["<Control>question"]),
                ("quit", lambda *_: self.quit(), ["<Control>q"])):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
            self.set_accels_for_action(f"app.{name}", accels)
        self.set_accels_for_action("win.refresh", ["F5", "<Control>r"])
        self.set_accels_for_action("win.search", ["<Control>f"])
        self.set_accels_for_action("win.add-app", ["<Control>n"])
        self.set_accels_for_action("window.close", ["<Control>w"])

    def do_startup(self):
        Adw.Application.do_startup(self)
        display = Gdk.Display.get_default()
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(display, provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        # Find the app icon when running from the source tree.
        icons = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "data", "icons")
        if os.path.isdir(icons):
            Gtk.IconTheme.get_for_display(display).add_search_path(icons)

    def do_activate(self):
        if self.window is None and self.screenshot_dir:
            from .ui import screenshots
            from .ui.window import MainWindow
            self.window = MainWindow(self, screenshots.sample_backend(), None, persist=False)
            screenshots.prepare_window(self.window)
            screenshots.start_screenshots(self, self.window, self.screenshot_dir)
        if self.window is None:
            from .ui.window import MainWindow
            backend, banner = pick_backend()
            self.window = MainWindow(self, backend, banner, persist=not self.self_test)
            if self.self_test:
                from .ui.selftest import start_self_test
                start_self_test(self, self.window)
        self.window.present()

    def _on_about(self, *_args):
        about = Adw.AboutDialog(
            application_name="Exora", application_icon=APP_ID, version=VERSION,
            developer_name="Kryx5", website=WEBSITE, issue_url=WEBSITE + "/issues",
            license_type=Gtk.License.GPL_3_0,
            comments="Take charge of what starts at login.\n\nA startup manager for GNOME. See "
                     "and choose what starts automatically: apps at login, GNOME Shell "
                     "extensions, services at boot, background programs, and scheduled tasks.")
        about.present(self.get_active_window())
        return about

    def _on_shortcuts(self, *_args):
        dialog = Adw.ShortcutsDialog()
        section = Adw.ShortcutsSection()
        for title, accel in (("Search", "<Control>f"), ("Refresh", "F5"), ("Add app", "<Control>n"),
                             ("Keyboard shortcuts", "<Control>question"),
                             ("Close window", "<Control>w"), ("Quit", "<Control>q")):
            section.add(Adw.ShortcutsItem(title=title, accelerator=accel))
        dialog.add(section)
        dialog.present(self.get_active_window())
        return dialog


def main(argv=None) -> int:
    argv = list(sys.argv if argv is None else argv)
    self_test = "--self-test" in argv
    if self_test:
        argv.remove("--self-test")
    # Developer option: save screenshots of the sample data to a folder, then quit.
    screenshot_dir = None
    if "--screenshots" in argv:
        at = argv.index("--screenshots")
        if at + 1 >= len(argv):
            print("--screenshots needs a folder", file=sys.stderr)
            return 2
        screenshot_dir = os.path.abspath(argv.pop(at + 1))
        argv.pop(at)
    app = ExoraApp(self_test=self_test, screenshot_dir=screenshot_dir)
    if self_test or screenshot_dir:
        from .ui.selftest import install_hooks
        install_hooks(app)
    status = app.run(argv)
    return app.exit_code if self_test or screenshot_dir else status
