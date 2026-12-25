"""The ``notes.delivery`` setting: how notes reach an agent (doc/NOTES.md §6).

Read by the engine at each prompt, and by the server for the
``notes_settings.get`` / ``notes_settings.set`` messages.
"""

from __future__ import annotations

__all__ = [
    "NOTES_DELIVERY_LIST_ALL",
    "NOTES_DELIVERY_MATCH_PROMPT",
    "NOTES_DELIVERY_ON_DEMAND",
    "notes_delivery",
]

#: Nothing is added to any prompt; an agent looks notes up itself. The default.
NOTES_DELIVERY_ON_DEMAND = "on_demand"
#: Kōdo attaches the headers of notes that match the user's prompt to it.
NOTES_DELIVERY_MATCH_PROMPT = "match_prompt"
#: The list of all notes is part of the system prompt.
NOTES_DELIVERY_LIST_ALL = "list_all"

_VALUES = (NOTES_DELIVERY_ON_DEMAND, NOTES_DELIVERY_MATCH_PROMPT, NOTES_DELIVERY_LIST_ALL)


def notes_delivery(settings: dict[str, object]) -> str:
    """Return the ``notes.delivery`` value of *settings*.

    Args:
        settings (dict[str, object]): The settings, as ``settings.json`` holds
            them. The file is edited by hand too, so nothing about its shape is
            assumed.

    Returns:
        str: One of the three ``NOTES_DELIVERY_*`` values;
        :data:`NOTES_DELIVERY_ON_DEMAND` for anything missing or unknown.
    """
    block = settings.get("notes")
    value = block.get("delivery") if isinstance(block, dict) else None
    return value if isinstance(value, str) and value in _VALUES else NOTES_DELIVERY_ON_DEMAND
