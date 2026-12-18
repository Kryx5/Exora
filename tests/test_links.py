# SPDX-License-Identifier: GPL-3.0-or-later
"""Linked starts: an app at login and a service that run the same program."""
import os
import tempfile
import unittest

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from exora.core.links import link_items, main_executable  # noqa: E402
from exora.core.model import Kind, Link, Origin  # noqa: E402
from exora.ui.rows import (also_starts_at_login, link_note, state_words,  # noqa: E402
                           still_starts_toast, warning_text)
from tests.helpers import fixture  # noqa: E402
from tests.test_backend import BackendCase, fake_runner  # noqa: E402
from tests.test_wording import item  # noqa: E402


def app(item_id="tray.desktop", command="/usr/bin/anydesk --tray", **kw):
    kw.setdefault("name", "AnyDesk Tray")
    return item(Kind.APP, item_id, command=command, **kw)


def service(item_id="anydesk.service", command="/usr/bin/anydesk --service", **kw):
    kw.setdefault("name", "AnyDesk")
    return item(Kind.SERVICE, item_id, command=command, **kw)


def linked(items):
    return {i.key: tuple(link.key for link in i.linked_starts) for i in link_items(items)}


class MainExecutableTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def link(self, name, target):
        path = os.path.join(self.root, name)
        os.symlink(target, path)
        return path

    def test_plain_and_prefixed(self):
        self.assertEqual(main_executable("/usr/bin/anydesk --tray"), "/usr/bin/anydesk")
        self.assertEqual(main_executable("/usr/bin/anydesk %U"), "/usr/bin/anydesk")
        for prefix in ("-", "@", ":", "+", "!", "!!", "-@"):
            self.assertEqual(main_executable(f"{prefix}/usr/bin/anydesk --service"),
                             "/usr/bin/anydesk", prefix)

    def test_env_and_assignments_are_skipped(self):
        for command in ("env /usr/bin/anydesk", "env -u X LANG=C /usr/bin/anydesk --tray",
                        "/usr/bin/env FOO=1 /usr/bin/anydesk", "FOO=1 BAR=2 /usr/bin/anydesk",
                        "env BAMF_DESKTOP_FILE_HINT=x env /usr/bin/anydesk"):
            self.assertEqual(main_executable(command), "/usr/bin/anydesk", command)

    def test_launchers_and_interpreters_never_link(self):
        for command in ("sh -c '/usr/bin/anydesk --tray'", "/bin/bash /opt/x/start.sh",
                        "dash -c x", "python3 /opt/x/main.py", "/usr/bin/python3.14 -m x",
                        "perl x.pl", "node x.js", "java -jar x.jar", "flatpak run org.x.X",
                        "/usr/bin/snap run x", "snap run x", "gjs x.js", "dbus-launch x",
                        "/usr/lib/systemd/systemd-resolved", "systemd-run x", "xdg-open x",
                        "gio launch x", "nohup /usr/bin/anydesk", "setsid /usr/bin/anydesk",
                        "sudo /usr/bin/anydesk", "pkexec /usr/bin/anydesk", "busybox sh",
                        "/bin/true --tray", "env", "", "LANG=C"):
            self.assertIsNone(main_executable(command), command)

    def test_wrappers_never_link(self):
        for command in ("nice -n 19 /usr/bin/foo", "ionice -c3 foo", "chrt -i 0 foo",
                        "taskset -c 0 foo", "/usr/bin/timeout 10 foo", "stdbuf -oL foo",
                        "runuser -u x foo", "su -c foo x", "dbus-run-session -- foo",
                        "gtk-launch foo", "gapplication launch org.x.Y", "/usr/bin/gdbus call",
                        "xargs foo", "sleep 5"):
            self.assertIsNone(main_executable(command), command)

    def test_systemd_path_wins_over_argv0(self):
        # ExecStart=@/usr/bin/anydesk anydesk-alias --x: systemctl shows path=/usr/bin/anydesk
        # and argv[]=anydesk-alias --x.
        self.assertEqual(main_executable("anydesk-alias --x", "/usr/bin/anydesk"),
                         "/usr/bin/anydesk")
        self.assertEqual(main_executable("/usr/bin/env FOO=1 /usr/bin/anydesk", "/usr/bin/env"),
                         "/usr/bin/anydesk")

    def test_resolves_links(self):
        real = os.path.join(self.root, "anydesk-real")
        a, b = self.link("a", real), self.link("b", real)
        self.assertEqual(main_executable(f"{a} --tray"), real)
        self.assertEqual(main_executable(f"{b} --service"), real)
        # /snap/bin/code is a link to /usr/bin/snap: a launcher after all.
        code = self.link("code", os.path.join(self.root, "snap"))
        self.assertIsNone(main_executable(code))

    def test_unknown_relative_program(self):
        self.assertIsNone(main_executable("no-such-program-xyz --tray"))


