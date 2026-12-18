# SPDX-License-Identifier: GPL-3.0-or-later
import datetime as dt
import json
import os
import unittest
from unittest import mock

from gi.repository import GLib

from exora.core import timers
from exora.core.backend import Backend, default_visible, run_command
from exora.core.model import (AppChoice, AuthCancelled, BackendError, Kind, Origin, Risk)
from tests.helpers import FIXTURES, FakeRunner, FakeShell, FakeSubscribe, TempXdg, fixture

OWNERS = {
    "update-notifier.desktop": "update-notifier",
    "at-spi-dbus-bus.desktop": "at-spi2-core",
    "input-remapper-autoload.desktop": "input-remapper-daemon",
    "/usr/lib/systemd/system/cups.service": "cups-daemon",
    "/lib/systemd/system/tailscaled.service": "tailscale",
    "/usr/lib/systemd/system/keyd.service": "keyd",
    "/usr/lib/systemd/system/NetworkManager.service": "network-manager",
    "/usr/lib/systemd/system/sudo.service": "sudo",
    "/usr/lib/systemd/user/pipewire.service": "pipewire",
    "/usr/lib/systemd/user/pipewire.socket": "pipewire",
    "metadata.json": "gnome-shell-ubuntu-extensions",   # system GNOME Shell extensions
    "/usr/lib/systemd/system/apt-daily.timer": "apt",
    "/usr/lib/systemd/system/logrotate.timer": "logrotate",
    "/usr/lib/systemd/system/snapd.snap-repair.timer": "snapd",
    "cron.daily/apport": "apport",
    "brave-browser": "brave-browser",                   # the cron.daily link and its target
}

PACKAGES = "".join(f"{p}\t{s}\t{prio}\t\t\t\n" for p, s, prio in (
    ("update-notifier", "install ok installed", "optional"),
    ("at-spi2-core", "install ok installed", "optional"),
    ("input-remapper-daemon", "deinstall ok config-files", "optional"),
    ("cups-daemon", "install ok installed", "optional"),
    ("tailscale", "install ok installed", "optional"), ("keyd", "install ok installed", "optional"),
    ("network-manager", "install ok installed", "optional"),
    ("sudo", "install ok installed", "important"),  # debootstrap: never in apt history
    ("pipewire", "install ok installed", "optional"),
    ("gnome-shell-ubuntu-extensions", "install ok installed", "optional"),
    ("apt", "install ok installed", "important"), ("logrotate", "install ok installed", "important"),
    ("snapd", "install ok installed", "important"), ("apport", "install ok installed", "important"),
    ("brave-browser", "install ok installed", "optional")))


def fake_dpkg_search(argv):
    lines = []
    for path in argv[2:]:
        for suffix, pkg in OWNERS.items():
            if path.endswith(suffix) and (suffix.startswith("/") is False or path == suffix):
                lines.append(f"{pkg}: {path}")
    return "\n".join(lines) + "\n"


def unit_files(*names: str) -> str:
    """One untyped list-unit-files listing made of these JSON fixtures (services, timers)."""
    return json.dumps([row for name in names for row in json.loads(fixture(name))])


def fake_runner(overrides=None):
    answers = {
        ("systemctl", "-o", "json", "list-unit-files"):
            unit_files("system-unit-files.json", "system-timer-files.json"),
        ("systemctl", "show"): fixture("system-show.txt"),
        ("systemctl", "--user", "-o", "json", "list-unit-files"):
            unit_files("user-unit-files.json", "user-timer-files.json"),
        ("systemctl", "--user", "show"): fixture("user-show.txt"),
        ("systemctl", "show", "-p", timers.TIMER_PROPS): fixture("system-timer-show.txt"),
        ("systemctl", "show", "-p", timers.SERVICE_PROPS): fixture("system-timer-services.txt"),
        ("systemctl", "list-timers"): fixture("system-list-timers.json"),
        ("systemctl", "--user", "show", "-p", timers.TIMER_PROPS): fixture("user-timer-show.txt"),
        ("systemctl", "--user", "show", "-p", timers.SERVICE_PROPS):
            fixture("user-timer-services.txt"),
        ("systemctl", "--user", "list-timers"): fixture("user-list-timers.json"),
        ("crontab", "-l"): "",
        ("systemd-analyze", "blame"): fixture("blame-system.txt"),
        ("systemd-analyze", "--user", "blame"): fixture("blame-user.txt"),
        ("dpkg-query",): PACKAGES,
        ("dpkg", "-S"): fake_dpkg_search,
    }
    answers.update(overrides or {})
    return FakeRunner(answers)


