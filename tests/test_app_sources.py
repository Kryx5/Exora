# SPDX-License-Identifier: GPL-3.0-or-later
"""Sections D, E and F: running apps found by cgroup, "started at login", snap autostart
files, and Flatpak autostart entries managed by the portal."""
import os
import unittest

from exora.core import autostart, snaps
from exora.core.model import BackendError, Kind, Origin, Risk
from tests.helpers import fixture
from tests.test_backend import BackendCase, fake_runner

EYEDROPPER = "com.github.finefindus.eyedropper"
DISCORD_FILE = "discord-stable.desktop"


class AppSourcesCase(BackendCase):
    def setUp(self):
        super().setUp()
        self.x.write(self.x.user_autostart, f"{EYEDROPPER}.desktop",
                     "[Desktop Entry]\nType=Application\nName=Eyedropper\n"
                     f"X-XDP-Autostart={EYEDROPPER}\n"
                     f"Exec=flatpak run --command=eyedropper {EYEDROPPER} --gapplication-service\n"
                     f"X-Flatpak={EYEDROPPER}\n")
        self.x.write(os.path.join(self.x.sys_data, "applications"), f"{EYEDROPPER}.desktop",
                     "[Desktop Entry]\nType=Application\nName=Eyedropper\n"
                     "Comment=Pick and format colors\nExec=eyedropper\n")
        os.makedirs(os.path.join(self.x.data_home, "flatpak", "app", EYEDROPPER))
        self.snap_root = os.path.join(self.x.root, "snap")
        self.write_snap("discord", "Discord", DISCORD_FILE)
        self.write_snap("plain", "Plain", None)
        self.live_dir = snaps.autostart_dir(self.x.home, "discord")
        self.x.write(self.live_dir, DISCORD_FILE,
                     "[Desktop Entry]\nType=Application\nExec=/snap/bin/discord\n")
        self.write_process("10", "ShotTool", "app-shottool@run1796160572.service")
        self.write_process("11", "Discord", "snap.discord.discord-4b1d.scope")
        self.runner = fake_runner({("journalctl",): fixture("journal-session-launches.json")})
        self.reload()

    def reload(self):
        self.backend = self.make(self.runner)
        self.items = {i.key: i for i in self.backend.load()}

    def write_snap(self, snap, title, autostart_file):
        meta = os.path.join(self.snap_root, snap, "current", "meta")
        app = f"    autostart: {autostart_file}\n" if autostart_file else ""
        self.x.write(meta, "snap.yaml", f"name: {snap}\ntitle: {title}\nversion: '1'\napps:\n"
                                        f"  {snap}:\n    command: bin/launcher\n{app}"
                                        "    plugs:\n    - desktop\n")
        self.x.write(os.path.join(meta, "gui"), f"{snap}.desktop",
                     f"[Desktop Entry]\nType=Application\nName={title}\nComment=Chat\n"
                     "Icon=${SNAP}/meta/gui/icon.png\nExec=x\n")
        os.makedirs(os.path.join(self.x.home, "snap", snap, "current"), exist_ok=True)

    def write_process(self, pid, comm, unit):
        d = os.path.join(self.x.root, "proc", pid)
        for name, text in (("comm", comm + "\n"), ("cmdline", comm + "\0"),
                           ("cgroup", f"0::/user.slice/user-1000.slice/user@1000.service/"
                                      f"app.slice/{unit}\n")):
            self.x.write(d, name, text)

    def app(self, item_id):
        return self.items[f"app:{item_id}"]


class RunningAndLoginTest(AppSourcesCase):
    def test_running_through_its_systemd_unit(self):
        # Exec is /bin/true, which never runs for long: the cgroup says ShotTool runs.
        self.assertTrue(self.app("shottool.desktop").running)

    def test_started_at_login(self):
        eyedropper = self.app(f"{EYEDROPPER}.desktop")
        self.assertTrue(eyedropper.started_at_login)
        self.assertFalse(eyedropper.running)
        self.assertFalse(self.app("update-notifier.desktop").started_at_login)

    def test_journal_unreadable_says_nothing(self):
        self.runner.answers[("journalctl",)] = None
        self.reload()
        self.assertIsNone(self.app(f"{EYEDROPPER}.desktop").started_at_login)


