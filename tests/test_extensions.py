# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import unittest

from exora.core import extensions
from exora.core.backend import Backend
from exora.core.model import BackendError, Kind, Origin, Risk, default_visible
from tests.helpers import FakeShell, TempXdg
from tests import test_backend

YOURS = ("clipboard-indicator@tudmotu.com", "my-tweak@example.com", "my-shortcut@example.com",
         "soft-brightness-plus@joelkitching.com")
UBUNTU = ("ding@rastersoft.com", "ubuntu-dock@ubuntu.com", "tiling-assistant@ubuntu.com",
          "ubuntu-appindicators@ubuntu.com", "snapd-prompting@canonical.com",
          "snapd-search-provider@canonical.com", "web-search-provider@ubuntu.com")
TOGGLES = ("EnableExtension", "DisableExtension", "Set")


class ParseTest(unittest.TestCase):
    def test_list_extensions_from_captured_output(self):
        exts = {e.uuid: e for e in extensions.list_extensions(FakeShell())}
        self.assertEqual(set(exts), set(YOURS + UBUNTU))
        clip = exts["clipboard-indicator@tudmotu.com"]
        self.assertEqual(clip.name, "Clipboard Indicator")
        self.assertEqual((clip.type, clip.state), (extensions.PER_USER, extensions.ACTIVE))
        self.assertIsInstance(clip.type, int)  # the Shell sends doubles
        self.assertTrue(clip.enabled and clip.has_prefs and clip.can_change)
        self.assertEqual(clip.shell_versions, ("47", "48", "49", "50", "51"))
        self.assertEqual(exts["my-tweak@example.com"].shell_versions, ("50",))
        self.assertIs(exts["ubuntu-dock@ubuntu.com"].type, extensions.SYSTEM)
        soft = exts["soft-brightness-plus@joelkitching.com"]
        self.assertNotIn("\n", soft.description)  # first line only
        self.assertTrue(soft.description.startswith("Add or override the brightness slider"))

    def test_broken_reasons(self):
        ext = extensions.from_info("x@y", {"state": 3.0, "error": "SyntaxError: bad"})
        self.assertEqual(extensions.broken_reason(ext, "50.1"), "SyntaxError: bad")
        ext = extensions.from_info("x@y", {"state": 3.0, "error": ""})
        self.assertEqual(extensions.broken_reason(ext, "50.1", lambda: ["Missing extension.js"]),
                         "Missing extension.js")
        self.assertEqual(extensions.broken_reason(ext, "50.1"), "GNOME Shell could not start it")
        ext = extensions.from_info("x@y", {"state": 4.0, "shell-version": ["45", "46"]})
        self.assertEqual(extensions.broken_reason(ext, "50.1"),
                         "Not made for GNOME 50.1 (made for 45, 46)")
        for state in (1.0, 2.0, 6.0, 8.0):
            self.assertIsNone(extensions.broken_reason(
                extensions.from_info("x@y", {"state": state}), "50.1"))


