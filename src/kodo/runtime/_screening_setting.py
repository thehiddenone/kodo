"""The ``command_screening`` setting (doc/COMMAND_SCREENING.md §15, A14).

Read by the engine at each command, and by the server for the
``command_screening.get`` / ``command_screening.set`` messages.
"""

from __future__ import annotations

__all__ = [
    "COMMAND_SCREENING_KEY",
    "COMMAND_SCREENING_OFF",
    "COMMAND_SCREENING_ON",
    "command_screening_enabled",
]

#: The key in ``settings.json``.
COMMAND_SCREENING_KEY = "command_screening"
#: Commands Kōdo would ask about run in a sandbox first. The default.
COMMAND_SCREENING_ON = "on"
#: Smart asks the user, and Autonomous runs commands as Permissive does.
COMMAND_SCREENING_OFF = "off"


def command_screening_enabled(settings: dict[str, object]) -> bool:
    """Whether the user left command screening switched on.

    Args:
        settings (dict[str, object]): The settings, as ``settings.json`` holds
            them.

    Returns:
        bool: ``False`` only for ``"off"``. Anything missing or unknown counts
        as the default, ``"on"``.
    """
    return settings.get(COMMAND_SCREENING_KEY) != COMMAND_SCREENING_OFF
