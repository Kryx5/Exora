# SPDX-License-Identifier: GPL-3.0-or-later
"""One tab (Apps, Extensions, Services ...): a preferences page with "Yours" and "Ubuntu system"."""
from collections import Counter

from gi.repository import Adw, GLib, Gtk

from ..core.model import Kind, Origin, StartupItem, default_visible
from .rows import StartupRow, item_matches

TAB_INFO = {
    Kind.APP: dict(
        name="apps", title="Apps", icon="view-app-grid-symbolic", when="at login",
        description="Apps that open by themselves when you log in.",
        empty_title="No apps start at login",
        empty_text="Add an app to open it automatically when you log in."),
    Kind.SERVICE: dict(
        name="services", title="Services", icon="computer-symbolic", when="at boot",
        description="Programs that start when the computer boots. Changes need your password "
                    "and take effect at the next boot.",
        empty_title="No services of yours",
        empty_text="Ubuntu’s own services are hidden. Turn on “Show system items” in the "
                   "main menu to see them.",
        empty_title_all="No services", empty_text_all="Nothing is set to start at boot."),
    Kind.BACKGROUND: dict(
        name="background", title="Background", icon="system-run-symbolic", when="at login",
        description="Programs that run in the background after you log in. Changes take "
                    "effect at the next login.",
        empty_title="Nothing of yours runs in the background",
        empty_text="Ubuntu’s own background programs are hidden. Turn on “Show system items” "
                   "in the main menu to see them.",
        empty_title_all="Nothing runs in the background",
        empty_text_all="Nothing is set to run in the background."),
    Kind.EXTENSION: dict(
        name="extensions", title="Extensions", icon="application-x-addon-symbolic", when="now",
        description="GNOME Shell extensions run inside the desktop from the moment you log in. "
                    "Changes apply right away.",
        count="{on} of {n} are on",
        toast_on="{name} turned on", toast_off="{name} turned off",
        empty_title="No extensions of yours",
        empty_text="Ubuntu’s own extensions are hidden. Turn on “Show system items” in the "
                   "main menu to see them.",
        empty_title_all="No extensions", empty_text_all="No GNOME Shell extensions are installed."),
    Kind.SCHEDULED: dict(
        name="scheduled", title="Scheduled", icon="alarm-symbolic", when="on schedule",
        description="Tasks that run on a schedule or when something happens. Turning one off "
                    "stops it now and at every login/boot.",
        count="{on} of {n} are on",
        toast_on="{name} will run on schedule",
        toast_off="{name} stopped: it won’t run again until you turn it back on",
        empty_title="No scheduled tasks of yours",
        empty_text="Ubuntu’s own scheduled tasks are hidden. Turn on “Show system items” in the "
                   "main menu to see them.",
        empty_title_all="No scheduled tasks", empty_text_all="Nothing runs on a schedule."),
}

TAB_ORDER = (Kind.APP, Kind.EXTENSION, Kind.SERVICE, Kind.BACKGROUND, Kind.SCHEDULED)

NOT_COVERED = ("Exora doesn’t list programs that start only when another program needs them, "
               "browser extensions, or keyboard shortcuts.")


def tabs_text(counts: list[tuple[str, int]]) -> str:
    """[("Extensions", 1), ("Background", 2)] -> "Extensions (1) and Background (2)"."""
    words = [f"{title} ({n})" for title, n in counts]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def search_summary(found: list[tuple[str, int]], hidden: list[tuple[str, int]],
                   ubuntu: bool = True) -> tuple[str, str]:
    """(title, description) for a tab with no visible match. found: other tabs with visible
    matches; hidden: tabs whose hidden items match. Both as (tab title, count). ubuntu: all
    those hidden items are Ubuntu's (an app of the user's that is not for GNOME is hidden too)."""
    hidden_line = ""
    if hidden:
        n = sum(count for _title, count in hidden)
        hidden_line = (f"{n} hidden {'Ubuntu ' if ubuntu else ''}"
                       f"item{'s match' if n > 1 else ' matches'} in {tabs_text(hidden)}.")
    if found:
        return (f"Found in {tabs_text(found)}",
                " ".join(t for t in ("Nothing on this tab matches.", hidden_line) if t))
    if hidden:
        return "Only system items match" if ubuntu else "Only hidden items match", hidden_line
    return "No results found", f"Try a different search. {NOT_COVERED}"


