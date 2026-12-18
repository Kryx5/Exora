# SPDX-License-Identifier: GPL-3.0-or-later
import os
import unittest

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from exora.core import cron, timers  # noqa: E402
from exora.core.model import (AuthCancelled, BackendError, Kind, Origin,  # noqa: E402
                                    PartlyChanged, Risk, default_visible)
from exora.ui.rows import scheduled_words  # noqa: E402
from tests.helpers import FakeRunner, fixture  # noqa: E402
from tests.test_backend import BackendCase, FakeBus, fake_runner  # noqa: E402


class TimerParseTest(unittest.TestCase):
    def schedules(self, name, user):
        shown = timers.parse_show(fixture(name))
        return {n: timers.schedule_words(p, user) for n, p in shown.items()}

    def test_schedule_words_from_this_machine(self):
        user = self.schedules("user-timer-show.txt", True)
        self.assertEqual(user["notes-sync.timer"], "Every 2 min, first run 1 min after login")
        self.assertEqual(user["home-backup.timer"], "Daily")
        self.assertEqual(user["snap.firmware-updater.firmware-notifier.timer"],
                         "Daily at 00:00, 03:00, 06:00, 09:00, 12:00, 15:00, 18:00 and 21:00")
        self.assertEqual(user["ubuntu-insights-collect.timer"], "Every month, first run 5 min after boot")
        self.assertTrue(user["extension-patch.path"].startswith("When /"))
        self.assertTrue(user["extension-patch.path"].endswith("extension.js changes"))
        self.assertTrue(user["ubuntu-report.path"].endswith("pending appears"))
        system = self.schedules("system-timer-show.txt", False)
        self.assertEqual(system["apt-daily.timer"], "Daily at 06:00 and 18:00")
        self.assertEqual(system["sysstat-collect.timer"], "Every 10 min")
        self.assertEqual(system["fwupd-refresh.timer"], "Hourly")
        self.assertEqual(system["fstrim.timer"], "Weekly on Monday")
        self.assertEqual(system["e2scrub_all.timer"], "Weekly on Sunday at 03:10")
        self.assertEqual(system["apport-autoreport.timer"], "Every 3 hours, first run 1 hour after boot")
        self.assertEqual(system["anacron.timer"], "*-*-* 07..23:30:00")   # unusual: shown as is
        self.assertEqual(system["motd-news.timer"], "Daily at 00:00 and 12:00, and 1 min after boot")
        self.assertEqual(system["apport-autoreport.path"], "When /var/crash changes")

    def test_repeated_keys_are_all_kept_in_any_order(self):
        text = ("Id=a.timer\nTimersMonotonic={ OnStartupUSec=1min ; next_elapse=0 }\n"
                "TimersMonotonic={ OnUnitActiveUSec=6h ; next_elapse=0 }\nDescription=A\n"
                "Description=ignored\n")
        props = timers.parse_show(text)["a.timer"]
        self.assertEqual(len(props["TimersMonotonic"]), 2)
        self.assertEqual(props["Description"], ["A"])
        self.assertEqual(timers.schedule_words(props, True), "Every 6 hours, first run 1 min after login")

    def test_calendar_and_durations(self):
        for expr, words in (("*-*-* 00:00:00", "Daily"), ("*-*-* 06:30:00", "Daily at 06:30"),
                            ("*-*-01 00:00:00", "Monthly"), ("Mon *-*-* 00:00:00", "Weekly on Monday"),
                            ("*-*-* *:00/15:00", "Every 15 min"), ("Xyz *-*-* 00:00:00",
                                                                    "Xyz *-*-* 00:00:00")):
            self.assertEqual(timers.calendar_words(expr), words, expr)
        self.assertEqual(timers.duration_words("1h 30min"), "1 hour 30 min")
        self.assertEqual(timers.duration_words("2d"), "2 days")
        self.assertEqual(timers.schedule_words({}, True), "When something starts it")

    def test_list_timers_times(self):
        times = timers.parse_list_timers(fixture("system-list-timers.json"))
        self.assertEqual(times["apport-autoreport.timer"], (None, None))  # null next, 0 last
        self.assertTrue(all(isinstance(v, int) for v in times["apt-daily.timer"]))
        self.assertEqual(timers.parse_list_timers("not json"), {})
        self.assertEqual(timers.parse_list_timers(None), {})

    def test_relative_time(self):
        now = 1_000_000.0
        us = lambda s: int((now + s) * 1_000_000)  # noqa: E731
        self.assertEqual(timers.relative_time(us(150), now), "in 2 min")
        self.assertEqual(timers.relative_time(us(-3 * 3600), now), "3 h ago")
        self.assertEqual(timers.relative_time(us(-2 * 86400), now), "2 days ago")
        self.assertEqual(timers.relative_time(us(-5), now), "just now")
        self.assertIsNone(timers.relative_time(None, now))

    def test_list_timers_batches_and_skips(self):
        runner = FakeRunner({
            ("systemctl", "--user", "-o", "json", "list-unit-files"): fixture("user-timer-files.json"),
            ("systemctl", "--user", "show", "-p", timers.TIMER_PROPS): fixture("user-timer-show.txt"),
            ("systemctl", "--user", "show", "-p", timers.SERVICE_PROPS):
                fixture("user-timer-services.txt"),
            ("systemctl", "--user", "list-timers"): fixture("user-list-timers.json"),
        })
        found = {t.name: t for t in timers.list_timers(runner, True)}
        self.assertNotIn("update-notifier-crash.path", found)       # static
        export = found["notes-sync.timer"]
        self.assertEqual(export.service, "notes-sync.service")
        self.assertIn("sync-notes.py", export.command)
        self.assertIsNotNone(export.next_us)
        self.assertEqual(found["systemd-tmpfiles-clean.timer"].state, "disabled")
        self.assertEqual(sum(c[:3] == ["systemctl", "--user", "show"] for c in runner.calls), 2)

    def test_failed_show_lists_nothing(self):
        """Without Triggers= a folded path unit (extension-patch.path) would get a switch."""
        runner = FakeRunner({
            ("systemctl", "--user", "-o", "json", "list-unit-files"): fixture("user-timer-files.json"),
            ("systemctl", "--user", "show"): None,
        })
        with self.assertRaises(BackendError):
            timers.list_timers(runner, True)

    def test_inactive_timer_and_missing_job(self):
        """On in its file but not started (stopped by hand, or a condition not met) is not
        "on and scheduled"; a timer whose .service file is gone can't run at all."""
        runner = FakeRunner({
            ("systemctl", "--user", "-o", "json", "list-unit-files"):
                '[{"unit_file":"a.timer","state":"enabled"},{"unit_file":"b.timer",'
                '"state":"enabled"},{"unit_file":"a.service","state":"static"}]',
            ("systemctl", "--user", "show", "-p", timers.TIMER_PROPS):
                "Id=a.timer\nActiveState=inactive\nTriggers=a.service\n\n"
                "Id=b.timer\nActiveState=active\nTriggers=gone.service\n",
            ("systemctl", "--user", "show", "-p", timers.SERVICE_PROPS):
                "Id=a.service\nLoadState=loaded\nExecStart={ path=/bin/true ; argv[]=/bin/true "
                "; ignore_errors=no }\n\nId=gone.service\nLoadState=not-found\n",
        })
        found = {t.name: t for t in timers.list_timers(runner, True)}
        self.assertEqual((found["a.timer"].active, found["a.timer"].service_missing),
                         (False, False))
        self.assertEqual((found["b.timer"].active, found["b.timer"].service_missing),
                         (True, True))

    def test_enabled_instances_of_template_timers_are_listed(self):
        """list-unit-files shows only 'backup@.timer indirect', never backup@docs.timer."""
        runner = FakeRunner({
            ("systemctl", "--user", "-o", "json", "list-unit-files"):
                '[{"unit_file":"backup@.timer","state":"indirect"},'
                '{"unit_file":"backup@.service","state":"static"}]',
            ("systemctl", "--user", "-o", "json", "list-units"):
                '[{"unit":"backup@docs.timer"},{"unit":"backup@docs.service"}]',
            ("systemctl", "--user", "show", "-p", timers.TIMER_PROPS):
                "Id=backup@docs.timer\nUnitFileState=enabled\nActiveState=active\n"
                "Triggers=backup@docs.service\n",
            ("systemctl", "--user", "show", "-p", timers.SERVICE_PROPS):
                "Id=backup@docs.service\nLoadState=loaded\n",
        })
        found = {t.name: t for t in timers.list_timers(runner, True)}
        self.assertEqual(list(found), ["backup@docs.timer"])
        self.assertEqual(found["backup@docs.timer"].service, "backup@docs.service")
        listing = next(c for c in runner.calls if "list-units" in c)
        self.assertIn("--type=timer,path", listing)
        self.assertEqual(listing[-1], "backup@*.timer")

    def test_risk_table_before_service_prefixes(self):
        risk, reason = timers.risk_for("snapd.snap-repair.timer", "snapd.snap-repair.service")
        self.assertIs(risk, Risk.CAUTION)
        self.assertNotIn("Firefox", reason)
        self.assertIs(timers.risk_for("logrotate.timer", "logrotate.service")[0], Risk.CRITICAL)
        self.assertIs(timers.risk_for("man-db.timer", "man-db.service")[0], Risk.NORMAL)


class CronTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="exora-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def write(self, rel, text="#!/bin/sh\n"):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_fields_words(self):
        for fields, words in (("10 3 * * *", "Daily at 03:10"), ("30 3 * * 0", "Weekly on Sunday at 03:30"),
                              ("0 4 1 * *", "Monthly on day 1 at 04:00"), ("*/5 * * * *", "Every 5 min"),
                              ("17 * * * *", "Hourly at 17 min past"), ("@reboot", "At boot"),
                              ("30 7-23 * * *", "30 7-23 * * *")):
            self.assertEqual(cron.fields_words(fields.split()), words, fields)

    def test_scan_system(self):
        self.write("etc/crontab", "SHELL=/bin/sh\n# comment\n"
                   "17 *\t* * *\troot\tcd / && run-parts --report /etc/cron.hourly\n"
                   "25 6 * * * root test -x /usr/sbin/anacron || { cd / && run-parts --report "
                   "/etc/cron.daily; }\n"
                   "0 5 * * * root /usr/local/bin/nightly --all\n")
        self.write("etc/cron.d/e2scrub_all", "30 3 * * 0 root /a\n10 3 * * * root /b\n")
        self.write("etc/cron.d/.placeholder", "# keep\n")
        self.write("etc/cron.daily/.placeholder")
        self.write("etc/cron.daily/0anacron")
        self.write("etc/cron.daily/dpkg.dpkg-old")
        self.write("etc/cron.daily/apport")
        target = self.write("opt/brave/cron/brave-browser")
        os.symlink(target, os.path.join(self.root, "etc/cron.daily/brave-browser"))
        self.write("usr/sbin/anacron")
        jobs = {j.id.removeprefix(f"cron:{self.root}"): j for j in cron.scan_system(self.root)}
        self.assertEqual(sorted(jobs), ["/etc/cron.d/e2scrub_all", "/etc/cron.daily/apport",
                                        "/etc/cron.daily/brave-browser", "/etc/crontab:5"])
        self.assertEqual(jobs["/etc/crontab:5"].name, "nightly")
        self.assertEqual(jobs["/etc/crontab:5"].schedule, "Daily at 05:00")
        e2 = jobs["/etc/cron.d/e2scrub_all"]
        self.assertEqual((e2.schedule, e2.command), ("Weekly on Sunday at 03:30; Daily at 03:10", "/a\n/b"))
        brave = jobs["/etc/cron.daily/brave-browser"]
        self.assertEqual((brave.target, brave.schedule), (target, "Daily, through anacron"))

    def test_names_skip_shell_words(self):
        """A row is named after the program, not 'sleep' or 'cd' in front of it."""
        jobs = cron.scan_user(FakeRunner({("crontab", "-l"):
            "@reboot sleep 60 && ~/bin/sync.sh\n*/5 * * * * cd ~/proj && ./run.sh\n"
            "0 1 * * * [ -x /usr/lib/x/clean ] && /usr/lib/x/clean\n"}))
        self.assertEqual([j.name for j in jobs], ["sync.sh", "run.sh", "clean"])

    def test_scan_user(self):
        self.assertEqual(cron.scan_user(FakeRunner({("crontab", "-l"): ""})), [])
        self.assertEqual(cron.scan_user(FakeRunner()), [])   # crontab not installed
        jobs = cron.scan_user(FakeRunner({("crontab", "-l"): "MAILTO=x\n\n@daily ~/bin/b --x\n"}))
        self.assertEqual([(j.id, j.name, j.schedule, j.command) for j in jobs],
                         [("crontab:3", "b", "Daily", "~/bin/b --x")])


