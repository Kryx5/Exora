# SPDX-License-Identifier: GPL-3.0-or-later
"""--self-test: drive the UI once through every screen, read-only, then quit.

Never toggles switches, adds, removes, or opens files, so it is safe with the real backend.
(With the FakeBackend only, it also turns the sample extensions on through the banner and
switches a sample extension, sample timers, a service with its own .path and a snap app off
and on.)
Set EXORA_SCREENSHOTS=<dir> to also save a PNG of each screen (development aid).
"""
import os
import sys
from collections import Counter
import threading
import time
import traceback

import gi

gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gio, GLib, Graphene, Gtk  # noqa: E402

from ..core.fake import FakeBackend  # noqa: E402
from ..core.model import Kind, Origin, default_visible  # noqa: E402
from .confirm import confirm_turn_off  # noqa: E402
from .page import NOT_COVERED  # noqa: E402
from .rows import item_matches, state_words, still_starts, warning_text  # noqa: E402

STEP_MS = 250
TIMEOUT_S = 45


def install_hooks(app):
    """Any uncaught exception, even one PyGObject would only print, fails the run."""
    def fail(kind, value, tb):
        traceback.print_exception(kind, value, tb)
        app.exit_code = 1
        app.quit()

    sys.excepthook = fail
    threading.excepthook = lambda args: fail(args.exc_type, args.exc_value, args.exc_traceback)


def start_self_test(app, window):
    steps = _steps(window)

    def tick():
        try:
            delay = next(steps)
        except StopIteration:
            print("self-test: ok" if app.exit_code == 0 else "self-test: failed")
            app.quit()
            return GLib.SOURCE_REMOVE
        except Exception:
            sys.excepthook(*sys.exc_info())
            return GLib.SOURCE_REMOVE
        GLib.timeout_add(delay, tick)
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(STEP_MS, tick)


def _toast_text(toast) -> str:
    """The toast's text: the window shows it in a wrapping label, not as the one-line title."""
    return toast.get_custom_title().get_label()


def _wait_for(condition, what):
    deadline = time.monotonic() + TIMEOUT_S
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out waiting for {what}")
        yield 50


def _steps(win):
    shots = os.environ.get("EXORA_SCREENSHOTS")
    app = win.get_application()

    # The header spinner shows during the first load too: a short window hides the page's own.
    assert win.loaded or win.load_error or win._spinner.get_visible(), "no spinner while loading"
    yield from _wait_for(lambda: win.loaded or win.load_error, "items to load")
    if win.load_error:
        raise RuntimeError(f"load failed: {win.load_error!r}")
    print(f"self-test: loaded {len(win.items)} items")
    yield from _check_loading_page(win)

    for name, page in win.pages.items():
        win.view_stack.set_visible_child_name(name)
        yield STEP_MS
        print(f"self-test: tab {name}: {len(page.rows)} rows, showing {page.get_visible_child_name()}")
        _shot(win, shots, f"tab-{name}")
    _check_rows(win)
    yield from _check_extensions(win, shots)
    yield from _check_scheduled(win, shots)
    yield from _check_triggers_and_apps(win, shots)
    yield from _check_linked_starts(win, shots)

    yield from _check_search(win, shots)

    for name, page in win.pages.items():
        win.view_stack.set_visible_child_name(name)
        item = page.first_item()
        if item is None:
            continue
        dialog = win.show_details(item)
        yield STEP_MS * 2
        _shot(win, shots, f"details-{name}")
        dialog.force_close()
        yield STEP_MS

    win.view_stack.set_visible_child_name("apps")
    dialog = win.show_add_dialog()
    yield from _wait_for(lambda: dialog.loaded, "installed apps")
    yield STEP_MS
    assert dialog._stack.get_visible_child_name() != "error", "listing installed apps failed"
    win.activate_action("win.add-app", None)  # Ctrl+N with the dialog open
    yield STEP_MS
    assert win.get_visible_dialog() is dialog, "a second Add dialog opened"
    _shot(win, shots, "add")
    dialog._search.set_text("zzz-no-such-app")
    yield STEP_MS * 2
    assert dialog._stack.get_visible_child_name() == "list", "custom command hidden by search"
    dialog._nav.push(dialog._command_page)
    yield STEP_MS * 2
    dialog._name.set_text("Self-test")
    dialog._command.set_text("no-such-program-xyz --x")
    assert not dialog._add_button.get_sensitive(), "missing program accepted"
    dialog._command.set_text("/bin/true --x")
    assert dialog._add_button.get_sensitive(), "valid command refused"
    _shot(win, shots, "add-command")
    dialog.force_close()
    yield STEP_MS

    for open_dialog in (app._on_shortcuts, app._on_about):
        dialog = open_dialog()
        yield STEP_MS
        dialog.force_close()
        yield STEP_MS

    win.activate_action("win.refresh", None)
    # A refresh keeps the list on screen and shows the small spinner in the header.
    assert win._spinner.get_visible() and win._root.get_visible_child_name() == "content", \
        "refresh left the list"
    yield from _wait_for(lambda: not win._loading, "refresh")
    if win.load_error:
        raise RuntimeError(f"refresh failed: {win.load_error!r}")
    print(f"self-test: refreshed, {len(win.items)} items")

    for _ in range(2):
        win.activate_action("win.show-system", None)
        yield STEP_MS * 2
        _check_rows(win)
        print(f"self-test: show system items = {win.show_system}: "
              + ", ".join(f"{n} {len(p.rows)}" for n, p in win.pages.items()))
        _shot(win, shots, f"system-{win.show_system}")


