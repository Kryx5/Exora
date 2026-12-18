# SPDX-License-Identifier: GPL-3.0-or-later
"""--screenshots DIR: save the README and AppStream screenshots (developer option).

Uses the sample data only, never the real backend, so no item from this computer can show.
The window is 900x640 in the light style, with animations off.

GNOME Shell stops drawing a window it hides behind others, so run it on a private
Broadway display:

    gtk4-broadwayd --address 127.0.0.1 :7 &
    GDK_BACKEND=broadway BROADWAY_DISPLAY=:7 python3 -m exora --screenshots data/screenshots

With EXORA_DEMO_GIF=PATH set, it saves the short README demo to PATH instead of the
pictures: the switch and its toast, search, a warning, Details and Show, all on the
sample data. Needs Pillow (a developer tool only, the app does not use it):

    EXORA_DEMO_GIF=data/screenshots/demo.gif GDK_BACKEND=broadway BROADWAY_DISPLAY=:7 \
        python3 -m exora --screenshots data/screenshots
"""
import io
import os
import sys
import time

import gi

gi.require_version("Graphene", "1.0")
from gi.repository import Adw, GLib, Graphene, Gtk  # noqa: E402

from ..core.fake import FakeBackend  # noqa: E402
from .selftest import _wait_for  # noqa: E402

WIDTH, HEIGHT = 900, 640
SETTLE_MS = 600
FRAMES = 3          # frames drawn after a change before the picture is taken
TIMEOUT_S = 20

DEMO_ENV = "EXORA_DEMO_GIF"
FADE_FRAMES, FADE_MS = 3, 60     # short cross-fade between two moments of the demo
GIF_MAX_BYTES = 3 * 1024 * 1024  # over this, the demo is scaled down to GIF_SMALL_WIDTH
GIF_SMALL_WIDTH = 800
GIF_BACKGROUND = (255, 255, 255)  # behind the window's rounded corners


def sample_backend() -> FakeBackend:
    backend = FakeBackend()
    backend.delay = 0.05
    backend.user_extensions_enabled = True   # no "all turned off" banner in the pictures
    backend._update_extensions()
    return backend


def prepare_window(win):
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    win.set_default_size(WIDTH, HEIGHT)


def start_screenshots(app, win, folder):
    gif = os.environ.get(DEMO_ENV)
    steps = _demo_steps(win, os.path.abspath(gif)) if gif else _steps(win, folder)

    def tick():
        try:
            delay = next(steps)
        except StopIteration:
            print(f"screenshots: saved to {os.path.abspath(gif) if gif else folder}")
            app.quit()
            return GLib.SOURCE_REMOVE
        except Exception:
            sys.excepthook(*sys.exc_info())
            return GLib.SOURCE_REMOVE
        GLib.timeout_add(delay, tick)
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(SETTLE_MS, tick)


def _render(win):
    """The window as a texture, or None while it still waits for its next layout."""
    w, h = win.get_width(), win.get_height()
    snapshot = Gtk.Snapshot()
    Gtk.WidgetPaintable(widget=win).snapshot(snapshot, w, h)
    node = snapshot.to_node()
    if node is None:
        return None
    return win.get_renderer().render_texture(node, Graphene.Rect().init(0, 0, w, h))


def _count_paints(win):
    painted = [0]
    win.get_frame_clock().connect("after-paint",
                                  lambda _clock: painted.__setitem__(0, painted[0] + 1))
    return painted


def _capture(win, painted, name, settle=SETTLE_MS, paints=FRAMES):
    """Wait for the window to draw the latest change, then return its picture."""
    yield settle
    deadline = time.monotonic() + TIMEOUT_S
    start = painted[0]
    while painted[0] < start + paints or (texture := _render(win)) is None:
        if time.monotonic() > deadline:
            raise TimeoutError(f"the window did not draw {name}")
        win.queue_draw()
        yield 100
    return texture


def _load(win):
    if not isinstance(win.backend, FakeBackend):
        raise RuntimeError("screenshots use the sample data only")
    yield from _wait_for(lambda: win.loaded or win.load_error, "items to load")
    if win.load_error:
        raise RuntimeError(f"load failed: {win.load_error!r}")
    if win.show_system:   # the saved setting may say otherwise; this window never saves it
        win.activate_action("win.show-system", None)


