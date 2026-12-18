# SPDX-License-Identifier: GPL-3.0-or-later
"""cron jobs, view-only: the user's crontab, /etc/crontab, /etc/cron.d and /etc/cron.*ly."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

from .autostart import SHELL_SKIP, script_program

# run-parts runs only names like this (no dots: skips .placeholder, foo.dpkg-old ...).
_RUN_PARTS_NAME = re.compile(r"[A-Za-z0-9_-]+")
_DIRS = (("hourly", "Hourly"), ("daily", "Daily"), ("weekly", "Weekly"), ("monthly", "Monthly"))
_SPECIAL = {"@reboot": "At boot", "@hourly": "Hourly", "@daily": "Daily", "@midnight": "Daily",
            "@weekly": "Weekly", "@monthly": "Monthly", "@yearly": "Yearly",
            "@annually": "Yearly"}
_GUARDS = {"[", "[[", "test", "("}   # checks before the real command, not the program
_WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
             "Sunday")


@dataclass
class Job:
    id: str            # cron:<path>, cron:/etc/crontab:<line>, crontab:<line>
    name: str
    path: str          # the file that sets it up ("" for the user's crontab)
    target: str        # where a link in cron.daily points, else == path
    schedule: str
    command: str
    user_crontab: bool = False


def fields_words(fields: list[str]) -> str:
    """The 5 time fields of a cron line in words, or the fields themselves."""
    raw = " ".join(fields)
    if len(fields) == 1:
        return _SPECIAL.get(fields[0], raw)
    minute, hour, dom, month, dow = fields
    if month != "*":
        return raw
    if (every := re.fullmatch(r"\*/(\d+)", minute)) and hour == dom == dow == "*":
        return f"Every {int(every.group(1))} min"
    if not minute.isdigit():
        return raw
    if hour == "*" and dom == dow == "*":
        return f"Hourly at {int(minute):02d} min past"
    if not hour.isdigit():
        return raw
    at = f"at {int(hour):02d}:{int(minute):02d}"
    if dom == dow == "*":
        return f"Daily {at}"
    if dom == "*" and dow.isdigit() and int(dow) <= 7:
        return f"Weekly on {_WEEKDAYS[int(dow)]} {at}"
    if dow == "*" and dom.isdigit():
        return f"Monthly on day {int(dom)} {at}"
    return raw


def parse_lines(text: str, system: bool) -> list[tuple[int, str, str]]:
    """Cron lines -> [(line number, schedule words, command)]. System files have a user field."""
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#") or re.match(r"[A-Za-z_]\w*\s*=", line):
            continue
        parts = line.split(None, 1)
        n = 1 if parts[0].startswith("@") else 5
        parts = line.split(None, n + (1 if system else 0))
        if len(parts) < n + 1 + system:
            continue
        out.append((number, fields_words(parts[:n]), parts[-1]))
    return out


def _program_name(command: str) -> str:
    """The program a cron line runs, for its name: skips 'sleep 60 &&', 'cd ~/proj &&'."""
    program = script_program(command)
    if not program:  # './run.sh' after a 'cd', or a '[ -x x ] && x' guard: the first word
        words = [w for part in re.split(r"&&|\|\||[;&|\n]", command) for w in part.split()[:1]]
        program = next((w for w in words if w not in SHELL_SKIP | _GUARDS),
                       words[0] if words else "")
    return os.path.basename(program) or command


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def scan_system(root: str = "/") -> list[Job]:
    jobs = []
    etc = os.path.join(root, "etc")
    crontab = os.path.join(etc, "crontab")
    for number, words, command in parse_lines(_read(crontab) or "", system=True):
        if "run-parts" in command:  # the lines that run the cron.*ly folders, listed below
            continue
        jobs.append(Job(f"cron:{crontab}:{number}", _program_name(command), crontab, crontab,
                        words, command))
    cron_d = os.path.join(etc, "cron.d")
    for name in _names(cron_d):
        path = os.path.join(cron_d, name)
        lines = parse_lines(_read(path) or "", system=True)
        if lines:
            jobs.append(Job(f"cron:{path}", name, path, os.path.realpath(path),
                            "; ".join(dict.fromkeys(w for _n, w, _c in lines)),
                            "\n".join(c for _n, _w, c in lines)))
    anacron = os.path.exists(os.path.join(root, "usr", "sbin", "anacron"))
    for folder, words in _DIRS:
        directory = os.path.join(etc, f"cron.{folder}")
        if anacron and folder != "hourly":
            words += ", through anacron"
        for name in _names(directory):
            if name == "0anacron":
                continue
            path = os.path.join(directory, name)
            target = os.path.realpath(path)
            jobs.append(Job(f"cron:{path}", name, path, target, words, target))
    return jobs


def _names(directory: str) -> list[str]:
    try:
        return sorted(n for n in os.listdir(directory) if _RUN_PARTS_NAME.fullmatch(n))
    except OSError:
        return []


def scan_user(runner) -> list[Job]:
    """``crontab -l`` (prints nothing to stdout when the user has no crontab)."""
    return [Job(f"crontab:{number}", _program_name(command), "", "", words, command,
                user_crontab=True)
            for number, words, command in parse_lines(runner(["crontab", "-l"]) or "",
                                                       system=False)]
