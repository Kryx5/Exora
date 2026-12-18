# SPDX-License-Identifier: GPL-3.0-or-later
"""systemd timers and trigger-only .path units: listing, schedule words, and on/off.

Unlike services, turning a timer or path unit off also stops it, so it does not keep firing
until the next boot or login. Only the timer/path itself is stopped or started, never the job
it runs: stopping a timer can't interrupt a run that is already going.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from gi.repository import GLib

from . import classify, systemd
from .model import BackendError, Risk

TIMER_PROPS = ("Id,Names,Description,FragmentPath,UnitFileState,ActiveState,Triggers,"
               "TimersCalendar,TimersMonotonic,Paths,DropInPaths")
SERVICE_PROPS = "Id,Description,ExecStart,UnitFileState,ActiveState,SubState,LoadState"
# Keys that show prints once per setting (two OnCalendar= lines give two TimersCalendar=).
_REPEATED = ("TimersCalendar", "TimersMonotonic", "Paths")
SHOWN_STATES = {"enabled", "disabled", "masked"}

HOUSEKEEPING = "Housekeeping that keeps the disk healthy."
CRITICAL = {name: HOUSEKEEPING for name in (
    "systemd-tmpfiles-clean.timer", "logrotate.timer", "e2scrub_all.timer", "fstrim.timer",
    "dpkg-db-backup.timer")}
_UPDATES = "Security updates stop downloading and installing automatically."
CAUTION = {
    "apt-daily.timer": _UPDATES,
    "apt-daily-upgrade.timer": _UPDATES,
    "fwupd-refresh.timer": "Firmware update checks stop.",
    "snapd.snap-repair.timer": "Repairs that Ubuntu sends for broken snaps stop being applied.",
}


@dataclass
class Timer:
    name: str               # notes-sync.timer, cups.path
    user: bool
    state: str              # enabled / disabled / masked
    description: str
    fragment: str
    service: str            # the unit it triggers
    schedule: str
    command: str            # the triggered service's ExecStart, "" if unknown
    program: str
    running: bool           # the triggered job is running right now
    next_us: int | None
    last_us: int | None
    drop_ins: tuple[str, ...] = ()   # files that change the timer or path unit
    active: bool = True     # started now; an "enabled" timer that isn't won't fire until the
    #                         next boot or login (stopped by hand, or a condition not met)
    service_missing: bool = False    # the unit it triggers has no unit file: it can't run


def risk_for(name: str, service: str) -> tuple[Risk, str | None]:
    """The timer's own table first: the prefix table is made for service names, and would
    call snapd.snap-repair.timer a snapd that stops Firefox."""
    if name in CRITICAL:
        return Risk.CRITICAL, CRITICAL[name]
    if name in CAUTION:
        return Risk.CAUTION, CAUTION[name]
    return classify.risk_for(service)


# ---------------------------------------------------------------- parsing

def parse_show(text: str) -> dict[str, dict[str, list[str]]]:
    """``systemctl show`` blocks -> {Id: {key: [values]}}; repeated keys keep every value."""
    units = {}
    for block in re.split(r"\n\s*\n", text or ""):
        props: dict[str, list[str]] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep and (key in _REPEATED or key not in props):
                props.setdefault(key, []).append(value)
        if props.get("Id"):
            units[props["Id"][0]] = props
    return units


def parse_list_timers(text: str | None) -> dict[str, tuple[int | None, int | None]]:
    """``list-timers --all -o json`` -> {timer: (next µs, last µs)}; 0 or null -> None."""
    try:
        rows = json.loads(text) if text else []
    except json.JSONDecodeError:
        return {}
    return {r["unit"]: (r.get("next") or None, r.get("last") or None)
            for r in rows if isinstance(r, dict) and r.get("unit")} if isinstance(rows, list) else {}


_UNITS = (("month", "month"), ("w", "week"), ("d", "day"), ("h", "hour"), ("min", "min"),
          ("s", "s"), ("ms", "ms"), ("us", "µs"), ("y", "year"))


def duration_words(text: str) -> str:
    """systemd spans ("2min", "1d", "1h 30min") -> "2 min", "1 day", "1 hour 30 min"."""
    parts = []
    for number, unit in re.findall(r"(\d+)\s*([a-zµ]+)", text):
        word = dict(_UNITS).get(unit, unit)
        plural = word not in ("min", "s", "ms", "µs") and number != "1"
        parts.append(f"{number} {word}{'s' if plural else ''}")
    return " ".join(parts) or text


def _every(span: str) -> str:
    words = duration_words(span)
    if words.startswith("1 ") and " " not in words[2:] and words not in ("1 min", "1 s"):
        return f"Every {words[2:]}"  # "Every day", not "Every 1 day"
    return f"Every {words}"


_DAYS = {"Mon": "Monday", "Tue": "Tuesday", "Wed": "Wednesday", "Thu": "Thursday",
         "Fri": "Friday", "Sat": "Saturday", "Sun": "Sunday"}


def calendar_words(expr: str) -> str:
    """An OnCalendar= expression in words, or the expression itself when it is unusual."""
    m = re.fullmatch(r"(?:(\w{3}) )?\*-\*-(\*|01) ([^:\s]+):([^:\s]+):00", expr.strip())
    if not m:
        return expr
    day, date, hours, minutes = m.groups()
    if (day and day not in _DAYS) or (day and date != "*"):
        return expr
    if hours == "*" and date == "*" and not day:
        if minutes == "00":
            return "Hourly"
        if every := re.fullmatch(r"00/(\d+)", minutes):
            return f"Every {int(every.group(1))} min"
        return expr
    if not re.fullmatch(r"\d\d(,\d\d)*", hours) or not re.fullmatch(r"\d\d", minutes):
        return expr
    times = [f"{h}:{minutes}" for h in hours.split(",")]
    at = "" if times == ["00:00"] else " at " + _and(times)
    if day:
        return f"Weekly on {_DAYS[day]}{at}"
    return f"{'Monthly' if date == '01' else 'Daily'}{at}"


def _and(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _settings(lines: list[str]) -> list[tuple[str, str]]:
    """'{ OnCalendar=*-*-* 00:00:00 ; next_elapse=... }' -> [("OnCalendar", "*-*-* 00:00:00")]."""
    return [m.groups() for line in lines if (m := re.match(r"\{ (\w+)=(.*?) ; ", line))]


def schedule_words(props: dict[str, list[str]], user: bool) -> str:
    """When a timer fires or a path unit triggers, in words."""
    if paths := props.get("Paths"):
        out = []
        for line in paths:
            path, _, kind = line.rpartition(" (")
            kind = kind.rstrip(")")
            out.append(f"When {path} appears" if kind == "PathExists"
                       else f"When files appear in {path}" if kind == "DirectoryNotEmpty"
                       else f"When {path} changes")
        return ", ".join(out)
    calendar = [calendar_words(v) for _k, v in _settings(props.get("TimersCalendar", []))]
    daily = [c.removeprefix("Daily at ") for c in calendar if c.startswith("Daily at ")]
    daily += ["00:00" for c in calendar if c == "Daily"]
    if len(calendar) > 1 and len(daily) == len(calendar):  # eight daily times, one phrase
        calendar = ["Daily at " + _and(sorted(set(daily)))]
    parts = list(dict.fromkeys(calendar))
    monotonic = dict(_settings(props.get("TimersMonotonic", [])))
    for key in ("OnUnitActiveUSec", "OnUnitInactiveUSec"):
        if key in monotonic:
            parts.append(_every(monotonic[key]))
    start = ("OnStartupUSec", "login" if user else "boot"), ("OnBootUSec", "boot"), \
        ("OnActiveUSec", "it is turned on")
    for key, event in start:
        if key in monotonic:
            when = f"{duration_words(monotonic[key])} after {event}"
            if any(p.startswith("Every") for p in parts):
                parts.append(f"first run {when}")
            elif parts:
                parts.append(f"and {when}")
            else:
                parts.append(when[0].upper() + when[1:])
    return ", ".join(parts) or "When something starts it"


def relative_time(us: int | None, now_s: float) -> str | None:
    """"in 3 min", "5 h ago", "just now" for a realtime µs stamp."""
    if not us:
        return None
    delta = us / 1_000_000 - now_s
    s = abs(delta)
    if s < 60:
        return "in under a minute" if delta > 0 else "just now"
    if s < 3600:
        amount = f"{int(s // 60)} min"
    elif s < 86400:
        amount = f"{int(s // 3600)} h"
    else:
        days = int(s // 86400)
        amount = f"{days} day{'s' if days > 1 else ''}"
    return f"in {amount}" if delta > 0 else f"{amount} ago"


# ---------------------------------------------------------------- listing

def list_timers(runner, user: bool, files: systemd.UnitFiles | None = None) -> list[Timer]:
    ctl = ["systemctl", "--user"] if user else ["systemctl"]
    listing = (files or systemd.UnitFiles(runner, user)).text((".timer", ".path"))
    states = {n: s for n, s in systemd.parse_unit_files(listing).items() if s in SHOWN_STATES}
    # list-unit-files shows only the template (backup@.timer), never backup@docs.timer.
    instances = systemd.list_instances(runner, user, systemd.parse_templates(
        listing, (".timer", ".path")), "timer,path")
    if not states and not instances:
        return []
    shown = parse_show(runner([*ctl, "show", "-p", TIMER_PROPS, "--", *sorted(states),
                               *instances]))
    if not shown:  # without Triggers= every timer would look like a job of its own
        raise BackendError("systemctl show gave no usable output for the timers")
    for name in instances:
        if (state := shown.get(name, {}).get("UnitFileState", [""])[0]) in SHOWN_STATES:
            states[name] = state
    services = sorted({p["Triggers"][0].split()[0] for p in shown.values()
                       if p.get("Triggers", [""])[0]})
    jobs = systemd.parse_show(runner([*ctl, "show", "-p", SERVICE_PROPS, "--", *services])) \
        if services else {}
    times = load_times(runner, user)
    out = []
    for name, state in sorted(states.items()):
        if (p := shown.get(name)) is None:
            continue
        service = (p.get("Triggers", [""])[0].split() or [""])[0]
        job = jobs.get(service, {})
        program, command = systemd.parse_exec(job.get("ExecStart", ""))
        description = p.get("Description", [""])[0].strip('"')
        next_us, last_us = times.get(name, (None, None))
        out.append(Timer(
            name=name, user=user, state=state,
            description="" if description == name else description,
            fragment=p.get("FragmentPath", [""])[0], service=service,
            schedule=schedule_words(p, user), command=command, program=program,
            running=job.get("ActiveState") in ("activating", "deactivating")
            or job.get("SubState") == "running",
            next_us=next_us, last_us=last_us,
            drop_ins=tuple(p.get("DropInPaths", [""])[0].split()),
            active=p.get("ActiveState", ["active"])[0] in ("active", "activating", "reloading"),
            # Only an explicit answer counts: a failed show must not flag every timer.
            service_missing=not service or job.get("LoadState") == "not-found"))
    return out


def load_times(runner, user: bool) -> dict[str, tuple[int | None, int | None]]:
    ctl = ["systemctl", "--user"] if user else ["systemctl"]
    return parse_list_timers(runner([*ctl, "list-timers", "--all", "-o", "json", "--no-pager"]))


# ---------------------------------------------------------------- changes

def set_timer_active(bus_call, name: str, user: bool, active: bool) -> None:
    """StartUnit/StopUnit on the timer or path unit itself (never on the job it triggers)."""
    if not name.endswith((".timer", ".path")):
        raise BackendError("Not changed: only timers and path units are stopped or started here.")
    bus_call(user, "StartUnit" if active else "StopUnit",
             GLib.Variant("(ss)", (name, "replace")), "(o)")
