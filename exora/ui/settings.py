# SPDX-License-Identifier: GPL-3.0-or-later
"""Tiny JSON settings file (there is no compiled GSettings schema for this app)."""
import json
import os

from gi.repository import GLib


def _path():
    return os.path.join(GLib.get_user_config_dir(), "exora", "settings.json")


def load() -> dict:
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(data: dict):
    path = _path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except OSError as err:
        print(f"exora: could not save settings: {err}")
