# SPDX-License-Identifier: GPL-3.0-or-later
"""Startup time per unit, from ``systemd-analyze blame``."""
from __future__ import annotations

import re

_UNITS_MS = {"h": 3_600_000, "min": 60_000, "s": 1000, "ms": 1, "us": 0.001, "µs": 0.001}
_TOKEN = re.compile(r"^(\d+(?:\.\d+)?)(h|min|ms|us|µs|s)$")


def parse_duration(text: str) -> int | None:
    """'1min 2.345s' -> 62345, '812ms' -> 812, '2.1s' -> 2100. None if not a duration."""
    total = 0.0
    tokens = text.split()
    if not tokens:
        return None
    for tok in tokens:
        m = _TOKEN.match(tok)
        if not m:
            return None
        total += float(m.group(1)) * _UNITS_MS[m.group(2)]
    return round(total)


def parse_blame(text: str) -> dict[str, int]:
    """Each line is '<duration tokens> <unit>'; the unit is the last token."""
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        ms = parse_duration(" ".join(parts[:-1]))
        if ms is not None:
            result[parts[-1]] = ms
    return result


def load_blame(runner, user: bool) -> dict[str, int]:
    argv = ["systemd-analyze", "--user", "blame"] if user else ["systemd-analyze", "blame"]
    return parse_blame(runner(argv) or "")


def impact_label(ms: int | None) -> str:
    if ms is None:
        return "Not measured"
    if ms >= 1000:
        return "High"
    if ms >= 300:
        return "Medium"
    return "Low"