class FakeBus:
    def __init__(self, error=None):
        self.calls, self.error = [], error
        self.params = []   # (method, unpacked arguments), next to calls

    def __call__(self, user, method, params, reply_type):
        self.calls.append((user, method))
        self.params.append((method, params.unpack() if params is not None else None))
        if self.error:
            raise self.error
        if method == "EnableUnitFiles":
            return GLib.Variant("(ba(sss))", (True, []))
        if method == "DisableUnitFiles":
            return GLib.Variant("(a(sss))", ([],))
        return None


class BackendCase(unittest.TestCase):
    """Temp dirs and fakes shared by the backend tests; holds no tests itself."""

    def setUp(self):
        self.x = TempXdg()
        self.addCleanup(self.x.cleanup)
        sa, ua = self.x.system_autostart, self.x.user_autostart
        self.x.write(sa, "update-notifier.desktop",
                     "[Desktop Entry]\nType=Application\nName=Update Notifier\nExec=/bin/true\n")
        self.x.write(sa, "at-spi-dbus-bus.desktop",
                     "[Desktop Entry]\nType=Application\nName=AT-SPI\nExec=/bin/true\n")
        self.x.write(sa, "input-remapper-autoload.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=input-remapper-autoload\nExec=bash -c \"true\"\n")
        self.x.write(sa, "anydesk_global_tray.desktop", "[Desktop Entry]\nType=Application\n"
                     "Name=AnyDesk Tray\nExec=/bin/true --tray\nIcon=anydesk\n")
        self.x.write(sa, "kde-only.desktop", "[Desktop Entry]\nType=Application\nName=K\n"
                     "Exec=/bin/true\nOnlyShowIn=KDE;\n")
        self.x.write(ua, "shottool.desktop", "[Desktop Entry]\nType=Application\nName=ShotTool\n"
                     "Exec=/bin/true\n")
        installer = os.path.join(self.x.root, "installer")
        os.makedirs(installer)
        ts = dt.datetime(2026, 5, 2, 16, 0).timestamp()
        os.utime(installer, (ts, ts))
        self.global_units = os.path.join(self.x.root, "etc", "systemd", "user")
        os.makedirs(os.path.join(self.global_units, "default.target.wants"))
        os.symlink("/usr/lib/systemd/user/pipewire.service",
                   os.path.join(self.global_units, "default.target.wants", "pipewire.service"))
        self.trashed = []
        self.launched = []
        self.bus = FakeBus()
        self.runner = fake_runner()
        self.backend = self.make(self.runner)
        self.items = {i.id: i for i in self.backend.load()}

    def make(self, runner, bus=None, shell=None):
        installer = os.path.join(self.x.root, "installer")
        self.subscribe = FakeSubscribe()
        return Backend(runner=runner, bus_call=bus or self.bus, trash=self.trashed.append,
                       dirs=self.x.dirs, proc_root=os.path.join(self.x.root, "proc"),
                       history_glob=os.path.join(FIXTURES, "history.log"),
                       installer_dir=installer, snap_seed=os.path.join(self.x.root, "seed.yaml"),
                       home=self.x.home, global_unit_dirs=[self.global_units],
                       ext_call=shell or FakeShell(), ext_subscribe=self.subscribe, env={},
                       cron_root=os.path.join(self.x.root, "cron-root"),
                       snap_root=os.path.join(self.x.root, "snap"), launch=self.launched.append)


