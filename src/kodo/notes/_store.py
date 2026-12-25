"""Read and create the notes in one folder (doc/NOTES.md §4)."""

from __future__ import annotations

import itertools
import os
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from ._frontmatter import (
    HEADER_MAX_BYTES,
    body_after_frontmatter,
    is_valid_key,
    parse_frontmatter,
    render_frontmatter,
)
from ._note import (
    NOTE_CATEGORIES,
    NOTE_KEYWORD_MAX_CHARS,
    NOTE_KEYWORDS_MAX,
    NOTE_NAME_MAX_CHARS,
    NOTE_NAME_MAX_WORDS,
    NOTE_TEXT_MAX_CHARS,
    OTHER_CATEGORY,
    Note,
    NoteError,
    NoteMatch,
)
from ._search import newest_first, normalize_keywords, search_notes

__all__ = ["PROMPT_SCAN_LIMIT", "NoteScan", "NoteStore", "scan_notes"]

#: How many files Kōdo reads when it needs the notes at every prompt.
PROMPT_SCAN_LIMIT = 2_000

_SUFFIX = ".md"
_SLUG_MAX_CHARS = 60
_FALLBACK_SLUG = "note"
# A session name is not checked against a limit anywhere, so it is cut here to
# keep the frontmatter inside the part of the file that is read back.
_SESSION_NAME_MAX_CHARS = 200
_MAX_COLLISIONS = 1_000

# The control characters, and the two Unicode separators that some editors also
# show as a line break. Also half of a surrogate pair, which a JSON escape or an
# undecodable file name can bring in: a request with one cannot be sent.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")

_OWN_KEYS = ("created", "session_id", "session_name", "name", "category", "keywords")


