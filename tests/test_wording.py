# SPDX-License-Identifier: GPL-3.0-or-later
"""Section G: search over every tab and the wording fixes (statuses, names, drop-ins,
skipped autostart entries)."""
import unittest

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from exora.core import systemd, timers  # noqa: E402
from exora.core.backend import first_upper  # noqa: E402
from exora.core.model import Kind, Origin, Risk, StartupItem, make_key  # noqa: E402
from exora.ui.page import NOT_COVERED, search_summary, tabs_text  # noqa: E402
from exora.ui.rows import (item_matches, state_words, switch_label,  # noqa: E402
                                  warning_text)
from tests.helpers import FakeRunner, fixture  # noqa: E402
from tests.test_backend import BackendCase, fake_runner  # noqa: E402


def item(kind=Kind.BACKGROUND, item_id="x.service", **kw):
    fields = dict(key=make_key(kind, item_id), kind=kind, id=item_id, name="X", description="",
                  icon=None, command="", source_path="", package=None, origin=Origin.USER,
                  enabled=True, running=False, broken=False, broken_reason=None, risk=Risk.NORMAL,
                  risk_reason=None, impact_ms=None, can_toggle=True, can_remove=False,
                  needs_admin=False)
    fields.update(kw)
    return StartupItem(**fields)


class SearchTest(unittest.TestCase):
    def test_more_fields_are_searched(self):
        found = item(package="bluez", source_path="/usr/lib/systemd/system/bluetooth.service",
                     schedule="Daily, through anacron", linked_units=("extension-patch.path",))
        for query in ("bluez", "/usr/lib/systemd", "anacron", "extension-patch.path"):
            self.assertTrue(item_matches(found, query), query)
        self.assertFalse(item_matches(item(), "bluez"))   # package None, no schedule
        # Words every unit path holds match only the file name, unless the query is a path.
        self.assertFalse(item_matches(found, "systemd"))
        self.assertTrue(item_matches(found, "bluetooth.serv"))

    def test_switch_label_says_what_the_switch_does(self):
        self.assertEqual(switch_label(item()), "Start X automatically")
        self.assertEqual(switch_label(item(Kind.EXTENSION)), "Turn on X")
        self.assertEqual(switch_label(item(Kind.SCHEDULED, "cron:/etc/cron.daily/x")),
                         "Run X on schedule")

    def test_tabs_text(self):
        self.assertEqual(tabs_text([("Services", 2)]), "Services (2)")
        self.assertEqual(tabs_text([("Apps", 1), ("Services", 2), ("Background", 3)]),
                         "Apps (1), Services (2) and Background (3)")

    def test_found_on_other_tabs(self):
        title, text = search_summary([("Extensions", 1), ("Background", 1)], [])
        self.assertEqual(title, "Found in Extensions (1) and Background (1)")
        self.assertEqual(text, "Nothing on this tab matches.")
        _title, text = search_summary([("Extensions", 1)], [("Services", 1)])
        self.assertIn("1 hidden Ubuntu item matches in Services (1).", text)

    def test_only_hidden_matches_name_every_tab(self):
        # "remote desktop" on this machine: nothing visible, hidden in two other tabs.
        title, text = search_summary([], [("Services", 2), ("Background", 3)])
        self.assertEqual(title, "Only system items match")
        self.assertEqual(text, "5 hidden Ubuntu items match in Services (2) and Background (3).")

    def test_no_results_says_what_is_not_covered(self):
        # An app of the user's that is not for GNOME is hidden too: not "Ubuntu" then.
        title, text = search_summary([], [("Apps", 1)], ubuntu=False)
        self.assertEqual((title, text),
                         ("Only hidden items match", "1 hidden item matches in Apps (1)."))
        title, text = search_summary([], [])
        self.assertEqual(title, "No results found")
        self.assertIn(NOT_COVERED, text)