def _steps(win, folder):
    painted = _count_paints(win)

    def shot(name):
        texture = yield from _capture(win, painted, name)
        os.makedirs(folder, exist_ok=True)
        texture.save_to_png(os.path.join(folder, f"{name}.png"))
        print(f"screenshots: {name}.png")

    yield from _load(win)

    for name in ("apps", "extensions", "services", "scheduled"):
        win.view_stack.set_visible_child_name(name)
        yield from shot(name)

    win.view_stack.set_visible_child_name("services")
    yield SETTLE_MS
    dialog = win.show_details(win.items["service:nxserver.service"])
    yield from shot("details")
    dialog.force_close()

    win.view_stack.set_visible_child_name("apps")
    win.search_bar.set_search_mode(True)
    win.search_entry.set_text("sync")
    yield from shot("search")


def _demo_steps(win, path):
    """The README demo: one picture per moment, each shown for a set time."""
    from PIL import Image  # developer tool only, imported here so the app never needs it

    painted = _count_paints(win)
    frames = []   # (picture, milliseconds shown, fade in from the one before)

    def frame(name, ms, fade=True, settle=SETTLE_MS, paints=FRAMES):
        texture = yield from _capture(win, painted, name, settle, paints)
        picture = Image.open(io.BytesIO(texture.save_to_png_bytes().get_data())).convert("RGBA")
        flat = Image.new("RGB", picture.size, GIF_BACKGROUND)
        flat.paste(picture, mask=picture.getchannel("A"))
        frames.append((flat, ms, fade))
        print(f"screenshots: demo: {name}")

    yield from _load(win)
    apps, services = win.pages["apps"], win.pages["services"]
    win.view_stack.set_visible_child_name("apps")
    yield from frame("apps", 1800, fade=False)

    # An app turned off: its switch and the toast with Undo.
    dropbox = "app:com.dropbox.Client.desktop"
    win._on_row_toggle(apps.rows[dropbox], False)
    yield from _wait_for(lambda: dropbox not in win._pending, "Dropbox to turn off")
    assert not win.items[dropbox].enabled, "Dropbox still on"
    yield from frame("switch off and toast", 1800)
    win.last_toast.dismiss()

    # Search, typed a letter at a time, finds the app that is off but still starts.
    win.search_bar.set_search_mode(True)
    yield from frame("search open", 500)
    for text in ("a", "an", "any"):
        win.search_entry.set_text(text)
        yield from frame(f"search {text!r}", 2000 if text == "any" else 250, fade=False)
    tray, service = "app:anydesk_global_tray.desktop", "service:anydesk.service"
    assert "Still starts with AnyDesk (Services)" in apps.rows[tray].get_subtitle(), \
        apps.rows[tray].get_subtitle()

    dialog = win.show_details(win.items[tray])
    yield from frame("details", 2200)

    # Show goes to the service and flashes its row for two seconds, and Broadway draws
    # about once a second: capture it after one frame.
    dialog.show_buttons[0].emit("clicked")
    row = services.rows[service]
    yield from _wait_for(lambda: win.view_stack.get_visible_child_name() == "services"
                         and row.has_css_class("highlight"), "Show to go to the service")
    yield from frame("service shown", 2000, settle=100, paints=1)
    assert row.has_css_class("highlight"), "the highlight was gone before the picture"

    win.view_stack.set_visible_child_name("extensions")
    yield from frame("extensions", 1800)

    _save_gif(frames, path)


def _save_gif(frames, path):
    from PIL import Image

    pictures, durations = [], []
    for picture, ms, fade in frames:
        if fade and pictures:
            before = pictures[-1]
            for step in range(1, FADE_FRAMES + 1):
                pictures.append(Image.blend(before, picture, step / (FADE_FRAMES + 1)))
                durations.append(FADE_MS)
        pictures.append(picture)
        durations.append(ms)

    def save(images):
        # One palette for every frame, so unchanged parts stay the same and cost nothing.
        width, height = images[0].size
        keys = [p for p, _ms, _fade in frames]
        sheet = Image.new("RGB", (width, height * len(keys)))
        for i, key in enumerate(keys):
            sheet.paste(key.resize((width, height), Image.Resampling.LANCZOS), (0, height * i))
        palette = sheet.quantize(256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        out = [p.quantize(palette=palette, dither=Image.Dither.NONE) for p in images]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        out[0].save(path, save_all=True, append_images=out[1:], duration=durations, loop=0,
                    optimize=True)

    save(pictures)
    if os.path.getsize(path) > GIF_MAX_BYTES:
        width, height = pictures[0].size
        size = (GIF_SMALL_WIDTH, round(height * GIF_SMALL_WIDTH / width))
        save([p.resize(size, Image.Resampling.LANCZOS) for p in pictures])

    with Image.open(path) as gif:
        count, total, width = gif.n_frames, 0, gif.width
        for i in range(count):
            gif.seek(i)
            total += gif.info["duration"]
    print(f"screenshots: demo: {width} px wide, {count} frames, {total / 1000:.1f} s, "
          f"{os.path.getsize(path) / 1024:.0f} KB")
