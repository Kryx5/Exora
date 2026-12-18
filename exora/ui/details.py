# SPDX-License-Identifier: GPL-3.0-or-later
"""Details dialog: what exactly starts, from where, and who installed it."""
import datetime as dt
import os
import time

from gi.repository import Adw, Gio, GLib, Gtk

from ..core.extensions import NO_START_TIME
from ..core.model import Kind, Origin, Risk, StartupItem
from .rows import (also_starts_at_login, impact_text, item_icon, link_label, link_note,
                   lock_reason, on_demand_words, state_words, still_starts)

KIND_TEXT = {Kind.APP: "App at login", Kind.SERVICE: "Service at boot",
             Kind.BACKGROUND: "Background program at login",
             Kind.EXTENSION: "GNOME Shell extension, runs at login",
             Kind.SCHEDULED: "Scheduled task"}


def _property_row(title, value, monospace=False):
    row = Adw.ActionRow(use_markup=False, title=title, subtitle=value, subtitle_selectable=True)
    row.add_css_class("property")
    if monospace:
        row.add_css_class("monospace")
    return row


class DetailsDialog(Adw.Dialog):
    def __init__(self, item: StartupItem, on_remove, on_settings=None, on_show=None):
        super().__init__(title=item.name, content_width=480, content_height=620)
        self.item = item
        self._on_remove = on_remove
        self.show_buttons: list[Gtk.Button] = []   # Show, per linked start

        page = Adw.PreferencesPage()

        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        icon = item_icon(item, 64)
        icon.set_halign(Gtk.Align.CENTER)
        icon.set_margin_bottom(6)
        header.append(icon)
        title = Gtk.Label(label=item.name, wrap=True, justify=Gtk.Justification.CENTER)
        title.add_css_class("title-2")
        header.append(title)
        if item.description and item.description != item.name:
            desc = Gtk.Label(label=item.description, wrap=True, justify=Gtk.Justification.CENTER)
            desc.add_css_class("dimmed")
            header.append(desc)
        status = Gtk.Label(label=state_words(item), wrap=True, justify=Gtk.Justification.CENTER)
        status.add_css_class("caption")
        status.add_css_class("dimmed")
        header.append(status)
        header_group = Adw.PreferencesGroup()
        header_group.add(header)
        page.add(header_group)

        still = still_starts(item) is not None
        if (item.broken or item.risk is not Risk.NORMAL or not item.can_toggle or item.notes
                or still):
            note = Adw.PreferencesGroup()
            if item.broken:
                note.add(self._note("dialog-warning-symbolic", "warning",
                                    item.broken_reason or "Program not installed",
                                    "This entry can't start as it is."))
            for link in item.linked_starts if still else ():
                row = self._note("dialog-warning-symbolic", "warning",
                                 f"Still starts with {link.name}", link_note(link))
                if on_show:
                    button = Gtk.Button(label="Show", valign=Gtk.Align.CENTER,
                                        tooltip_text=f"Show {link_label(link)}")
                    button.connect("clicked", lambda _b, k=link.key: on_show(k, self))
                    row.add_suffix(button)
                    self.show_buttons.append(button)
                note.add(row)
            if item.risk is Risk.CRITICAL:
                note.add(self._note("changes-prevent-symbolic", None, "Required by the system",
                                    item.risk_reason or "Ubuntu needs this to work."))
            elif not item.can_toggle:
                note.add(self._note("changes-prevent-symbolic", None, "Can't be changed here",
                                    lock_reason(item)))
            elif item.risk is Risk.CAUTION:
                note.add(self._note("dialog-information-symbolic", None, "Think before turning off",
                                    item.risk_reason or ""))
            for text in item.notes:
                note.add(self._note("dialog-information-symbolic", None, text, ""))
            page.add(note)

        info = Adw.PreferencesGroup(title="Details")
        if item.kind is not Kind.EXTENSION:
            info.add(_property_row("Command", item.command or "—", monospace=True))
        info.add(_property_row("File", item.source_path, monospace=True))
        for path in item.drop_ins:  # view only: open the folder, never edit here
            row = _property_row("Changed by", path, monospace=True)
            button = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Open file location")
            button.add_css_class("flat")
            button.connect("clicked", lambda _b, p=path: self._open_location(p))
            row.add_suffix(button)
            info.add(row)
        info.add(_property_row("Type", KIND_TEXT[item.kind]))
        info.add(_property_row("Source", "Yours" if item.origin is Origin.USER else "Ubuntu system"))
        info.add(_property_row("Package", item.package or "Not from a package"))
        if item.kind is Kind.EXTENSION:
            info.add(_property_row("Startup impact", NO_START_TIME))
        elif item.kind is Kind.SCHEDULED:
            info.add(_property_row("Schedule", item.schedule or "—"))
            upcoming = item.next_run_us if (item.next_run_us or 0) > time.time() * 1e6 else None
            for title, us in (("Next run", upcoming), ("Last ran", item.last_run_us)):
                if us:
                    info.add(_property_row(title, _local_time(us)))
        elif item.kind is Kind.APP:
            info.add(_property_row("Startup impact", "Not measured for apps"))
        else:
            info.add(_property_row("Startup impact", impact_text(item.impact_ms) or "Not measured"))
        if item.linked_units:
            info.add(_property_row("Also started by", ", ".join(item.linked_units)
                                   + " (switched together with it)"))
        if item.on_demand:
            info.add(_property_row("Can also start", on_demand_words(item.on_demand)))
        if also := also_starts_at_login(item):
            info.add(_property_row("Also starts at login", also))
        page.add(info)

        actions = Adw.PreferencesGroup()
        if item.settings_target and on_settings:
            settings_row = Adw.ButtonRow(
                title="Extension Settings" if item.kind is Kind.EXTENSION else "Open in Settings",
                start_icon_name="preferences-system-symbolic")
            settings_row.connect("activated", lambda _r: on_settings(self.item, self))
            actions.add(settings_row)
        open_row = Adw.ButtonRow(title="Open file location", start_icon_name="folder-open-symbolic")
        open_row.connect("activated", lambda _r: self._open_location(self.item.source_path))
        open_row.set_sensitive(bool(item.source_path))
        actions.add(open_row)
        if item.can_remove:
            remove_row = Adw.ButtonRow(title="Remove leftover" if item.broken else "Remove",
                                       start_icon_name="user-trash-symbolic")
            remove_row.add_css_class("destructive-action")
            remove_row.connect("activated", lambda _r: self._on_remove(self.item, self))
            actions.add(remove_row)
        page.add(actions)

        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar(show_title=False))
        self.set_child(view)

    @staticmethod
    def _note(icon_name, css, title, text):
        row = Adw.ActionRow(use_markup=False, title=title, subtitle=text)
        image = Gtk.Image(icon_name=icon_name, valign=Gtk.Align.CENTER)
        if css:
            image.add_css_class(css)
        row.add_prefix(image)
        return row

    def _open_location(self, path: str):
        launcher = Gtk.FileLauncher(file=Gio.File.new_for_path(path))
        if not os.path.exists(path):
            launcher.set_file(Gio.File.new_for_path(os.path.dirname(path)))
            launcher.launch(self.get_root(), None, _finish, launcher.launch_finish)
        else:
            launcher.open_containing_folder(self.get_root(), None, _finish,
                                            launcher.open_containing_folder_finish)


def _local_time(us: int) -> str:
    return dt.datetime.fromtimestamp(us / 1_000_000).strftime("%a %-d %b %Y, %H:%M")


def _finish(_launcher, result, finish):
    try:
        finish(result)
    except GLib.Error as err:
        print(f"exora: could not open file location: {err.message}")