class NoteStore:
    """The notes in one folder.

    The store keeps nothing between calls: every read looks at the disk again.
    Before each read and write it checks that no symlink leads from the folder
    to somewhere else, because a cloned repository can contain such a link.

    Args:
        root: The notes folder. It need not exist.
        within: The folder *root* has to lie in. Links on the way to *within*
            are allowed, links between *within* and *root* are not. For a
            project's notes this is the project folder, so that a linked
            ``.kodo`` is refused as well as a linked ``.kodo/notes``.
        scope: The scope to put on every note of this store.

    Raises:
        ValueError: *root* is not below *within*.
    """

    __root: Path
    __within: Path
    __relative: Path
    __scope: str

    def __init__(self, root: Path, *, within: Path, scope: str) -> None:
        self.__root = root
        self.__within = within
        self.__relative = root.relative_to(within)
        self.__scope = scope

    @property
    def root(self) -> Path:
        """The notes folder."""
        return self.__root

    @property
    def scope(self) -> str:
        """The scope of every note in this store."""
        return self.__scope

    @property
    def contained(self) -> bool:
        """Whether the folder really lies where the caller expects it.

        ``False`` when a symlink leads somewhere else. The store then reads
        nothing and refuses to create a note.
        """
        try:
            expected = self.__within.resolve() / self.__relative
            actual = self.__root.resolve()
        except (OSError, RuntimeError):
            return False
        return os.path.normcase(actual) == os.path.normcase(expected)

    def ensure_root(self) -> Path:
        """Create the notes folder if it is absent and return it.

        Returns:
            Path: The notes folder.

        Raises:
            NoteError: A symlink leads out of the expected folder, or the
                folder cannot be created.
        """
        self.__check_contained()
        try:
            self.__root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise NoteError(
                f"Kōdo could not create the notes folder {self.__root}: {exc.strerror or exc}."
            ) from exc
        # The check above ran before the folder existed.
        self.__check_contained()
        return self.__root

    def files(self) -> list[tuple[Path, float]]:
        """The files in the folder that can be notes, with when each was last changed.

        Returns:
            list[tuple[Path, float]]: Regular ``*.md`` files directly in the
            folder. Empty when the folder cannot be read or is a link that
            leads elsewhere.
        """
        if not self.contained:
            return []
        found: list[tuple[Path, float]] = []
        try:
            with os.scandir(self.__root) as entries:
                for entry in entries:
                    # A name with a line break could pass for several lines of
                    # the blocks that Kōdo puts into a prompt.
                    if not entry.name.endswith(_SUFFIX) or _has_control_chars(entry.name):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False):
                            changed = entry.stat(follow_symlinks=False).st_mtime
                            found.append((self.__root / entry.name, changed))
                    except OSError:
                        continue
        except OSError:
            return []
        return found

    def read(self, path: Path, changed: float) -> Note | None:
        """Read the header of one file listed by :meth:`files`.

        Args:
            path: The file.
            changed: When it was last changed; used when the file does not say
                when the note was created.

        Returns:
            Note | None: The note, or ``None`` when the file is not a note or
            cannot be read.
        """
        try:
            with path.open("rb") as file:
                data = file.read(HEADER_MAX_BYTES)
        except OSError:
            return None
        if b"\0" in data:  # no text file, or one in UTF-16
            return None
        fields = parse_frontmatter(data)
        if fields is None:
            return None
        texts = {key: _one_line(value) for key, value in fields.items() if isinstance(value, str)}
        name = texts.get("name", "")
        if not name:
            return None
        category = texts.get("category", "").lower()
        keywords = fields.get("keywords")
        return Note(
            name=name,
            category=category if category in NOTE_CATEGORIES else OTHER_CATEGORY,
            keywords=(
                normalize_keywords(_one_line(item) for item in keywords)[:NOTE_KEYWORDS_MAX]
                if isinstance(keywords, list)
                else ()
            ),
            created=_parse_created(texts.get("created", ""), changed),
            session_id=texts.get("session_id", ""),
            session_name=texts.get("session_name", ""),
            path=path,
            scope=self.__scope,
            extra={key: value for key, value in texts.items() if key not in _OWN_KEYS},
        )

    def read_text(self, note: Note) -> str:
        """The text of a note, without its frontmatter.

        Args:
            note: A note that this store read.

        Returns:
            str: The text, cut at :data:`~kodo.notes.NOTE_TEXT_MAX_CHARS`;
            empty when the file is gone, or is not a regular file of this
            folder.
        """
        path = note.path
        if not self.contained or path.parent != self.__root or path.is_symlink():
            return ""
        try:
            with path.open("rb") as file:
                data = file.read(HEADER_MAX_BYTES + 4 * NOTE_TEXT_MAX_CHARS)
        except OSError:
            return ""
        return body_after_frontmatter(data)[:NOTE_TEXT_MAX_CHARS]

    def entries(self) -> list[Note]:
        """Every note in the folder, newest first."""
        return scan_notes([self]).notes

    def search(self, keywords: Iterable[str]) -> list[NoteMatch]:
        """The notes that share at least one keyword with *keywords*.

        Args:
            keywords: What to look for. Case and surrounding spaces do not
                matter.

        Returns:
            list[NoteMatch]: Most matching keywords first, then newest first.
        """
        return search_notes(self.entries(), keywords)

    def create(
        self,
        *,
        name: str,
        category: str,
        keywords: Sequence[str],
        text: str,
        session_id: str,
        session_name: str,
        extra: Mapping[str, str] | None = None,
        created: datetime | None = None,
    ) -> Note:
        """Write a new note.

        Args:
            name: Short name, 1 to 10 words and at most 120 characters.
            category: One of :data:`~kodo.notes.NOTE_CATEGORIES`.
            keywords: 1 to 32 keywords of at most 40 characters each. They are
                stored in lower case and without duplicates.
            text: The body, at most 20,000 characters.
            session_id: Id of the main session that caused the note.
            session_name: Name of that session. A line break in it becomes a
                space.
            extra: Further one-line frontmatter values, read back in
                :attr:`Note.extra`.
            created: When the note was created. Defaults to now.

        Returns:
            Note: The note as stored.

        Raises:
            NoteError: A value is outside its limits, a symlink leads out of
                the expected folder, or the file cannot be written.
            ValueError: A key in *extra* cannot be a frontmatter key or is one
                that every note already has.
        """
        extra = dict(extra or {})
        for key in extra:
            if not is_valid_key(key) or key in _OWN_KEYS:
                raise ValueError(f"{key!r} cannot be used as an extra frontmatter key")
        name = _check_name(name)
        category = _check_category(category)
        stored_keywords = _check_keywords(keywords)
        _check_text(text)
        for key, value in extra.items():
            _refuse_control_chars(f"The value of `{key}`", value)

        moment = (created or datetime.now()).astimezone().replace(microsecond=0)
        note = Note(
            name=name,
            category=category,
            keywords=stored_keywords,
            created=moment,
            session_id=_one_line(session_id),
            session_name=_one_line(session_name)[:_SESSION_NAME_MAX_CHARS].rstrip(),
            path=self.__root,
            scope=self.__scope,
            extra={key: _one_line(value) for key, value in extra.items()},
        )
        return replace(note, path=self.__write(note, text))

    def __check_contained(self) -> None:
        if not self.contained:
            raise NoteError(
                f"The notes folder {self.__root} is, or lies in, a symbolic link that leads "
                f"somewhere else, so Kōdo does not use it."
            )

    def __write(self, note: Note, text: str) -> Path:
        """Write *note* under a file name that is still free and return the path."""
        header = render_frontmatter(
            {
                "created": note.created.isoformat(),
                "session_id": note.session_id,
                "session_name": note.session_name,
                "name": note.name,
                "category": note.category,
                "keywords": note.keywords,
                **note.extra,
            }
        )
        # Spaces at the start stay: they can belong to an indented code block.
        body = text.lstrip("\r\n").rstrip()
        try:
            data = f"{header}\n{body}\n".encode()
        except UnicodeEncodeError as exc:
            raise NoteError("The note contains characters that are not valid Unicode.") from exc
        # Every header Kōdo writes has to fit into what it reads back.
        if len(header.encode()) >= HEADER_MAX_BYTES:
            raise NoteError(
                f"The frontmatter of the note is larger than {HEADER_MAX_BYTES // 1024} KB. "
                f"Use fewer or shorter keywords."
            )

        self.ensure_root()
        stem = f"{note.created:%Y%m%d-%H%M%S}-{_slug(note.name)}"
        for number in itertools.count(1):
            path = self.__root / f"{stem}{'' if number == 1 else f'-{number}'}{_SUFFIX}"
            try:
                # Exclusive creation: two sessions can write in the same second.
                file = path.open("xb")
            except FileExistsError as exc:
                if number < _MAX_COLLISIONS:
                    continue
                raise NoteError(f"No free file name is left for {stem}{_SUFFIX}.") from exc
            except OSError as exc:
                raise _write_error(path, exc) from exc
            try:
                with file:
                    file.write(data)
            except OSError as exc:
                path.unlink(missing_ok=True)
                raise _write_error(path, exc) from exc
            break
        return path


