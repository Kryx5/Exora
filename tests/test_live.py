# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only check against the machine it runs on: runs only Backend().load().

Skipped unless EXORA_LIVE=1. Changes nothing. It names no app, unit or extension that a
person added. LiveInvariantsTest holds on any GNOME desktop. StockUbuntuTest checks how the
parts of a stock Ubuntu 26.04 install come out; it checks only the ones present.
"""
import os
import unittest

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from exora.core import classify, extensions  # noqa: E402
from exora.core.model import Kind, Origin, Risk, default_visible, make_key  # noqa: E402
from exora.ui.page import TAB_INFO, TAB_ORDER  # noqa: E402
from exora.ui.rows import item_matches  # noqa: E402

LIVE = os.environ.get("EXORA_LIVE") == "1"


@unittest.skipUnless(LIVE, "set EXORA_LIVE=1 to check this machine (read-only)")
class LiveInvariantsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from exora.core.backend import Backend
        cls.loaded = Backend().load()
        cls.items = {i.key: i for i in cls.loaded}

    def of(self, kind):
        return [i for i in self.items.values() if i.kind is kind]

    def test_loads_with_unique_keys(self):
        self.assertTrue(self.loaded)
        self.assertEqual(len(self.items), len(self.loaded))
        for item in self.loaded:
            self.assertEqual(item.key, make_key(item.kind, item.id))
            self.assertTrue(item.name, item.key)

    def test_has_system_units(self):
        self.assertTrue(any(i.origin is Origin.SYSTEM for i in self.of(Kind.SERVICE)))
        self.assertTrue(self.of(Kind.BACKGROUND))

    def test_every_kind_has_a_tab(self):
        for item in self.loaded:
            self.assertIn(item.kind, TAB_ORDER, item.key)
            self.assertIn("title", TAB_INFO[item.kind])

    def test_risk_tables_consistent(self):
        for item in self.loaded:
            if item.risk is not Risk.NORMAL:
                self.assertTrue(item.risk_reason, item.key)
            if item.risk is Risk.CRITICAL:
                self.assertFalse(item.can_toggle, item.key)
            if item.kind in (Kind.SERVICE, Kind.BACKGROUND):
                self.assertIs(item.risk, classify.risk_for(item.id)[0], item.key)
            if item.kind is Kind.EXTENSION and item.id in extensions.CAUTION:
                self.assertIs(item.risk, Risk.CAUTION, item.key)

    def test_only_own_triggers_are_switched(self):
        for item in self.loaded:
            if item.linked_units:
                self.assertIs(item.origin, Origin.USER, item.key)

    def test_scheduled_rows_have_a_schedule(self):
        for item in self.of(Kind.SCHEDULED):
            self.assertTrue(item.schedule, item.key)

    def test_snap_rows_name_their_package(self):
        for item in self.loaded:
            if item.id.startswith("snap:"):
                self.assertTrue(item.package.endswith(" (snap)"), item.id)

    def test_overrides_written_before_the_rename(self):
        """Autostart files the app turned off while it was called Startup still count as ours."""
        from exora.core import autostart
        dirs = autostart.Dirs.from_env()
        try:
            names = sorted(os.listdir(dirs.user_autostart))
        except OSError:
            names = []
        checked = 0
        for name in names:
            if not name.endswith(".desktop"):
                continue
            kf = autostart.load_keyfile(os.path.join(dirs.user_autostart, name))
            if kf is None or autostart.get_value(kf, "X-Startup-App-Override") is None:
                continue
            entry = autostart.find_entry(dirs, name)
            if entry is None or entry.system_path is None:
                continue
            checked += 1
            self.assertTrue(entry.is_override, name)
            item = self.items.get(make_key(Kind.APP, name))
            self.assertIsNotNone(item, name)
            self.assertEqual((item.can_remove, item.can_toggle), (False, True), name)
            self.assertEqual(item.enabled, autostart.is_enabled(kf), name)
        if not checked:
            self.skipTest("no override with the old mark on this machine")

    def test_every_item_is_found_by_its_name(self):
        for item in self.loaded:
            self.assertTrue(item_matches(item, item.name.strip().casefold()), item.key)


STOCK_EXTENSIONS = {
    "ding@rastersoft.com": Risk.NORMAL,
    "ubuntu-dock@ubuntu.com": Risk.CAUTION,
    "tiling-assistant@ubuntu.com": Risk.NORMAL,
    "ubuntu-appindicators@ubuntu.com": Risk.CAUTION,
    "snapd-prompting@canonical.com": Risk.CAUTION,
    "snapd-search-provider@canonical.com": Risk.NORMAL,
    "web-search-provider@ubuntu.com": Risk.NORMAL,
}
STOCK_SCHEDULED = [
    "system:apt-daily.timer", "system:apt-daily-upgrade.timer", "system:fwupd-refresh.timer",
    "system:motd-news.timer", "system:logrotate.timer", "system:man-db.timer",
    "system:update-notifier-download.timer", "system:update-notifier-motd.timer",
    "system:sysstat-collect.timer", "system:sysstat-rotate.timer", "system:sysstat-summary.timer",
    "system:ua-timer.timer", "user:ubuntu-insights-collect.timer",
    "user:ubuntu-insights-upload.timer", "user:snap.firmware-updater.firmware-notifier.timer",
    "user:launchpadlib-cache-clean.timer", "user:systemd-tmpfiles-clean.timer",
    "cron:/etc/cron.daily/apport", "cron:/etc/cron.daily/apt-compat", "cron:/etc/cron.daily/dpkg",
    "cron:/etc/cron.daily/logrotate", "cron:/etc/cron.daily/man-db", "cron:/etc/cron.d/anacron",
    "cron:/etc/cron.d/e2scrub_all",
]


@unittest.skipUnless(LIVE, "set EXORA_LIVE=1 to check this machine (read-only)")
class StockUbuntuTest(unittest.TestCase):
    """Parts of a stock Ubuntu 26.04 install: Ubuntu system, hidden by default."""

    @classmethod
    def setUpClass(cls):
        from exora.core.backend import Backend
        cls.items = {i.key: i for i in Backend().load()}

    def present(self, kind, ids):
        found = {i: self.items[make_key(kind, i)] for i in ids if make_key(kind, i) in self.items}
        if not found:
            self.skipTest(f"none of the stock {kind.value} items is here")
        return found

    def assert_ubuntu(self, item):
        self.assertIs(item.origin, Origin.SYSTEM, item.key)
        self.assertFalse(default_visible(item), item.key)

    def test_extensions(self):
        for uuid, item in self.present(Kind.EXTENSION, STOCK_EXTENSIONS).items():
            self.assert_ubuntu(item)
            self.assertIs(item.risk, STOCK_EXTENSIONS[uuid], uuid)

    def test_scheduled(self):
        for item in self.present(Kind.SCHEDULED, STOCK_SCHEDULED).values():
            self.assert_ubuntu(item)

    def test_cups_triggers_fold_into_the_service(self):
        cups = self.present(Kind.SERVICE, ["cups.service"])["cups.service"]
        self.assert_ubuntu(cups)
        self.assertEqual((cups.linked_units, cups.on_demand), ((), "cups.path, cups.socket"))
        self.assertNotIn(make_key(Kind.SCHEDULED, "system:cups.path"), self.items)

    def test_anacron_timer_folds_into_the_service(self):
        anacron = self.present(Kind.SERVICE, ["anacron.service"])["anacron.service"]
        self.assertEqual(anacron.on_demand, "anacron.timer")
        self.assertNotIn(make_key(Kind.SCHEDULED, "system:anacron.timer"), self.items)

    def test_template_timer_has_no_row(self):
        self.assertNotIn(make_key(Kind.SCHEDULED, "system:chrony-dnssrv@.timer"), self.items)

    def test_dbus_activated_services(self):
        for item in self.present(Kind.SERVICE, ["upower.service", "rtkit-daemon.service"]).values():
            self.assertEqual(item.on_demand, "when a program asks for it", item.key)

    def test_localsearch_autostart_wording(self):
        item = self.present(Kind.APP, ["localsearch-3.desktop"])["localsearch-3.desktop"]
        self.assertEqual(item.risk_reason, "GNOME runs this as localsearch-3.service instead.")

    def test_snap_userd_autostart(self):
        item = self.present(Kind.APP, ["snap-userd-autostart.desktop"])["snap-userd-autostart.desktop"]
        self.assert_ubuntu(item)
        self.assertIs(item.risk, Risk.CAUTION)


if __name__ == "__main__":
    unittest.main()
