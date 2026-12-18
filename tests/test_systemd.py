# SPDX-License-Identifier: GPL-3.0-or-later
import glob
import json
import os
import subprocess
import tempfile
import time
import unittest
import uuid

from gi.repository import Gio, GLib

from exora.core import systemd
from exora.core.backend import Backend, run_command
from exora.core.model import AuthCancelled, BackendError, Kind
from tests.helpers import FakeRunner, FakeShell, TempXdg, fixture


class ParseTest(unittest.TestCase):
    def test_unit_files_keeps_only_shown_states(self):
        states = systemd.parse_unit_files(fixture("system-unit-files.json"))
        self.assertEqual(states["anydesk.service"], "enabled")
        self.assertEqual(states["sudo.service"], "masked")
        self.assertEqual(states["brltty.service"], "disabled")
        for skipped in ("getty@.service", "alsa-restore.service",      # template, static
                        "systemd-fsck-root.service"):                   # runtime
            self.assertNotIn(skipped, states)
        self.assertEqual(states["input-remapper.service"], "bad")  # leftover of a removed package
        self.assertTrue(all(s in systemd.SHOWN_STATES for s in states.values()))
        for bad in ("not json", "", None, "{}"):
            with self.assertRaises(BackendError):
                systemd.parse_unit_files(bad)

    def test_user_unit_files_skip_generated_and_transient(self):
        states = systemd.parse_unit_files(fixture("user-unit-files.json"))
        self.assertIn("shottool-copy-on-save.service", states)
        self.assertNotIn("wireplumber@.service", states)
        raw = fixture("user-unit-files.json")
        for row in json.loads(raw):
            if row["state"] in ("generated", "transient", "alias", "indirect", "static"):
                self.assertNotIn(row["unit_file"], states)

    def test_show_blocks(self):
        shown = systemd.parse_show(fixture("system-show.txt"))
        any_ = shown["anydesk.service"]
        self.assertEqual(any_["FragmentPath"], "/etc/systemd/system/anydesk.service")
        self.assertEqual(systemd.parse_exec(any_["ExecStart"]),
                         ("/usr/bin/anydesk", "/usr/bin/anydesk --service"))
        self.assertEqual(shown["sudo.service"]["UnitFileState"], "masked")

    def test_show_first_execstart_wins_and_missing_is_empty(self):
        text = ("Id=a.service\nExecStart={ path=/bin/a ; argv[]=/bin/a 1 ; ignore_errors=no ; x }\n"
                "ExecStart={ path=/bin/b ; argv[]=/bin/b ; ignore_errors=no ; x }\n\n"
                "Description=B\nId=b.service\n")
        shown = systemd.parse_show(text)
        self.assertEqual(systemd.parse_exec(shown["a.service"]["ExecStart"])[0], "/bin/a")
        self.assertEqual(systemd.parse_exec(shown["b.service"].get("ExecStart", "")), ("", ""))
        self.assertEqual(shown["b.service"]["Description"], "B")

    def test_list_units_batches_show(self):
        runner = FakeRunner({
            ("systemctl", "-o", "json", "list-unit-files"): fixture("system-unit-files.json"),
            ("systemctl", "show"): fixture("system-show.txt"),
        })
        units = {u.name: u for u in systemd.list_units(runner, user=False)}
        self.assertEqual(sum(c[1] == "show" for c in runner.calls), 1)
        a = units["anydesk.service"]
        self.assertEqual((a.state, a.sub, a.program, a.description),
                         ("enabled", "running", "/usr/bin/anydesk", "AnyDesk"))
        self.assertIn("/etc/init.d/anydesk", a.vendor_paths)
        self.assertEqual(units["brltty.service"].fragment, "")  # not in the show sample

    def test_triggers_are_read_in_one_batch(self):
        runner = FakeRunner({
            ("systemctl", "-o", "json", "list-unit-files"):
                '[{"unit_file":"cups.service","state":"enabled"},'
                '{"unit_file":"ssh.service","state":"enabled"}]',
            ("systemctl", "show", "-p", systemd.SHOW_PROPS):
                "Id=cups.service\nTriggeredBy=cups.socket cups.path\n\n"
                "Id=ssh.service\nTriggeredBy=\n",
            ("systemctl", "show", "-p", systemd.TRIGGER_PROPS):
                "Id=cups.path\nUnitFileState=enabled\nFragmentPath=/usr/lib/systemd/system/cups.path"
                "\n\nId=cups.socket\nUnitFileState=disabled\n"
                "FragmentPath=/usr/lib/systemd/system/cups.socket\n",
        })
        units = {u.name: u for u in systemd.list_units(runner, user=False)}
        self.assertEqual(units["cups.service"].triggers, (
            systemd.Trigger("cups.socket", "disabled", "/usr/lib/systemd/system/cups.socket"),
            systemd.Trigger("cups.path", "enabled", "/usr/lib/systemd/system/cups.path")))
        self.assertEqual(units["ssh.service"].triggers, ())
        shows = [c for c in runner.calls if c[1] == "show"]
        self.assertEqual(len(shows), 2)
        self.assertEqual(shows[1][-3:], ["--", "cups.path", "cups.socket"])

    def test_dbus_activated_units(self):
        with tempfile.TemporaryDirectory() as d:
            services = os.path.join(d, "dbus-1", "system-services")
            os.makedirs(services)
            for name, body in (("org.freedesktop.UPower.service",
                                "[D-BUS Service]\nName=org.freedesktop.UPower\n"
                                "Exec=/usr/libexec/upowerd\nUser=root\n"
                                "SystemdService=upower.service\n"),
                               ("org.bluez.service", "[D-BUS Service]\nName=org.bluez\n"
                                "SystemdService=dbus-org.bluez.service\n"),
                               ("plain.service", "[D-BUS Service]\nName=x\nExec=/bin/x\n")):
                with open(os.path.join(services, name), "w") as f:
                    f.write(body)
            self.assertEqual(systemd.dbus_activated([services, os.path.join(d, "missing")]),
                             {"upower.service", "dbus-org.bluez.service"})

    def test_enabled_instances_of_templates_are_listed(self):
        """list-unit-files shows only 'getty@.service enabled'; the instance comes from list-units."""
        runner = FakeRunner({
            ("systemctl", "-o", "json", "list-unit-files"):
                '[{"unit_file":"getty@.service","state":"enabled"},'
                '{"unit_file":"wg-quick@.service","state":"indirect"},'
                '{"unit_file":"user@.service","state":"static"},'
                '{"unit_file":"ssh.service","state":"enabled"}]',
            ("systemctl", "-o", "json", "list-units"):
                '[{"unit":"getty@tty1.service"},{"unit":"wg-quick@wg0.service"},'
                '{"unit":"wg-quick@old.service"},{"unit":"user@1000.service"}]',
            ("systemctl", "show"): "Id=ssh.service\nUnitFileState=enabled\n\n"
                                   "Id=getty@tty1.service\nUnitFileState=enabled\n"
                                   "FragmentPath=/usr/lib/systemd/system/getty@.service\n\n"
                                   "Id=wg-quick@wg0.service\nUnitFileState=enabled\n\n"
                                   "Id=wg-quick@old.service\nUnitFileState=disabled\n",
        })
        units = {u.name: u for u in systemd.list_units(runner, user=False)}
        self.assertEqual({n: u.state for n, u in units.items()},
                         {"ssh.service": "enabled", "getty@tty1.service": "enabled",
                          "wg-quick@wg0.service": "enabled", "wg-quick@old.service": "disabled"})
        self.assertEqual(units["getty@tty1.service"].fragment, "/usr/lib/systemd/system/getty@.service")
        listing = next(c for c in runner.calls if "list-units" in c)
        self.assertEqual(listing[-2:], ["getty@*.service", "wg-quick@*.service"])
        # list-units failing only loses the instances.
        runner.answers[("systemctl", "-o", "json", "list-units")] = None
        self.assertEqual([u.name for u in systemd.list_units(runner, user=False)], ["ssh.service"])

    def test_unit_files_listed_once_for_every_type(self):
        """Services, their triggers and the timers share one untyped list-unit-files: each
        listing costs about 0.4 s inside systemd whatever --type says."""
        runner = FakeRunner({
            ("systemctl", "-o", "json", "list-unit-files"):
                '[{"unit_file":"a.service","state":"enabled"},'
                '{"unit_file":"a.path","state":"enabled"}]'})
        files = systemd.UnitFiles(runner, False)
        self.assertEqual(json.loads(files.text((".service",))),
                         [{"unit_file": "a.service", "state": "enabled"}])
        self.assertEqual(json.loads(files.text((".timer", ".path"))),
                         [{"unit_file": "a.path", "state": "enabled"}])
        self.assertEqual(runner.calls, [["systemctl", "-o", "json", "list-unit-files",
                                         "--no-pager"]])
        broken = systemd.UnitFiles(FakeRunner({("systemctl",): "oops"}), False)
        self.assertEqual(broken.text((".service",)), "oops")   # the parser reports it

    def test_list_units_user_and_failure(self):
        runner = FakeRunner({
            ("systemctl", "--user", "-o", "json", "list-unit-files"): fixture("user-unit-files.json"),
            ("systemctl", "--user", "show"): fixture("user-show.txt"),
        })
        units = {u.name: u for u in systemd.list_units(runner, user=True)}
        self.assertTrue(units["pipewire.service"].user)
        self.assertEqual(units["pipewire.service"].fragment, "/usr/lib/systemd/user/pipewire.service")
        with self.assertRaises(BackendError):  # "could not read", not "there are none"
            systemd.list_units(FakeRunner(), user=True)

    def test_unit_enabled_only_through_an_alias_link_counts_as_enabled(self):
        """gdm.service is 'disabled' but display-manager.service links to it from /etc."""
        with tempfile.TemporaryDirectory() as etc:
            os.symlink("/usr/lib/systemd/system/gdm3.service",
                       os.path.join(etc, "display-manager.service"))
            runner = FakeRunner({
                ("systemctl", "-o", "json", "list-unit-files"):
                    '[{"unit_file":"gdm.service","state":"disabled"},'
                    '{"unit_file":"brltty.service","state":"disabled"},'
                    '{"unit_file":"gdm3.service","state":"alias"}]',
                ("systemctl", "show"): "Id=gdm.service\nNames=gdm.service gdm3.service "
                                       "display-manager.service\n\nId=brltty.service\n"
                                       "Names=brltty.service\n",
            })
            units = {u.name: u.state for u in systemd.list_units(runner, False, link_dir=etc)}
        self.assertEqual(units, {"gdm.service": "enabled", "brltty.service": "disabled"})

    def test_has_any_link_sees_alias_links(self):
        with tempfile.TemporaryDirectory() as d:
            os.symlink("/usr/lib/systemd/user/obex.service",
                       os.path.join(d, "dbus-org.bluez.obex.service"))
            os.symlink("/dev/null", os.path.join(d, "masked.service"))
            self.assertTrue(systemd.has_any_link([d], "obex.service"))
            self.assertFalse(systemd.has_wants_link([d], "obex.service"))
            self.assertFalse(systemd.has_any_link([d, "/nonexistent"], "other.service"))
            self.assertFalse(systemd.has_any_link([d], "null"))

    def test_units_turned_on_by_hand(self):
        with tempfile.TemporaryDirectory() as d:
            outside = os.path.join(d, "dotfiles", "x.service")
            os.makedirs(os.path.dirname(outside))
            with open(outside, "w") as f:
                f.write("[Service]\nExecStart=/bin/true\n# [Install]\n")
            conf = os.path.join(d, "conf")
            os.makedirs(conf)
            os.symlink(outside, os.path.join(conf, "x.service"))
            os.symlink("/usr/lib/systemd/system/y.service", os.path.join(conf, "y.service"))
            os.symlink("/dev/null", os.path.join(conf, "z.service"))
            self.assertTrue(systemd.linked_by_hand(conf, "x.service"))
            self.assertFalse(systemd.linked_by_hand(conf, "y.service"))
            self.assertFalse(systemd.linked_by_hand(conf, "z.service"))
            self.assertFalse(systemd.linked_by_hand(conf, "missing.service"))
            self.assertIs(systemd.has_install_section(outside), False)
            with open(outside, "w") as f:
                f.write("[Service]\nExecStart=/bin/true\n[Install]\nWantedBy = default.target\n")
            self.assertIs(systemd.has_install_section(outside), True)
            self.assertIsNone(systemd.has_install_section(os.path.join(d, "nope.service")))

    def test_has_wants_link(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "default.target.wants"))
            os.symlink("/x", os.path.join(d, "default.target.wants", "pipewire.service"))
            self.assertTrue(systemd.has_wants_link([d], "pipewire.service"))
            self.assertFalse(systemd.has_wants_link([d, "/nonexistent"], "other.service"))


