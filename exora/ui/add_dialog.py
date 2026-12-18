# SPDX-License-Identifier: GPL-3.0-or-later
"""Add dialog: pick an installed app, or enter a custom command, to start at login."""
from gi.repository import Adw, Gtk

from ..core.autostart import command_exec
from ..core.model import AppChoice, BackendError, StartupItem
from .rows import icon_image
from .worker import error_text, run_in_thread


class AddDialog(Adw.Dialog):
    def __init__(self, backend, existing: dict[str, StartupItem], on_add_app, on_add_command):
        super().__init__(title="Add app", content_width=440, content_height=600)
        self.loaded = False
        self._existing = existing
        self._on_add_app = on_add_app
        self._on_add_command = on_add_command
        self._rows = []

        self._nav = Adw.NavigationView()
        self._nav.add(self._build_apps_page())
        self._command_page = self._build_command_page()
        self.set_child(self._nav)

        run_in_thread(backend.list_installed_apps, on_done=self._fill, on_error=self._failed)

    # Installed apps

    def _build_apps_page(self):
        self._search = Gtk.SearchEntry(placeholder_text="Search apps", hexpand=True)
        self._search.connect("search-changed", self._filter)
        self._search.connect("activate", self._activate_first)
        self._search.set_key_capture_widget(self)
        header = Adw.HeaderBar(title_widget=Adw.Clamp(child=self._search, maximum_size=320))

        custom = Adw.ActionRow(title="Custom command", activatable=True,
                               subtitle="Run a program or script of your own")
        custom.add_prefix(Gtk.Image(icon_name="utilities-terminal-symbolic"))
        custom.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
        custom.connect("activated", lambda _r: self._nav.push(self._command_page))
        custom_group = Adw.PreferencesGroup()
        custom_group.add(custom)

        self._apps_group = Adw.PreferencesGroup(title="Installed apps")
        page = Adw.PreferencesPage()
        page.add(custom_group)
        page.add(self._apps_group)

        self._stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self._stack.add_named(Adw.StatusPage(paintable=Adw.SpinnerPaintable(widget=self),
                                             title="Loading apps"), "loading")
        self._stack.add_named(page, "list")
        self._error = Adw.StatusPage(icon_name="dialog-warning-symbolic", title="Could not list apps")
        self._stack.add_named(self._error, "error")

        view = Adw.ToolbarView(content=self._stack)
        view.add_top_bar(header)
        return Adw.NavigationPage(title="Add app", child=view, tag="apps")

    def _fill(self, choices: list[AppChoice]):
        for choice in sorted(choices, key=lambda c: c.name.casefold()):
            row = Adw.ActionRow(title=choice.name, use_markup=False, activatable=True)
            row.add_prefix(icon_image(choice.icon, "application-x-executable", 32))
            if item := self._existing.get(choice.id):
                if item.enabled and not item.not_for_this_desktop:
                    row.set_subtitle("Already starts at login")
                    row.set_sensitive(False)
                elif item.can_toggle and not item.not_for_this_desktop:
                    row.set_subtitle("In your startup list, turned off")  # picking turns it on
                else:
                    row.set_subtitle("Already in your startup list")
                    row.set_sensitive(False)
            row.choice = choice
            row.connect("activated", self._pick)
            self._apps_group.add(row)
            self._rows.append(row)
        self.loaded = True
        self._filter(self._search)

    def _failed(self, exc):
        self._error.set_description(error_text(exc))
        self._stack.set_visible_child_name("error")
        self.loaded = True

    def _filter(self, _entry):
        if not self.loaded or self._stack.get_visible_child_name() == "error":
            return
        query = self._search.get_text().strip().casefold()
        shown = 0
        for row in self._rows:
            row.set_visible(query in row.choice.name.casefold() or query in row.choice.id.casefold())
            shown += row.get_visible()
        # With no matching app, keep the page: "Custom command" may be what the user wants.
        self._apps_group.set_description(None if shown or not query else "No installed app matches.")
        self._stack.set_visible_child_name("list")

    def _activate_first(self, _entry):
        """Enter adds the best match, but only for a typed search and never another app than
        that one (when the best match already starts, nothing happens)."""
        if not self._search.get_text().strip():
            return
        row = next((r for r in self._rows if r.get_visible()), None)
        if row is not None and row.get_sensitive():
            self._pick(row)

    def _pick(self, row):
        self._on_add_app(row.choice)
        self.close()

    # Custom command

    def _build_command_page(self):
        self._name = Adw.EntryRow(title="Name")
        self._command = Adw.EntryRow(title="Command")
        self._comment = Adw.EntryRow(title="Description (optional)")
        group = self._group = Adw.PreferencesGroup(
            description="The command runs every time you log in.")
        for row in (self._name, self._command, self._comment):
            row.connect("changed", self._validate)
            group.add(row)
        self._command.connect("entry-activated", self._submit)
        self._comment.connect("entry-activated", self._submit)
        page = Adw.PreferencesPage()
        page.add(group)

        self._add_button = Gtk.Button(label="Add", sensitive=False)
        self._add_button.add_css_class("suggested-action")
        self._add_button.connect("clicked", self._submit)
        header = Adw.HeaderBar()
        header.pack_end(self._add_button)

        view = Adw.ToolbarView(content=page)
        view.add_top_bar(header)
        return Adw.NavigationPage(title="Custom command", child=view, tag="command")

    def _validate(self, *_args):
        command = self._command.get_text().strip()
        problem = None
        if command:
            try:
                command_exec(command)
            except BackendError as e:
                problem = e.user_message
        if problem:
            self._command.add_css_class("error")
        else:
            self._command.remove_css_class("error")
        self._command.set_tooltip_text(problem)
        self._group.set_description(problem or "The command runs every time you log in.")
        self._add_button.set_sensitive(bool(self._name.get_text().strip() and command
                                            and not problem))

    def _submit(self, *_args):
        if not self._add_button.get_sensitive():
            return
        self._on_add_command(self._name.get_text().strip(), self._command.get_text().strip(),
                             self._comment.get_text().strip())
        self.close()

