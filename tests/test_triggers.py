# SPDX-License-Identifier: GPL-3.0-or-later
"""Section C: a service's own .path/.timer/.socket triggers are switched together with it;
the system's triggers and D-Bus activation only explain that it can still start."""
import json
import os
import unittest

from gi.repository import GLib

from exora.core import systemd
from exora.core.model import AuthCancelled, BackendError, PartlyChanged
from tests.test_backend import BackendCase, FakeBus, fake_runner

INSTALL = "[Unit]\nDescription=x\n[Install]\nWantedBy=default.target\n"


class UnitFilesBus(FakeBus):
    """Changes the unit file states the way systemd would."""

    def __init__(self, states):
        super().__init__()
        self.states = states

    def __call__(self, user, method, params, reply_type):
        if method in ("EnableUnitFiles", "DisableUnitFiles"):
            for name in params.unpack()[0]:
                self.states[name] = "enabled" if method == "EnableUnitFiles" else "disabled"
        return super().__call__(user, method, params, reply_type)


class TriggerTest(BackendCase):
    def setUp(self):
        super().setUp()
        user_dir = os.path.join(self.x.config_home, "systemd", "user")
        self.files = {name: self.x.write(user_dir, name, body) for name, body in (
            ("extension-patch.service", INSTALL), ("extension-patch.path", INSTALL),
            ("off-svc.service", INSTALL), ("off-svc.path", INSTALL),
            ("nolink.service", INSTALL), ("nolink.path", "[Path]\nPathChanged=/tmp/x\n"),
            ("shared.service", INSTALL), ("shared.path", INSTALL),
            ("late.service", INSTALL), ("late.path", INSTALL))}
        # shared.path is turned on for all users: it can't be put back from here.
        os.symlink(self.files["shared.path"],
                   os.path.join(self.global_units, "default.target.wants", "shared.path"))
        services = {"extension-patch.service": ("enabled", "extension-patch.path"),
                    "off-svc.service": ("disabled", "off-svc.path"),
                    "nolink.service": ("enabled", "nolink.path"),
                    "shared.service": ("enabled", "shared.path"),
                    "pipewire.service": ("enabled", "pipewire.socket masked.socket"),
                    # late.path is disabled and not loaded: only its own Triggers= names it.
                    "late.service": ("disabled", "")}
        triggers = {"extension-patch.path": ("enabled", self.files["extension-patch.path"]),
                    "off-svc.path": ("enabled", self.files["off-svc.path"]),
                    "nolink.path": ("enabled", self.files["nolink.path"]),
                    "shared.path": ("enabled", self.files["shared.path"]),
                    "pipewire.socket": ("enabled", "/usr/lib/systemd/user/pipewire.socket"),
                    "masked.socket": ("masked", "/usr/lib/systemd/user/masked.socket"),
                    "late.path": ("disabled", self.files["late.path"])}
        self.states = {name: state for name, (state, _t) in {**services, **triggers}.items()}
        self.runner = fake_runner({
            ("systemctl", "--user", "-o", "json", "list-unit-files"):
                json.dumps([{"unit_file": n, "state": s} for n, (s, _t) in
                            {**services, **triggers}.items()]),
            ("systemctl", "--user", "show", "-p", systemd.SHOW_PROPS): "\n\n".join(
                f"Id={n}\nUnitFileState={s}\nTriggeredBy={t}\nFragmentPath="
                f"{self.files.get(n, '/usr/lib/systemd/user/' + n)}" for n, (s, t) in services.items()),
            ("systemctl", "--user", "show", "-p", systemd.TRIGGER_PROPS): "\n\n".join(
                f"Id={n}\nUnitFileState={s}\nFragmentPath={f}\n"
                f"Triggers={n.rsplit('.', 1)[0]}.service"
                for n, (s, f) in triggers.items()),
            ("systemctl", "--user", "is-enabled"): lambda argv: self.states[argv[-1]] + "\n",
        })
        self.write_dbus("system-services", "cups.service", self.x.sys_data)
        self.write_dbus("services", "off-svc.service", self.x.data_home)
        self.backend = self.make(self.runner)
        self.items = {i.key: i for i in self.backend.load()}

    def write_dbus(self, folder, unit, base):
        self.x.write(os.path.join(base, "dbus-1", folder), f"org.x.{unit}",
                     f"[D-BUS Service]\nName=org.x\nSystemdService={unit}\n")

    def bg(self, name):
        return self.items[f"background:{name}"]

    def test_own_trigger_is_linked(self):
        item = self.bg("extension-patch.service")
        self.assertEqual(item.linked_units, ("extension-patch.path",))
        self.assertIsNone(item.on_demand)
        self.assertTrue(item.can_toggle)

    def test_unloaded_trigger_is_found_from_its_own_side(self):
        """systemd fills TriggeredBy= only while the trigger is loaded; after a new login a
        disabled .path is not, so it must still pair with its service and be turned on with it."""
        item = self.bg("late.service")
        self.assertEqual((item.linked_units, item.enabled), (("late.path",), False))
        self.assertNotIn("scheduled:user:late.path", self.items)

    def test_on_while_only_its_trigger_is_on(self):
        item = self.bg("off-svc.service")
        self.assertEqual(item.linked_units, ("off-svc.path",))
        self.assertTrue(item.enabled)

    def test_triggers_that_cannot_be_switched_explain_instead(self):
        self.assertEqual(self.bg("nolink.service").linked_units, ())       # no [Install]
        self.assertEqual(self.bg("nolink.service").on_demand, "nolink.path")
        self.assertEqual(self.bg("shared.service").linked_units, ())       # for all users
        self.assertEqual(self.bg("shared.service").on_demand, "shared.path")
        # Ubuntu's socket explains, a masked one can't start anything.
        self.assertEqual(self.bg("pipewire.service").linked_units, ())
        self.assertEqual(self.bg("pipewire.service").on_demand, "pipewire.socket")

    def test_dbus_activation(self):
        self.assertEqual(self.items["service:cups.service"].on_demand, systemd.ON_DEMAND_DBUS)
        self.assertEqual(self.items["service:anydesk.service"].on_demand, None)
        # Its own .path is switched with it, but D-Bus can still start it when it is off.
        self.assertEqual(self.bg("off-svc.service").on_demand, systemd.ON_DEMAND_DBUS)

    def test_turn_off_switches_service_and_trigger_in_one_call(self):
        bus = UnitFilesBus(self.states)
        backend = self.make(self.runner, bus=bus)
        self.runner.calls.clear()
        new = backend.set_enabled(self.bg("extension-patch.service"), False)
        self.assertFalse(new.enabled)
        # One call for both, then the .path is stopped so it can't start the service again
        # this session. The service itself is never stopped.
        self.assertEqual(bus.params, [
            ("DisableUnitFiles", (["extension-patch.service", "extension-patch.path"], False)),
            ("Reload", None), ("StopUnit", ("extension-patch.path", "replace"))])
        # What was on before (for turning back on), then the read-back.
        read_back = [c[-1] for c in self.runner.calls if "is-enabled" in c]
        self.assertEqual(read_back, ["extension-patch.service", "extension-patch.path"] * 2)

    def test_undo_restores_only_what_was_on(self):
        """off-svc.service itself was off; only its .path was on. Undo must not turn the
        service on too (it would then start at every login), and starts the .path again."""
        bus = UnitFilesBus(self.states)
        backend = self.make(self.runner, bus=bus)
        off = backend.set_enabled(self.bg("off-svc.service"), False)
        self.assertFalse(off.enabled)
        bus.params.clear()
        on = backend.set_enabled(off, True)
        self.assertTrue(on.enabled)
        self.assertEqual(bus.params, [("EnableUnitFiles", (["off-svc.path"], False, False)),
                                      ("Reload", None), ("StartUnit", ("off-svc.path", "replace"))])
        self.assertEqual(self.states["off-svc.service"], "disabled")

    def test_turn_on_after_the_linked_units_changed(self):
        """A remembered trigger that is no longer linked (removed, then F5) is not sent."""
        bus = UnitFilesBus(self.states)
        backend = self.make(self.runner, bus=bus)
        off = backend.set_enabled(self.bg("off-svc.service"), False)
        bus.params.clear()
        on = backend.set_enabled(off.with_(linked_units=()), True)
        self.assertTrue(on.enabled)
        self.assertEqual(bus.params[0], ("EnableUnitFiles", (["off-svc.service"], False, False)))
        self.assertNotIn("StartUnit", [m for m, _p in bus.params])

    def test_stop_cancelled_is_partly_changed(self):
        class StopCancelled(UnitFilesBus):
            def __call__(self, user, method, params, reply_type):
                if method == "StopUnit":
                    raise AuthCancelled()
                return super().__call__(user, method, params, reply_type)
        backend = self.make(self.runner, bus=StopCancelled(self.states))
        with self.assertRaises(PartlyChanged) as cm:
            backend.set_enabled(self.bg("extension-patch.service"), False)
        self.assertFalse(cm.exception.item.enabled)
        self.assertIn("extension-patch.path wasn’t stopped now", cm.exception.user_message)

    def test_turn_on_and_undo(self):
        item = self.bg("extension-patch.service").with_(enabled=False)
        new = self.backend.set_enabled(item, True)
        self.assertTrue(new.enabled)
        self.assertEqual(self.bus.params[0], (
            "EnableUnitFiles", (["extension-patch.service", "extension-patch.path"],
                                False, False)))
        self.assertNotIn("StartUnit", [m for m, _p in self.bus.params])

    def test_trigger_still_on_is_not_changed(self):
        self.states["extension-patch.service"] = "disabled"   # the .path stays enabled
        with self.assertRaises(BackendError) as cm:
            self.backend.set_enabled(self.bg("extension-patch.service"), False)
        self.assertIn("extension-patch.path is still on", cm.exception.user_message)

    def test_only_trigger_units_are_sent(self):
        item = self.bg("extension-patch.service").with_(linked_units=("other.service",))
        with self.assertRaises(BackendError):
            self.backend.set_enabled(item, False)
        self.assertEqual(self.bus.calls, [])

    def test_trigger_owners_asked_in_the_same_dpkg_call(self):
        searches = [c for c in self.runner.calls if c[:2] == ["dpkg", "-S"]]
        self.assertEqual(len(searches), 1)
        self.assertIn("/usr/lib/systemd/user/pipewire.socket", searches[0])