class RunCommandTest(unittest.TestCase):
    def test_no_crontab_is_not_a_warning(self):
        done = mock.Mock(returncode=1, stdout="", stderr="no crontab for someone\n")
        with mock.patch("subprocess.run", return_value=done):
            with self.assertNoLogs("exora.core.backend"):
                self.assertEqual(run_command(["crontab", "-l"]), "")
            done.stderr = "crontab: cannot read\n"
            with self.assertLogs("exora.core.backend", "WARNING"):
                run_command(["crontab", "-l"])


class BackendTest(BackendCase):
    def test_kinds_and_keys(self):
        i = self.items
        self.assertIs(i["shottool.desktop"].kind, Kind.APP)
        self.assertIs(i["anydesk.service"].kind, Kind.SERVICE)
        self.assertIs(i["pipewire.service"].kind, Kind.BACKGROUND)
        self.assertEqual(i["anydesk.service"].key, "service:anydesk.service")
        self.assertEqual(len({x.key for x in i.values()}), len(i))

    def test_classification_matches_acceptance_rules(self):
        i = self.items
        shown = {n for n, x in i.items() if default_visible(x)}
        for name in ("shottool.desktop", "anydesk_global_tray.desktop", "input-remapper-autoload.desktop",
                     "anydesk.service", "tailscaled.service", "keyd.service", "rustdesk.service",
                     "shottool-copy-on-save.service"):
            self.assertIn(name, shown)
            self.assertIs(i[name].origin, Origin.USER, name)
        for name in ("update-notifier.desktop", "at-spi-dbus-bus.desktop", "kde-only.desktop",
                     "cups.service", "NetworkManager.service", "pipewire.service", "sudo.service"):
            self.assertNotIn(name, shown)
        self.assertIs(i["cups.service"].origin, Origin.SYSTEM)
        self.assertEqual(i["tailscaled.service"].package, "tailscale")  # found via /lib/...
        self.assertTrue(i["kde-only.desktop"].not_for_this_desktop)

    def test_broken_leftover(self):
        ir = self.items["input-remapper-autoload.desktop"]
        self.assertTrue(ir.broken)
        self.assertIn("input-remapper-daemon", ir.broken_reason)
        self.assertFalse(self.items["shottool.desktop"].broken)

    def test_broken_system_item_stays_hidden_by_default(self):
        cups = self.items["cups.service"].with_(broken=True, broken_reason="gone")
        self.assertFalse(default_visible(cups))

    def test_flags(self):
        i = self.items
        self.assertFalse(i["at-spi-dbus-bus.desktop"].can_toggle)          # critical
        self.assertIs(i["at-spi-dbus-bus.desktop"].risk, Risk.CRITICAL)
        self.assertFalse(i["NetworkManager.service"].can_toggle)
        self.assertTrue(i["tailscaled.service"].can_toggle)
        self.assertIs(i["tailscaled.service"].risk, Risk.CAUTION)
        self.assertFalse(i["sudo.service"].can_toggle)                     # masked
        self.assertIn("Masked", i["sudo.service"].risk_reason)
        self.assertFalse(i["sudo.service"].enabled)
        self.assertTrue(i["anydesk.service"].needs_admin)
        self.assertFalse(i["pipewire.service"].needs_admin)
        self.assertTrue(i["shottool.desktop"].can_remove)
        self.assertFalse(i["update-notifier.desktop"].can_remove)
        self.assertFalse(i["anydesk.service"].can_remove)
        self.assertTrue(i["anydesk.service"].running)
        self.assertEqual(i["tailscaled.service"].impact_ms, 266)
        self.assertEqual(i["notes-sync-on-exit.service"].impact_ms, 7)
        self.assertEqual(i["anydesk_global_tray.desktop"].icon, "anydesk")

    def test_disable_system_app_keeps_it_system(self):
        item = self.items["update-notifier.desktop"]
        new = self.backend.set_enabled(item, False)
        self.assertFalse(new.enabled)
        self.assertTrue(os.path.exists(os.path.join(self.x.user_autostart, "update-notifier.desktop")))
        reloaded = {i.id: i for i in self.backend.load()}["update-notifier.desktop"]
        self.assertIs(reloaded.origin, Origin.SYSTEM)
        self.assertEqual(reloaded.package, "update-notifier")
        self.assertFalse(reloaded.can_remove)
        self.assertFalse(reloaded.enabled)
        self.assertTrue(self.backend.set_enabled(reloaded, True).enabled)
        self.assertFalse(os.path.exists(os.path.join(self.x.user_autostart, "update-notifier.desktop")))

    def test_toggle_service_uses_dbus_and_rereads_state(self):
        runner = fake_runner({("systemctl", "is-enabled"): "disabled\n"})
        backend = self.make(runner)
        new = backend.set_enabled(self.items["anydesk.service"], False)
        self.assertEqual(self.bus.calls, [(False, "DisableUnitFiles"), (False, "Reload")])
        self.assertFalse(new.enabled)
        self.assertFalse(any(c[:2] == ["systemctl", "stop"] or "start" in c for c in runner.calls))

    def test_disable_that_changes_nothing_is_an_error(self):
        """The user manager cannot remove links in /etc/systemd/user: the unit stays enabled."""
        runner = fake_runner({("systemctl", "--user", "is-enabled"): "enabled\n"})
        with self.assertRaises(BackendError):
            self.make(runner).set_enabled(self.items["shottool-copy-on-save.service"], False)

    def test_unit_enabled_for_all_users_is_locked(self):
        pipewire = self.items["pipewire.service"]
        self.assertTrue(pipewire.enabled)
        self.assertFalse(pipewire.can_toggle)
        self.assertIn("all users", pipewire.risk_reason)
        self.assertTrue(self.items["shottool-copy-on-save.service"].can_toggle)
        # A link of the user's own as well doesn't help: turning it off would delete only that
        # one, and the link for all users would keep it on.
        own = os.path.join(self.x.config_home, "systemd", "user", "default.target.wants")
        os.makedirs(own)
        os.symlink("/x", os.path.join(own, "pipewire.service"))
        self.assertFalse({i.id: i for i in self.backend.load()}["pipewire.service"].can_toggle)

    def test_cancelled_reload_does_not_hide_a_change_that_was_made(self):
        """Reload has its own password prompt. The readback is is-enabled, which reads the
        disk; 'show -p UnitFileState' would still say enabled until a reload."""
        class ReloadCancelled(FakeBus):
            def __call__(self, user, method, params, reply_type):
                if method == "Reload":
                    raise AuthCancelled()
                return super().__call__(user, method, params, reply_type)
        runner = fake_runner({("systemctl", "is-enabled"): "disabled\n",
                              ("systemctl", "show", "-p", "UnitFileState"): "enabled\n"})
        new = self.make(runner, bus=ReloadCancelled()).set_enabled(self.items["anydesk.service"],
                                                                   False)
        self.assertFalse(new.enabled)

    def test_units_that_must_be_locked(self):
        units = os.path.join(self.x.root, "units")
        own = os.path.join(self.x.config_home, "systemd", "user")
        os.makedirs(os.path.join(own, "default.target.wants"))
        with_install = "[Service]\nExecStart=/bin/true\n[Install]\nWantedBy=default.target\n"
        self.x.write(units, "linked.service", with_install)
        os.symlink(os.path.join(units, "linked.service"), os.path.join(own, "linked.service"))
        self.x.write(own, "noinst.service", "[Service]\nExecStart=/bin/true\n")
        self.x.write(own, "plain.service", with_install)
        os.symlink("/usr/lib/systemd/user/obex.service",
                   os.path.join(self.global_units, "dbus-org.bluez.obex.service"))
        user_list = ",".join(f'{{"unit_file":"{n}","state":"{s}"}}' for n, s in (
            ("linked.service", "enabled"), ("noinst.service", "enabled"),
            ("plain.service", "enabled"), ("obex.service", "enabled"), ("gone.service", "bad")))
        user_show = "\n\n".join(f"Id={n}\nFragmentPath={os.path.join(own, n)}" for n in
                                 ("linked.service", "noinst.service", "plain.service"))
        runner = fake_runner({
            ("systemctl", "-o", "json", "list-unit-files"):
                '[{"unit_file":"lightdm.service","state":"enabled"}]',
            ("systemctl", "show"): "Id=lightdm.service\nNames=lightdm.service display-manager.service\n",
            ("systemctl", "--user", "-o", "json", "list-unit-files"): f"[{user_list}]",
            ("systemctl", "--user", "show"): user_show + "\n\nId=obex.service\n"
                "FragmentPath=/usr/lib/systemd/user/obex.service\n",
        })
        items = {i.id: i for i in self.make(runner).load()}
        lightdm = items["lightdm.service"]
        self.assertEqual((lightdm.risk, lightdm.can_toggle), (Risk.CRITICAL, False))
        for name, words in (("obex.service", "all users"), ("linked.service", "by hand"),
                            ("noinst.service", "by hand"), ("gone.service", "missing")):
            self.assertFalse(items[name].can_toggle, name)
            self.assertIn(words, items[name].risk_reason, name)
        self.assertTrue(items["plain.service"].can_toggle)
        gone = items["gone.service"]
        self.assertEqual((gone.broken, gone.origin, gone.source_path),
                         (True, Origin.USER, os.path.join(own, "gone.service")))
        self.assertTrue(default_visible(gone))

    def test_debug_shell_cannot_be_turned_on(self):
        item = self.items["debug-shell.service"]
        self.assertFalse(item.enabled)
        self.assertFalse(item.can_toggle)
        self.assertIn("root shell", item.risk_reason)

    def test_entries_gnome_does_not_launch(self):
        self.x.write(self.x.system_autostart, "localsearch-3.desktop", "[Desktop Entry]\n"
                     "Type=Application\nName=Search\nExec=/bin/true\nX-systemd-skip=true\n")
        item = {i.id: i for i in self.backend.load()}["localsearch-3.desktop"]
        self.assertEqual((item.enabled, item.running, item.can_toggle, item.not_for_this_desktop),
                         (False, None, False, True))
        self.assertIn("another way", item.risk_reason)

    def test_users_file_that_shadows_a_system_entry(self):
        """A copy made by Tweaks, or a Hidden=true stub, changes the system entry. Removing it
        would bring the system entry back, so it can only be switched."""
        self.x.write(self.x.user_autostart, "update-notifier.desktop", "[Desktop Entry]\n"
                     "Type=Application\nName=Update Notifier\nExec=/bin/true\n"
                     "X-GNOME-Autostart-enabled=false\n")
        self.x.write(self.x.user_autostart, "at-spi-dbus-bus.desktop", "[Desktop Entry]\nHidden=true\n")
        items = {i.id: i for i in self.backend.load()}
        notifier, atspi = items["update-notifier.desktop"], items["at-spi-dbus-bus.desktop"]
        self.assertEqual((notifier.enabled, notifier.can_remove, notifier.origin),
                         (False, False, Origin.SYSTEM))
        self.assertEqual((atspi.name, atspi.broken, atspi.can_remove, atspi.enabled),
                         ("AT-SPI", False, False, False))
        with self.assertRaises(BackendError):
            self.backend.remove(notifier)

    def test_legacy_override_from_before_the_rename(self):
        """An override written by the app when it was called Startup is still our override of
        the system entry: it can only be switched, and turning it on removes it."""
        self.x.write(self.x.user_autostart, "anydesk_global_tray.desktop", "[Desktop Entry]\n"
                     "Type=Application\nName=AnyDesk Tray\nExec=/bin/true --tray\nIcon=anydesk\n"
                     "X-GNOME-Autostart-enabled=false\nX-Startup-App-Override=true\n")
        before = self.items["anydesk_global_tray.desktop"]
        item = {i.id: i for i in self.backend.load()}["anydesk_global_tray.desktop"]
        self.assertEqual((item.enabled, item.can_remove, item.can_toggle, item.origin,
                          item.source_path),
                         (False, False, True, before.origin, before.source_path))
        with self.assertRaises(BackendError):
            self.backend.remove(item)
        self.assertTrue(self.backend.set_enabled(item, True).enabled)
        self.assertFalse(os.path.exists(os.path.join(self.x.user_autostart,
                                                     "anydesk_global_tray.desktop")))

    def test_legacy_added_entry_can_be_removed(self):
        self.x.write(self.x.user_autostart, "old-tool.desktop", "[Desktop Entry]\n"
                     "Type=Application\nName=Old tool\nExec=/bin/true\nX-Startup-App-Added=true\n")
        item = {i.id: i for i in self.backend.load()}["old-tool.desktop"]
        self.assertTrue(item.enabled and item.can_remove and item.can_toggle)
        self.backend.remove(item)
        self.assertEqual(self.trashed, [os.path.join(self.x.user_autostart, "old-tool.desktop")])

    def test_toggle_user_service_on_session_bus(self):
        self.backend.set_enabled(self.items["shottool-copy-on-save.service"], False)
        self.assertEqual(self.bus.calls[0], (True, "DisableUnitFiles"))

    def test_auth_cancel_propagates(self):
        backend = self.make(self.runner, bus=FakeBus(error=AuthCancelled()))
        with self.assertRaises(AuthCancelled):
            backend.set_enabled(self.items["anydesk.service"], False)

    def test_locked_items_refuse(self):
        with self.assertRaises(BackendError):
            self.backend.set_enabled(self.items["NetworkManager.service"], False)
        with self.assertRaises(BackendError):
            self.backend.set_enabled(self.items["sudo.service"], True)
        self.assertEqual(self.bus.calls, [])

    def test_remove(self):
        self.backend.remove(self.items["shottool.desktop"])
        self.assertEqual(self.trashed, [os.path.join(self.x.user_autostart, "shottool.desktop")])
        for name in ("update-notifier.desktop", "anydesk.service"):
            with self.assertRaises(BackendError):
                self.backend.remove(self.items[name])

    def test_add_app_and_command(self):
        src = self.x.write(os.path.join(self.x.sys_data, "applications"), "org.x.App.desktop",
                           "[Desktop Entry]\nType=Application\nName=App\nExec=/bin/true\nIcon=app\n")
        apps = self.backend.list_installed_apps()
        self.assertEqual([a.id for a in apps], ["org.x.App.desktop"])
        item = self.backend.add_app(apps[0])
        self.assertEqual((item.id, item.origin, item.enabled, item.can_remove, item.icon),
                         ("org.x.App.desktop", Origin.USER, True, True, "app"))
        cmd = self.backend.add_command("Backup", "/bin/true --now", "nightly")
        self.assertEqual((cmd.name, cmd.description, cmd.kind), ("Backup", "nightly", Kind.APP))
        self.assertIn(cmd.id, {i.id for i in self.backend.load()})
        with self.assertRaises(BackendError):
            self.backend.add_app(AppChoice(id="x.desktop", name="X", icon=None, path=src + ".missing"))

    def test_add_survives_a_failing_process_scan(self):
        """The entry is written before the running check: that check must not fail the add."""
        with mock.patch("exora.core.autostart.scan_processes", side_effect=IndexError):
            with self.assertLogs("exora.core", level="WARNING"):
                item = self.backend.add_command("Test", "/bin/true")
        self.assertEqual(item.id, "test.desktop")

    def test_failing_sources_degrade(self):
        runner = fake_runner({
            ("systemctl", "-o", "json", "list-unit-files"): RuntimeError("boom"),
            ("systemctl", "--user", "-o", "json", "list-unit-files"): None,
            ("systemd-analyze", "blame"): "garbage output\n",
            ("dpkg-query",): None,
            ("dpkg", "-S"): None,
        })
        backend = self.make(runner)
        with self.assertLogs("exora.core", level="WARNING"):
            items = {i.id: i for i in backend.load()}
        self.assertIn("shottool.desktop", items)
        self.assertNotIn("anydesk.service", items)
        self.assertIs(items["update-notifier.desktop"].origin, Origin.USER)  # unknown owner
        # The UI is told what could not be read instead of showing empty tabs.
        text = " ".join(backend.warnings)
        for words in ("services", "background programs", "Ubuntu’s own items"):
            self.assertIn(words, text)
        self.assertEqual(self.backend.warnings, [])

    def test_one_dpkg_search_per_load(self):
        self.assertEqual(sum(c[:2] == ["dpkg", "-S"] for c in self.runner.calls), 1)


if __name__ == "__main__":
    unittest.main()
