"""Find notes by keyword: for ``check_notes``, and against a user's prompt."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable

from ._note import Note, NoteMatch

__all__ = [
    "ATTACHED_NOTES_MAX",
    "match_prompt",
    "newest_first",
    "normalize_keywords",
    "search_notes",
]

#: How many notes are attached to one user prompt (doc/NOTES.md §6.2).
ATTACHED_NOTES_MAX = 10

_WORD_RE = re.compile(r"\w+")


def normalize_keywords(keywords: Iterable[str]) -> tuple[str, ...]:
    """Trim *keywords* and put them in lower case, without blanks or duplicates.

    Args:
        keywords: Keywords in any spelling.

    Returns:
        tuple[str, ...]: The keywords as they are stored and compared.
    """
    return tuple(dict.fromkeys(kw for raw in keywords if (kw := _normalize(raw))))


def search_notes(notes: Iterable[Note], keywords: Iterable[str]) -> list[NoteMatch]:
    """The notes that share at least one keyword with *keywords*.

    Args:
        notes: The notes to search, from any number of stores.
        keywords: What to look for. Case and surrounding spaces do not matter.

    Returns:
        list[NoteMatch]: Most matching keywords first, then newest first.
    """
    wanted = set(normalize_keywords(keywords))
    return _ranked((note, tuple(kw for kw in note.keywords if kw in wanted)) for note in notes)


def match_prompt(
    notes: Iterable[Note],
    text: str,
    exclude_paths: Collection[str] = (),
    limit: int = ATTACHED_NOTES_MAX,
) -> list[NoteMatch]:
    """The notes of which a keyword occurs in *text* as a whole word or phrase.

    Args:
        notes: The notes to match.
        text: The user's prompt.
        exclude_paths: Paths of notes to leave out, as ``str(note.path)``: the
            ones already attached earlier in the session.
        limit: The most notes to return.

    Returns:
        list[NoteMatch]: Most keywords found first, then newest first.
    """
    haystack = _normalize(text)
    words = set(_WORD_RE.findall(haystack))
    excluded = set(exclude_paths)
    found = _ranked(
        (note, tuple(kw for kw in note.keywords if _occurs(kw, haystack, words)))
        for note in notes
        if str(note.path) not in excluded
    )
    return found[: max(limit, 0)]


def newest_first(notes: Iterable[Note]) -> list[Note]:
    """*notes* ordered by creation time, newest first."""
    # Two passes: notes created at the same moment keep a fixed order.
    by_path = sorted(notes, key=lambda note: str(note.path))
    return sorted(by_path, key=lambda note: note.created, reverse=True)


def _ranked(candidates: Iterable[tuple[Note, tuple[str, ...]]]) -> list[NoteMatch]:
    """The candidates that matched anything, in the order both searches use."""
    matched = {note.path: (note, words) for note, words in candidates if words}
    ordered = newest_first(note for note, _ in matched.values())
    matches = [NoteMatch(note=note, matched=matched[note.path][1]) for note in ordered]
    return sorted(matches, key=lambda match: len(match.matched), reverse=True)


def _normalize(text: str) -> str:
    """Lower case, one space between words, and one spelling per accented letter."""
    return " ".join(unicodedata.normalize("NFC", text).lower().split())


def _occurs(keyword: str, text: str, words: set[str]) -> bool:
    """Whether *keyword* is in *text* with no letter, digit or ``_`` touching it.

    A prompt is compared with up to 64,000 keywords, so the keyword's own words
    are looked up in *words*, those of the text, before the text is searched.
    """
    if not words.issuperset(_WORD_RE.findall(keyword)):
        return False
    start = text.find(keyword)
    while start != -1:
        end = start + len(keyword)
        around = text[max(start - 1, 0) : start] + text[end : end + 1]
        if not _WORD_RE.search(around):
            return True
        start = text.find(keyword, start + 1)
    return False