class StatusWordsTest(unittest.TestCase):
    def test_failed(self):
        self.assertEqual(state_words(item(failed=True)), "Failed to start")
        self.assertEqual(state_words(item(failed=True, enabled=False)), "Off · Failed to start")
        self.assertFalse(item(failed=True).broken)   # a warning, not a broken entry
        self.assertEqual(warning_text(item(failed=True)), "It failed the last time it started.")

    def test_ran_once(self):
        self.assertEqual(state_words(item(ran_once=True)), "Ran at startup")
        self.assertEqual(state_words(item(ran_once=True, enabled=False)),
                         "Ran at startup · Off from next login")

    def test_on_but_not_running(self):
        self.assertEqual(state_words(item()), "On · Not running now")
        self.assertEqual(state_words(item(Kind.SERVICE, needs_admin=True)), "On · Not running now")
        # Apps keep their own wording; extra parts still follow.
        self.assertEqual(state_words(item(Kind.APP, "a.desktop")), "Starts at login")
        self.assertEqual(state_words(item(linked_units=("x.path",))),
                         "On · Not running now · Also started by x.path")

    def test_running_and_off_unchanged(self):
        self.assertEqual(state_words(item(running=True)), "Running")
        self.assertEqual(state_words(item(enabled=False)), "Off")
        self.assertEqual(state_words(item(enabled=False, on_demand="cups.socket")),
                         "Off · Still starts when needed (cups.socket)")

    def test_warning_tooltip_follows_the_reason(self):
        self.assertEqual(warning_text(item(broken=True, broken_reason="Snap not installed: x")),
                         "Snap not installed: x")
        self.assertEqual(warning_text(item(broken=True)), "Program not installed")
        self.assertIsNone(warning_text(item()))

    def test_first_upper(self):
        self.assertEqual(first_upper("key remapping daemon"), "Key remapping daemon")
        self.assertEqual(first_upper("CUPS scheduler"), "CUPS scheduler")
        self.assertEqual(first_upper(""), "")


class UnitStatesTest(BackendCase):
    """Type, ActiveState and DropInPaths read from a show block captured on this machine."""

    def load_with(self, text):
        backend = self.make(fake_runner({("systemctl", "--user", "show", "-p",
                                          systemd.SHOW_PROPS): text}))
        return {i.id: i for i in backend.load()}

    def test_ran_once_failed_and_drop_ins(self):
        text = fixture("user-show-types.txt")
        items = self.load_with(text)
        export = items["notes-sync-on-exit.service"]   # oneshot, active (exited)
        self.assertTrue(export.ran_once)
        self.assertTrue(state_words(export).startswith("Ran at startup"))
        fix = items["extension-patch.service"]               # oneshot, inactive
        self.assertFalse(fix.ran_once or fix.failed)
        self.assertEqual(items["snap.prompting-client.daemon.service"].drop_ins,
                         ("/usr/lib/systemd/user/snap.prompting-client.daemon.service.d/"
                          "70-gdm-skip.conf",))
        self.assertEqual(items["shottool-copy-on-save.service"].drop_ins, ())

        failed = text.replace("ActiveState=inactive\nSubState=dead\n"
                              "FragmentPath=/home/alex/.config/systemd/user/extension-patch",
                              "ActiveState=failed\nSubState=failed\n"
                              "FragmentPath=/home/alex/.config/systemd/user/extension-patch")
        self.assertNotEqual(failed, text)
        fix = self.load_with(failed)["extension-patch.service"]
        self.assertTrue(fix.failed)
        self.assertFalse(fix.broken)

    def test_description_used_as_name_starts_upper_case(self):
        self.assertEqual(self.items["keyd.service"].name, "Key remapping daemon")
        self.assertEqual(self.items["keyd.service"].description, "keyd.service")

    def test_timer_drop_ins(self):
        text = fixture("user-timer-show.txt").replace(
            "DropInPaths=", "DropInPaths=/home/u/.config/systemd/user/x.timer.d/a.conf", 1)
        ctl = ("systemctl", "--user")
        found = timers.list_timers(FakeRunner({
            (*ctl, "-o", "json", "list-unit-files"): fixture("user-timer-files.json"),
            (*ctl, "show", "-p", timers.TIMER_PROPS): text,
            (*ctl, "show", "-p", timers.SERVICE_PROPS): fixture("user-timer-services.txt"),
            (*ctl, "list-timers"): fixture("user-list-timers.json")}), True)
        with_drop_in = [t for t in found if t.drop_ins]
        self.assertEqual([t.drop_ins for t in with_drop_in],
                         [("/home/u/.config/systemd/user/x.timer.d/a.conf",)])


class SkippedEntryTest(BackendCase):
    """An autostart entry GNOME skips names the user unit it runs instead (G12)."""

    def test_reason_names_the_unit(self):
        skipped = "[Desktop Entry]\nType=Application\nName=N\nExec=/bin/true\n" \
                  "X-GNOME-HiddenUnderSystemd=true\n"
        self.x.write(self.x.system_autostart, "localsearch-3.desktop", skipped)
        self.x.write(self.x.system_autostart, "no-unit.desktop", skipped)
        self.x.write(self.global_units, "localsearch-3.service", "[Service]\nExecStart=/bin/true\n")
        items = {i.id: i for i in self.backend.load()}
        search = items["localsearch-3.desktop"]
        self.assertEqual(search.risk_reason, "GNOME runs this as localsearch-3.service instead.")
        self.assertTrue(search.not_for_this_desktop)
        self.assertFalse(search.can_toggle)
        self.assertIn("another way", items["no-unit.desktop"].risk_reason)


if __name__ == "__main__":
    unittest.main()