class LinkItemsTest(unittest.TestCase):
    def test_same_program_links_both_ways_only_while_on(self):
        tray, svc = app(enabled=False), service(enabled=True)
        out = linked([tray, svc])
        self.assertEqual(out[tray.key], (svc.key,))
        self.assertEqual(out[svc.key], ())               # the app is off
        out = linked([tray.with_(enabled=True), svc.with_(enabled=False)])
        self.assertEqual(out[tray.key], ())               # the service is off
        self.assertEqual(out[svc.key], (tray.key,))
        result = link_items([tray, svc])
        self.assertEqual(result[0].linked_starts, (Link(svc.key, "AnyDesk", Kind.SERVICE),))

    def test_background_programs_link_too(self):
        tray = app(enabled=False)
        bg = item(Kind.BACKGROUND, "anydesk.service", command="/usr/bin/anydesk", name="A")
        self.assertEqual(linked([tray, bg])[tray.key], (bg.key,))

    def test_launchers_never_link(self):
        a = app(command="python3 /opt/a/tray.py", enabled=False)
        s = service(command="/usr/bin/python3 /opt/b/daemon.py")
        self.assertEqual(linked([a, s])[a.key], ())
        a = app(command="flatpak run org.a.A", enabled=False)
        s = service(command="/usr/bin/flatpak run org.b.B")
        self.assertEqual(linked([a, s])[a.key], ())

    def test_subcommands_of_one_program(self):
        # tailscale wait (a oneshot service) does not start the tailscale systray app.
        a = app(command="/usr/bin/tool systray", enabled=False)
        s = service(command="/usr/bin/tool wait")
        self.assertEqual(linked([a, s])[a.key], ())
        self.assertEqual(linked([a.with_(enabled=True), s])[s.key], ())
        self.assertEqual(linked([a, s.with_(command="/usr/bin/tool systray --x")])[a.key],
                         (s.key,))
        # Options are no subcommand, and one side without a subcommand still links.
        self.assertEqual(linked([app(enabled=False), service()])["app:tray.desktop"],
                         ("service:anydesk.service",))
        self.assertEqual(linked([app(command="/usr/bin/tool %U", enabled=False), s])[a.key],
                         (s.key,))
        self.assertEqual(linked([app(command="/usr/bin/tool ./x.conf", enabled=False), s])
                         [a.key], (s.key,))

    def test_unit_with_an_argv0_alias(self):
        a = app(command="/usr/bin/anydesk --tray", enabled=False)
        s = service(command="anydesk-alias --service", program="/usr/bin/anydesk")
        self.assertEqual(linked([a, s])[a.key], (s.key,))

    def test_different_programs_do_not_link(self):
        self.assertEqual(linked([app(enabled=False), service(command="/usr/bin/other")])
                         ["app:tray.desktop"], ())

    def test_package_of_the_users_own(self):
        a = app(command="/opt/x/tray", package="xvpn", enabled=False)
        s = service(command="/opt/x/daemon", package="xvpn")
        self.assertEqual(linked([a, s])[a.key], (s.key,))
        # Ubuntu's own packages ship many unrelated programs; Flatpak is no package at all.
        sys_a, sys_s = (i.with_(origin=Origin.SYSTEM) for i in (a, s))
        self.assertEqual(linked([sys_a, sys_s])[a.key], ())
        fa, fs = (i.with_(package="org.x.X (Flatpak)") for i in (a, s))
        self.assertEqual(linked([fa, fs])[a.key], ())
        self.assertEqual(linked([a, s.with_(package=None)])[a.key], ())

    def test_no_self_link_and_only_app_to_service(self):
        a1, a2 = app("a.desktop", enabled=False), app("b.desktop")
        s1, s2 = service("a.service"), service("b.service")
        out = linked([a1, a2, s1, s2])
        self.assertEqual(out[a1.key], (s1.key, s2.key))
        self.assertEqual(out[s1.key], (a2.key,))          # a1 is off, never itself or s2
        self.assertNotIn(a1.key, out[a1.key])

    def test_apps_gnome_skips_are_left_out(self):
        a = app(enabled=False, not_for_this_desktop=True)
        s = service()
        self.assertEqual(linked([a, s]), {a.key: (), s.key: ()})

    def test_unchanged_items_are_kept(self):
        a, s = app(enabled=False), service(command="/usr/bin/other")
        self.assertIs(link_items([a, s])[0], a)