def key(item_id):
    return f"scheduled:{item_id}"


class ScheduledBackendTest(BackendCase):
    def setUp(self):
        super().setUp()
        self.sched = {i.id: i for i in self.backend.load() if i.kind is Kind.SCHEDULED}

    def test_one_row_per_job(self):
        s = self.sched
        for item_id in ("user:notes-sync.timer", "user:home-backup.timer",
                        "system:apt-daily.timer", "system:apport-autoreport.path"):
            self.assertIn(item_id, s)
        # Their services have rows of their own (Background, Services): no second switch.
        for item_id in ("user:extension-patch.path", "system:cups.path"):
            self.assertNotIn(item_id, s)
        self.assertFalse(any("@" in i for i in s))                        # chrony-dnssrv@.timer
        self.assertEqual(s["user:notes-sync.timer"].key,
                         key("user:notes-sync.timer"))

    def test_user_timers(self):
        export = self.sched["user:notes-sync.timer"]
        self.assertEqual(export.schedule, "Every 2 min, first run 1 min after login")
        self.assertIn("sync-notes.py", export.command)
        self.assertIn("notes-sync.service", export.description)
        self.assertTrue(export.enabled and export.applies_now and export.can_toggle)
        self.assertFalse(export.needs_admin)
        self.assertIs(export.origin, Origin.USER)
        self.assertTrue(default_visible(export))
        self.assertIsNotNone(export.next_run_us)
        self.assertEqual(self.sched["user:home-backup.timer"].schedule, "Daily")

    def test_inactive_and_broken_items(self):
        # snapd.snap-repair.timer: enabled, but its condition fails here, so it is inactive.
        repair = self.sched["system:snapd.snap-repair.timer"]
        self.assertTrue(repair.enabled and repair.inactive)
        self.assertTrue(scheduled_words(repair).startswith("On · Not active now · "))
        self.assertFalse(self.sched["user:notes-sync.timer"].inactive)
        runner = fake_runner({("systemctl", "--user", "show", "-p", timers.SERVICE_PROPS):
                              "Id=notes-sync.service\nLoadState=not-found\n"})
        export = {i.id: i for i in self.make(runner).load()}["user:notes-sync.timer"]
        self.assertEqual(export.broken_reason,
                         "The task it runs (notes-sync.service) is missing")

    def test_system_timers(self):
        s = self.sched
        apt = s["system:apt-daily.timer"]
        self.assertEqual((apt.origin, apt.package, apt.risk, apt.needs_admin),
                         (Origin.SYSTEM, "apt", Risk.CAUTION, True))
        self.assertFalse(default_visible(apt))
        self.assertFalse(s["system:logrotate.timer"].can_toggle)
        self.assertNotIn("Firefox", s["system:snapd.snap-repair.timer"].risk_reason)

    def test_snap_and_all_users_timers(self):
        with open(os.path.join(self.x.root, "seed.yaml"), "w") as f:
            f.write("snaps:\n  - name: firmware-updater\n")
        wants = os.path.join(self.global_units, "timers.target.wants")
        os.makedirs(wants)
        os.symlink("/usr/lib/systemd/user/launchpadlib-cache-clean.timer",
                   os.path.join(wants, "launchpadlib-cache-clean.timer"))
        s = {i.id: i for i in self.backend.load() if i.kind is Kind.SCHEDULED}
        snap = s["user:snap.firmware-updater.firmware-notifier.timer"]
        self.assertEqual((snap.origin, snap.package), (Origin.SYSTEM, "firmware-updater (snap)"))
        lp = s["user:launchpadlib-cache-clean.timer"]
        self.assertFalse(lp.can_toggle)
        self.assertIn("all users", lp.risk_reason)

    def test_turn_user_timer_off_stops_the_timer_only(self):
        runner = fake_runner({("systemctl", "--user", "is-enabled"): "disabled\n"})
        new = self.make(runner).set_enabled(self.sched["user:notes-sync.timer"], False)
        self.assertFalse(new.enabled)
        self.assertEqual(self.bus.calls, [(True, "DisableUnitFiles"), (True, "Reload"),
                                          (True, "StopUnit")])
        self.assertEqual(self.bus.params[0][1], (["notes-sync.timer"], False))
        self.assertEqual(self.bus.params[2][1], ("notes-sync.timer", "replace"))
        self.assertFalse(any("service" in str(p) for _m, p in self.bus.params))

    def test_turn_system_timer_on_starts_it(self):
        item = self.sched["system:man-db.timer"].with_(enabled=False)
        runner = fake_runner({("systemctl", "is-enabled"): "enabled\n"})
        new = self.make(runner).set_enabled(item, True)
        self.assertTrue(new.enabled)
        self.assertEqual(self.bus.calls, [(False, "EnableUnitFiles"), (False, "Reload"),
                                          (False, "StartUnit")])
        self.assertEqual(self.bus.params[2][1], ("man-db.timer", "replace"))

    def test_enable_that_does_not_take_starts_nothing(self):
        item = self.sched["system:man-db.timer"].with_(enabled=False)
        runner = fake_runner({("systemctl", "is-enabled"): "disabled\n"})
        self.assertFalse(self.make(runner).set_enabled(item, True).enabled)
        self.assertNotIn((False, "StartUnit"), self.bus.calls)

    def test_only_timer_and_path_units_are_switched(self):
        item = self.sched["user:notes-sync.timer"].with_(id="user:notes-sync.service")
        with self.assertRaises(BackendError):
            self.backend.set_enabled(item, False)
        self.assertEqual(self.bus.calls, [])

    def test_disable_that_changes_nothing_stops_nothing(self):
        runner = fake_runner({("systemctl", "--user", "is-enabled"): "enabled\n"})
        with self.assertRaises(BackendError):
            self.make(runner).set_enabled(self.sched["user:notes-sync.timer"], False)
        self.assertNotIn((True, "StopUnit"), self.bus.calls)

    def test_cancelled_stop_after_disable_is_a_partial_change(self):
        class StopCancelled(FakeBus):
            def __call__(self, user, method, params, reply_type):
                if method == "StopUnit":
                    raise AuthCancelled()
                return super().__call__(user, method, params, reply_type)
        runner = fake_runner({("systemctl", "is-enabled"): "disabled\n"})
        with self.assertRaises(PartlyChanged) as ctx, self.assertLogs("exora.core", "WARNING"):
            self.make(runner, bus=StopCancelled()).set_enabled(self.sched["system:man-db.timer"],
                                                               False)
        self.assertFalse(ctx.exception.item.enabled)
        self.assertIn("won’t run from next boot", ctx.exception.user_message)

    def test_failed_start_leaves_it_on_but_not_active(self):
        class StartCancelled(FakeBus):
            def __call__(self, user, method, params, reply_type):
                if method == "StartUnit":
                    raise AuthCancelled()
                return super().__call__(user, method, params, reply_type)
        backend = self.make(fake_runner({("systemctl", "is-enabled"): "enabled\n"}),
                            bus=StartCancelled())
        off = self.sched["system:man-db.timer"].with_(enabled=False)
        with self.assertRaises(PartlyChanged) as caught:
            backend.set_enabled(off, True)
        self.assertTrue(caught.exception.item.enabled and caught.exception.item.inactive)

    def test_cancelled_disable_is_not_changed(self):
        backend = self.make(self.runner, bus=FakeBus(error=AuthCancelled()))
        with self.assertRaises(AuthCancelled):
            backend.set_enabled(self.sched["system:man-db.timer"], False)

    def test_item_without_scope_is_refused(self):
        item = self.items["anydesk.service"].with_(kind=Kind.SCHEDULED)
        with self.assertRaises(BackendError):
            self.backend.set_enabled(item, False)
        self.assertEqual(self.bus.calls, [])

    def test_cron_rows_are_view_only(self):
        root = os.path.join(self.x.root, "cron-root")
        daily = os.path.join(root, "etc", "cron.daily")
        os.makedirs(daily)
        target = self.x.write(os.path.join(root, "opt", "brave", "cron"), "brave-browser", "#!/bin/sh\n")
        os.symlink(target, os.path.join(daily, "brave-browser"))
        self.x.write(daily, "apport", "#!/bin/sh\n")
        runner = fake_runner({("crontab", "-l"): "0 9 * * 1 /bin/true\n"})
        s = {i.id: i for i in self.make(runner).load() if i.kind is Kind.SCHEDULED}
        brave = s[f"cron:{daily}/brave-browser"]
        self.assertEqual((brave.origin, brave.package, brave.can_toggle, brave.enabled),
                         (Origin.USER, "brave-browser", False, True))
        self.assertTrue(brave.schedule.startswith("Daily"))
        self.assertIn("removing brave-browser removes it", brave.risk_reason)
        self.assertIs(s[f"cron:{daily}/apport"].origin, Origin.SYSTEM)
        mine = s["crontab:1"]
        self.assertEqual((mine.origin, mine.schedule, mine.risk_reason),
                         (Origin.USER, "Weekly on Monday at 09:00", "Edit with crontab -e."))
        with self.assertRaises(BackendError):
            self.backend.set_enabled(brave, False)
        self.assertEqual(self.bus.calls, [])
        self.assertEqual(sum(c[:2] == ["dpkg", "-S"] for c in runner.calls), 1)

    def test_row_words(self):
        export = self.sched["user:notes-sync.timer"]
        now = export.next_run_us / 1_000_000 - 90
        self.assertEqual(scheduled_words(export.with_(last_run_us=None), now),
                         "Every 2 min, first run 1 min after login · Next in 1 min")
        off = export.with_(enabled=False, last_run_us=None, next_run_us=None)
        self.assertEqual(scheduled_words(off, now), "Off · Every 2 min, first run 1 min after login")
        # Its file is off but the timer wasn't stopped: it still fires until the next login.
        self.assertEqual(scheduled_words(off.with_(next_run_us=export.next_run_us), now),
                         "Off from next login · Every 2 min, first run 1 min after login · "
                         "Next in 1 min")
        self.assertEqual(scheduled_words(off.with_(running=True), now),
                         "Off · Running now · Every 2 min, first run 1 min after login")
        # What the switch does comes before the long schedule, which may be cut off.
        apt = self.sched["system:apt-daily.timer"]
        self.assertTrue(scheduled_words(apt.with_(last_run_us=None, next_run_us=None), now)
                        .startswith("Needs password · Daily at 06:00 and 18:00"))
        self.assertEqual(scheduled_words(export.with_(inactive=True, last_run_us=None,
                                                      next_run_us=None), now),
                         "On · Not active now · Every 2 min, first run 1 min after login")
        # Drawn a while ago: a next time already past is not shown as "Next 3 min ago".
        later = now + 90 + 180
        self.assertEqual(scheduled_words(export.with_(last_run_us=None), later),
                         "Every 2 min, first run 1 min after login")


