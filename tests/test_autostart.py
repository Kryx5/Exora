# SPDX-License-Identifier: GPL-3.0-or-later
import os
import tempfile
import unittest
from unittest import mock

import gi

from exora.core import autostart
from exora.core.model import AppChoice, BackendError
from tests.helpers import FakeRunner, TempXdg, fixture

SYSTEM_ENTRY = """
    [Desktop Entry]
    # a comment that must survive
    Type=Application
    Name=Update Notifier
    Name[de]=Aktualisierungsbenachrichtigung
    Comment=Check for updates
    Exec=/bin/true --flag %U
    X-Unknown-Key=keep me
"""


class XdgCase(unittest.TestCase):
    def setUp(self):
        self.x = TempXdg()
        self.addCleanup(self.x.cleanup)
        self.dirs = self.x.dirs

    def entries(self):
        return {e.id: e for e in autostart.scan(self.dirs)}


class ScanTest(XdgCase):
    def test_user_dir_overrides_system_by_filename(self):
        self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        self.x.write(self.x.user_autostart, "a.desktop", "[Desktop Entry]\nType=Application\n"
                                                          "Name=Mine\nExec=/bin/true\n")
        self.x.write(self.x.system_autostart, "b.desktop", SYSTEM_ENTRY)
        e = self.entries()
        self.assertEqual(autostart.name_of(e["a.desktop"].kf, ""), "Mine")
        self.assertTrue(e["a.desktop"].is_user)
        self.assertFalse(e["a.desktop"].is_override)  # not our marker: the user's own copy
        self.assertEqual(e["a.desktop"].system_path,
                         os.path.join(self.x.system_autostart, "a.desktop"))
        self.assertFalse(e["b.desktop"].is_user)

    def test_skips_non_applications_and_garbage(self):
        self.x.write(self.x.system_autostart, "link.desktop", "[Desktop Entry]\nType=Link\nName=x\n")
        self.x.write(self.x.system_autostart, "junk.desktop", "not a key file")
        self.x.write(self.x.system_autostart, "readme.txt", "x")
        self.assertEqual(self.entries(), {})

    def test_enabled_hidden_and_desktop_filters(self):
        self.x.write(self.x.system_autostart, "hidden.desktop",
                     "[Desktop Entry]\nType=Application\nName=H\nExec=/bin/true\nHidden=true\n")
        self.x.write(self.x.system_autostart, "off.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=O\nExec=/bin/true\nX-GNOME-Autostart-enabled=false\n")
        self.x.write(self.x.system_autostart, "kde.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=K\nExec=/bin/true\nOnlyShowIn=KDE;\n")
        self.x.write(self.x.system_autostart, "notgnome.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=N\nExec=/bin/true\nNotShowIn=GNOME;\n")
        self.x.write(self.x.system_autostart, "gnome.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=G\nExec=/bin/true\nOnlyShowIn=GNOME;Unity;\n")
        e = self.entries()
        self.assertFalse(autostart.is_enabled(e["hidden.desktop"].kf))
        self.assertFalse(autostart.is_enabled(e["off.desktop"].kf))
        self.assertTrue(autostart.is_enabled(e["kde.desktop"].kf))
        desk = self.dirs.desktops
        self.assertTrue(autostart.not_for_desktop(e["kde.desktop"].kf, desk))
        self.assertTrue(autostart.not_for_desktop(e["notgnome.desktop"].kf, desk))
        self.assertFalse(autostart.not_for_desktop(e["gnome.desktop"].kf, desk))

    def test_localized_name(self):
        self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        kf = self.entries()["a.desktop"].kf
        self.assertEqual(kf.get_locale_string("Desktop Entry", "Name", "de"),
                         "Aktualisierungsbenachrichtigung")
        self.assertEqual(autostart.name_of(kf, "x"), "Update Notifier")  # C/en locale in tests
        self.assertEqual(autostart.description_of(kf), "Check for updates")


