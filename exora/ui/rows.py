# SPDX-License-Identifier: GPL-3.0-or-later
"""One row per startup item: icon, name, state words, switch."""
import os
import time

from gi.repository import Adw, Gdk, Gio, Gtk

from ..core.extensions import ALL_OFF
from ..core.impact import impact_label
from ..core.model import Kind, Link, Risk, StartupItem
from ..core.systemd import ON_DEMAND_DBUS
from ..core.timers import relative_time

FALLBACK_ICONS = {
    Kind.APP: "application-x-executable",
    Kind.SERVICE: "applications-system-symbolic",
    Kind.BACKGROUND: "system-run-symbolic",
    Kind.EXTENSION: "application-x-addon-symbolic",
    Kind.SCHEDULED: "alarm-symbolic",
}

NEXT_TIME = {Kind.APP: "next login", Kind.SERVICE: "next boot", Kind.BACKGROUND: "next login",
             Kind.EXTENSION: "next login", Kind.SCHEDULED: "next run"}


def icon_image(icon: str | None, fallback: str, size: int) -> Gtk.Image:
    """Image from a themed icon name or a file path. Symbolic icons sit on a soft tile."""
    image = None
    if icon and os.path.isabs(icon):
        if os.path.isfile(icon):
            image = Gtk.Image.new_from_gicon(Gio.FileIcon.new(Gio.File.new_for_path(icon)))
    elif icon:
        name = icon.removesuffix(".png").removesuffix(".svg")
        if Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).has_icon(name):
            image = Gtk.Image.new_from_icon_name(name)
    if image is None:
        image = Gtk.Image.new_from_icon_name(fallback)
    if (image.get_icon_name() or "").endswith("-symbolic"):
        image.set_pixel_size(size // 2)
        image.set_size_request(size, size)
        image.add_css_class("icon-tile")
    else:
        image.set_pixel_size(size)
        image.add_css_class("lowres-icon")
    image.set_valign(Gtk.Align.CENTER)
    image.set_accessible_role(Gtk.AccessibleRole.PRESENTATION)
    return image


def item_icon(item: StartupItem, size: int) -> Gtk.Image:
    return icon_image(item.icon, FALLBACK_ICONS[item.kind], size)


def impact_text(ms: int | None) -> str | None:
    if ms is None:
        return None
    level = impact_label(ms)
    amount = f"{ms / 1000:.1f} s" if ms >= 1000 else f"{ms} ms"
    return f"{level} impact · {amount}"


def state_words(item: StartupItem) -> str:
    """Short status line such as "Running · High impact · 1.2 s"."""
    if item.broken:
        return item.broken_reason or "Program not installed"
    if item.not_for_this_desktop:
        return "Not used on GNOME"
    if item.kind is Kind.SCHEDULED:
        return scheduled_words(item)
    parts = []
    if item.applies_now and not item.can_toggle and item.risk_reason == ALL_OFF:
        return ALL_OFF
    later = NEXT_TIME.get(item.kind, "next login")
    if item.enabled and item.running:
        parts.append("Running")
    elif item.applies_now:  # the switch acts now, so there is nothing pending
        parts.append("Off" if not item.enabled else "On" if item.running is None
                     else "On · Not running")
    elif item.enabled and item.started_at_login and item.running is False:
        parts += ["Started at login", "Closed since"]
    elif item.enabled and item.failed:
        parts.append("Failed to start")
    elif item.enabled and item.ran_once:
        parts.append("Ran at startup")
    elif item.enabled and item.kind in (Kind.SERVICE, Kind.BACKGROUND):
        # Not "Starts at next boot", which reads like a change still waiting to happen.
        parts += ["On", "Not running now"]
    elif item.enabled:
        parts.append("Starts at login" if item.kind is Kind.APP else f"Starts at {later}")
    elif item.on_demand == ON_DEMAND_DBUS and item.running:  # upower, rtkit-daemon
        parts.append("Started on demand")
    elif item.on_demand:  # off, but a socket, path or D-Bus can still start it
        parts += ["Running", f"Off from {later}"] if item.running else ["Off"]
        parts.append(f"Still starts {on_demand_words(item.on_demand)}")
    elif item.running:
        parts += ["Running", f"Off from {later}"]
    elif item.ran_once:
        parts += ["Ran at startup", f"Off from {later}"]
    else:
        parts.append("Off")
    if still := still_starts(item):
        parts.append(still)
    if item.failed and not item.enabled:
        parts.append("Failed to start")
    if item.enabled and item.linked_units:
        parts.append(f"Also started by {', '.join(item.linked_units)}")
    if impact := impact_text(item.impact_ms):
        parts.append(impact)
    if item.id.startswith("snap:"):
        parts.append("via Snap")
    if item.needs_admin and item.kind is not Kind.SERVICE:
        parts.append("Needs password")
    if item.risk is Risk.CRITICAL:
        parts.append("Required by Ubuntu")
    elif not item.can_toggle:
        parts.append("Locked")
    return " · ".join(parts)


def link_label(link: Link) -> str:
    """"AnyDesk (Services)": the linked item and the tab it is on."""
    from .page import TAB_INFO   # page.py imports this module
    return f"{link.name} ({TAB_INFO[link.kind]['title']})"


def still_starts(item: StartupItem) -> str | None:
    """"Still starts with AnyDesk (Services)" for an app that is off while a service that runs
    the same program is on; None otherwise."""
    if item.kind is not Kind.APP or item.enabled or not item.linked_starts:
        return None
    return f"Still starts with {', '.join(link_label(link) for link in item.linked_starts)}"


def link_note(link: Link) -> str:
    """Details of an app that is off: what still starts it and how to stop that too."""
    from .page import TAB_INFO
    info = TAB_INFO[link.kind]
    return (f"It is on in {info['title']} and runs the same program {info['when']}. To stop "
            f"this app completely, turn it off there too.")


def also_starts_at_login(item: StartupItem) -> str | None:
    """"AnyDesk Tray (Apps)" for the Details of a service that is on, or None. An off service
    starts nothing, so it lists nothing."""
    if item.kind is Kind.APP or not item.enabled or not item.linked_starts:
        return None
    return ", ".join(link_label(link) for link in item.linked_starts)


def still_starts_toast(item: StartupItem) -> str | None:
    """"AnyDesk Tray turned off, but AnyDesk (Services) still starts it", or None."""
    if not still_starts(item):
        return None
    labels = [link_label(link) for link in item.linked_starts]
    return (f"{item.name} turned off, but {' and '.join(labels)} "
            f"{'still starts' if len(labels) == 1 else 'still start'} it")


def on_demand_words(on_demand: str) -> str:
    """"when needed (cups.socket, cups.path)" or "when a program asks for it"."""
    return on_demand if on_demand == ON_DEMAND_DBUS else f"when needed ({on_demand})"


def scheduled_words(item: StartupItem, now: float | None = None) -> str:
    """"Daily · Next in 3 h · Last ran 21 h ago" for a timer or cron job."""
    now = time.time() if now is None else now
    # A time already past (the row was drawn a while ago) is no "Next" any more.
    upcoming = item.next_run_us if (item.next_run_us or 0) > now * 1_000_000 else None
    if item.enabled and item.inactive:  # on in its file, but stopped or its condition not met
        parts = ["On", "Not active now"]
    elif item.enabled:
        parts = []
    elif upcoming:  # its file is off, but the timer itself still runs (it wasn't stopped)
        parts = [f"Off from {'next boot' if item.needs_admin else 'next login'}"]
    else:
        parts = ["Off"]
    if item.running:
        parts.append("Running now")
    # What the switch will do comes before the long schedule, which may be cut off.
    if item.needs_admin:
        parts.append("Needs password")
    if item.risk is Risk.CRITICAL:
        parts.append("Required by Ubuntu")
    elif not item.can_toggle:
        parts.append("View only" if item.id.startswith(("cron:", "crontab:")) else "Locked")
    if item.schedule:
        parts.append(item.schedule)
    if when := relative_time(upcoming, now):
        parts.append(f"Next {when}")
    if when := relative_time(item.last_run_us, now):
        parts.append(f"Last ran {when}")
    return " · ".join(parts)


def lock_reason(item: StartupItem) -> str | None:
    """Why the switch can't be used, or None when it can."""
    if item.risk is Risk.CRITICAL:
        return item.risk_reason or "Ubuntu needs this to work."
    if not item.can_toggle:
        return item.risk_reason or "This can't be changed here."
    return None


def item_matches(item: StartupItem, query: str) -> bool:
    """query is already stripped and casefolded."""
    # Every unit path holds "systemd", "system" or ".config": the file name only, unless the
    # query is a path itself.
    path = item.source_path if "/" in query else os.path.basename(item.source_path)
    fields = (item.name, item.id, item.description, item.command, item.package or "",
              path, item.schedule or "", *item.linked_units)
    return query in "\n".join(fields).casefold()


def switch_label(item: StartupItem) -> str:
    """What the switch does, for screen readers."""
    if item.kind is Kind.SCHEDULED:
        return f"Run {item.name} on schedule"
    if item.kind is Kind.EXTENSION:
        return f"Turn on {item.name}"
    return f"Start {item.name} automatically"


def warning_text(item: StartupItem) -> str | None:
    """Tooltip of the row's warning icon, or None when there is nothing to warn about."""
    if item.broken:
        return item.broken_reason or "Program not installed"
    if item.failed:
        return "It failed the last time it started."
    return still_starts(item)


class StartupRow(Adw.ActionRow):
    """Row with a switch. on_toggle(row, enabled) is called when the user flips it;
    the switch then stays in its pending position until set_item() or revert()."""

    def __init__(self, item: StartupItem, on_toggle, on_open):
        super().__init__(use_markup=False, activatable=True, subtitle_lines=2)
        self._on_toggle = on_toggle
        self._syncing = False
        self.item = item
        self.show_id = False   # another row on the tab has the same name: say which one this is

        self.add_prefix(item_icon(item, 32))

        self._warning = Gtk.Image(icon_name="dialog-warning-symbolic", valign=Gtk.Align.CENTER)
        self._warning.add_css_class("warning")
        self.add_suffix(self._warning)

        self._spinner = Adw.Spinner(valign=Gtk.Align.CENTER, visible=False)
        self.add_suffix(self._spinner)

        self.switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.switch.connect("state-set", self._on_state_set)
        # An insensitive switch shows no tooltip, so the wrapper carries it.
        self._switch_box = Gtk.Box(valign=Gtk.Align.CENTER)
        self._switch_box.append(self.switch)
        self.add_suffix(self._switch_box)

        self.add_suffix(Gtk.Image(icon_name="go-next-symbolic", valign=Gtk.Align.CENTER,
                                  accessible_role=Gtk.AccessibleRole.PRESENTATION))
        self.connect("activated", lambda _row: on_open(self.item))
        self.set_item(item)

    def set_item(self, item: StartupItem):
        self.item = item
        self.set_title(item.name)
        self.update_words()
        self.set_tooltip_text(item.description if item.description != item.name else None)
        warning = warning_text(item)
        # Never cut off the tab that "Still starts with X (Services)" sends the user to.
        self.set_subtitle_lines(0 if still_starts(item) else 2)
        self._warning.set_tooltip_text(warning)
        self._warning.set_visible(warning is not None)
        self._set_switch(item.enabled)
        self.set_pending(False)

        tip = lock_reason(item)
        self._switch_box.set_tooltip_text(tip)
        # A locked switch can't take focus and tooltips are mouse-only, so tell screen readers.
        # (The row's own description is its subtitle, which says "Locked" or "Required by Ubuntu".)
        self.switch.update_property([Gtk.AccessibleProperty.LABEL], [switch_label(item)])
        if tip:
            self.switch.update_property([Gtk.AccessibleProperty.DESCRIPTION], [tip])
        else:
            self.switch.reset_property(Gtk.AccessibleProperty.DESCRIPTION)

    def update_words(self):
        """Write the subtitle again ("Next in 3 min" gets old). Leaves the switch alone."""
        words = state_words(self.item)
        self.set_subtitle(f"{words} · {self.item.id}" if self.show_id else words)

    def set_pending(self, pending: bool, enabled: bool | None = None):
        if enabled is not None:
            self._syncing = True
            self.switch.set_active(enabled)
            self._syncing = False
        self._spinner.set_visible(pending)
        self.switch.set_sensitive(not pending and self.item.can_toggle
                                  and self.item.risk is not Risk.CRITICAL)

    def revert(self):
        self._set_switch(self.item.enabled)
        self.set_pending(False)

    def matches(self, query: str) -> bool:
        return item_matches(self.item, query)

    def _set_switch(self, enabled: bool):
        self._syncing = True
        self.switch.set_active(enabled)
        self.switch.set_state(enabled)
        self._syncing = False

    def _on_state_set(self, _switch, state):
        if self._syncing:
            return False
        if state == self.item.enabled:
            # Flipped back before anything was sent.
            return False
        self._on_toggle(self, state)
        return True
