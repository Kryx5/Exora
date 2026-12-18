# SPDX-License-Identifier: GPL-3.0-or-later
"""Run blocking backend calls off the UI thread and deliver results on it."""
import threading
import traceback

from gi.repository import GLib


def run_in_thread(func, *args, on_done, on_error):
    """Call func(*args) in a worker thread, then on_done(result) or on_error(exc) on the main loop."""
    def work():
        try:
            result = func(*args)
        except Exception as exc:  # delivered to the UI, which decides how to show it
            if not hasattr(exc, "user_message"):
                traceback.print_exc()
            GLib.idle_add(_once, on_error, exc)
        else:
            GLib.idle_add(_once, on_done, result)

    threading.Thread(target=work, daemon=True).start()


def _once(callback, value):
    callback(value)
    return GLib.SOURCE_REMOVE


def error_text(exc) -> str:
    return getattr(exc, "user_message", None) or f"Something went wrong: {exc}"
