"""The security notes of one project (doc/COMMAND_SCREENING.md §7).

Two kinds of note record what the user permits, and Kōdo writes the mark of
both itself: ``permission: verified`` on a note whose quote it found in the
user's own words, and ``origin: user_decision`` on a note about the user's
answer at a prompt. Every other note is an observation, and nothing in it can
be cited as a permission.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from pathlib import Path

from kodo.notes import SCOPE_PROJECT, Note, NoteStore
from kodo.project import kodo_security_notes_dir, kodo_user_dir

from ._context import SessionInfo

__all__ = [
    "is_user_decision",
    "note_permits",
    "security_note_store",
    "user_decision_marks",
    "verified_permission_marks",
    "verified_quote",
    "write_security_note",
]

_CATEGORY = "security"
_PROJECT_FILE = "project.txt"

_PERMISSION = "permission"
_VERIFIED = "verified"
_PERMISSION_SOURCE = "permission_source"
_PERMISSION_QUOTE = "permission_quote"

_ORIGIN = "origin"
_USER_DECISION = "user_decision"
_DECISION = "decision"
_ALLOWED = "allowed"
_DECLINED = "declined"


def security_note_store(working_dir: str) -> NoteStore | None:
    """The store of one project's security notes.

    Args:
        working_dir (str): The session's working directory.

    Returns:
        NoteStore | None: The store, or ``None`` when the session has no
        working directory or the directory no longer exists.
    """
    if not working_dir or not Path(working_dir).is_dir():
        return None
    folder = kodo_security_notes_dir(Path(working_dir))
    return NoteStore(folder, within=kodo_user_dir(), scope=SCOPE_PROJECT)


def write_security_note(
    store: NoteStore,
    info: SessionInfo,
    *,
    name: str,
    keywords: Sequence[str],
    text: str,
    marks: Mapping[str, str] | None = None,
) -> Note:
    """Write a note, and beside it which project the folder belongs to.

    Args:
        store (NoteStore): The result of :func:`security_note_store`.
        info (SessionInfo): The session the note comes from.
        name (str): Short name of the note.
        keywords (Sequence[str]): What a later search finds it by.
        text (str): The note.
        marks (Mapping[str, str] | None): The result of
            :func:`verified_permission_marks` or :func:`user_decision_marks`,
            for a note that records a permission.

    Returns:
        Note: The note as stored.

    Raises:
        NoteError: A value is outside its limits, or the file cannot be
            written.
    """
    note = store.create(
        name=name,
        category=_CATEGORY,
        keywords=keywords,
        text=text,
        session_id=info.session_id,
        session_name=info.session_name,
        extra=marks,
    )
    # For a person who is browsing the folder; Kōdo never reads it.
    project_file = store.root / _PROJECT_FILE
    if not project_file.exists():
        with contextlib.suppress(OSError):
            project_file.write_text(f"{Path(info.working_dir).resolve()}\n", encoding="utf-8")
    return note


def verified_permission_marks(source: str, quote: str) -> dict[str, str]:
    """The frontmatter of a note whose quote Kōdo found in its source.

    Args:
        source (str): Where the user wrote it.
        quote (str): The whole sentence.

    Returns:
        dict[str, str]: Further frontmatter values.
    """
    return {
        _PERMISSION: _VERIFIED,
        _PERMISSION_SOURCE: source,
        _PERMISSION_QUOTE: " ".join(quote.split()),
    }


def user_decision_marks(allowed: bool) -> dict[str, str]:
    """The frontmatter of a note about the user's answer at a prompt.

    Args:
        allowed (bool): Whether the user allowed what the prompt asked for.

    Returns:
        dict[str, str]: Further frontmatter values.
    """
    return {_ORIGIN: _USER_DECISION, _DECISION: _ALLOWED if allowed else _DECLINED}


def verified_quote(note: Note) -> str:
    """The user's sentence that Kōdo found when the note was written.

    Args:
        note (Note): A note of the store.

    Returns:
        str: The sentence, or ``""`` when the note has none.
    """
    return note.extra.get(_PERMISSION_QUOTE, "") if _is_verified(note) else ""


def is_user_decision(note: Note) -> bool:
    """Whether Kōdo wrote the note about an answer of the user.

    Args:
        note (Note): A note of the store.

    Returns:
        bool: ``True`` for an answer of either kind.
    """
    return note.extra.get(_ORIGIN) == _USER_DECISION


def note_permits(note: Note) -> bool:
    """Whether the note records something the user permitted.

    Args:
        note (Note): A note of the store.

    Returns:
        bool: ``True`` for a verified permission and for an answer that
        allowed something; ``False`` for an answer that declined, and for an
        observation.
    """
    if is_user_decision(note):
        return note.extra.get(_DECISION) == _ALLOWED
    return _is_verified(note)


def _is_verified(note: Note) -> bool:
    return note.extra.get(_PERMISSION) == _VERIFIED
