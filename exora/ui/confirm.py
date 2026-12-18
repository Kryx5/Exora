# SPDX-License-Identifier: GPL-3.0-or-later
"""Confirmation dialogs for risky changes."""
from gi.repository import Adw

from ..core.model import Kind, Risk, StartupItem
from .rows import NEXT_TIME, on_demand_words


def _ask(parent, heading, body, confirm_label, on_answer):
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("confirm", confirm_label)
    dialog.set_response_appearance("confirm", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")
    dialog.connect("response", lambda _d, response: on_answer(response == "confirm"))
    dialog.present(parent)
    return dialog


def confirm_turn_off(parent, item: StartupItem, on_answer):
    if item.kind is Kind.SCHEDULED:
        body = (f"{item.risk_reason or ''}\n\nIt stops right away and won’t run again until you "
                "turn it back on. A run already in progress finishes.")
    elif item.applies_now:
        body = f"{item.risk_reason or ''}\n\nIt turns off right away."
    else:
        body = f"{item.risk_reason or ''}\n\nIt keeps running until the {NEXT_TIME[item.kind]}."
        if item.on_demand:
            body += f" After that it still starts {on_demand_words(item.on_demand)}."
    return _ask(parent, f"Turn off {item.name}?", body.strip(), "Turn off", on_answer)


def confirm_remove(parent, item: StartupItem, on_answer):
    body = "It will no longer start at login. The entry is moved to the Trash."
    if item.risk is Risk.CAUTION and not item.broken and item.risk_reason:
        body = f"{item.risk_reason}\n\n{body}"
    return _ask(parent, f"Remove {item.name}?", body, "Remove", on_answer)
