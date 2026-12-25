"""How a session's agents get to their notes: the two settings that read them.

Under ``on_demand`` an agent looks for notes itself, with ``check_notes``, and
nothing here reads anything. Under ``match_prompt`` the headers of the notes
that fit a user prompt are attached to it, and under ``list_all`` a list of all
notes goes into system prompts (doc/NOTES.md §6).

The prompt matters more than the notes: when reading them fails, the prompt
runs without them and the reason is logged.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass

from kodo.notes import (
    PROMPT_SCAN_LIMIT,
    Note,
    NoteScan,
    match_prompt,
    render_attached_notes,
    render_note_list,
    scan_notes,
)
from kodo.state import TransientStore
from kodo.tools import SessionInfo, global_note_store, project_note_store

from .._notes_delivery import (
    NOTES_DELIVERY_LIST_ALL,
    NOTES_DELIVERY_MATCH_PROMPT,
    notes_delivery,
)

__all__ = ["AttachedNotes", "SessionNotes", "note_refs"]

_log = logging.getLogger(__name__)

_REF_KEYS = ("name", "category", "scope", "path")


@dataclass(frozen=True)
class AttachedNotes:
    """The notes attached to one user prompt.

    Attributes:
        block: The text the model gets after the prompt.
        refs: What the client shows for each note:
            ``{"name", "category", "scope", "path"}``.
    """

    block: str
    refs: list[dict[str, str]]

    def to_record(self) -> dict[str, object]:
        """The ``notes`` field of the prompt's line in ``session.jsonl``."""
        return {"block": self.block, "refs": self.refs}


class SessionNotes:
    """Reads the notes one session's prompts need. One per engine."""

    __session_info: Callable[[], SessionInfo]
    __get_settings: Callable[[], dict[str, object]]
    __transient: TransientStore

    def __init__(
        self,
        *,
        session_info: Callable[[], SessionInfo],
        get_settings: Callable[[], dict[str, object]],
        transient: TransientStore,
    ) -> None:
        """Bind the reader to the session. Reads nothing yet.

        Args:
            session_info (Callable[[], SessionInfo]): The working directory
                right now, and whether this run uses notes at all.
            get_settings (Callable[[], dict[str, object]]): The settings, read
                again for every prompt.
            transient (TransientStore): The session log, which says which notes
                were attached before.
        """
        self.__session_info = session_info
        self.__get_settings = get_settings
        self.__transient = transient

    async def list_block(self) -> str:
        """Return the list of all notes for a system prompt.

        Returns:
            str: The ``## Notes`` section; ``""`` unless ``notes.delivery`` is
            ``list_all`` and there are notes.
        """
        try:
            if not self.__delivers(NOTES_DELIVERY_LIST_ALL):
                return ""
            return await asyncio.to_thread(_list_block, self.__session_info().working_dir)
        except Exception:
            _log.exception("Could not list the notes; the prompt runs without the list")
            return ""

    async def attach(self, text: str) -> AttachedNotes | None:
        """Find the notes whose keywords occur in a user prompt.

        A note is attached at most once per session, also across restarts: the
        compactor copies a user message word for word, so an attached header
        stays in the context. A note that this session created is not attached.

        Args:
            text (str): The prompt as the user typed it.

        Returns:
            AttachedNotes | None: The matches; ``None`` unless
            ``notes.delivery`` is ``match_prompt`` and a new note matches.
        """
        try:
            if not text or not self.__delivers(NOTES_DELIVERY_MATCH_PROMPT):
                return None
            return await asyncio.to_thread(self.__match, text, self.__session_info())
        except Exception:
            _log.exception("Could not match the notes; the prompt runs without them")
            return None

    def __delivers(self, delivery: str) -> bool:
        return (
            self.__session_info().notes_enabled
            and notes_delivery(self.__get_settings()) == delivery
        )

    def __match(self, text: str, info: SessionInfo) -> AttachedNotes | None:
        scan = _scan(info.working_dir)
        # A note this session wrote is no news to it, and the block says that
        # its notes are from earlier sessions.
        earlier = [note for note in scan.notes if note.session_id != info.session_id]
        if not earlier:
            return None
        attached_before = {
            ref["path"]
            for line in self.__transient.read_session_lines()
            for ref in note_refs(line.get("notes"))
        }
        notes = [match.note for match in match_prompt(earlier, text, attached_before)]
        if not notes:
            return None
        return AttachedNotes(
            block=render_attached_notes(notes, scan.not_scanned),
            refs=[_ref(note) for note in notes],
        )


def note_refs(record: object) -> list[dict[str, str]]:
    """Return the notes that a ``session.jsonl`` line says were attached to it.

    Args:
        record (object): The line's ``notes`` field, or ``None``.

    Returns:
        list[dict[str, str]]: As :attr:`AttachedNotes.refs`; empty when the
        line has none.
    """
    refs = record.get("refs") if isinstance(record, dict) else None
    if not isinstance(refs, list):
        return []
    return [
        {key: str(ref.get(key, "")) for key in _REF_KEYS}
        for ref in refs
        if isinstance(ref, dict) and ref.get("path")
    ]


def _ref(note: Note) -> dict[str, str]:
    return {
        "name": note.name,
        "category": note.category,
        "scope": note.scope,
        "path": str(note.path),
    }


def _scan(working_dir: str) -> NoteScan:
    """Read the global notes and those of the working directory (blocking)."""
    project = project_note_store(working_dir)
    stores = [global_note_store(), *([project] if project is not None else [])]
    return scan_notes(stores, PROMPT_SCAN_LIMIT)


def _list_block(working_dir: str) -> str:
    scan = _scan(working_dir)
    return render_note_list(scan.notes, scan.not_scanned)
