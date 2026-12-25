"""Agent notes: short Markdown files in which agents store what they learned (doc/NOTES.md).

A note is one ``*.md`` file directly in a notes folder: frontmatter that says
what the note is about and which session wrote it, then the text. Kōdo creates
notes through :class:`NoteStore` and reads only their frontmatter. An agent
reads the text itself with ``read_file``. There is no index and no cache, so a
note that somebody edited, renamed or deleted by hand is seen correctly the
next time the folder is read.

This is a leaf package: it imports nothing from ``kodo``. The caller passes the
folder, and the folder it has to lie in, to :class:`NoteStore`. The same class
serves the global notes, the notes of one project, and any other folder of
notes in the same file format.
"""

from ._note import (
    NOTE_CATEGORIES,
    NOTE_CATEGORY_MEANINGS,
    NOTE_KEYWORD_MAX_CHARS,
    NOTE_KEYWORDS_MAX,
    NOTE_NAME_MAX_CHARS,
    NOTE_NAME_MAX_WORDS,
    NOTE_TEXT_MAX_CHARS,
    SCOPE_GLOBAL,
    SCOPE_PROJECT,
    Note,
    NoteError,
    NoteMatch,
)
from ._render import render_attached_notes, render_note_list
from ._search import ATTACHED_NOTES_MAX, match_prompt, normalize_keywords, search_notes
from ._store import PROMPT_SCAN_LIMIT, NoteScan, NoteStore, scan_notes

__all__ = [
    "ATTACHED_NOTES_MAX",
    "NOTE_CATEGORIES",
    "NOTE_CATEGORY_MEANINGS",
    "NOTE_KEYWORDS_MAX",
    "NOTE_KEYWORD_MAX_CHARS",
    "NOTE_NAME_MAX_CHARS",
    "NOTE_NAME_MAX_WORDS",
    "NOTE_TEXT_MAX_CHARS",
    "PROMPT_SCAN_LIMIT",
    "SCOPE_GLOBAL",
    "SCOPE_PROJECT",
    "Note",
    "NoteError",
    "NoteMatch",
    "NoteScan",
    "NoteStore",
    "match_prompt",
    "normalize_keywords",
    "render_attached_notes",
    "render_note_list",
    "scan_notes",
    "search_notes",
]
