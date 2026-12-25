"""The note record, its categories and its limits (doc/NOTES.md §4.1, §4.2)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

__all__ = [
    "NOTE_CATEGORIES",
    "NOTE_CATEGORY_MEANINGS",
    "NOTE_KEYWORDS_MAX",
    "NOTE_KEYWORD_MAX_CHARS",
    "NOTE_NAME_MAX_CHARS",
    "NOTE_NAME_MAX_WORDS",
    "NOTE_TEXT_MAX_CHARS",
    "OTHER_CATEGORY",
    "SCOPE_GLOBAL",
    "SCOPE_PROJECT",
    "Note",
    "NoteError",
    "NoteMatch",
]

NOTE_NAME_MAX_WORDS = 10
NOTE_NAME_MAX_CHARS = 120
NOTE_KEYWORDS_MAX = 32
NOTE_KEYWORD_MAX_CHARS = 40
NOTE_TEXT_MAX_CHARS = 20_000

#: The scope of a note in ``~/.kodo/notes``.
SCOPE_GLOBAL = "global"
#: The scope of a note in ``{working directory}/.kodo/notes``.
SCOPE_PROJECT = "project"

#: The category a note gets when its file names none, or one Kōdo does not know.
OTHER_CATEGORY = "other"

#: Every category a note can have, with what belongs in it.
NOTE_CATEGORY_MEANINGS: dict[str, str] = {
    "coding": "How code is written here: idioms, patterns, naming, code style.",
    "architecture": "How the system is structured, and why.",
    "testing": "How tests are written, run and kept reliable.",
    "debugging": "A failure seen before, its cause, and how it was found.",
    "build": "Building, dependencies, toolchains, packaging.",
    "tooling": "Command-line tools, scripts, editors, the local environment.",
    "version-control": "Branching, commits, reviews, what may be pushed.",
    "deployment": "Releases, CI, infrastructure.",
    "data": "Data sets, schemas, migrations, where data comes from.",
    "performance": "Speed, memory, limits that were measured.",
    "security": "Secrets, access, things that must never be done.",
    "project": "Facts about this project: goals, layout, history, decisions.",
    "domain": "The subject matter the software deals with.",
    "requirements": "What the user or the product needs, and constraints on it.",
    "documentation": "How documents are structured and kept up to date.",
    "writing-style": "How prose is written: tone, wording, format.",
    "communication": ("How to talk to the user: language, level of detail, when to report."),
    "behavior": ("How the agent should work: when to ask, what to avoid, how careful to be."),
    "workflow": "The process the user follows, step by step.",
    "user": "Who the user is: role, experience, tools they know.",
    OTHER_CATEGORY: "Anything else.",
}

#: The category names alone, in the order they are documented.
NOTE_CATEGORIES: tuple[str, ...] = tuple(NOTE_CATEGORY_MEANINGS)


class NoteError(Exception):
    """A note could not be created. The message is written for the agent that asked."""


@dataclass(frozen=True)
class Note:
    """The header of one note: its frontmatter and where the file is, without the text.

    Attributes:
        name: Short name of the note.
        category: One of :data:`NOTE_CATEGORIES`.
        keywords: Lower-case words and phrases that find the note.
        created: When the note was created. Always carries a UTC offset.
        session_id: Id of the main session that caused the note; empty when the
            file does not say.
        session_name: Name of that session at the time; empty when the file
            does not say.
        path: Absolute path of the file.
        scope: The scope of the store that read or wrote the note.
        extra: Every other one-line frontmatter value, by key.
    """

    name: str
    category: str
    keywords: tuple[str, ...]
    created: datetime
    session_id: str
    session_name: str
    path: Path
    scope: str
    extra: dict[str, str] = field(default_factory=dict)

    def header(self) -> dict[str, object]:
        """The header as plain JSON values, in the shape the note tools return."""
        return {
            "path": str(self.path),
            "scope": self.scope,
            "name": self.name,
            "category": self.category,
            "keywords": list(self.keywords),
            "created": self.created.isoformat(),
            "session_id": self.session_id,
            "session_name": self.session_name,
        }


@dataclass(frozen=True)
class NoteMatch:
    """One note that a search found.

    Attributes:
        note: The note.
        matched: Which of the note's keywords matched, in the note's own order.
    """

    note: Note
    matched: tuple[str, ...]
