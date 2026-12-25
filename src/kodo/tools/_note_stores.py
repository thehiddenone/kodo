"""Which notes folders a session uses (doc/NOTES.md §3.1, §4.1)."""

from __future__ import annotations

import os
from pathlib import Path

from kodo.notes import SCOPE_GLOBAL, SCOPE_PROJECT, NoteStore
from kodo.project import ProjectLayout, kodo_notes_dir, kodo_user_dir

__all__ = ["global_note_store", "project_note_store"]


def global_note_store() -> NoteStore:
    """The store of the notes for every project, ``~/.kodo/notes``."""
    return NoteStore(kodo_notes_dir(), within=kodo_user_dir(), scope=SCOPE_GLOBAL)


def project_note_store(working_dir: str) -> NoteStore | None:
    """The store of one project's notes, ``{working directory}/.kodo/notes``.

    Args:
        working_dir: The session's working directory, as
            :attr:`~kodo.tools.SessionInfo.working_dir` gives it.

    Returns:
        NoteStore | None: The store, or ``None`` when the session has no
        working directory, the directory no longer exists, or it is the home
        folder, whose ``.kodo/notes`` already is the global folder.
    """
    if not working_dir:
        return None
    root = Path(working_dir)
    if not root.is_dir() or _same_folder(root, kodo_user_dir().parent):
        return None
    return NoteStore(ProjectLayout(root=root).notes_dir, within=root, scope=SCOPE_PROJECT)


def _same_folder(first: Path, second: Path) -> bool:
    try:
        # Not a comparison of the paths: macOS and Windows ignore case.
        return os.path.samefile(first, second)
    except OSError:
        return False