def _check_loading_page(win):
    """The first-load page shows the octopus, and its fade-in ends fully shown."""
    from ..app import APP_ID
    from .window import OCTOPUS
    icon = win._logo.get_gicon()
    assert isinstance(icon, Gio.FileIcon) and icon.get_file().get_path() == OCTOPUS, \
        "no octopus on the loading page"
    assert os.path.isfile(OCTOPUS), "octopus picture missing"
    assert Gtk.IconTheme.get_for_display(win.get_display()).has_icon(APP_ID), "app icon not found"
    assert win._root.get_visible_child_name() == "content", "still on the loading page"
    yield from _wait_for(lambda: not win._root.get_transition_running(), "the crossfade")
    if win._fade.get_state() is not Adw.AnimationState.IDLE:   # idle: loaded before it showed
        assert win._fade.get_state() is Adw.AnimationState.FINISHED, "fade-in still running"
        assert win._logo.get_parent().get_opacity() == 1, "loading page left faded"
    print("self-test: loading page ok")


def _check_rows(win):
    """Warning tooltips, same-name rows and the hidden count (any backend; reads only)."""
    for page in win.pages.values():
        names = Counter(r.item.name for r in page.rows.values())
        for row in page.rows.values():
            item = row.item
            assert row._warning.get_tooltip_text() == warning_text(item), f"{item.id}: tooltip"
            if names[item.name] > 1:
                assert row.get_subtitle().endswith(item.id), f"{item.id}: same name, no id"
            if item.failed and not item.broken and not item.not_for_this_desktop:
                assert "Failed to start" in row.get_subtitle(), f"{item.id}: failed not shown"
        yours = next((g for g in page._groups if g.origin is Origin.USER), None)
        if yours and page._hidden and not win.show_system:
            ubuntu = all(i.origin is Origin.SYSTEM for i in page._hidden)
            assert f"{len(page._hidden)} {'Ubuntu ' if ubuntu else ''}item" \
                in yours.get_description(), \
                f"{page.kind}: hidden count missing"
    win._update_times()   # the once-a-minute refresh of "Next in 3 min" (reads only)
    print("self-test: row wording ok")