class ExecTest(XdgCase):
    def kf(self, body):
        return autostart.load_keyfile(self.x.write(self.x.system_autostart, "t.desktop",
                                                   "[Desktop Entry]\nType=Application\nName=T\n" + body))

    def test_exec_argv_strips_field_codes(self):
        self.assertEqual(autostart.exec_argv(self.kf('Exec=foo --x "a b" %U 100%%\n')),
                         ["foo", "--x", "a b", "100%"])

    def test_program_of(self):
        p = autostart.program_of
        self.assertEqual(p(["/usr/bin/anydesk", "--tray"]), "/usr/bin/anydesk")
        self.assertEqual(p(["bash", "-c", "input-remapper-control --command stop-all && x"]),
                         "input-remapper-control")
        self.assertEqual(p(["env", "FOO=1", "prog"]), "prog")
        self.assertEqual(p(["sh", "-c", "exec FOO=1 prog --y"]), "prog")
        self.assertEqual(p(["sh", "-c", "cd /tmp && prog"]), "prog")
        self.assertIsNone(p(["sh", "-c", "if true; then prog; fi"]))
        # env options that take a value, combined shell flags, the usual delayed start
        self.assertEqual(p(["env", "-u", "WAYLAND_DISPLAY", "/usr/bin/calc"]), "/usr/bin/calc")
        self.assertEqual(p(["env", "-C", "/tmp", "prog"]), "prog")
        self.assertEqual(p(["env", "--unset=X", "-S", "prog --a", "b"]), "prog")
        self.assertEqual(p(["bash", "-lc", "foo --x"]), "foo")
        self.assertEqual(p(["sh", "-c", "sleep 5; exec app"]), "app")
        self.assertEqual(p(["sh", "-c", "~/bin/sync.sh"]), os.path.expanduser("~/bin/sync.sh"))
        # NAME=value only means something inside a shell; GNOME runs Exec without one.
        self.assertEqual(p(["FOO=1", "/usr/bin/true"]), "FOO=1")
        self.assertEqual(p(["flatpak", "run", "--command=eyedropper", "com.x.Eye"]), "eyedropper")
        self.assertIsNone(p(["flatpak", "run", "com.x.Eye"]))
        self.assertIsNone(p([]))

    def test_broken(self):
        r = lambda body: autostart.broken_reason(self.kf(body), self.dirs)  # noqa: E731
        self.assertIsNone(r("Exec=/bin/true\n"))
        self.assertIsNone(r("Exec=sh -c true\n"))
        self.assertIn("not installed", r("Exec=/nonexistent/prog\n"))
        self.assertIn("not installed", r("Exec=no-such-program-xyz --a\n"))
        self.assertIn("not installed", r("Exec=/bin/true\nTryExec=no-such-program-xyz\n"))
        # The input-remapper case: the shell exists but the program it runs does not.
        self.assertIn("input-remapper-control",
                      r('Exec=bash -c "input-remapper-control --command stop-all"\n'))
        self.assertIn("Flatpak", r("Exec=flatpak run --command=x com.example.Gone\n"
                                   "X-Flatpak=com.example.Gone\n"))
        os.makedirs(os.path.join(self.x.data_home, "flatpak", "app", "com.example.Here"))
        self.assertIsNone(r("Exec=flatpak run com.example.Here\n"))
        self.assertEqual(r(""), "No command to run")
        self.assertIn("quotes", r('Exec=/bin/true "oops\n'))
        self.assertIn("not installed", r("Exec=env -u WAYLAND_DISPLAY no-such-program-xyz\n"))
        self.assertIsNone(r("Exec=env -u WAYLAND_DISPLAY /bin/true\n"))
        # './run.sh' is relative to the script's 'cd': can't be checked, so not flagged.
        self.assertIsNone(r('Exec=bash -c "cd /nonexistent && ./run.sh"\n'))
        no_type = autostart.load_keyfile(self.x.write(self.x.system_autostart, "n.desktop",
                                                      "[Desktop Entry]\nExec=/bin/true\n"))
        self.assertIn("Type=Application", autostart.broken_reason(no_type, self.dirs))

    def test_session_skip_reason(self):
        self.assertIsNone(autostart.session_skip_reason(self.kf("Exec=/bin/true\n")))
        for key in ("X-systemd-skip=true", "X-GNOME-HiddenUnderSystemd=true",
                    "X-GNOME-Autostart-Phase=Initialization"):
            self.assertIsNotNone(autostart.session_skip_reason(self.kf(f"Exec=/bin/true\n{key}\n")))