class ExtensionBackendTest(test_backend.BackendCase):
    """Runs on BackendCase's temp dirs and fakes; the Shell is a FakeShell."""

    def ext(self, uuid):
        return self.items[uuid]

    def shell_toggles(self, shell):
        return [c for c in shell.calls if c[0] in TOGGLES]

    def test_items_and_classification(self):
        for uuid in YOURS:
            item = self.ext(uuid)
            self.assertIs(item.kind, Kind.EXTENSION)
            self.assertEqual(item.key, f"extension:{uuid}")
            self.assertIs(item.origin, Origin.USER, uuid)
            self.assertTrue(default_visible(item))
            self.assertTrue(item.enabled and item.running and item.can_toggle, uuid)
            self.assertIsNone(item.package)
        for uuid in UBUNTU:  # owned by a base package -> hidden by default, and all on
            item = self.ext(uuid)
            self.assertIs(item.origin, Origin.SYSTEM, uuid)
            self.assertEqual(item.package, "gnome-shell-ubuntu-extensions")
            self.assertFalse(default_visible(item))
            self.assertTrue(item.enabled and item.running, uuid)
        clip = self.ext("clipboard-indicator@tudmotu.com")
        self.assertEqual(clip.name, "Clipboard Indicator")
        self.assertTrue(clip.applies_now)
        self.assertEqual(clip.icon, extensions.ICON)
        self.assertEqual(clip.command, "")
        self.assertIsNone(clip.impact_ms)
        self.assertFalse(clip.can_remove or clip.needs_admin)
        self.assertTrue(clip.source_path.endswith("clipboard-indicator@tudmotu.com/metadata.json"))
        self.assertEqual(clip.settings_target, "clipboard-indicator@tudmotu.com")  # hasPrefs
        self.assertIsNone(self.ext("my-tweak@example.com").settings_target)
        self.assertTrue(self.backend.user_extensions_enabled)
        self.assertEqual(self.backend.shell_version, "50.1")

    def test_extension_risk_uses_its_own_table(self):
        caution = {u for u in UBUNTU + YOURS if self.ext(u).risk is Risk.CAUTION}
        self.assertEqual(caution, {"ubuntu-appindicators@ubuntu.com", "ubuntu-dock@ubuntu.com",
                                   "snapd-prompting@canonical.com"})
        # The snapd prefix rule of services must not catch the search provider.
        self.assertIs(self.ext("snapd-search-provider@canonical.com").risk, Risk.NORMAL)
        self.assertFalse(any(self.ext(u).risk is Risk.CRITICAL for u in UBUNTU + YOURS))
        self.assertIn("Tray icons", self.ext("ubuntu-appindicators@ubuntu.com").risk_reason)

    def test_states_errors_updates_and_locks(self):
        shell = FakeShell()
        shell.exts["my-tweak@example.com"].update(state=4.0)
        shell.exts["my-shortcut@example.com"].update(state=3.0, error="")
        shell.errors["my-shortcut@example.com"] = ["TypeError: x is undefined", "second"]
        shell.exts["soft-brightness-plus@joelkitching.com"].update(hasUpdate=True)
        shell.exts["ding@rastersoft.com"].update(canChange=False)
        items = {i.id: i for i in self.make(self.runner, shell=shell).load()}
        fix = items["my-tweak@example.com"]
        self.assertTrue(fix.broken)
        self.assertEqual(fix.broken_reason, "Not made for GNOME 50.1 (made for 50)")
        self.assertFalse(fix.running)
        self.assertEqual(items["my-shortcut@example.com"].broken_reason,
                         "TypeError: x is undefined")
        self.assertEqual(items["soft-brightness-plus@joelkitching.com"].notes,
                         (extensions.UPDATE_NOTE,))
        ding = items["ding@rastersoft.com"]
        self.assertFalse(ding.can_toggle)
        self.assertEqual(ding.risk_reason, extensions.LOCKED)

    def test_all_user_extensions_turned_off(self):
        shell = FakeShell(user_enabled=False)
        for uuid in YOURS:  # what the Shell reports then
            shell.exts[uuid].update(enabled=False, state=6.0, canChange=False)
        backend = self.make(self.runner, shell=shell)
        items = {i.id: i for i in backend.load()}
        self.assertIs(backend.user_extensions_enabled, False)
        for uuid in YOURS:
            self.assertFalse(items[uuid].enabled or items[uuid].running or items[uuid].can_toggle)
            self.assertEqual(items[uuid].risk_reason, extensions.ALL_OFF)
        self.assertTrue(items["ubuntu-dock@ubuntu.com"].can_toggle)  # mode extensions stay on
        backend.set_user_extensions_enabled(True)
        self.assertEqual(shell.calls[-1], ("Set", ("org.gnome.Shell.Extensions",
                                                   "UserExtensionsEnabled", True),
                                           extensions.PROPS_IFACE))
        self.assertIs(backend.user_extensions_enabled, True)

    def test_turn_off_and_on_through_the_shell(self):
        shell = FakeShell()
        backend = self.make(self.runner, shell=shell)
        clip = {i.id: i for i in backend.load()}["clipboard-indicator@tudmotu.com"]
        off = backend.set_enabled(clip, False)
        self.assertEqual(self.shell_toggles(shell),
                         [("DisableExtension", ("clipboard-indicator@tudmotu.com",),
                           extensions.IFACE)])
        self.assertEqual(shell.calls[-1][0], "GetExtensionInfo")  # read back
        self.assertFalse(off.enabled or off.running)
        on = backend.set_enabled(off, True)
        self.assertEqual(self.shell_toggles(shell)[-1][:2],
                         ("EnableExtension", ("clipboard-indicator@tudmotu.com",)))
        self.assertTrue(on.enabled)
        self.assertEqual(self.bus.calls, [])  # never the systemd bus

    def test_refused_or_vanished_extension_is_not_changed(self):
        shell = FakeShell()
        backend = self.make(self.runner, shell=shell)
        clip = {i.id: i for i in backend.load()}["clipboard-indicator@tudmotu.com"]
        shell.reply = False
        with self.assertRaises(BackendError):
            backend.set_enabled(clip, False)
        del shell.exts["clipboard-indicator@tudmotu.com"]
        shell.reply = True
        with self.assertRaises(BackendError):
            backend.set_enabled(clip, False)

    def test_locked_extension_never_reaches_the_shell(self):
        shell = FakeShell()
        backend = self.make(self.runner, shell=shell)
        clip = {i.id: i for i in backend.load()}["clipboard-indicator@tudmotu.com"]
        with self.assertRaises(BackendError):
            backend.set_enabled(clip.with_(can_toggle=False), False)
        self.assertEqual(self.shell_toggles(shell), [])

    def test_open_prefs(self):
        shell = FakeShell()
        self.make(self.runner, shell=shell).open_extension_prefs("clipboard-indicator@tudmotu.com")
        self.assertEqual(shell.calls[-1][:2],
                         ("OpenExtensionPrefs", ("clipboard-indicator@tudmotu.com", "", {})))

    def test_live_updates(self):
        seen, resets = [], []
        self.backend.watch_extensions(lambda key, item: seen.append((key, item)),
                                      lambda: resets.append(1))
        info = dict(FakeShell().exts["clipboard-indicator@tudmotu.com"], enabled=False, state=2.0)
        self.subscribe.on_state("clipboard-indicator@tudmotu.com", info)
        key, item = seen[-1]
        self.assertEqual(key, "extension:clipboard-indicator@tudmotu.com")
        self.assertFalse(item.enabled or item.running)
        self.assertIs(item.origin, Origin.USER)
        self.subscribe.on_state("gone@example.com", {"state": 99.0})
        self.assertEqual(seen[-1], ("extension:gone@example.com", None))
        self.subscribe.on_user_enabled(False)
        self.assertEqual(resets, [1])
        self.assertIs(self.backend.user_extensions_enabled, False)
        reloaded = {i.id for i in self.backend.load_extensions()}
        self.assertEqual(reloaded, set(YOURS + UBUNTU))

    def test_watch_failure_is_not_fatal(self):
        def broken(*_a):
            raise RuntimeError("no session bus")
        self.backend.ext_subscribe = broken
        with self.assertLogs("exora.core", level="WARNING"):
            self.assertIsNone(self.backend.watch_extensions(print, print))