def _check_search(win, shots):
    """Search covers every tab: badges, the footer for hidden matches, and a tab without
    matches naming the tabs that have some (any backend; reads only)."""
    pages = list(win.pages.values())
    win.view_stack.set_visible_child_name("apps")
    win.search_bar.set_search_mode(True)

    def search(text):
        win.search_entry.set_text(text)
        yield STEP_MS * 2
        query = text.strip().casefold()
        hidden_any = False
        for page in pages:
            mine = [i for i in win.items.values() if i.kind is page.kind and item_matches(i, query)]
            shown = sum(win.show_system or default_visible(i) for i in mine)
            assert (page.shown, page.hidden_matches) == (shown, len(mine) - shown), \
                f"{text!r} on {page.kind}: {page.shown}/{page.hidden_matches} matches"
            assert page.stack_page.get_badge_number() == shown, f"{page.kind}: wrong badge"
            assert page._footer.get_visible() == bool(shown and len(mine) > shown)
            hidden_any |= len(mine) > shown
        for page in pages:
            if page.shown:
                continue
            assert page.get_visible_child_name() == "no-results", f"{page.kind}: no results page"
            title = page._no_results.get_title()
            others = [p for p in pages if p is not page and p.shown]
            if others:
                assert title.startswith("Found in") and all(
                    f"{p.info['title']} ({p.shown})" in title for p in others), title
            elif hidden_any:
                expected = ("Only system items match" if all(p.hidden_ubuntu for p in pages)
                            else "Only hidden items match")
                assert title == expected, f"{text!r}: {title}"
            else:
                assert title == "No results found", title
                assert NOT_COVERED in page._no_results.get_description()
            assert page._show_hidden.get_visible() == hidden_any, f"{text!r}: Show System Items"
        print(f"self-test: search {text!r}: "
              + ", ".join(f"{p.info['name']} {p.shown}+{p.hidden_matches}" for p in pages))

    yield from search("zzz-no-such-item")
    _shot(win, shots, "search-empty")
    visible = [i for i in win.items.values() if win.show_system or default_visible(i)]
    # The case v1 missed: no visible match on any tab, only hidden ones (maybe on other tabs).
    only_hidden = next((i for i in win.items.values() if not default_visible(i) and not any(
        item_matches(v, i.id.casefold()) for v in visible)), None)
    if only_hidden and not win.show_system:
        yield from search(only_hidden.id)
        _shot(win, shots, "search-only-hidden")
    elsewhere = next((i for i in visible if i.kind is not Kind.APP), None)
    if elsewhere:
        yield from search(elsewhere.id)
    for text in ("clipboard", "backup", "chrome", "remote desktop", "a"):
        yield from search(text)
        _shot(win, shots, f"search-{text}")
    if isinstance(win.backend, FakeBackend) and not win.show_system:
        yield from search("clipboard")
        apps = win.pages["apps"]
        assert apps._no_results.get_title() == "Found in Extensions (1) and Background (2)", \
            apps._no_results.get_title()
        assert len(list(apps._tab_buttons)) == 2, "one button per tab"
        yield from search("/usr/bin/")
        assert apps._footer.get_visible(), "hidden matches under the list not shown"
    win.search_bar.set_search_mode(False)
    yield STEP_MS
    assert win.search_entry.get_text() == "", "search text not cleared"
    assert all(p.stack_page.get_badge_number() == 0 for p in pages), "badges left after search"