class ChangeTest(XdgCase):
    def test_disable_and_enable_user_entry_in_place(self):
        self.x.write(self.x.user_autostart, "mine.desktop", "[Desktop Entry]\n# keep\nType=Application\n"
                     "Name=Mine\nName[fr]=Le mien\nExec=/bin/true\nX-Custom=1\n")
        autostart.set_entry_enabled(self.dirs, "mine.desktop", False)
        text = self.x.read(self.x.user_autostart, "mine.desktop")
        self.assertIn("X-GNOME-Autostart-enabled=false", text)
        for kept in ("# keep", "Name[fr]=Le mien", "X-Custom=1"):
            self.assertIn(kept, text)
        autostart.set_entry_enabled(self.dirs, "mine.desktop", True)
        self.assertIn("X-GNOME-Autostart-enabled=true",
                      self.x.read(self.x.user_autostart, "mine.desktop"))
        self.assertNotIn(autostart.OVERRIDE_MARK, self.x.read(self.x.user_autostart, "mine.desktop"))

    def test_disable_system_entry_writes_marked_override_then_enable_removes_it(self):
        sys_path = self.x.write(self.x.system_autostart, "upd.desktop", SYSTEM_ENTRY)
        with open(sys_path) as f:
            original = f.read()
        autostart.set_entry_enabled(self.dirs, "upd.desktop", False)
        override = self.x.read(self.x.user_autostart, "upd.desktop")
        self.assertIn("X-GNOME-Autostart-enabled=false", override)
        self.assertIn(autostart.OVERRIDE_MARK + "=true", override)
        for kept in ("# a comment that must survive", "Name[de]=Aktualisierungsbenachrichtigung",
                     "X-Unknown-Key=keep me", "Exec=/bin/true --flag %U"):
            self.assertIn(kept, override)
        e = self.entries()["upd.desktop"]
        self.assertTrue(e.is_override)
        self.assertFalse(autostart.is_enabled(e.kf))
        autostart.set_entry_enabled(self.dirs, "upd.desktop", True)
        self.assertFalse(os.path.exists(os.path.join(self.x.user_autostart, "upd.desktop")))
        with open(sys_path) as f:
            self.assertEqual(f.read(), original)  # system file never touched

    def test_enable_override_kept_when_system_entry_is_off(self):
        self.x.write(self.x.system_autostart, "off.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=O\nExec=/bin/true\nHidden=true\n")
        autostart.set_entry_enabled(self.dirs, "off.desktop", True)
        e = self.entries()["off.desktop"]
        self.assertTrue(e.is_override and autostart.is_enabled(e.kf))
        autostart.set_entry_enabled(self.dirs, "off.desktop", False)
        self.assertFalse(autostart.is_enabled(self.entries()["off.desktop"].kf))

    def test_stale_override_is_removed_after_a_package_update(self):
        sys_path = self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        autostart.set_entry_enabled(self.dirs, "a.desktop", False)
        with open(sys_path, "w") as f:
            f.write(SYSTEM_ENTRY.replace("--flag", "--new-flag"))
        autostart.set_entry_enabled(self.dirs, "a.desktop", True)
        self.assertFalse(os.path.exists(os.path.join(self.x.user_autostart, "a.desktop")))
        self.assertIn("--new-flag", autostart.get_value(self.entries()["a.desktop"].kf, "Exec"))

    def test_users_own_copy_of_a_system_entry_is_edited_in_place(self):
        self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        path = self.x.write(self.x.user_autostart, "a.desktop", SYSTEM_ENTRY + "X-Mine=1\n"
                            "X-GNOME-Autostart-enabled=false\n")
        autostart.set_entry_enabled(self.dirs, "a.desktop", True)
        self.assertIn("X-Mine=1", self.x.read(self.x.user_autostart, "a.desktop"))
        self.assertTrue(autostart.is_enabled(autostart.load_keyfile(path)))

    def test_hidden_stub_is_merged_with_the_system_entry(self):
        """~/.config/autostart/a.desktop with only Hidden=true: the usual way to hide an entry."""
        self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        self.x.write(self.x.user_autostart, "a.desktop", "[Desktop Entry]\nHidden=true\n")
        e = self.entries()["a.desktop"]
        self.assertTrue(e.is_user and e.is_stub)
        self.assertEqual(autostart.name_of(e.kf, ""), "Update Notifier")
        self.assertFalse(autostart.is_enabled(e.kf))
        self.assertIsNone(autostart.broken_reason(e.kf, self.dirs))
        autostart.set_entry_enabled(self.dirs, "a.desktop", True)
        self.assertFalse(os.path.exists(os.path.join(self.x.user_autostart, "a.desktop")))
        # A stub with other changes becomes a full, marked copy that GNOME can run.
        self.x.write(self.x.user_autostart, "a.desktop", "[Desktop Entry]\nHidden=true\n"
                     "X-GNOME-Autostart-Delay=10\n")
        autostart.set_entry_enabled(self.dirs, "a.desktop", True)
        text = self.x.read(self.x.user_autostart, "a.desktop")
        for kept in ("Type=Application", "Exec=/bin/true --flag %U", "X-GNOME-Autostart-Delay=10",
                     autostart.OVERRIDE_MARK + "=true"):
            self.assertIn(kept, text)

    def test_legacy_override_mark_is_still_ours(self):
        """Overrides written while the app was called Startup carry X-Startup-App-Override."""
        self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        self.x.write(self.x.user_autostart, "a.desktop", SYSTEM_ENTRY
                     + "X-GNOME-Autostart-enabled=false\nX-Startup-App-Override=true\n")
        e = self.entries()["a.desktop"]
        self.assertTrue(e.is_override)
        self.assertFalse(autostart.is_enabled(e.kf))
        autostart.set_entry_enabled(self.dirs, "a.desktop", True)
        self.assertFalse(os.path.exists(os.path.join(self.x.user_autostart, "a.desktop")))

    def test_legacy_override_of_a_changed_system_entry_is_removed_when_on(self):
        sys_path = self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        self.x.write(self.x.user_autostart, "a.desktop", SYSTEM_ENTRY
                     + "X-GNOME-Autostart-enabled=false\nX-Startup-App-Override=true\n")
        with open(sys_path, "w") as f:
            f.write(SYSTEM_ENTRY.replace("--flag", "--new-flag"))
        autostart.set_entry_enabled(self.dirs, "a.desktop", True)
        self.assertFalse(os.path.exists(os.path.join(self.x.user_autostart, "a.desktop")))

    def test_legacy_override_that_is_kept_gets_the_new_mark(self):
        self.x.write(self.x.system_autostart, "off.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=O\nExec=/bin/true\nHidden=true\n")
        self.x.write(self.x.user_autostart, "off.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=O\nExec=/bin/true\nHidden=false\nX-Startup-App-Override=true\n")
        self.assertTrue(self.entries()["off.desktop"].is_override)
        autostart.set_entry_enabled(self.dirs, "off.desktop", False)
        text = self.x.read(self.x.user_autostart, "off.desktop")
        self.assertIn(autostart.OVERRIDE_MARK + "=true", text)
        self.assertNotIn("X-Startup-App-Override", text)
        e = self.entries()["off.desktop"]
        self.assertTrue(e.is_override)
        self.assertFalse(autostart.is_enabled(e.kf))

    def test_legacy_added_entry_is_rewritten_with_the_new_mark(self):
        self.x.write(self.x.user_autostart, "old.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=Old\nExec=/bin/true\nX-GNOME-Autostart-enabled=true\n"
                     "X-Startup-App-Added=true\n")
        e = self.entries()["old.desktop"]
        self.assertTrue(e.is_user and autostart.is_enabled(e.kf))
        self.assertFalse(e.is_override)
        autostart.set_entry_enabled(self.dirs, "old.desktop", False)
        text = self.x.read(self.x.user_autostart, "old.desktop")
        self.assertIn(autostart.ADDED_MARK + "=true", text)
        self.assertNotIn("X-Startup-App-Added", text)
        self.assertFalse(autostart.is_enabled(self.entries()["old.desktop"].kf))

    def test_new_marks_are_written(self):
        self.assertEqual((autostart.OVERRIDE_MARK, autostart.ADDED_MARK),
                         ("X-Exora-Override", "X-Exora-Added"))

    def test_unreadable_user_file_falls_back_to_the_system_entry(self):
        self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        self.x.write(self.x.user_autostart, "a.desktop", "garbage line\n[Desktop Entry]\n")
        e = self.entries()["a.desktop"]
        self.assertFalse(e.is_user)
        self.assertEqual(autostart.name_of(e.kf, ""), "Update Notifier")

    def test_write_follows_a_link_to_the_users_own_file(self):
        target = self.x.write(os.path.join(self.x.home, "dotfiles"), "dot.desktop",
                              "[Desktop Entry]\nType=Application\nName=D\nExec=/bin/true\n")
        link = os.path.join(self.x.user_autostart, "dot.desktop")
        os.symlink(target, link)
        autostart.set_entry_enabled(self.dirs, "dot.desktop", False)
        self.assertTrue(os.path.islink(link))
        with open(target) as f:
            self.assertIn("X-GNOME-Autostart-enabled=false", f.read())

    def test_booleans_are_read_like_glib(self):
        """GNOME reads these keys with GLib: true/1 and false/0, case-sensitive."""
        def on(body):
            path = self.x.write(self.x.system_autostart, "t.desktop",
                                "[Desktop Entry]\nType=Application\nName=T\n" + body)
            return autostart.is_enabled(autostart.load_keyfile(path))
        self.assertFalse(on("Hidden=1\n"))
        self.assertFalse(on("X-GNOME-Autostart-enabled=0\n"))
        self.assertTrue(on("Hidden=TRUE\n"))       # GLib can't read it, so it is not hidden
        self.assertTrue(on("Hidden=0\nX-GNOME-Autostart-enabled=1\n"))
        self.x.write(self.x.user_autostart, "h.desktop",
                     "[Desktop Entry]\nType=Application\nName=H\nExec=/bin/true\nHidden=1\n")
        self.assertFalse(autostart.is_enabled(self.entries()["h.desktop"].kf))
        autostart.set_entry_enabled(self.dirs, "h.desktop", True)
        self.assertTrue(autostart.is_enabled(self.entries()["h.desktop"].kf))
        self.assertIn("Hidden=false", self.x.read(self.x.user_autostart, "h.desktop"))

    def test_a_link_to_a_file_that_is_not_yours_becomes_a_copy(self):
        """'ln -s /usr/share/applications/x.desktop ~/.config/autostart/' is a common way in."""
        target = self.x.write(os.path.join(self.x.sys_data, "applications"), "app.desktop",
                              "[Desktop Entry]\nType=Application\nName=A\nExec=/bin/true\n")
        link = os.path.join(self.x.user_autostart, "app.desktop")
        os.symlink(target, link)
        with mock.patch("os.getuid", return_value=os.getuid() + 1):  # as if root owned target
            autostart.set_entry_enabled(self.dirs, "app.desktop", False)
        self.assertFalse(os.path.islink(link))
        self.assertIn("X-GNOME-Autostart-enabled=false", self.x.read(self.x.user_autostart,
                                                                     "app.desktop"))
        self.assertNotIn("Autostart-enabled", self.x.read(os.path.dirname(target), "app.desktop"))
        self.assertFalse(autostart.is_enabled(self.entries()["app.desktop"].kf))

    def test_a_user_file_scan_cannot_use_is_never_overwritten(self):
        self.x.write(self.x.system_autostart, "a.desktop", SYSTEM_ENTRY)
        mine = "[Desktop Entry]\nType=Application\nExec=my-custom --flag\nstray line\n"
        self.x.write(self.x.user_autostart, "a.desktop", mine)
        self.x.write(self.x.user_autostart, "foo.desktop", mine)
        self.assertFalse(self.entries()["a.desktop"].is_user)
        with self.assertRaises(BackendError):
            autostart.set_entry_enabled(self.dirs, "a.desktop", False)
        src = self.x.write(os.path.join(self.x.sys_data, "applications"), "foo.desktop",
                           "[Desktop Entry]\nType=Application\nName=Foo\nExec=/bin/true\n")
        with self.assertRaises(BackendError):
            autostart.add_app(self.dirs, AppChoice(id="foo.desktop", name="Foo", icon=None, path=src))
        for name in ("a.desktop", "foo.desktop"):
            self.assertEqual(self.x.read(self.x.user_autostart, name), mine)

    def test_bytes_that_are_not_utf8(self):
        """An old Latin-1 translation must not break the scan or leave an entry stuck off."""
        with open(os.path.join(self.x.system_autostart, "lat.desktop"), "wb") as f:
            f.write(b"[Desktop Entry]\nType=Application\nName=Lat\nComment[de]=Schlie\xdfen\n"
                    b"Exec=/bin/true\n")
        self.x.write(self.x.system_autostart, "other.desktop", SYSTEM_ENTRY)
        autostart.set_entry_enabled(self.dirs, "lat.desktop", False)
        self.assertFalse(autostart.is_enabled(self.entries()["lat.desktop"].kf))
        autostart.set_entry_enabled(self.dirs, "lat.desktop", True)
        self.assertFalse(os.path.exists(os.path.join(self.x.user_autostart, "lat.desktop")))
        # A Hidden=true stub with a stray byte, shadowing a system entry.
        with open(os.path.join(self.x.user_autostart, "other.desktop"), "wb") as f:
            f.write(b"[Desktop Entry]\nHidden=true\nComment[fr]=caf\xe9\n")
        entries = self.entries()
        self.assertEqual(set(entries), {"lat.desktop", "other.desktop"})
        self.assertFalse(autostart.is_enabled(entries["other.desktop"].kf))

    def test_missing_entry(self):
        with self.assertRaises(BackendError):
            autostart.set_entry_enabled(self.dirs, "nope.desktop", False)

    def test_add_app(self):
        src = self.x.write(os.path.join(self.x.sys_data, "applications"), "org.x.App.desktop",
                           "[Desktop Entry]\nType=Application\nName=App\nExec=/bin/true\n"
                           "Icon=org.x.App\nX-GNOME-Autostart-enabled=false\n")
        choice = AppChoice(id="org.x.App.desktop", name="App", icon="org.x.App", path=src)
        entry_id = autostart.add_app(self.dirs, choice)
        text = self.x.read(self.x.user_autostart, entry_id)
        self.assertIn(autostart.ADDED_MARK + "=true", text)
        self.assertIn("X-GNOME-Autostart-enabled=true", text)
        with self.assertRaises(BackendError):
            autostart.add_app(self.dirs, choice)  # already starts
        autostart.set_entry_enabled(self.dirs, entry_id, False)
        autostart.add_app(self.dirs, choice)       # re-enables instead of failing
        self.assertTrue(autostart.is_enabled(self.entries()[entry_id].kf))

    def test_add_app_with_the_name_of_a_system_entry_turns_that_entry_on(self):
        self.x.write(self.x.system_autostart, "org.x.App.desktop", "[Desktop Entry]\n"
                     "Type=Application\nName=App\nExec=/bin/true --autostart\nHidden=true\n")
        src = self.x.write(os.path.join(self.x.sys_data, "applications"), "org.x.App.desktop",
                           "[Desktop Entry]\nType=Application\nName=App\nExec=/bin/true\n")
        autostart.add_app(self.dirs, AppChoice(id="org.x.App.desktop", name="App", icon=None,
                                               path=src))
        e = self.entries()["org.x.App.desktop"]
        self.assertTrue(e.is_override and autostart.is_enabled(e.kf))
        self.assertEqual(autostart.get_value(e.kf, "Exec"), "/bin/true --autostart")

    def test_add_command(self):
        a = autostart.add_command(self.dirs, "My Script!", 'sh -c "echo 50% > /tmp/x"', "does things")
        b = autostart.add_command(self.dirs, "My Script!", "/bin/true")
        self.assertEqual((a, b), ("my-script.desktop", "my-script-2.desktop"))
        kf = self.entries()[a].kf
        self.assertEqual(autostart.exec_argv(kf), ["sh", "-c", "echo 50% > /tmp/x"])
        self.assertEqual(autostart.description_of(kf), "does things")
        for name, cmd in (("", "/bin/true"), ("x", ""), ("x", 'unterminated "quote'),
                          ("x", "no-such-program-xyz --a")):
            with self.assertRaises(BackendError):
                autostart.add_command(self.dirs, name, cmd)

    def test_add_command_never_replaces_a_system_entry(self):
        self.x.write(self.x.system_autostart, "gnome-keyring-secrets.desktop", SYSTEM_ENTRY)
        entry_id = autostart.add_command(self.dirs, "gnome keyring secrets", "/bin/true")
        self.assertEqual(entry_id, "gnome-keyring-secrets-2.desktop")

    def test_command_that_cds_first_is_accepted(self):
        self.assertTrue(autostart.command_exec("cd /usr/bin && ./true").startswith("sh -c "))
        self.assertTrue(autostart.command_exec("cd ~/.local/bin && ./shottool-start"))
        with self.assertRaises(BackendError):
            autostart.command_exec("no-such-program-xyz --x")
        with self.assertRaises(BackendError):
            autostart.command_exec("cd /tmp && no-such-program-xyz")

    def test_shell_syntax_is_wrapped_in_sh(self):
        """GNOME runs Exec without a shell (g_shell_parse_argv), so ~, $X, &&, > need sh -c."""
        gi.require_version("GioUnix", "2.0")
        from gi.repository import GioUnix
        cases = {"FOO=1 /bin/true": "/bin/true", "cd /tmp && /bin/true": "/bin/true",
                 "/bin/true > /tmp/log 2>&1": "/bin/true", "/bin/echo $HOME/x 50%": "/bin/echo",
                 "/bin/true 'a b'": "/bin/true"}
        for n, (cmd, program) in enumerate(cases.items()):
            entry_id = autostart.add_command(self.dirs, f"c{n}", cmd)
            path = os.path.join(self.x.user_autostart, entry_id)
            kf = autostart.load_keyfile(path)
            argv = autostart.exec_argv(kf)
            if any(c in cmd for c in "$&>="):
                self.assertEqual(argv, ["sh", "-c", cmd], cmd)
            else:
                self.assertEqual(argv, ["/bin/true", "a b"])
            self.assertEqual(autostart.program_of(argv), program)
            self.assertIsNone(autostart.broken_reason(kf, self.dirs))
            self.assertIsNotNone(GioUnix.DesktopAppInfo.new_from_filename(path), cmd)