class FlatpakTest(AppSourcesCase):
    def test_portal_entry(self):
        item = self.app(f"{EYEDROPPER}.desktop")
        self.assertEqual(item.package, f"{EYEDROPPER} (Flatpak)")
        self.assertEqual(item.notes, (autostart.FLATPAK_NOTE,))
        self.assertEqual(item.settings_target, EYEDROPPER)
        self.assertEqual(item.description, "Pick and format colors")  # from the exported file
        self.assertTrue(item.can_toggle and item.can_remove)
        self.assertIs(item.origin, Origin.USER)

    def test_entry_without_portal_key_has_no_note(self):
        self.x.write(self.x.user_autostart, "fp.desktop", "[Desktop Entry]\nType=Application\n"
                     f"Name=F\nExec=flatpak run {EYEDROPPER}\n")
        self.reload()
        item = self.app("fp.desktop")
        self.assertEqual((item.package, item.notes, item.settings_target),
                         (f"{EYEDROPPER} (Flatpak)", (), None))

    def test_open_in_settings(self):
        self.backend.open_app_settings(EYEDROPPER)
        self.assertEqual(self.launched, [["gnome-control-center", "applications", EYEDROPPER]])
        for bad in ("--help", "", "a b", "../x"):
            with self.assertRaises(BackendError):
                self.backend.open_app_settings(bad)
        self.assertEqual(len(self.launched), 1)