def _check_extensions(win, shots):
    page = win.pages["extensions"]
    assert page.kind is Kind.EXTENSION, "no Extensions tab"
    if not isinstance(win.backend, FakeBackend):  # never change the user's real extensions
        print(f"self-test: extensions banner shown = {win.extensions_banner.get_revealed()}")
        return

    def yours():
        return [r for r in page.rows.values() if r.item.origin is Origin.USER]

    win.view_stack.set_visible_child_name("extensions")
    yield STEP_MS
    assert win.extensions_banner.get_revealed(), "turned-off extensions banner not shown"
    assert yours() and not any(r.switch.get_sensitive() for r in yours()), \
        "switches usable while all extensions are off"
    _shot(win, shots, "extensions-off")
    win.extensions_banner.emit("button-clicked")
    yield from _wait_for(lambda: not win.extensions_banner.get_revealed()
                         and all(r.switch.get_sensitive() for r in yours()), "extensions turned on")
    with_notes = next(r.item for r in yours() if r.item.notes)
    dialog = win.show_details(with_notes)
    yield STEP_MS * 2
    dialog.force_close()
    yield STEP_MS

    # A live change that arrives while a reload with an older snapshot is in flight wins.
    row = next(r for r in yours() if r.item.running)
    win._reload_extensions()
    yield 50
    win.backend.simulate_extension_change(row.item.id, running=False)

    def updated():
        return page.rows[row.item.key].get_subtitle() == "On · Not running"
    yield from _wait_for(updated, "a live extension change")
    yield int(win.backend.delay * 1000 * 4)
    assert updated(), "an older snapshot overwrote a live extension change"

    # Off and on again with Undo. A live signal that arrives while the change is in flight is
    # skipped, then made up for with a reload once the change is answered.
    key = "extension:caffeine@patapon.info"
    win._on_row_toggle(page.rows[key], False)
    yield 50
    win.backend.simulate_extension_change(win.items[key].id, running=True)
    yield 50
    assert key in win._ext_skipped, "a signal during a change was not set aside"
    yield from _wait_for(lambda: key not in win._pending and not win._ext_skipped,
                         "an extension switched off")
    assert _toast_text(win.last_toast) == "Caffeine turned off", _toast_text(win.last_toast)
    yield int(win.backend.delay * 1000 * 3)   # the catch-up reload
    assert not win.items[key].enabled and page.rows[key].get_subtitle() == "Off", \
        page.rows[key].get_subtitle()
    win.last_toast.emit("button-clicked")  # Undo
    yield from _wait_for(lambda: win.items[key].enabled and key not in win._pending, "Undo")
    assert page.rows[key].get_subtitle() == "Running", page.rows[key].get_subtitle()
    assert _toast_text(win.last_toast) == "Caffeine turned on", _toast_text(win.last_toast)

    dock = win.items["extension:ubuntu-dock@ubuntu.com"]
    answers = []
    dialog = confirm_turn_off(win, dock, answers.append)
    yield STEP_MS
    assert "It turns off right away." in dialog.get_body(), dialog.get_body()
    dialog.force_close()
    yield STEP_MS
    assert answers in ([], [False]) and win.items[dock.key].enabled, "confirm changed something"
    print("self-test: extensions banner, live update and switch ok")