class AlsoBus(FakeBus):
    """DisableUnitFiles(cups.service) answers like systemd: its Also= units went off too."""

    def __init__(self, put_back_error=None):
        super().__init__()
        self.put_back_error = put_back_error

    def __call__(self, user, method, params, reply_type):
        if method == "DisableUnitFiles":
            super().__call__(user, method, params, reply_type)
            return GLib.Variant("(a(sss))", ([
                ("unlink", f"/etc/systemd/system/x.wants/{n}", "")
                for n in ("cups.service", "cups.socket", "cups.path")],))
        if method == "EnableUnitFiles" and self.put_back_error:
            self.calls.append((user, method))
            raise self.put_back_error
        return super().__call__(user, method, params, reply_type)


class AlsoTest(BackendCase):
    """systemd switches the units in a service's [Install] Also= along with it. Ubuntu's
    triggers (cups.socket, cups.path) are never switched here, so they are put back."""

    def setUp(self):
        super().setUp()
        fragment = self.x.write(self.x.root, "cups.service",
                                "[Install]\nWantedBy=printer.target\nAlso=cups.socket cups.path\n")
        self.cups = self.items["cups.service"].with_(source_path=fragment, can_toggle=True)
        self.runner = fake_runner({("systemctl", "is-enabled"): "disabled\n"})

    def test_put_back_right_away(self):
        bus = AlsoBus()
        new = self.make(self.runner, bus=bus).set_enabled(self.cups, False)
        self.assertFalse(new.enabled)
        self.assertEqual(bus.params[:2], [
            ("DisableUnitFiles", (["cups.service"], False)),
            ("EnableUnitFiles", (["cups.path", "cups.socket"], False, False))])

    def test_not_put_back_is_said(self):
        bus = AlsoBus(put_back_error=AuthCancelled())
        with self.assertLogs("exora.core.systemd", level="WARNING"), \
                self.assertRaises(PartlyChanged) as cm:
            self.make(self.runner, bus=bus).set_enabled(self.cups, False)
        self.assertFalse(cm.exception.item.enabled)
        self.assertIn("cups.path, cups.socket", cm.exception.user_message)


if __name__ == "__main__":
    unittest.main()