class FakeBus:
    def __init__(self, enable_reply=(True, [("symlink", "a", "b")]), error=None,
                 disable_changes=()):
        self.calls = []
        self.enable_reply = enable_reply
        self.error = error
        self.disable_changes = list(disable_changes)

    def __call__(self, user, method, params, reply_type):
        self.calls.append((user, method, params.unpack() if params else None))
        if self.error:
            raise self.error
        if method == "EnableUnitFiles":
            return GLib.Variant("(ba(sss))", self.enable_reply)
        if method == "DisableUnitFiles":
            return GLib.Variant("(a(sss))", (self.disable_changes,))
        return None


CUPS_OFF = [("unlink", f"/etc/systemd/system/{d}.wants/{n}", "") for d, n in (
    ("printer.target", "cups.service"), ("sockets.target", "cups.socket"),
    ("multi-user.target", "cups.path"))]


class EnableTest(unittest.TestCase):
    def test_enable_then_reload_on_right_bus(self):
        bus = FakeBus()
        systemd.set_unit_enabled(bus, "x.service", user=False, enabled=True)
        self.assertEqual(bus.calls, [(False, "EnableUnitFiles", (["x.service"], False, False)),
                                     (False, "Reload", None)])

    def test_disable_user_unit(self):
        bus = FakeBus()
        systemd.set_unit_enabled(bus, "x.service", user=True, enabled=False)
        self.assertEqual(bus.calls, [(True, "DisableUnitFiles", (["x.service"], False)),
                                     (True, "Reload", None)])

    def test_service_and_its_triggers_in_one_call(self):
        bus = FakeBus()
        systemd.set_unit_enabled(bus, "x.service", True, False, ("x.path",))
        systemd.set_unit_enabled(bus, "x.service", True, True, ("x.path",))
        self.assertEqual(bus.calls, [
            (True, "DisableUnitFiles", (["x.service", "x.path"], False)), (True, "Reload", None),
            (True, "EnableUnitFiles", (["x.service", "x.path"], False, False)),
            (True, "Reload", None)])

    def test_also_units_are_put_back(self):
        """DisableUnitFiles(cups.service) also disables cups.socket and cups.path (its Also=):
        those are Ubuntu's triggers and are enabled again right away."""
        bus = FakeBus(disable_changes=CUPS_OFF)
        not_back = systemd.set_unit_enabled(bus, "cups.service", False, False,
                                            keep=("cups.socket", "cups.path", "other.socket"))
        self.assertEqual(not_back, ())
        self.assertEqual([c[1:] for c in bus.calls], [
            ("DisableUnitFiles", (["cups.service"], False)),
            ("EnableUnitFiles", (["cups.path", "cups.socket"], False, False)),
            ("Reload", None)])
        # Turning on puts back only the Also= units that the call newly turned on.
        bus = FakeBus(enable_reply=(True, [("symlink", "/etc/x.wants/cups.socket", "/usr/x")]))
        systemd.set_unit_enabled(bus, "cups.service", False, True, keep=("cups.socket",))
        self.assertEqual(bus.calls[1][1:], ("DisableUnitFiles", (["cups.socket"], False)))

    def test_also_units_not_put_back_are_returned(self):
        class PutBackCancelled(FakeBus):
            def __call__(self, user, method, params, reply_type):
                if method == "EnableUnitFiles":
                    raise AuthCancelled()
                return super().__call__(user, method, params, reply_type)
        with self.assertLogs("exora.core.systemd", level="WARNING"):
            not_back = systemd.set_unit_enabled(PutBackCancelled(disable_changes=CUPS_OFF),
                                                "cups.service", False, False,
                                                keep=("cups.socket", "cups.path"))
        self.assertEqual(not_back, ("cups.path", "cups.socket"))

    def test_install_also(self):
        with tempfile.NamedTemporaryFile("w", suffix=".service") as f:
            f.write("[Unit]\nAlso=not-this.socket\n[Install]\nWantedBy=multi-user.target\n"
                    "Also=cups.socket cups.path\nAlso=x.timer\n")
            f.flush()
            self.assertEqual(systemd.install_also(f.name), ("cups.socket", "cups.path", "x.timer"))
            self.assertTrue(systemd.has_install_section(f.name))
        self.assertEqual(systemd.install_also("/nonexistent"), ())

    def test_enable_without_install_section(self):
        with self.assertRaises(BackendError):
            systemd.set_unit_enabled(FakeBus(enable_reply=(False, [])), "x.service", False, True)

    def test_cancelled_reload_still_counts_as_changed(self):
        class ReloadCancelled(FakeBus):
            def __call__(self, user, method, params, reply_type):
                if method == "Reload":
                    raise AuthCancelled()
                return super().__call__(user, method, params, reply_type)
        with self.assertLogs("exora.core.systemd", level="WARNING"):
            systemd.set_unit_enabled(ReloadCancelled(), "x.service", user=False, enabled=False)

    def test_errors_propagate(self):
        with self.assertRaises(AuthCancelled):
            systemd.set_unit_enabled(FakeBus(error=AuthCancelled()), "x.service", False, False)

    def test_error_mapping(self):
        self.assertIsInstance(systemd.map_dbus_error("org.freedesktop.DBus.Error.AccessDenied", "x"),
                              AuthCancelled)
        e = systemd.map_dbus_error("org.freedesktop.DBus.Error.InteractiveAuthorizationRequired", "x")
        self.assertNotIsInstance(e, AuthCancelled)
        self.assertIn("password", e.user_message)
        self.assertIn("boom", systemd.map_dbus_error(None, "boom").user_message)

    def test_real_remote_error_name_is_mapped(self):
        """The remote error name GDBus encodes in a GLib.Error is recovered and mapped."""
        err = GLib.Error.new_literal(
            Gio.dbus_error_quark(),
            "GDBus.Error:org.freedesktop.DBus.Error.AccessDenied: Access denied", 9)
        name = Gio.DBusError.get_remote_error(err)
        self.assertIsInstance(systemd.map_dbus_error(name, err.message), AuthCancelled)