def _check_scheduled(win, shots):
    page = win.pages["scheduled"]
    assert page.kind is Kind.SCHEDULED, "no Scheduled tab"
    for row in page.rows.values():
        if row.item.id.startswith(("cron:", "crontab:")):
            assert not row.switch.get_sensitive(), f"cron job {row.item.id} has a usable switch"
            assert "View only" in row.get_subtitle(), f"cron job {row.item.id} not marked view-only"
    if not isinstance(win.backend, FakeBackend):  # never switch the user's real timers
        print(f"self-test: scheduled: {len(page.rows)} rows, switches untouched")
        return

    win.view_stack.set_visible_child_name("scheduled")
    key = "scheduled:user:notes-autosave.timer"
    row = page.rows[key]
    win._on_row_toggle(row, False)
    yield from _wait_for(lambda: key not in win._pending, "a timer switched off")
    assert not win.items[key].enabled and page.rows[key].get_subtitle().startswith("Off"), \
        "timer not shown as off"
    assert "stopped" in _toast_text(win.last_toast), "wrong toast for a stopped timer"
    _shot(win, shots, "scheduled-off")
    win.last_toast.emit("button-clicked")  # Undo
    yield from _wait_for(lambda: win.items[key].enabled and key not in win._pending, "Undo")

    # An older toast's Undo, after the switch was already flipped back by hand: nothing to do.
    win._set_enabled(key, False)
    yield from _wait_for(lambda: key not in win._pending, "a timer switched off again")
    stale = win.last_toast
    win._set_enabled(key, True)
    yield from _wait_for(lambda: key not in win._pending, "a timer switched on by hand")
    stale.emit("button-clicked")
    yield STEP_MS
    assert key not in win._pending and win.items[key].enabled, "a stale Undo was sent again"
    assert not _toast_text(win.last_toast).startswith("Not changed"), "stale Undo: not changed"

    # A long name wraps in the toast instead of cutting off what happened.
    key = "scheduled:user:restic-backup.timer"
    win._set_enabled(key, False)
    yield from _wait_for(lambda: key not in win._pending, "a long-named timer switched off")
    label = win.last_toast.get_custom_title()
    assert label.get_wrap() and _toast_text(win.last_toast).endswith("turn it back on"), \
        _toast_text(win.last_toast)
    _shot(win, shots, "scheduled-long-toast")
    win._set_enabled(key, True, False)
    yield from _wait_for(lambda: key not in win._pending, "a long-named timer switched on")

    words = page.rows["scheduled:user:photo-sync.timer"].get_subtitle()
    assert words.startswith("On · Not active now"), words
    words = page.rows["scheduled:user:old-report.timer"].get_subtitle()
    assert "is missing" in words, words

    # The timer could be turned off only from the next boot: the toast says so.
    key = "scheduled:system:man-db.timer"
    win._set_enabled(key, False)
    yield from _wait_for(lambda: key not in win._pending, "a timer switched off partly")
    assert not win.items[key].enabled, "partly changed timer not shown as off"
    assert "next boot" in _toast_text(win.last_toast), "partly changed timer: wrong toast"
    words = state_words(win.items[key])
    assert words.startswith("Off from next boot") and "· Next in" in words, words
    win._set_enabled(key, True, False)
    yield from _wait_for(lambda: key not in win._pending, "a timer switched back on")
    print("self-test: scheduled switches ok")


def _check_triggers_and_apps(win, shots):
    """Wording for triggers, on-demand services, apps started at login, snaps and Flatpaks.
    Opens Details (read-only) for any backend; switches only with the FakeBackend."""
    shown_drop_ins = False
    for item in win.items.values():
        words = state_words(item)
        if item.enabled and item.linked_units:
            assert f"Also started by {item.linked_units[0]}" in words, f"{item.id}: {words}"
        if not item.enabled and item.on_demand and not item.broken:
            assert "Still starts" in words or "Started on demand" in words, f"{item.id}: {words}"
        if item.id.startswith("snap:") and not item.broken:
            assert words.endswith("via Snap") or "via Snap ·" in words, f"{item.id}: {words}"
        if item.drop_ins and not shown_drop_ins:
            shown_drop_ins = True
            dialog = win.show_details(item)
            yield STEP_MS * 2
            _shot(win, shots, "details-drop-ins")
            dialog.force_close()
            yield STEP_MS
        if item.settings_target and item.kind is Kind.APP:
            dialog = win.show_details(item)
            yield STEP_MS * 2
            _shot(win, shots, "details-flatpak")
            dialog.force_close()
            yield STEP_MS
    if not isinstance(win.backend, FakeBackend):  # never switch the user's real services
        print("self-test: triggers and app wording ok, switches untouched")
        return

    dropbox = win.items["app:com.dropbox.Client.desktop"]
    assert state_words(dropbox) == "Started at login · Closed since", state_words(dropbox)
    upower = win.items["service:upower.service"]
    assert state_words(upower).startswith("Started on demand"), state_words(upower)

    # The service and its own .path go off and on together; the toast names the .path.
    key = "background:clipboard-sync.service"
    win.view_stack.set_visible_child_name("background")
    win._set_enabled(key, False)
    yield from _wait_for(lambda: key not in win._pending, "a service with a trigger switched off")
    assert "clipboard-sync.path is off too" in _toast_text(win.last_toast), \
        _toast_text(win.last_toast)
    win.last_toast.emit("button-clicked")  # Undo
    yield from _wait_for(lambda: win.items[key].enabled and key not in win._pending, "Undo")
    assert "clipboard-sync.path is on too" in _toast_text(win.last_toast)

    key = "app:snap:slack/slack.desktop"
    win._set_enabled(key, False)
    yield from _wait_for(lambda: key not in win._pending, "a snap app switched off")
    assert not win.items[key].enabled, "snap app not shown as off"
    win._set_enabled(key, True, False)
    yield from _wait_for(lambda: key not in win._pending, "a snap app switched back on")
    print("self-test: triggers, snap and Flatpak ok")