@dataclass(frozen=True)
class NoteScan:
    """What :func:`scan_notes` read.

    Attributes:
        notes: The notes, newest first.
        not_scanned: How many files were left unread because of the limit.
    """

    notes: list[Note]
    not_scanned: int


def scan_notes(stores: Iterable[NoteStore], limit: int | None = None) -> NoteScan:
    """Read the notes of several stores.

    Args:
        stores: The stores to read.
        limit: The most files to read, counted over all stores. The files
            changed last are read first. ``None`` reads every file.

    Returns:
        NoteScan: The notes, and how many files were not looked at.
    """
    files = [(changed, path, store) for store in stores for path, changed in store.files()]
    total = len(files)
    if limit is not None and total > limit:
        files.sort(key=lambda entry: (entry[0], str(entry[1])), reverse=True)
        del files[limit:]
    read = (store.read(path, changed) for changed, path, store in files)
    return NoteScan(
        notes=newest_first(note for note in read if note is not None),
        not_scanned=total - len(files),
    )


def _write_error(path: Path, exc: OSError) -> NoteError:
    return NoteError(f"Kōdo could not write the note {path}: {exc.strerror or exc}.")


def _parse_created(text: str, changed: float) -> datetime:
    """The creation time in *text*, or the time of the last change if it is unusable."""
    try:
        created = datetime.fromisoformat(text)
        return created if created.tzinfo is not None else created.astimezone()
    except (ValueError, OverflowError, OSError):
        pass
    try:
        return datetime.fromtimestamp(changed, tz=UTC).astimezone().replace(microsecond=0)
    except (ValueError, OverflowError, OSError):
        return datetime.fromtimestamp(0, tz=UTC)


def _slug(name: str) -> str:
    """*name* as lower-case ASCII letters, digits and hyphens, for the file name."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")
    return slug[:_SLUG_MAX_CHARS].rstrip("-") or _FALLBACK_SLUG


def _check_name(name: str) -> str:
    _refuse_control_chars("`name`", name)
    words = name.split()
    if not 1 <= len(words) <= NOTE_NAME_MAX_WORDS:
        raise NoteError(
            f"`name` has {len(words)} words. A note's name has 1 to {NOTE_NAME_MAX_WORDS} words."
        )
    joined = " ".join(words)
    if len(joined) > NOTE_NAME_MAX_CHARS:
        raise NoteError(f"`name` has {len(joined)} characters. The limit is {NOTE_NAME_MAX_CHARS}.")
    return joined


def _check_category(category: str) -> str:
    normalized = category.strip().lower()
    if normalized not in NOTE_CATEGORIES:
        raise NoteError(
            f"{category!r} is not a note category. Use one of: {', '.join(NOTE_CATEGORIES)}."
        )
    return normalized


def _check_keywords(keywords: Sequence[str]) -> tuple[str, ...]:
    for keyword in keywords:
        _refuse_control_chars("A keyword", keyword)
    normalized = normalize_keywords(keywords)
    if not 1 <= len(normalized) <= NOTE_KEYWORDS_MAX:
        raise NoteError(
            f"`keywords` has {len(normalized)} different entries. "
            f"A note has 1 to {NOTE_KEYWORDS_MAX} keywords."
        )
    for keyword in normalized:
        if len(keyword) > NOTE_KEYWORD_MAX_CHARS:
            raise NoteError(
                f"The keyword {keyword!r} has {len(keyword)} characters. "
                f"The limit is {NOTE_KEYWORD_MAX_CHARS}."
            )
    return normalized


def _check_text(text: str) -> None:
    if not text.strip():
        raise NoteError("`text` is empty. A note needs a text.")
    if len(text) > NOTE_TEXT_MAX_CHARS:
        raise NoteError(f"`text` has {len(text)} characters. The limit is {NOTE_TEXT_MAX_CHARS}.")


def _refuse_control_chars(what: str, value: str) -> None:
    if _has_control_chars(value):
        raise NoteError(f"{what} contains a line break or another control character.")


def _has_control_chars(text: str) -> bool:
    return _CONTROL_RE.search(text) is not None


def _one_line(text: str) -> str:
    """*text* with every line break and control character turned into a space."""
    return " ".join(_CONTROL_RE.sub(" ", text).split())
