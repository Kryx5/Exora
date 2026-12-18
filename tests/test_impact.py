# SPDX-License-Identifier: GPL-3.0-or-later
import unittest

from exora.core import impact
from tests.helpers import FakeRunner, fixture


class ImpactTest(unittest.TestCase):
    def test_parse_duration(self):
        cases = {"812ms": 812, "2.1s": 2100, "1min 2.345s": 62345, "1h 2min": 3_720_000,
                 "250us": 0, "1.5s": 1500, "": None, "abc": None, "3 apples": None}
        for text, ms in cases.items():
            self.assertEqual(impact.parse_duration(text), ms, text)

    def test_parse_real_blame(self):
        blame = impact.parse_blame(fixture("blame-system.txt"))
        self.assertGreater(len(blame), 20)
        self.assertEqual(blame["NetworkManager-wait-online.service"], 3891)
        self.assertTrue(all(isinstance(v, int) for v in blame.values()))
        user = impact.parse_blame(fixture("blame-user.txt"))
        self.assertEqual(user["home-backup.service"], 7167)

    def test_load_blame_degrades(self):
        self.assertEqual(impact.load_blame(FakeRunner(), user=False), {})
        runner = FakeRunner({("systemd-analyze", "--user", "blame"): "1min 2.5s a.service\n"})
        self.assertEqual(impact.load_blame(runner, user=True), {"a.service": 62500})

    def test_labels(self):
        self.assertEqual([impact.impact_label(v) for v in (None, 0, 299, 300, 999, 1000)],
                         ["Not measured", "Low", "Low", "Medium", "Medium", "High"])


if __name__ == "__main__":
    unittest.main()