def _check_linked_starts(win, shots):
    """An app that is off while a service runs the same program says it still starts (any
    backend; reads only). With the FakeBackend: Details, Show, the toast, and the warning
    going away while the service is off."""
    for page in win.pages.values():
        for row in page.rows.values():
            if still := still_starts(row.item):
                assert still in row.get_subtitle(), f"{row.item.id}: {row.get_subtitle()}"
                assert row._warning.get_visible(), f"{row.item.id}: no warning icon"
                print(f"self-test: linked start: {row.item.id}: {row.get_subtitle()}")
    if not isinstance(win.backend, FakeBackend):  # never switch the user's real services
        return

    tray, service = "app:anydesk_global_tray.desktop", "service:anydesk.service"
    apps, services = win.pages["apps"], win.pages["services"]
    win.view_stack.set_visible_child_name("apps")
    yield STEP_MS
    words = apps.rows[tray].get_subtitle()
    assert "Off from next login · Still starts with AnyDesk (Services)" in words, words
    assert apps.rows[tray].get_subtitle_lines() == 0, "the warning can be cut off"
    _shot(win, shots, "apps-linked")

    dialog = win.show_details(win.items[tray])
    yield STEP_MS * 2
    _shot(win, shots, "details-linked")
    assert len(dialog.show_buttons) == 1, "no Show button for the linked service"
    dialog.show_buttons[0].emit("clicked")
    yield from _wait_for(lambda: win.view_stack.get_visible_child_name() == "services"
                         and win.get_focus() is services.rows[service], "Show to focus the service")
    assert win.get_visible_dialog() is None, "Details still open after Show"
    assert services.rows[service].has_css_class("highlight"), "service row not highlighted"
    yield STEP_MS * 2
    _shot(win, shots, "linked-shown")

    # Off while the service is on: the toast says so and offers Show instead of Undo.
    win._set_enabled(tray, True)
    yield from _wait_for(lambda: tray not in win._pending, "the tray app switched on")
    assert "Still starts" not in apps.rows[tray].get_subtitle(), apps.rows[tray].get_subtitle()
    assert apps.rows[tray].get_subtitle_lines() == 2, apps.rows[tray].get_subtitle_lines()
    win._set_enabled(tray, False)
    yield from _wait_for(lambda: tray not in win._pending, "the tray app switched off")
    text = _toast_text(win.last_toast)
    assert text == "AnyDesk Tray turned off, but AnyDesk (Services) still starts it", text
    assert win.last_toast.get_button_label() == "Show", win.last_toast.get_button_label()

    # Turning the service off clears the warning on the app without a refresh.
    win._set_enabled(service, False)
    yield from _wait_for(lambda: service not in win._pending, "the service switched off")
    assert "Still starts" not in apps.rows[tray].get_subtitle(), apps.rows[tray].get_subtitle()
    assert not apps.rows[tray]._warning.get_visible(), "warning left after the service is off"
    win._set_enabled(service, True, False)
    yield from _wait_for(lambda: service not in win._pending, "the service switched on")
    assert "Still starts with AnyDesk" in apps.rows[tray].get_subtitle()
    print("self-test: linked starts ok")


def _shot(win, folder, name):
    if not folder:
        return
    os.makedirs(folder, exist_ok=True)
    w, h = win.get_width(), win.get_height()
    snapshot = Gtk.Snapshot()
    Gtk.WidgetPaintable(widget=win).snapshot(snapshot, w, h)
    node = snapshot.to_node()
    if node is None:
        return
    texture = win.get_renderer().render_texture(node, Graphene.Rect().init(0, 0, w, h))
    texture.save_to_png(os.path.join(folder, f"{name}.png"))
