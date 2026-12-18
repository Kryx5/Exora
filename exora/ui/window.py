# SPDX-License-Identifier: GPL-3.0-or-later
"""Main window: the tabs, search, menu, and the toggle/add/remove flows."""
import os

from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from ..app import APP_ID
from ..core.links import link_items
from ..core.model import AuthCancelled, Kind, PartlyChanged, Risk, StartupItem, default_visible
from . import settings
from .add_dialog import AddDialog
from .confirm import confirm_remove, confirm_turn_off
from .details import DetailsDialog
from .page import TAB_INFO, TAB_ORDER, TabPage
from .rows import still_starts_toast
from .worker import error_text, run_in_thread

# The octopus from the app icon without its tile, for the loading page.
OCTOPUS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "octopus.svg")


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app, backend, banner_text: str | None, persist: bool = True):
        super().__init__(application=app, title="Exora", default_width=900, default_height=760,
                         width_request=360, height_request=294)
        self.backend = backend
        self.items: dict[str, StartupItem] = {}
        self.loaded = False
        self.load_error = None
        self._loading = False
        self._persist = persist
        self._settings = settings.load()
        self._banner_text = banner_text
        self._pending: dict[str, bool] = {}            # key -> requested state, while in flight
        # Changes made while a load is running; None marks a removal.
        self._changed: dict[str, StartupItem | None] = {}
        self._new_keys: set[str] = set()               # keys of those that are new entries
        self._watching_extensions = False
        self._ext_signals = 0                          # ExtensionStateChanged seen so far
        self._ext_skipped: set[str] = set()            # keys whose signal came while in flight

        self._build(banner_text)
        self._add_actions()
        self.refresh()
        # Scheduled rows say "Next in 3 min": keep such times current without a reload.
        clock = GLib.timeout_add_seconds(60, self._update_times)
        self.connect("destroy", lambda _w: GLib.source_remove(clock))

    # Layout

    def _build(self, banner_text):
        self.view_stack = Adw.ViewStack()
        self.pages: dict[str, TabPage] = {}
        for kind in TAB_ORDER:
            info = TAB_INFO[kind]
            page = TabPage(kind, self._on_row_toggle, self.show_details,
                           on_add=self.show_add_dialog if kind is Kind.APP else None)
            self.pages[info["name"]] = page
            page.stack_page = self.view_stack.add_titled_with_icon(
                page, info["name"], info["title"], info["icon"])
        self.extensions_banner = self._page_for(Kind.EXTENSION).banner
        self.extensions_banner.set_title("All your extensions are turned off. GNOME does this "
                                         "after GNOME Shell crashes at login.")
        self.extensions_banner.set_button_label("Turn On")
        self.extensions_banner.connect("button-clicked",
                                       lambda _b: self._set_user_extensions_enabled(True))

        switcher = Adw.ViewSwitcher(stack=self.view_stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header = Adw.HeaderBar(title_widget=switcher)

        search_button = Gtk.ToggleButton(icon_name="system-search-symbolic",
                                         tooltip_text="Search (Ctrl+F)")
        header.pack_start(search_button)

        menu = Gio.Menu()
        section = Gio.Menu()
        section.append("Show system items", "win.show-system")
        menu.append_section(None, section)
        section = Gio.Menu()
        section.append("Refresh", "win.refresh")
        section.append("Keyboard shortcuts", "app.shortcuts")
        section.append("About Exora", "app.about")
        menu.append_section(None, section)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       primary=True, tooltip_text="Main menu"))
        self._spinner = Adw.Spinner(visible=False, tooltip_text="Refreshing")
        header.pack_end(self._spinner)

        self.search_entry = Gtk.SearchEntry(placeholder_text="Search startup items", hexpand=True)
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_bar = Gtk.SearchBar(child=Adw.Clamp(child=self.search_entry, maximum_size=400))
        self.search_bar.connect_entry(self.search_entry)
        self.search_bar.set_key_capture_widget(self)
        self.search_bar.bind_property("search-mode-enabled", search_button, "active",
                                      GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)

        banner = self._banner = Adw.Banner(title=banner_text or "", revealed=bool(banner_text))

        self._root = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               transition_duration=300)
        self._root.add_named(self._build_loading(), "loading")
        self._error_page = Adw.StatusPage(icon_name="dialog-warning-symbolic",
                                          title="Could not read startup items")
        retry = Gtk.Button(label="Try again", halign=Gtk.Align.CENTER, action_name="win.refresh")
        retry.add_css_class("pill")
        self._error_page.set_child(retry)
        self._root.add_named(self._error_page, "error")
        self._root.add_named(self.view_stack, "content")

        switcher_bar = Adw.ViewSwitcherBar(stack=self.view_stack)

        view = Adw.ToolbarView(content=self._root)
        view.add_top_bar(header)
        view.add_top_bar(self.search_bar)
        view.add_top_bar(banner)
        view.add_bottom_bar(switcher_bar)

        self._toasts = Adw.ToastOverlay(child=view)
        self.set_content(self._toasts)

        # Wide enough for every tab label with the refresh spinner shown next to the menu.
        narrow = Adw.Breakpoint(condition=Adw.BreakpointCondition.parse("max-width: 890sp"))
        narrow.add_setter(header, "title-widget", Adw.WindowTitle(title="Exora"))
        narrow.add_setter(switcher_bar, "reveal", True)
        self.add_breakpoint(narrow)

    def _build_loading(self):
        """The first load: the octopus, a title and a spinner, which fade in together as the
        window opens. Loading never waits for the fade."""
        self._logo = Gtk.Image(pixel_size=144, accessible_role=Gtk.AccessibleRole.PRESENTATION)
        if os.path.isfile(OCTOPUS):
            # A vector file, so it stays sharp at any scale.
            self._logo.set_from_gicon(Gio.FileIcon.new(Gio.File.new_for_path(OCTOPUS)))
        else:
            self._logo.set_from_icon_name(APP_ID)
            self._logo.add_css_class("icon-dropshadow")
        title = Gtk.Label(label="Looking for startup items", wrap=True,
                          justify=Gtk.Justification.CENTER)
        title.add_css_class("title-1")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24, valign=Gtk.Align.CENTER,
                      margin_top=36, margin_bottom=36, margin_start=12, margin_end=12, opacity=0)
        for child in (self._logo, title, Adw.Spinner(width_request=32, height_request=32)):
            box.append(child)
        self._fade = Adw.TimedAnimation(widget=box, value_from=0, value_to=1, duration=350,
                                        easing=Adw.Easing.EASE_OUT_CUBIC,
                                        target=Adw.PropertyAnimationTarget.new(box, "opacity"))
        # Started before the window shows, it would skip straight to its end.
        box.connect("map", lambda _b: self._fade.get_state() is Adw.AnimationState.IDLE
                    and self._fade.play())
        # Scrolls in a small window, like a status page.
        return Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER)

    def _add_actions(self):
        show_system = Gio.SimpleAction.new_stateful(
            "show-system", None, GLib.Variant.new_boolean(bool(self._settings.get("show_system"))))
        show_system.connect("change-state", self._on_show_system)
        self.add_action(show_system)
        for name, callback in (("refresh", lambda *_: self.refresh()),
                               ("search", lambda *_: self.search_bar.set_search_mode(
                                   not self.search_bar.get_search_mode())),
                               # Ctrl+N still reaches the window while a dialog is open.
                               ("add-app", lambda *_: self.loaded and self.get_visible_dialog() is None
                                and self.show_add_dialog())):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
        show_tab = Gio.SimpleAction.new("show-tab", GLib.VariantType.new("s"))
        show_tab.connect("activate", lambda _a, name: self.view_stack.set_visible_child_name(
            name.get_string()))
        self.add_action(show_tab)

    @property
    def show_system(self) -> bool:
        return self.lookup_action("show-system").get_state().get_boolean()

    def _on_show_system(self, action, value):
        action.set_state(value)
        self._settings["show_system"] = value.get_boolean()
        if self._persist:
            settings.save(self._settings)
        self._rebuild()

    # Loading

    def refresh(self):
        if self._loading:
            return
        self._set_loading(True)
        self._changed, self._new_keys = {}, set()
        if not self.loaded:
            self._root.set_visible_child_name("loading")
        run_in_thread(self.backend.load, on_done=self._on_loaded, on_error=self._on_load_failed)

    def _set_loading(self, loading: bool):
        self._loading = loading
        self._spinner.set_visible(loading)
        self.lookup_action("refresh").set_enabled(not loading)

    def _on_loaded(self, items):
        self._set_loading(False)
        self.loaded = True
        self.load_error = None
        loaded = {i.key: i for i in items}
        # Changes that finished while the load ran are newer than what it read. A toggled item
        # the load no longer lists stays gone; an added one is kept, a removed one dropped.
        for key, item in self._changed.items():
            if item is None:
                loaded.pop(key, None)
            elif key in loaded or key in self._new_keys:
                loaded[key] = item
        # The changes kept above may have been made after the links were worked out.
        self.items = {i.key: i for i in link_items(list(loaded.values()))}
        self._changed, self._new_keys = {}, set()
        notes = [t for t in (self._banner_text, *getattr(self.backend, "warnings", [])) if t]
        self._banner.set_title(" ".join(notes))
        self._banner.set_revealed(bool(notes))
        self._rebuild()
        self._root.set_visible_child_name("content")
        self._update_extensions_banner()
        if not self._watching_extensions:
            self._watching_extensions = True
            self.backend.watch_extensions(self._on_extension_changed, self._reload_extensions)

    def _on_load_failed(self, exc):
        self._set_loading(False)
        self.load_error = exc
        if self.loaded:
            self._toast(error_text(exc), error=True)
        else:
            self._error_page.set_description(error_text(exc))
            self._root.set_visible_child_name("error")

    def _rebuild(self, *kinds: Kind):
        items = list(self.items.values())
        query = self.search_entry.get_text()
        for page in self.pages.values():
            if not kinds or page.kind in kinds:
                page.set_items(items, self.show_system, query)
                for key, target in self._pending.items():
                    if row := page.rows.get(key):
                        row.set_pending(True, target)   # rebuilt rows forget a change in flight
        self._point_to_other_tabs()

    def _on_search_changed(self, entry):
        for page in self.pages.values():
            page.filter(entry.get_text())
        self._point_to_other_tabs()

    def _point_to_other_tabs(self):
        """Searching covers every tab: each tab shows its number of matches as a badge, and a
        tab without matches names the tabs that have some, hidden system items included."""
        query = self.search_entry.get_text().strip()
        for page in self.pages.values():
            page.stack_page.set_badge_number(page.shown if query else 0)
        hidden = [(p.info["title"], p.hidden_matches) for p in self.pages.values()
                  if p.hidden_matches]
        ubuntu = all(p.hidden_ubuntu for p in self.pages.values())
        for page in self.pages.values():
            page.point_elsewhere([(name, p.info["title"], p.shown) for name, p in self.pages.items()
                                  if p is not page and p.shown], hidden, ubuntu)

    def _update_times(self):
        for row in self._page_for(Kind.SCHEDULED).rows.values():
            row.update_words()
        return GLib.SOURCE_CONTINUE

    def _page_for(self, kind: Kind) -> TabPage:
        return self.pages[TAB_INFO[kind]["name"]]

    def _relink(self):
        """Work out the linked starts again after a change: turning a service off clears the
        warning on the app it starts."""
        for new in link_items(list(self.items.values())):
            if new is not self.items[new.key]:
                self.items[new.key] = new
                if new.key in self._changed:
                    self._changed[new.key] = new
                page = self._page_for(new.kind)
                page.update_item(new)
                if (row := page.rows.get(new.key)) and new.key in self._pending:
                    row.set_pending(True, self._pending[new.key])

    def show_item(self, key: str, dialog: Adw.Dialog | None = None):
        """Go to an item's row (the Show button of a linked start): its tab, with the search
        cleared and system items shown if it is one of those, then focus and flash the row."""
        item = self.items.get(key)
        if item is None:
            return

        def go(*_args):
            self.search_bar.set_search_mode(False)
            if not (self.show_system or default_visible(item)):
                self.activate_action("win.show-system", None)
            page = self._page_for(item.kind)
            self.view_stack.set_visible_child_name(page.info["name"])
            GLib.idle_add(lambda: page.highlight(key) and False)

        if dialog is None:
            go()
        else:  # after it closes, or it gives the focus back to the row it was opened from
            dialog.connect("closed", go)
            dialog.close()

    # Turning things on and off

    def _on_row_toggle(self, row, enabled: bool):
        item = row.item
        # A broken leftover can't stop anything from working, so it needs no warning.
        if not enabled and item.risk is Risk.CAUTION and not item.broken:
            confirm_turn_off(self, item, lambda ok: self._set_enabled(item.key, False)
                             if ok else row.revert())
        else:
            self._set_enabled(item.key, enabled)

    def _set_enabled(self, key: str, enabled: bool, offer_undo: bool = True):
        item = self.items.get(key)
        if item is None or item.risk is Risk.CRITICAL or not item.can_toggle or key in self._pending:
            return
        previous = item.enabled
        self._pending[key] = enabled
        if row := self._page_for(item.kind).rows.get(key):
            row.set_pending(True, enabled)

        def done(new: StartupItem, text: str | None = None):
            self._pending.pop(key, None)
            self._catch_up_extension(key)
            self.items[new.key] = new
            self._changed[new.key] = new
            self._page_for(new.kind).update_item(new)
            self._relink()
            new = self.items[new.key]
            if new.enabled == previous:
                self._toast(f"Not changed: {new.name}", error=True)
                return
            info = TAB_INFO[new.kind]
            undo = (lambda: self._undo_toggle(new.key, previous)) if offer_undo else None
            if text:  # changed, but only from the next boot or login
                self._toast(text, undo)
                return
            if new.enabled and new.broken:
                self._toast(f"{new.name} is on, but can’t start: {new.broken_reason}", undo,
                            error=True)
                return
            if still := still_starts_toast(new):  # off here, but a service still starts it
                self._toast(still, show=lambda: self.show_item(new.linked_starts[0].key))
                return
            verb = "will start" if new.enabled else "won’t start"
            text = info.get("toast_on" if new.enabled else "toast_off", "{name} {verb} {when}")
            text = text.format(name=new.name, verb=verb, when=info["when"])
            if new.linked_units:
                names = ", ".join(new.linked_units)
                text += (f", and {names} {'is' if len(new.linked_units) == 1 else 'are'} "
                         f"{'on' if new.enabled else 'off'} too")
            elif new.on_demand and not new.enabled:
                text += ", but it can still start when a program needs it"
            self._toast(text, undo)

        def failed(exc):
            if isinstance(exc, PartlyChanged):
                done(exc.item, exc.user_message)
                return
            self._pending.pop(key, None)
            self._catch_up_extension(key)
            if row := self._page_for(item.kind).rows.get(key):
                row.revert()
            self._toast("Not changed" if isinstance(exc, AuthCancelled) else error_text(exc),
                        error=True)

        run_in_thread(self.backend.set_enabled, item, enabled, on_done=done, on_error=failed)

    def _undo_toggle(self, key: str, target: bool):
        """Undo from a toast that may still be on screen after the switch was flipped back by
        hand: then there is nothing to undo, and sending it again would only say "Not changed"."""
        if (item := self.items.get(key)) is not None and item.enabled != target:
            self._set_enabled(key, target, False)

    # Extensions: live changes from GNOME Shell and the "all turned off" banner

    def _on_extension_changed(self, key: str, item: StartupItem | None):
        self._ext_signals += 1
        if key in self._pending:  # the change in flight reports back itself
            self._ext_skipped.add(key)
            return
        known = key in self.items
        if item is None:
            if known:
                self.items.pop(key)
                self._changed[key] = None
                self._rebuild(Kind.EXTENSION)
            return
        self.items[key] = item
        self._changed[key] = item
        if known:
            self._page_for(Kind.EXTENSION).update_item(item)
        else:
            self._new_keys.add(key)
            self._rebuild(Kind.EXTENSION)

    def _catch_up_extension(self, key: str):
        """A signal skipped while a change was in flight may be newer than its answer."""
        if key in self._ext_skipped:
            self._ext_skipped.discard(key)
            self._reload_extensions()

    def _reload_extensions(self):
        seen = self._ext_signals

        def done(items):
            if self._ext_signals != seen:  # this snapshot may be older than a signal: read again
                self._reload_extensions()
                return
            fresh = {i.key: i for i in items}
            for key in [k for k, i in self.items.items()
                        if i.kind is Kind.EXTENSION and k not in self._pending]:
                del self.items[key]
            for key, item in fresh.items():
                if key not in self._pending:
                    self.items[key] = self._changed[key] = item
            self._rebuild(Kind.EXTENSION)
            self._update_extensions_banner()

        run_in_thread(self.backend.load_extensions, on_done=done,
                      on_error=lambda exc: self._toast(error_text(exc), error=True))

    def _update_extensions_banner(self):
        self.extensions_banner.set_revealed(
            getattr(self.backend, "user_extensions_enabled", None) is False)

    def _set_user_extensions_enabled(self, enabled: bool, offer_undo: bool = True):
        self.extensions_banner.set_sensitive(False)

        def done(_result):
            self.extensions_banner.set_sensitive(True)
            self._reload_extensions()
            undo = (lambda: self._set_user_extensions_enabled(not enabled, False)) \
                if offer_undo else None
            self._toast(f"Your extensions are turned {'on' if enabled else 'off'}", undo)

        def failed(exc):
            self.extensions_banner.set_sensitive(True)
            self._toast(error_text(exc), error=True)

        run_in_thread(self.backend.set_user_extensions_enabled, enabled, on_done=done,
                      on_error=failed)

    def _open_settings(self, item: StartupItem, dialog: Adw.Dialog):
        def not_opened(exc):  # the details dialog covers the toasts, so answer in a dialog
            alert = Adw.AlertDialog(heading=f"Could not open the settings of {item.name}",
                                    body=error_text(exc))
            alert.add_response("ok", "OK")
            alert.present(dialog)

        if item.kind is Kind.EXTENSION:
            run_in_thread(self.backend.open_extension_prefs, item.id, on_done=lambda _r: None,
                          on_error=not_opened)
        else:  # a Flatpak app: Settings → Apps
            run_in_thread(self.backend.open_app_settings, item.settings_target,
                          on_done=lambda _r: None, on_error=not_opened)

    # Details, add, remove

    def show_details(self, item: StartupItem) -> DetailsDialog:
        dialog = DetailsDialog(self.items.get(item.key, item), self._remove, self._open_settings,
                               self.show_item)
        dialog.present(self)
        return dialog

    def _remove(self, item: StartupItem, dialog: Adw.Dialog):
        def removed(_result):
            self.items.pop(item.key, None)
            self._changed[item.key] = None
            self._rebuild(item.kind)
            self._relink()
            dialog.close()
            self._toast(f"{item.name} moved to the Trash")

        def not_removed(exc):  # the details dialog covers the toasts, so answer in a dialog
            alert = Adw.AlertDialog(heading=f"Could not remove {item.name}", body=error_text(exc))
            alert.add_response("ok", "OK")
            alert.present(dialog)

        def go(ok):
            if ok:
                run_in_thread(self.backend.remove, item, on_done=removed, on_error=not_removed)

        confirm_remove(dialog, item, go)

    def show_add_dialog(self) -> AddDialog:
        existing = {i.id: i for i in self.items.values() if i.kind is Kind.APP}
        dialog = AddDialog(self.backend, existing, self._add_app, self._add_command)
        dialog.present(self)
        return dialog

    def _add_app(self, choice):
        run_in_thread(self.backend.add_app, choice, on_done=self._added,
                      on_error=lambda exc: self._toast(error_text(exc), error=True))

    def _add_command(self, name, command, comment):
        run_in_thread(self.backend.add_command, name, command, comment, on_done=self._added,
                      on_error=lambda exc: self._toast(error_text(exc), error=True))

    def _added(self, item: StartupItem):
        previous = self.items.get(item.key)
        self.items[item.key] = item
        self._changed[item.key] = item
        if previous is None:
            self._new_keys.add(item.key)
        self._rebuild(item.kind)
        self._relink()
        self.view_stack.set_visible_child_name(TAB_INFO[item.kind]["name"])

        def removed_again(_result):
            self.items.pop(item.key, None)
            self._changed[item.key] = None
            self._rebuild(item.kind)
            self._relink()

        def remove_again():
            run_in_thread(self.backend.remove, item, on_done=removed_again,
                          on_error=lambda exc: self._toast(error_text(exc), error=True))

        if previous is None:
            undo = remove_again if item.can_remove else None
        else:  # an entry that was already there got turned on: undo turns it off again
            undo = (lambda: self._undo_toggle(item.key, previous.enabled)) \
                if previous.enabled != item.enabled else None
        if item.broken:
            self._toast(f"Added {item.name}, but it can’t start: {item.broken_reason}", undo,
                        error=True)
        else:
            self._toast(f"{item.name} will start at login", undo)

    # Toasts

    def _toast(self, title: str, undo=None, error: bool = False, show=None) -> Adw.Toast:
        # Errors jump the queue: the switch has already snapped back and needs its reason now.
        toast = Adw.Toast(priority=Adw.ToastPriority.HIGH if error else Adw.ToastPriority.NORMAL)
        # A title is one line, so a long name would cut off the outcome after it.
        toast.set_custom_title(Gtk.Label(label=title, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                         justify=Gtk.Justification.CENTER))
        self._toasts.announce(title, Gtk.AccessibleAnnouncementPriority.MEDIUM)
        if show:  # a toast has one button: where to finish the job beats Undo
            toast.set_button_label("Show")
            toast.connect("button-clicked", lambda _t: show())
        elif undo:
            toast.set_button_label("Undo")
            toast.connect("button-clicked", lambda _t: undo())
        self._toasts.add_toast(toast)
        self.last_toast = toast
        return toast
