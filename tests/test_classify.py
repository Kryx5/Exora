# SPDX-License-Identifier: GPL-3.0-or-later
import datetime as dt
import gzip
import os
import tempfile
import unittest

from exora.core import classify
from exora.core.model import Origin, Risk
from tests.helpers import FIXTURES, FakeRunner, fixture


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tx = classify.parse_history(fixture("history.log"))

    def test_parses_transactions(self):
        self.assertEqual(self.tx[0][0], dt.date(2026, 4, 16))
        tailscale_tx = next(t for t in self.tx if "tailscale anydesk" in t[1])
        self.assertIn("tailscale", tailscale_tx[2])
        self.assertIn("anydesk", tailscale_tx[2])
        self.assertIn("brave-keyring", tailscale_tx[2])  # "(1.20, automatic)" entries too

    def test_base_set_is_install_time_history(self):
        base, upgrades = classify.base_packages(self.tx, dt.date(2026, 5, 2))
        # From the image transaction (Install: line or the install command line).
        for pkg in ("openvpn", "grub-efi-amd64", "accountsservice"):
            self.assertIn(pkg, base)
        for pkg in ("tailscale", "anydesk", "keyd", "rustdesk", "input-remapper-daemon"):
            self.assertNotIn(pkg, base | upgrades)

    def test_upgrade_runs_pull_in_base_packages(self):
        text = ("Start-Date: 2026-05-20  10:00:00\nCommandline: apt upgrade\n"
                "Install: linux-image-9:amd64 (9, automatic)\nEnd-Date: x\n\n"
                "Start-Date: 2026-05-21  10:00:00\nCommandline: /usr/bin/unattended-upgrade\n"
                "Install: newdep:amd64 (1)\nEnd-Date: x\n\n"
                "Start-Date: 2026-05-22  10:00:00\nCommandline: apt install foo\n"
                "Install: foo:amd64 (1)\nEnd-Date: x\n")
        base, upgrades = classify.base_packages(classify.parse_history(text), dt.date(2026, 5, 2))
        self.assertEqual((base, upgrades), (set(), {"linux-image-9", "newdep"}))

    def test_users_own_install_on_the_install_day_is_not_base(self):
        """The install date has no time: an 'apt install' that evening is told apart by
        Requested-By, which the installer never writes. A user's upgrade still counts."""
        text = ("Start-Date: 2026-05-02  11:00:00\nCommandline: apt-get install grub-efi-amd64\n"
                "Install: grub-efi-amd64:amd64 (1)\nEnd-Date: x\n\n"
                "Start-Date: 2026-05-02  21:00:00\nCommandline: apt install tailscale\n"
                "Requested-By: u (1000)\nInstall: tailscale:amd64 (1)\nEnd-Date: x\n\n"
                "Start-Date: 2026-05-02  22:00:00\nCommandline: apt upgrade\n"
                "Requested-By: u (1000)\nInstall: linux-image-9:amd64 (9, automatic)\nEnd-Date: x\n")
        base, upgrades = classify.base_packages(classify.parse_history(text), dt.date(2026, 5, 2))
        self.assertEqual((base, upgrades), ({"grub-efi-amd64"}, {"linux-image-9"}))

    def test_commandline_packages(self):
        self.assertEqual(classify._commandline_packages("apt-get --yes install a b:amd64 c=1.0 -y ./x.deb"),
                         {"a", "b", "c"})
        self.assertEqual(classify._commandline_packages("apt-get remove a"), set())

    def test_read_history_includes_gz(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "history.log"), "w") as f:
                f.write("Start-Date: 2026-05-10  10:00:00\nInstall: new:amd64 (1)\n")
            with gzip.open(os.path.join(d, "history.log.1.gz"), "wt") as f:
                f.write("Start-Date: 2026-01-01  10:00:00\nInstall: old:amd64 (1)\n")
            tx = classify.parse_history(classify.read_history(os.path.join(d, "history.log*")))
        self.assertEqual({p for t in tx for p in t[2]}, {"new", "old"})

    def test_read_history_skips_a_truncated_gz(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "history.log"), "w") as f:
                f.write("Start-Date: 2026-05-10  10:00:00\nInstall: new:amd64 (1)\n")
            data = gzip.compress(b"Start-Date: 2026-01-01  10:00:00\nInstall: old:amd64 (1)\n" * 50)
            with open(os.path.join(d, "history.log.1.gz"), "wb") as f:
                f.write(data[:len(data) // 2])
            with open(os.path.join(d, "history.log.2.gz"), "wb") as f:
                f.write(data[:12] + b"garbage" * 20)
            with self.assertLogs("exora.core", level="WARNING"):
                tx = classify.parse_history(classify.read_history(os.path.join(d, "history.log*")))
        self.assertIn("new", {p for t in tx for p in t[2]})

    def test_install_date_from_installer_dir_or_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "curtin-install.log")
            open(p, "w").close()
            ts = dt.datetime(2026, 5, 2, 15, 55).timestamp()
            os.utime(p, (ts, ts))
            self.assertEqual(classify.install_date(d, self.tx), dt.date(2026, 5, 2))
        self.assertEqual(classify.install_date("/nonexistent", self.tx), dt.date(2026, 4, 17))


class DpkgTest(unittest.TestCase):
    def test_parse_dpkg_search(self):
        owners = classify.parse_dpkg_search(fixture("dpkg-S.txt") +
                                            "diversion by foo from: /usr/bin/x\n"
                                            "libc6:amd64, libc6:i386: /usr/lib/x\n")
        self.assertEqual(owners["/lib/systemd/system/tailscaled.service"], "tailscale")
        self.assertEqual(owners["/etc/xdg/autostart/input-remapper-autoload.desktop"],
                         "input-remapper-daemon")
        self.assertEqual(owners["/usr/lib/x"], "libc6")
        self.assertNotIn("/usr/bin/x", owners)

    def test_parse_dpkg_query(self):
        pkgs = classify.parse_dpkg_query(fixture("dpkg-query.txt"))
        self.assertEqual(pkgs["input-remapper-daemon"]["state"], "config-files")
        self.assertEqual(pkgs["keyd"]["state"], "installed")
        self.assertIn("alsa-utils", pkgs["ubuntu-desktop-minimal"]["deps"])

    def test_path_variants(self):
        self.assertEqual(classify.path_variants("/usr/lib/systemd/system/a.service"),
                         ["/usr/lib/systemd/system/a.service", "/lib/systemd/system/a.service"])
        self.assertEqual(classify.path_variants("/lib/x"), ["/lib/x", "/usr/lib/x"])
        self.assertEqual(classify.path_variants("/etc/xdg/autostart/a.desktop"),
                         ["/etc/xdg/autostart/a.desktop"])

    def test_fallback_base_uses_priority_and_metapackage_closure(self):
        pkgs = classify.parse_dpkg_query(
            "base-files\tinstall ok installed\trequired\t\t\t\n"
            "ubuntu-desktop\tinstall ok installed\toptional\t\tpipewire, cups | lpr\tgdm3\n"
            "pipewire\tinstall ok installed\toptional\t\tlibpipewire (= 1)\t\n"
            "tailscale\tinstall ok installed\textra\t\tiptables\t\n")
        base = classify.fallback_base(pkgs)
        self.assertTrue({"base-files", "ubuntu-desktop", "pipewire", "cups", "lpr", "gdm3",
                         "libpipewire"} <= base)
        self.assertNotIn("tailscale", base)


class ClassifierTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        os.makedirs(self.home)
        installer = self.installer = os.path.join(self.tmp.name, "installer")
        os.makedirs(installer)
        ts = dt.datetime(2026, 5, 2, 15, 55).timestamp()
        os.utime(installer, (ts, ts))
        open(os.path.join(installer, "x"), "w").close()
        os.utime(os.path.join(installer, "x"), (ts, ts))
        seed = os.path.join(self.tmp.name, "seed.yaml")
        with open(seed, "w") as f:
            f.write("snaps:\n  -\n    name: snapd\n  -\n    name: mesa-2404\n")
        self.runner = FakeRunner({("dpkg-query",): fixture("dpkg-query.txt"),
                                  ("dpkg", "-S"): fixture("dpkg-S.txt")})
        self.cls = classify.Classifier(self.runner, home=self.home,
                                       history_glob=os.path.join(FIXTURES, "history.log"),
                                       installer_dir=installer, snap_seed=seed)
        self.cls.prepare_packages()

    def tearDown(self):
        self.tmp.cleanup()

    def test_ownership_and_origin(self):
        paths = ["/usr/lib/systemd/system/tailscaled.service", "/usr/lib/systemd/system/cups.service",
                 os.path.join(self.home, ".config/autostart/x.desktop")]
        self.cls.prepare_owners(paths)
        dpkg_calls = [c for c in self.runner.calls if c[:2] == ["dpkg", "-S"]]
        self.assertEqual(len(dpkg_calls), 1)  # batched
        self.assertIn("/lib/systemd/system/tailscaled.service", dpkg_calls[0])
        self.assertFalse(any(self.home in a for a in dpkg_calls[0]))  # never ask about $HOME
        tail = self.cls.owner("/usr/lib/systemd/system/tailscaled.service")
        cups = self.cls.owner("/usr/lib/systemd/system/cups.service")
        self.assertEqual((tail, cups), ("tailscale", "cups-daemon"))
        self.assertIs(self.cls.origin("/usr/lib/systemd/system/tailscaled.service", tail), Origin.USER)
        self.assertIs(self.cls.origin("/usr/lib/systemd/system/cups.service", cups), Origin.SYSTEM)
        self.assertIs(self.cls.origin("/etc/systemd/system/anydesk.service", None), Origin.USER)
        self.assertIs(self.cls.origin(paths[2], "cups-daemon"), Origin.USER)
        self.assertFalse(self.cls.unsure)

    def test_package_missing_from_history_is_yours(self):
        """e.g. installed with 'dpkg -i': it never shows up in an Install: line."""
        self.assertFalse(self.cls.is_base("teamviewer"))
        self.assertIs(self.cls.origin("/usr/lib/systemd/system/teamviewerd.service", "teamviewer"),
                      Origin.USER)

    def test_base_set_is_saved_and_survives_log_rotation(self):
        cache = os.path.join(self.tmp.name, "cache", "base-packages")
        args = dict(home=self.home, installer_dir=self.installer, snap_seed="/nonexistent",
                    base_cache=cache)
        first = classify.Classifier(self.runner, history_glob=os.path.join(FIXTURES, "history.log"),
                                    **args)
        first.prepare_packages()
        self.assertTrue(os.path.exists(cache))
        rotated = os.path.join(self.tmp.name, "rotated.log")
        with open(rotated, "w") as f:  # a year later only new transactions are left
            f.write("Start-Date: 2027-12-01  10:00:00\nCommandline: apt install vim\n"
                    "Install: vim:amd64 (1)\nEnd-Date: x\n")
        later = classify.Classifier(self.runner, history_glob=rotated, **args)
        later.prepare_packages()
        self.assertTrue(later.is_base("accountsservice"))
        self.assertFalse(later.is_base("tailscale"))
        self.assertFalse(later.is_base("vim"))
        # Without the saved set the rotated history has no install-time transactions: fallback.
        bare = classify.Classifier(self.runner, history_glob=rotated, home=self.home,
                                   installer_dir=self.installer, snap_seed="/nonexistent")
        bare.prepare_packages()
        self.assertFalse(bare.is_base("tailscale"))
        self.assertTrue(bare.is_base("ubuntu-desktop-minimal"))

    def test_package_gone(self):
        self.assertTrue(self.cls.package_gone("input-remapper-daemon"))
        self.assertFalse(self.cls.package_gone("keyd"))
        self.assertFalse(self.cls.package_gone(None))

    def test_snap_origin(self):
        self.assertIs(self.cls.snap_origin("snapd"), Origin.SYSTEM)
        self.assertIs(self.cls.snap_origin("mesa-2604"), Origin.SYSTEM)  # same family as seeded
        self.assertIs(self.cls.snap_origin("discord"), Origin.USER)

    def test_unreadable_history_uses_fallback(self):
        cls = classify.Classifier(self.runner, home=self.home, history_glob="/nonexistent/*",
                                  installer_dir="/nonexistent", snap_seed="/nonexistent")
        cls.prepare_packages()
        self.assertTrue(cls.is_base("ubuntu-desktop-minimal"))
        self.assertFalse(cls.is_base("tailscale"))

    def test_failed_dpkg_degrades(self):
        cls = classify.Classifier(FakeRunner(), home=self.home, history_glob="/nonexistent/*",
                                  installer_dir="/nonexistent", snap_seed="/nonexistent")
        cls.prepare_packages()
        cls.prepare_owners(["/usr/lib/systemd/system/cups.service"])
        self.assertIsNone(cls.owner("/usr/lib/systemd/system/cups.service"))
        # Fails closed: package-style paths count as system, the UI says the split is a guess.
        self.assertTrue(cls.unsure)
        self.assertIs(cls.origin("/usr/lib/systemd/system/cups.service", None), Origin.SYSTEM)
        self.assertIs(cls.origin("/etc/systemd/system/anydesk.service", None), Origin.USER)
        self.assertIs(cls.origin(os.path.join(self.home, "x.desktop"), None), Origin.USER)


class RiskTest(unittest.TestCase):
    def test_levels(self):
        cases = {
            "dbus.service": Risk.CRITICAL, "systemd-resolved.service": Risk.CRITICAL,
            "NetworkManager.service": Risk.CRITICAL, "gdm.service": Risk.CRITICAL,
            "at-spi-dbus-bus.desktop": Risk.CRITICAL, "gnome-keyring-secrets.desktop": Risk.CRITICAL,
            "tailscaled.service": Risk.CAUTION, "rustdesk.service": Risk.CAUTION,
            "anydesk_global_tray.desktop": Risk.CAUTION, "ssh.service": Risk.CAUTION,
            "keyd.service": Risk.CAUTION, "input-remapper-autoload.desktop": Risk.CAUTION,
            "pipewire-pulse.service": Risk.CAUTION, "snapd.service": Risk.CAUTION,
            "cups-browsed.service": Risk.CAUTION, "shottool.desktop": Risk.NORMAL,
            "wg-quick@wg0.service": Risk.CAUTION, "openvpn-client@work.service": Risk.CAUTION,
            "getty@tty1.service": Risk.CAUTION, "nxserver.service": Risk.CAUTION,
            "teamviewerd.service": Risk.CAUTION, "zerotier-one.service": Risk.CAUTION,
            "xrdp.service": Risk.CAUTION,
        }
        for name, level in cases.items():
            risk, reason = classify.risk_for(name)
            self.assertIs(risk, level, name)
            self.assertEqual(reason is None, level is Risk.NORMAL, name)

    def test_turn_on_blocked(self):
        self.assertIn("root shell", classify.turn_on_blocked("debug-shell.service"))
        self.assertIsNone(classify.turn_on_blocked("tailscaled.service"))


if __name__ == "__main__":
    unittest.main()