class TabPage(Gtk.Stack):
    def __init__(self, kind: Kind, on_toggle, on_open, on_add=None):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.kind = kind
        self.info = TAB_INFO[kind]
        self._on_toggle = on_toggle
        self._on_open = on_open
        self._on_add = on_add
        self._groups = []
        self._hidden: list[StartupItem] = []   # system items not shown right now
        self._layout = None
        self.rows: dict[str, StartupRow] = {}
        self.stack_page = None                  # its Adw.ViewStackPage, for the search badge
        self.shown = 0                          # rows matching the current search
        self.hidden_matches = 0                 # hidden system items matching it
        self.hidden_ubuntu = True               # ... and all of those are Ubuntu's

        self._page = Adw.PreferencesPage(description=self.info["description"])
        self.banner = Adw.Banner(revealed=False)   # used by the Extensions tab
        self._page.set_banner(self.banner)
        self.add_named(self._page, "list")

        # Under the list while searching: hidden system items that match too.
        self._footer_row = Adw.ActionRow(use_markup=False)
        show = Gtk.Button(label="Show", valign=Gtk.Align.CENTER, action_name="win.show-system")
        show.add_css_class("flat")
        self._footer_row.add_suffix(show)
        self._footer = Adw.PreferencesGroup(visible=False)
        self._footer.add(self._footer_row)
        self._page.add(self._footer)

        empty = self._empty = Adw.StatusPage(icon_name=self.info["icon"],
                                             title=self.info["empty_title"],
                                             description=self.info["empty_text"])
        if on_add:
            button = Gtk.Button(label="Add app", halign=Gtk.Align.CENTER)
            button.add_css_class("pill")
            button.add_css_class("suggested-action")
            button.connect("clicked", lambda _b: on_add())
            empty.set_child(button)
        self.add_named(empty, "empty")

        self._no_results = Adw.StatusPage(icon_name="edit-find-symbolic", title="No results found",
                                          description="Try a different search.")
        self._show_hidden = Gtk.Button(label="Show System Items", halign=Gtk.Align.CENTER,
                                       action_name="win.show-system")
        self._show_hidden.add_css_class("pill")
        self._tab_buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        buttons.append(self._tab_buttons)
        buttons.append(self._show_hidden)
        self._no_results.set_child(buttons)
        self.add_named(self._no_results, "no-results")

    def set_items(self, items: list[StartupItem], show_system: bool, query: str = ""):
        mine = [i for i in items if i.kind is self.kind]
        visible = [i for i in mine if show_system or default_visible(i)]
        visible.sort(key=lambda i: i.name.casefold())
        self._hidden = [i for i in mine if not (show_system or default_visible(i))]
        everything = show_system and "empty_text_all" in self.info
        self._empty.set_title(self.info["empty_title_all" if everything else "empty_title"])
        self._empty.set_description(self.info["empty_text_all" if everything else "empty_text"])

        layout = [(i.key, i.origin, i.icon) for i in visible]
        if layout == self._layout:
            # Same rows in the same places (a refresh): update them in place, which keeps
            # the scroll position and keyboard focus.
            self._mark_same_names(visible)
            for item in visible:
                self.rows[item.key].set_item(item)
            self._update_counts()
            self.filter(query)
            return
        self._layout = layout

        for group in self._groups:
            self._page.remove(group)
        self._groups.clear()
        self._page.remove(self._footer)
        self.rows.clear()
        for origin, title in ((Origin.USER, "Yours"), (Origin.SYSTEM, "Ubuntu system")):
            members = [i for i in visible if i.origin is origin]
            if not members:
                continue
            group = Adw.PreferencesGroup(title=title)
            group.origin = origin
            group.rows = []
            if self._on_add and not self._groups:
                group.set_header_suffix(self._add_button())
            for item in members:
                row = StartupRow(item, self._on_toggle, self._on_open)
                self.rows[item.key] = row
                group.rows.append(row)
                group.add(row)
            self._page.add(group)
            self._groups.append(group)
        self._page.add(self._footer)   # stays last
        self._mark_same_names(visible)
        for item in visible:
            self.rows[item.key].set_item(item)
        self._update_counts()
        self.filter(query)

    def _mark_same_names(self, items: list[StartupItem]):
        """Rows that share a name ("User folders update") show their id too."""
        names = Counter(i.name for i in items)
        for i in items:
            self.rows[i.key].show_id = names[i.name] > 1

    def update_item(self, item: StartupItem):
        if row := self.rows.get(item.key):
            row.set_item(item)
            self._update_counts()

    def filter(self, query: str) -> int:
        """Show the rows matching query; returns how many match. Also counts the hidden
        system items that match (hidden_matches), shown in a footer under the list."""
        query = query.strip().casefold()
        shown = 0
        for group in self._groups:
            group_visible = False
            for row in group.rows:
                row.set_visible(row.matches(query))
                group_visible |= row.get_visible()
                shown += row.get_visible()
            group.set_visible(group_visible)
        matched = [i for i in self._hidden if item_matches(i, query)] if query else []
        hidden = len(matched)
        self.hidden_ubuntu = all(i.origin is Origin.SYSTEM for i in matched)
        self._footer_row.set_title(f"{hidden} more {'Ubuntu' if self.hidden_ubuntu else 'hidden'} "
                                   f"item{'s match' if hidden > 1 else ' matches'}")
        self._footer.set_visible(bool(shown and hidden))
        if shown:
            self.set_visible_child_name("list")
        elif not query:
            self.set_visible_child_name("empty")
        else:
            self.set_visible_child_name("no-results")
        self.shown, self.hidden_matches = shown, hidden
        return shown

    def point_elsewhere(self, found: list[tuple[str, str, int]], hidden: list[tuple[str, int]],
                        ubuntu: bool = True):
        """After filter() on every tab: with no match here, say where matches are. found holds
        (name, title, count) of the other tabs with visible matches; hidden (title, count) of
        every tab whose hidden system items match."""
        if self.get_visible_child_name() != "no-results":
            return
        title, description = search_summary([(t, n) for _name, t, n in found], hidden, ubuntu)
        self._no_results.set_title(title)
        self._no_results.set_description(description)
        while child := self._tab_buttons.get_first_child():
            self._tab_buttons.remove(child)
        for name, tab_title, _n in found:
            button = Gtk.Button(label=f"Show {tab_title}", halign=Gtk.Align.CENTER,
                                action_name="win.show-tab",
                                action_target=GLib.Variant.new_string(name))
            button.add_css_class("pill")
            self._tab_buttons.append(button)
        self._tab_buttons.set_visible(bool(found))
        self._show_hidden.set_visible(bool(hidden))

    def highlight(self, key: str):
        """Scroll to a row, focus it and flash it for a moment."""
        row = self.rows.get(key)
        if row is None:
            return
        row.grab_focus()
        row.add_css_class("highlight")
        GLib.timeout_add(2000, lambda: row.remove_css_class("highlight") and False)

    def first_item(self) -> StartupItem | None:
        return next(iter(self.rows.values())).item if self.rows else None

    def _update_counts(self):
        for group in self._groups:
            items = [r.item for r in group.rows]
            on = sum(i.enabled and not i.broken for i in items)  # a broken entry starts nothing
            text = self.info.get("count", "{on} of {n} start {when}").format(
                on=on, n=len(items), when=self.info["when"])
            if group.origin is not Origin.USER:
                text = f"Part of Ubuntu · {text}"
            elif n := len(self._hidden):
                ubuntu = all(i.origin is Origin.SYSTEM for i in self._hidden)
                text += f" · {n} {'Ubuntu ' if ubuntu else ''}item{'s' if n > 1 else ''} hidden"
            group.set_description(text)

    def _add_button(self):
        button = Gtk.Button(child=Adw.ButtonContent(icon_name="list-add-symbolic", label="Add app"),
                            valign=Gtk.Align.CENTER, tooltip_text="Add an app to start at login")
        button.add_css_class("flat")
        button.connect("clicked", lambda _b: self._on_add())
        return button