USER_UNIT_DIR = os.path.expanduser("~/.config/systemd/user")


@unittest.skipUnless(os.environ.get("DBUS_SESSION_BUS_ADDRESS") and os.path.isdir(USER_UNIT_DIR),
                     "needs a user session bus")
class DummyUserUnitIntegrationTest(unittest.TestCase):
    """Real session-bus enable/disable of a throwaway exora-test-*.service unit."""

    @classmethod
    def setUpClass(cls):
        """Remove dummies a killed earlier run left behind (addCleanup never ran for them).
        Only files older than a few minutes, so a run going on in parallel is left alone."""
        stale = time.time() - 300
        swept = False
        for path in glob.glob(os.path.join(USER_UNIT_DIR, "exora-test-*.service")) + \
                glob.glob(os.path.join(USER_UNIT_DIR, "*.wants", "exora-test-*.service")):
            assert os.path.basename(path).startswith("exora-test-")
            if os.lstat(path).st_mtime < stale:
                os.remove(path)
                swept = True
        if swept:
            subprocess.run(["systemctl", "--user", "daemon-reload"], timeout=10)

    def setUp(self):
        self.name = f"exora-test-{uuid.uuid4().hex[:8]}.service"
        assert self.name.startswith("exora-test-")
        self.path = os.path.join(USER_UNIT_DIR, self.name)
        self.addCleanup(self._cleanup)  # registered before anything is created
        with open(self.path, "w") as f:
            f.write("[Unit]\nDescription=Exora test dummy (safe to delete)\n\n"
                    "[Service]\nType=oneshot\nExecStart=/bin/true\n\n"
                    "[Install]\nWantedBy=default.target\n")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=10)

    def _cleanup(self):
        assert self.name.startswith("exora-test-")
        link = os.path.join(USER_UNIT_DIR, "default.target.wants", self.name)
        for p in (link, self.path):
            if os.path.lexists(p):
                os.remove(p)
        subprocess.run(["systemctl", "--user", "daemon-reload"], timeout=10)

    def test_enable_disable_on_session_bus(self):
        self.assertEqual(systemd.unit_file_state(run_command, self.name, True), "disabled")
        systemd.set_unit_enabled(systemd.dbus_call, self.name, user=True, enabled=True)
        self.assertEqual(systemd.unit_file_state(run_command, self.name, True), "enabled")
        systemd.set_unit_enabled(systemd.dbus_call, self.name, user=True, enabled=False)
        self.assertEqual(systemd.unit_file_state(run_command, self.name, True), "disabled")
        active = run_command(["systemctl", "--user", "show", "-p", "ActiveState", "--value", self.name])
        self.assertEqual(active.strip(), "inactive")  # never started

    def test_backend_lists_and_toggles_the_dummy_unit(self):
        x = TempXdg()  # keeps the backend away from the real autostart folders
        self.addCleanup(x.cleanup)
        backend = Backend(dirs=x.dirs, home=x.home, ext_call=FakeShell())
        item = next(i for i in backend.load() if i.id == self.name)
        self.assertIs(item.kind, Kind.BACKGROUND)
        self.assertFalse(item.enabled)
        self.assertTrue(item.can_toggle)
        self.assertTrue(backend.set_enabled(item, True).enabled)
        self.assertFalse(backend.set_enabled(item, False).enabled)
        active = run_command(["systemctl", "--user", "show", "-p", "ActiveState", "--value", self.name])
        self.assertEqual(active.strip(), "inactive")  # never started

    def test_unknown_unit_is_a_clear_error(self):
        with self.assertRaises(BackendError) as ctx:
            systemd.set_unit_enabled(systemd.dbus_call, "exora-test-missing.service",
                                     user=True, enabled=True)
        self.assertFalse(ctx.exception.user_message.startswith("GDBus.Error"))


if __name__ == "__main__":
    unittest.main()