class LinkedWordingTest(unittest.TestCase):
    ANYDESK = Link("service:anydesk.service", "AnyDesk", Kind.SERVICE)

    def tray(self, **kw):
        return app(enabled=False, linked_starts=(self.ANYDESK,), **kw)

    def test_subtitle(self):
        self.assertEqual(state_words(self.tray()), "Off · Still starts with AnyDesk (Services)")
        self.assertEqual(state_words(self.tray(running=True)),
                         "Running · Off from next login · Still starts with AnyDesk (Services)")
        two = self.tray().with_(linked_starts=(
            self.ANYDESK, Link("background:x.service", "X", Kind.BACKGROUND)))
        self.assertIn("Still starts with AnyDesk (Services), X (Background)", state_words(two))

    def test_only_apps_that_are_off_warn(self):
        on = self.tray().with_(enabled=True)
        self.assertNotIn("Still starts", state_words(on))
        self.assertIsNone(warning_text(on))
        svc = service(linked_starts=(Link("app:tray.desktop", "AnyDesk Tray", Kind.APP),),
                      enabled=False)
        self.assertNotIn("Still starts", state_words(svc))
        self.assertIsNone(warning_text(svc))

    def test_service_details_list_apps_only_while_on(self):
        tray = Link("app:tray.desktop", "AnyDesk Tray", Kind.APP)
        self.assertEqual(also_starts_at_login(service(linked_starts=(tray,))),
                         "AnyDesk Tray (Apps)")
        self.assertIsNone(also_starts_at_login(service(linked_starts=(tray,), enabled=False)))
        self.assertIsNone(also_starts_at_login(service()))
        self.assertIsNone(also_starts_at_login(self.tray()))

    def test_warning_icon_and_toast(self):
        self.assertEqual(warning_text(self.tray()), "Still starts with AnyDesk (Services)")
        self.assertEqual(still_starts_toast(self.tray()),
                         "AnyDesk Tray turned off, but AnyDesk (Services) still starts it")
        self.assertIsNone(still_starts_toast(app(enabled=False)))
        self.assertEqual(warning_text(self.tray(broken=True, broken_reason="Gone")), "Gone")

    def test_details_note(self):
        # The note's title names the item; the text never builds "The <Description> service".
        self.assertEqual(link_note(self.ANYDESK),
                         "It is on in Services and runs the same program at boot. To stop "
                         "this app completely, turn it off there too.")
        self.assertEqual(link_note(Link("background:x.service", "X", Kind.BACKGROUND)),
                         "It is on in Background and runs the same program at login. To stop "
                         "this app completely, turn it off there too.")
        for text in (link_note(self.ANYDESK), state_words(self.tray())):
            self.assertNotIn("—", text)


class AnyDeskTest(BackendCase):
    """The reported case: AnyDesk Tray turned off in Apps (an override in the user's autostart
    folder), while anydesk.service, enabled, runs the same /usr/bin/anydesk at boot. Neither
    file belongs to a package."""

    def test_tray_turned_off_still_starts_with_the_service(self):
        real = os.path.join(self.x.root, "usr", "lib", "anydesk", "anydesk")
        os.makedirs(os.path.dirname(real))
        with open(real, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(real, 0o755)
        program = os.path.join(self.x.root, "usr", "bin", "anydesk")
        os.makedirs(os.path.dirname(program))
        os.symlink(real, program)
        self.x.write(self.x.system_autostart, "anydesk_global_tray.desktop",
                     f"[Desktop Entry]\nType=Application\nName=AnyDesk Tray\n"
                     f"Exec={program} --tray\nIcon=anydesk\n")
        show = fixture("system-show.txt").replace("/usr/bin/anydesk", program)
        backend = self.make(fake_runner({("systemctl", "show"): show}))
        items = {i.id: i for i in backend.load()}
        tray, svc = items["anydesk_global_tray.desktop"], items["anydesk.service"]
        self.assertTrue(tray.enabled)
        self.assertTrue(svc.enabled)
        self.assertEqual(svc.program, program)   # the path= systemd runs, not argv[0]
        self.assertIsNone(tray.package)
        self.assertIsNone(svc.package)
        self.assertEqual(tray.linked_starts, (Link(svc.key, svc.name, Kind.SERVICE),))
        self.assertNotIn("Still starts", state_words(tray))   # on: nothing to warn about
        self.assertEqual(svc.linked_starts, (Link(tray.key, "AnyDesk Tray", Kind.APP),))

        backend.set_enabled(tray, False)                # writes the override, as the user did
        self.assertIn("X-GNOME-Autostart-enabled=false",
                      self.x.read(self.x.user_autostart, "anydesk_global_tray.desktop"))
        items = {i.id: i for i in backend.load()}
        tray, svc = items["anydesk_global_tray.desktop"], items["anydesk.service"]
        self.assertFalse(tray.enabled)
        self.assertEqual(tray.linked_starts, (Link(svc.key, svc.name, Kind.SERVICE),))
        self.assertEqual(svc.linked_starts, ())
        self.assertEqual(state_words(tray), f"Off · Still starts with {svc.name} (Services)")

    def test_fixture_tray_running_true_is_not_linked(self):
        # The shared fixture's tray runs /bin/true, which is no program of its own.
        self.assertEqual(self.items["anydesk_global_tray.desktop"].linked_starts, ())


if __name__ == "__main__":
    unittest.main()