class SnapTest(AppSourcesCase):
    KEY = f"snap:discord/{DISCORD_FILE}"

    def test_listed_in_apps(self):
        item = self.app(self.KEY)
        self.assertIs(item.kind, Kind.APP)
        self.assertEqual((item.name, item.package, item.origin, item.enabled, item.broken),
                         ("Discord", "discord (snap)", Origin.USER, True, False))
        self.assertEqual(item.icon, os.path.join(self.snap_root, "discord/current/meta/gui/icon.png"))
        self.assertTrue(item.running)
        self.assertFalse(item.can_remove)

    def test_off_moves_the_file_out_and_on_moves_it_back(self):
        new = self.backend.set_enabled(self.app(self.KEY), False)
        parked = os.path.join(self.x.data_home, "exora", "disabled", "snap", "discord",
                              DISCORD_FILE)
        self.assertEqual((new.enabled, new.source_path), (False, parked))
        self.assertFalse(os.path.exists(os.path.join(self.live_dir, DISCORD_FILE)))
        self.reload()
        self.assertFalse(self.app(self.KEY).enabled)
        new = self.backend.set_enabled(self.app(self.KEY), True)
        self.assertTrue(new.enabled)
        self.assertTrue(os.path.exists(os.path.join(self.live_dir, DISCORD_FILE)))
        self.assertFalse(os.path.exists(parked))

    def test_never_overwrites(self):
        parked_dir = snaps.parked_dir(self.x.data_home, "discord")
        self.x.write(parked_dir, DISCORD_FILE, "mine\n")
        # The fake Trash keeps the file where it is: the move must still refuse.
        with self.assertRaises(BackendError):
            self.backend.set_enabled(self.app(self.KEY), False)
        self.assertTrue(os.path.exists(os.path.join(self.live_dir, DISCORD_FILE)))
        self.assertEqual(self.x.read(parked_dir, DISCORD_FILE), "mine\n")
        with self.assertRaises(BackendError):   # nothing to trash with: refused as well
            snaps.set_enabled(self.x.home, self.x.data_home, self.KEY, False)
        os.remove(os.path.join(self.live_dir, DISCORD_FILE))
        with self.assertRaises(BackendError):   # on: never into a file that is there
            self.x.write(self.live_dir, DISCORD_FILE, "new\n")
            snaps.set_enabled(self.x.home, self.x.data_home, self.KEY, True)

    def test_older_parked_copy_goes_to_the_trash(self):
        """The app wrote its file again while an older copy was parked: the row reads On, and
        turning it off must still work instead of asking to delete a hidden file by hand."""
        parked_dir = snaps.parked_dir(self.x.data_home, "discord")
        old = self.x.write(parked_dir, DISCORD_FILE, "older\n")
        trash = os.path.join(self.x.root, "trash")
        os.makedirs(trash)
        self.backend.trash = lambda path: os.rename(path, os.path.join(trash, "old.desktop"))
        new = self.backend.set_enabled(self.app(self.KEY), False)
        self.assertEqual((new.enabled, new.source_path), (False, old))
        self.assertNotEqual(self.x.read(parked_dir, DISCORD_FILE), "older\n")
        self.assertEqual(self.x.read(trash, "old.desktop"), "older\n")

    def legacy_parked_dir(self):
        """Where the app parked files while it was called Startup."""
        return os.path.join(self.x.data_home, "startup-app", "disabled", "snap", "discord")

    def test_entry_parked_in_the_legacy_folder_is_listed_and_restored(self):
        os.remove(os.path.join(self.live_dir, DISCORD_FILE))
        legacy = self.x.write(self.legacy_parked_dir(), DISCORD_FILE, "legacy\n")
        self.reload()
        item = self.app(self.KEY)
        self.assertEqual((item.enabled, item.source_path), (False, legacy))
        self.assertTrue(item.can_toggle)
        new = self.backend.set_enabled(item, True)
        self.assertTrue(new.enabled)
        self.assertEqual(self.x.read(self.live_dir, DISCORD_FILE), "legacy\n")
        self.assertFalse(os.path.exists(legacy))
        # Off again parks it in the new folder.
        self.reload()
        new = self.backend.set_enabled(self.app(self.KEY), False)
        self.assertEqual(new.source_path,
                         os.path.join(snaps.parked_dir(self.x.data_home, "discord"), DISCORD_FILE))
        self.assertFalse(os.path.exists(legacy))

    def test_new_folder_wins_when_both_hold_a_parked_copy(self):
        os.remove(os.path.join(self.live_dir, DISCORD_FILE))
        legacy = self.x.write(self.legacy_parked_dir(), DISCORD_FILE, "legacy\n")
        current = self.x.write(snaps.parked_dir(self.x.data_home, "discord"), DISCORD_FILE,
                               "current\n")
        self.reload()
        self.assertEqual(self.app(self.KEY).source_path, current)
        self.backend.set_enabled(self.app(self.KEY), True)
        self.assertEqual(self.x.read(self.live_dir, DISCORD_FILE), "current\n")
        self.assertFalse(os.path.exists(current))
        self.assertTrue(os.path.exists(legacy))   # not listed while the live file is there

    def test_older_copy_in_the_legacy_folder_goes_to_the_trash(self):
        legacy = self.x.write(self.legacy_parked_dir(), DISCORD_FILE, "older\n")
        trashed = []
        self.backend.trash = lambda path: (trashed.append(path), os.remove(path))
        self.assertTrue(self.app(self.KEY).enabled)
        new = self.backend.set_enabled(self.app(self.KEY), False)
        self.assertEqual(trashed, [legacy])
        self.assertEqual(new.source_path,
                         os.path.join(snaps.parked_dir(self.x.data_home, "discord"), DISCORD_FILE))

    def test_bad_ids_are_refused(self):
        for bad in ("snap:../x/y.desktop", "snap:discord/../y.desktop", "snap:discord/x",
                    "app:discord/x.desktop", "snap:discord"):
            with self.assertRaises(BackendError):
                snaps.split_id(bad)

    def test_undeclared_and_uninstalled_snaps_are_broken(self):
        self.x.write(snaps.autostart_dir(self.x.home, "plain"), "plain.desktop",
                     "[Desktop Entry]\nType=Application\nExec=x\n")
        self.x.write(snaps.autostart_dir(self.x.home, "gone"), "gone.desktop",
                     "[Desktop Entry]\nType=Application\nName=Gone\nExec=x\n")
        self.reload()
        self.assertIn("doesn’t list", self.app("snap:plain/plain.desktop").broken_reason)
        self.assertEqual(self.app("snap:gone/gone.desktop").broken_reason,
                         "Snap not installed: gone")

    def test_snap_userd_entry_names_the_snaps(self):
        self.x.write(self.x.system_autostart, "snap-userd-autostart.desktop",
                     "[Desktop Entry]\nType=Application\nName=Snap\n"
                     "Exec=/usr/bin/snap userd --autostart\n")
        self.reload()
        item = self.app("snap-userd-autostart.desktop")
        self.assertIs(item.risk, Risk.CAUTION)
        self.assertEqual(item.risk_reason, "Starts snap apps that you set to open at login: Discord.")

    def test_snap_meta(self):
        self.assertEqual(snaps.snap_meta("discord", self.snap_root), ("Discord", {DISCORD_FILE}))
        self.assertIsNone(snaps.snap_meta("missing", self.snap_root))
        self.assertEqual(snaps.autostart_snaps(self.snap_root), ["Discord"])


if __name__ == "__main__":
    unittest.main()