USER_UNIT_DIR = os.path.expanduser("~/.config/systemd/user")


@unittest.skipUnless(os.environ.get("DBUS_SESSION_BUS_ADDRESS") and os.path.isdir(USER_UNIT_DIR),
                     "needs a user session bus")
class DummyUserTimerIntegrationTest(unittest.TestCase):
    """Real session-bus off/on of a throwaway exora-test-*.timer that would fire only in
    2099. Checks the timer is stopped and started, and its service is never run."""

    @classmethod
    def setUpClass(cls):
        """Remove dummies a killed earlier run left behind (enabled timers would show up in
        the real Scheduled tab). Only files older than a few minutes, so a run going on in
        parallel is left alone."""
        import glob
        import subprocess
        import time
        stale = time.time() - 300
        swept = []
        for pattern in ("exora-test-*.timer", "exora-test-*.service",
                        "timers.target.wants/exora-test-*.timer"):
            for path in glob.glob(os.path.join(USER_UNIT_DIR, pattern)):
                assert os.path.basename(path).startswith("exora-test-")
                if os.lstat(path).st_mtime < stale:
                    os.remove(path)
                    swept.append(os.path.basename(path))
        for name in swept:
            if name.endswith(".timer"):
                subprocess.run(["systemctl", "--user", "stop", name], timeout=10)
        if swept:
            subprocess.run(["systemctl", "--user", "daemon-reload"], timeout=10)

    def setUp(self):
        import subprocess
        import uuid
        self.run = lambda *a: subprocess.run(["systemctl", "--user", *a], capture_output=True,
                                             text=True, timeout=10).stdout.strip()
        stem = f"exora-test-{uuid.uuid4().hex[:8]}"
        assert stem.startswith("exora-test-")
        self.timer, self.service = f"{stem}.timer", f"{stem}.service"
        self.paths = [os.path.join(USER_UNIT_DIR, self.timer), os.path.join(USER_UNIT_DIR, self.service),
                      os.path.join(USER_UNIT_DIR, "timers.target.wants", self.timer)]
        self.addCleanup(self._cleanup)  # registered before anything is created
        with open(self.paths[1], "w") as f:
            f.write("[Unit]\nDescription=Exora test dummy (safe to delete)\n\n"
                    "[Service]\nType=oneshot\nExecStart=/bin/true\n")
        with open(self.paths[0], "w") as f:
            f.write("[Unit]\nDescription=Exora test dummy timer (safe to delete)\n\n"
                    "[Timer]\nOnCalendar=2099-01-01 00:00:00\n\n"
                    "[Install]\nWantedBy=timers.target\n")
        self.run("daemon-reload")

    def _cleanup(self):
        assert self.timer.startswith("exora-test-")
        self.run("stop", self.timer)  # our own dummy only
        for path in self.paths:
            assert os.path.basename(path).startswith("exora-test-")
            if os.path.lexists(path):
                os.remove(path)
        self.run("daemon-reload")

    def test_off_stops_and_on_starts_the_timer_only(self):
        from exora.core.backend import Backend
        from tests.helpers import FakeShell, TempXdg
        x = TempXdg()  # keeps the backend away from the real autostart folders
        self.addCleanup(x.cleanup)
        backend = Backend(dirs=x.dirs, home=x.home, ext_call=FakeShell(),
                          cron_root=os.path.join(x.root, "cron"))
        item = next(i for i in backend.load() if i.id == f"user:{self.timer}")
        self.assertFalse(item.enabled)
        self.assertTrue(item.can_toggle)
        self.assertEqual(item.schedule, "2099-01-01 00:00:00")
        on = backend.set_enabled(item, True)
        self.assertTrue(on.enabled)
        self.assertEqual((self.run("is-enabled", self.timer), self.run("is-active", self.timer)),
                         ("enabled", "active"))
        self.assertIsNotNone(on.next_run_us)
        off = backend.set_enabled(on, False)
        self.assertFalse(off.enabled)
        self.assertIsNone(off.next_run_us)
        self.assertEqual((self.run("is-enabled", self.timer), self.run("is-active", self.timer)),
                         ("disabled", "inactive"))
        self.assertEqual(self.run("show", "-p", "ExecMainStartTimestampMonotonic", "--value",
                                  self.service), "0")  # the job never ran


if __name__ == "__main__":
    unittest.main()