class AppsAndIconsTest(XdgCase):
    def setUp(self):
        super().setUp()
        apps = os.path.join(self.x.sys_data, "applications")
        self.x.write(apps, "anydesk.desktop", "[Desktop Entry]\nType=Application\nName=AnyDesk\n"
                     "Exec=/usr/bin/anydesk %u\nIcon=anydesk\n")
        self.x.write(apps, "zz.desktop", "[Desktop Entry]\nType=Application\nName=aardvark\n"
                     "Exec=/bin/true\nIcon=zz\n")
        self.x.write(apps, "hidden.desktop", "[Desktop Entry]\nType=Application\nName=H\n"
                     "Exec=/bin/true\nNoDisplay=true\n")
        self.x.write(apps, "kde.desktop", "[Desktop Entry]\nType=Application\nName=K\n"
                     "Exec=/bin/true\nOnlyShowIn=KDE;\n")
        self.x.write(apps, "gone.desktop", "[Desktop Entry]\nType=Application\nName=G\n"
                     "Exec=/bin/true\nTryExec=no-such-program-xyz\n")
        self.x.write(os.path.join(self.x.data_home, "applications"), "zz.desktop",
                     "[Desktop Entry]\nType=Application\nName=Zed (mine)\nExec=/bin/true\n")
        self.x.write(os.path.join(self.x.data_home, "applications"), "tailscale-ui.desktop",
                     "[Desktop Entry]\nType=Application\nName=TS\nExec=/usr/bin/tailscale up\n"
                     "Icon=tailscale\n")
        for name in ("anydesk.svg", "tailscale.png"):
            self.x.write(os.path.join(self.x.sys_data, "icons", "hicolor", "scalable", "apps"), name, "x")

    def test_list_installed_apps(self):
        apps = autostart.list_installed_apps(self.dirs)
        self.assertEqual([a.id for a in apps], ["anydesk.desktop", "tailscale-ui.desktop",
                                                "zz.desktop"])
        self.assertEqual(apps[-1].name, "Zed (mine)")  # data home wins over data dirs

    def test_icon_lookup(self):
        index = autostart.IconIndex(self.dirs, autostart.scan_applications(self.dirs))
        self.assertEqual(index.lookup("anydesk.service", "/usr/bin/anydesk"), "anydesk")
        self.assertEqual(index.lookup("tailscaled.service", "/usr/sbin/tailscaled"), "tailscale")
        self.assertIsNone(index.lookup("pipewire.service", "/usr/bin/pipewire"))
        # A matching desktop file whose icon is not installed gives no icon.
        self.x.write(os.path.join(self.x.sys_data, "applications"), "keyd.desktop",
                     "[Desktop Entry]\nType=Application\nName=keyd\nExec=keyd\nIcon=keyd\n")
        index = autostart.IconIndex(self.dirs, autostart.scan_applications(self.dirs))
        self.assertIsNone(index.lookup("keyd.service", "/usr/bin/keyd"))