class FallbackTest(unittest.TestCase):
    """GNOME Shell not answering: read extensions from disk and gsettings, read-only."""

    def setUp(self):
        self.x = TempXdg()
        self.addCleanup(self.x.cleanup)
        user = os.path.join(self.x.data_home, "gnome-shell", "extensions")
        system = os.path.join(self.x.sys_data, "gnome-shell", "extensions")
        for root, uuid, name in ((user, "clip@me", "Clip"), (user, "dup@x", "Mine"),
                                 (system, "dup@x", "System copy"), (system, "dock@ubuntu.com", "Dock"),
                                 (system, "off@ubuntu.com", "Off by user"),
                                 (system, "plain@ubuntu.com", "Plain")):
            self.x.write(os.path.join(root, uuid), "metadata.json",
                         json.dumps({"uuid": uuid, "name": name, "shell-version": ["50"]}))
        self.x.write(os.path.join(system, "bad@x"), "metadata.json", "{not json")
        modes = os.path.join(self.x.sys_data, "gnome-shell", "modes")
        self.x.write(modes, "ubuntu.json", json.dumps({
            "parentMode": "user", "enabledExtensions": ["dock@ubuntu.com", "off@ubuntu.com"]}))
        self.x.write(modes, "child.json", json.dumps({"parentMode": "ubuntu"}))

    def scan(self, settings, mode="ubuntu"):
        data_dirs = self.x.dirs.data_dirs
        found = extensions.scan_installed(self.x.data_home, data_dirs, settings,
                                          extensions.mode_extensions(data_dirs, mode))
        return {e.uuid: e for e in found}

    def test_enabled_rule(self):
        found = self.scan((["clip@me", "dup@x"], ["off@ubuntu.com"], False))
        self.assertEqual(set(found), {"clip@me", "dup@x", "dock@ubuntu.com", "off@ubuntu.com",
                                      "plain@ubuntu.com"})
        self.assertEqual(found["dup@x"].name, "Mine")  # the user's copy wins
        self.assertEqual(found["dup@x"].type, extensions.PER_USER)
        self.assertEqual(found["dock@ubuntu.com"].type, extensions.SYSTEM)
        on = {u for u, e in found.items() if e.enabled}
        self.assertEqual(on, {"clip@me", "dup@x", "dock@ubuntu.com"})  # disabled wins over mode
        self.assertIsNone(found["clip@me"].state)
        # User extensions turned off: only the mode's ones stay on.
        found = self.scan((["clip@me", "dup@x"], [], True))
        self.assertEqual({u for u, e in found.items() if e.enabled},
                         {"dock@ubuntu.com", "off@ubuntu.com"})

    def test_modes(self):
        dirs = self.x.dirs.data_dirs
        self.assertEqual(extensions.mode_extensions(dirs, "child"),
                         ["dock@ubuntu.com", "off@ubuntu.com"])  # from the parent
        self.assertEqual(extensions.mode_extensions(dirs, "user"), [])
        self.assertEqual(extensions.session_mode(dirs, {"XDG_SESSION_DESKTOP": "ubuntu"}), "ubuntu")
        self.assertEqual(extensions.session_mode(dirs, {"GNOME_SHELL_SESSION_MODE": "child",
                                                        "XDG_SESSION_DESKTOP": "ubuntu"}), "child")
        self.assertEqual(extensions.session_mode(dirs, {"DESKTOP_SESSION": "plasma"}), "user")
        self.assertEqual(extensions.session_mode(dirs, {"DESKTOP_SESSION": "../ubuntu"}), "user")

    def test_backend_falls_back_read_only(self):
        shell = FakeShell()
        shell.error = BackendError("GNOME Shell did not answer")
        runner = test_backend.fake_runner({
            ("gsettings", "get", "org.gnome.shell", "enabled-extensions"): "['clip@me']\n",
            ("gsettings", "get", "org.gnome.shell", "disabled-extensions"): "@as []\n",
            ("gsettings", "get", "org.gnome.shell", "disable-user-extensions"): "false\n",
        })
        backend = Backend(runner=runner, bus_call=None, dirs=self.x.dirs, home=self.x.home,
                          proc_root=os.path.join(self.x.root, "proc"), ext_call=shell,
                          env={"XDG_SESSION_DESKTOP": "ubuntu"},
                          installer_dir=os.path.join(self.x.root, "none"),
                          history_glob=os.path.join(self.x.root, "none*"))
        with self.assertLogs("exora.core", level="WARNING"):
            items = {i.id: i for i in backend.load() if i.kind is Kind.EXTENSION}
        self.assertIn(extensions.NO_SHELL, backend.warnings)
        self.assertIsNone(backend.user_extensions_enabled)
        clip, dock = items["clip@me"], items["dock@ubuntu.com"]
        self.assertTrue(clip.enabled and dock.enabled)
        self.assertFalse(items["plain@ubuntu.com"].enabled)
        self.assertIs(clip.origin, Origin.USER)
        for item in items.values():
            self.assertIsNone(item.running)
            self.assertFalse(item.can_toggle)
            self.assertEqual(item.risk_reason, extensions.NO_SHELL)
        with self.assertRaises(BackendError):
            backend.set_enabled(clip, False)
        self.assertEqual([c for c in shell.calls if c[0] in TOGGLES], [])

    def test_unreadable_gsettings(self):
        with self.assertRaises(BackendError):
            extensions.read_shell_settings(lambda argv: None)


if __name__ == "__main__":
    unittest.main()