class RunningTest(unittest.TestCase):
    def test_running_programs_from_proc(self):
        with tempfile.TemporaryDirectory() as proc:
            for pid, comm, cmdline in (("10", "anydesk", b"/usr/bin/anydesk\0--tray\0"),
                                       ("11", "run-sync.sh", b"/bin/bash\0/x/run-sync.sh\0"),
                                       ("12", "a-very-long-pro", b"/opt/a-very-long-program-name\0")):
                os.makedirs(os.path.join(proc, pid))
                with open(os.path.join(proc, pid, "comm"), "w") as f:
                    f.write(comm + "\n")
                with open(os.path.join(proc, pid, "cmdline"), "wb") as f:
                    f.write(cmdline)
            os.makedirs(os.path.join(proc, "self"))
            names = autostart.scan_processes(proc).programs
        self.assertTrue({"anydesk", "run-sync.sh", "bash"} <= names)
        self.assertTrue(autostart.is_running(["/usr/bin/anydesk", "--tray"], names))
        self.assertTrue(autostart.is_running(["/home/u/run-sync.sh"], names))
        self.assertTrue(autostart.is_running(["a-very-long-program-name"], names))  # comm is cut
        self.assertFalse(autostart.is_running(["rustdesk"], names))
        self.assertFalse(autostart.is_running(["sh", "-c", "cd / && x"], names))
        self.assertTrue(autostart.is_running(["sh", "-c", "sleep 5; exec anydesk"], names))
        # The interpreter is always running, which says nothing about this entry.
        self.assertIsNone(autostart.is_running(["bash", "-lc", "bash"], names | {"python3"}))
        self.assertIsNone(autostart.is_running(["python3", "/x/app.py"], names | {"python3"}))

    def test_blank_argv0(self):
        """Any process can set argv[0] to ' ' (exec -a ' ')."""
        with tempfile.TemporaryDirectory() as proc:
            os.makedirs(os.path.join(proc, "10"))
            with open(os.path.join(proc, "10", "comm"), "w") as f:
                f.write("sleep\n")
            with open(os.path.join(proc, "10", "cmdline"), "wb") as f:
                f.write(b" \x00100\x00")
            self.assertEqual(autostart.scan_processes(proc).programs, {"sleep"})

    def test_missing_proc(self):
        self.assertEqual(autostart.scan_processes("/nonexistent"), autostart.Processes(set(), set()))

    def test_cgroup_units_from_proc(self):
        lines = fixture("proc-cgroup.txt").splitlines()
        with tempfile.TemporaryDirectory() as proc:
            for pid, line in zip(("10", "11", "12", "13"), [*lines, "garbage"]):
                os.makedirs(os.path.join(proc, pid))
                for name, text in (("comm", "x\n"), ("cmdline", "x\0"), ("cgroup", line + "\n")):
                    with open(os.path.join(proc, pid, name), "w") as f:
                        f.write(text)
            units = autostart.scan_processes(proc).units
        self.assertEqual(units, {"app-gnome-tailscale\\x2dsystray-5563.scope",
                                 "app-shottool@run1796160572.service",
                                 "shottool-copy-on-save.service"})

    def test_unit_escape(self):
        self.assertEqual(autostart.unit_escape("tailscale-systray"), "tailscale\\x2dsystray")
        self.assertEqual(autostart.unit_escape("com.github.finefindus.eyedropper"),
                         "com.github.finefindus.eyedropper")
        self.assertEqual(autostart.unit_escape("a b+é"), "a\\x20b\\x2b\\xc3\\xa9")

    def test_runs_in_units(self):
        units = {"app-gnome-tailscale\\x2dsystray-5563.scope", "app-shottool@run1796160572.service",
                 "app-flatpak-com.github.finefindus.eyedropper-3131487662.scope"}
        self.assertTrue(autostart.runs_in_units("tailscale-systray.desktop", None, units))
        # The wrapper in shottool.desktop exits; ShotTool runs on in its systemd-run service.
        self.assertTrue(autostart.runs_in_units("shottool.desktop", None, units))
        self.assertTrue(autostart.runs_in_units("eyedropper-autostart.desktop",
                                                "com.github.finefindus.eyedropper", units))
        # Anchored: a shorter id is not a prefix match of a longer one.
        self.assertFalse(autostart.runs_in_units("tailscale.desktop", None, units))
        self.assertFalse(autostart.runs_in_units("shottool-copy.desktop", None, units))
        self.assertFalse(autostart.runs_in_units("com.github.finefindus.eyedropper.desktop",
                                                 None, units))

    def test_app_running_uses_units_then_names(self):
        x = TempXdg()
        self.addCleanup(x.cleanup)
        path = x.write(x.user_autostart, "shottool.desktop", "[Desktop Entry]\nType=Application\n"
                       "Name=ShotTool\nExec=/home/u/.local/bin/shottool-start\n")
        kf = autostart.load_keyfile(path)
        procs = autostart.Processes({"ShotTool"}, {"app-shottool@run1.service"})
        self.assertTrue(autostart.app_running("shottool.desktop", kf, procs))
        self.assertFalse(autostart.app_running("shottool.desktop", kf,
                                               autostart.Processes({"ShotTool"}, set())))
        self.assertTrue(autostart.app_running("shottool.desktop", kf,
                                              autostart.Processes({"shottool-start"}, set())))


class SessionLaunchTest(unittest.TestCase):
    def test_parse_journal(self):
        stems = autostart.parse_session_launches(fixture("journal-session-launches.json"))
        self.assertEqual(stems, {"notes\\x2dsync\\x2dlogin",
                                 "com.github.finefindus.eyedropper", "tailscale\\x2dsystray",
                                 "shottool"})  # brave was launched by gnome-shell, not the session
        self.assertTrue(autostart.started_at_login("com.github.finefindus.eyedropper.desktop",
                                                   stems))
        self.assertTrue(autostart.started_at_login("tailscale-systray.desktop", stems))
        self.assertFalse(autostart.started_at_login("brave-browser.desktop", stems))
        self.assertIsNone(autostart.started_at_login("shottool.desktop", None))
        self.assertEqual(autostart.parse_session_launches("not json\n[1]\n"), set())

    def test_journal_unreadable(self):
        self.assertIsNone(autostart.session_launches(FakeRunner({})))
        runner = FakeRunner({("journalctl",): fixture("journal-session-launches.json")})
        self.assertIn("shottool", autostart.session_launches(runner))
        self.assertIn("MESSAGE_ID=39f53479d3a045ac8e11786248231fbf", runner.calls[0])


if __name__ == "__main__":
    unittest.main()
