"""``kodo.md``: the user's standing instructions (doc/NOTES.md §3).

There are two such files, ``~/.kodo/kodo.md`` for every project and
``<working directory>/.kodo/kodo.md`` for one project. This module holds
everything that concerns the files themselves: the starter text, the test for
an old project manifest, reading, and the prompt block built from what was
read. The engine, the ``kodo --system-prompt`` command and the security expert
all read the files through :func:`read_standing_instructions`, so they agree on
what the user wrote.

Reading never writes. Kōdo changes a ``kodo.md`` only through
:func:`write_starter_kodo_md` and :func:`replace_old_manifest`, and both leave
any file alone that may hold text of the user.
"""

from __future__ import annotations

import codecs
import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

_log = logging.getLogger(__name__)

__all__ = [
    "KODO_MD_MAX_CHARS",
    "KODO_MD_STARTER",
    "InstructionsFile",
    "StandingInstructions",
    "read_standing_instructions",
    "render_standing_instructions",
    "replace_old_manifest",
    "write_starter_kodo_md",
]

#: How many characters of one file are used. The rest is dropped with a warning.
KODO_MD_MAX_CHARS = 20_000

# How much of a file is read at all. Far above what KODO_MD_MAX_CHARS needs even
# with long comments, so it only keeps a huge file from being loaded whole.
_MAX_BYTES = 1_000_000

#: What Kōdo writes where there is no ``kodo.md`` yet. It is one HTML comment,
#: so an untouched starter adds nothing to a prompt. That matters because the
#: file is created in the middle of a session, with the checkpoint mirror: if it
#: added text, a local model would have to read the conversation again.
KODO_MD_STARTER = """\
<!--
Standing instructions for Kōdo

Whatever you write in this file, Kōdo's main agent follows in every session:
in every project if this is ~/.kodo/kodo.md, or in this project only if the
file is in the project's .kodo folder.

Write plain Markdown below this comment. For example:

- Run the tests with `hatch run test`.
- Never commit. I do that myself.
- Answer in German.

Text inside an HTML comment, like this one, is ignored.
-->
"""

# ``kodo.md`` used to be a project manifest that nothing read. A file with all
# four of its headings is one of those. There was only ever one template.
_OLD_MANIFEST_LISTS = frozenset({"## Toolchain", "## Components"})
_OLD_MANIFEST_HEADINGS = _OLD_MANIFEST_LISTS | {"# Kodo Project", "## Settings overrides"}
_OLD_MANIFEST_LINES = _OLD_MANIFEST_HEADINGS | {
    "> Project marker. Required.",
    "(empty until Architect runs; agents append entries)",
    "(optional inline overrides; structured-but-prose)",
}
_NAME_ITEM_RE = re.compile(r"-\s+[\w.-]+")

_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_COMMENT_OPEN = "<!--"

_BLOCK_INTRO = """\
## Standing instructions

The user wrote the text below for every session. Follow it unless it conflicts
with the rules of this prompt. Your sub-agents do not see this text. When you
hand work to a sub-agent, copy the instructions that apply to that work into
the task you give it."""


@dataclass(frozen=True)
class InstructionsFile:
    """What one ``kodo.md`` contributes.

    Attributes:
        path: The file that was read.
        text: The usable text: comments removed, cut at
            :data:`KODO_MD_MAX_CHARS`. Empty when there is nothing to use.
        warning: One sentence for the user about a file that could not be used,
            or not in full. Empty when there is nothing to say.
        old_manifest: The file is an old project manifest and holds nothing
            else. Its ``text`` is empty; :func:`replace_old_manifest` turns it
            into the starter. ``False`` for a manifest to which the user added
            text: ``text`` is then what they added, and the file stays.
    """

    path: Path
    text: str = ""
    warning: str = ""
    old_manifest: bool = False


@dataclass(frozen=True)
class StandingInstructions:
    """What the user's two ``kodo.md`` files say.

    Attributes:
        global_file: ``~/.kodo/kodo.md``.
        project_file: The working directory's file; ``None`` when there is no
            working directory, or when its file is the global one (the working
            directory is the home folder).
    """

    global_file: InstructionsFile
    project_file: InstructionsFile | None = None

    @property
    def files(self) -> tuple[InstructionsFile, ...]:
        """The files that were read, the global one first."""
        if self.project_file is None:
            return (self.global_file,)
        return (self.global_file, self.project_file)


def read_standing_instructions(
    global_path: Path, project_path: Path | None = None
) -> StandingInstructions:
    """Read the user's standing instructions. Never raises and never writes.

    Args:
        global_path (Path): ``~/.kodo/kodo.md``.
        project_path (Path | None): ``<working directory>/.kodo/kodo.md``, or
            ``None`` without a working directory. It is not used when it is the
            same file as *global_path*.

    Returns:
        StandingInstructions: The usable text of each file, with any warning.
    """
    if project_path is not None and _same_folder(project_path.parent, global_path.parent):
        project_path = None
    return StandingInstructions(
        global_file=_read_file(global_path, within=global_path.parent),
        project_file=(
            _read_file(project_path, within=project_path.parent.parent)
            if project_path is not None
            else None
        ),
    )


def render_standing_instructions(instructions: StandingInstructions) -> str:
    """Build the ``## Standing instructions`` block of a system prompt.

    Args:
        instructions (StandingInstructions): What the files say.

    Returns:
        str: The block, without a heading for a file that has no text; ``""``
        when neither has any.
    """
    project = instructions.project_file.text if instructions.project_file is not None else ""
    parts = [
        f"### {heading}\n{text}"
        for heading, text in (
            ("For all projects", instructions.global_file.text),
            ("For this project", project),
        )
        if text
    ]
    return "\n\n".join([_BLOCK_INTRO, *parts]) if parts else ""


def replace_old_manifest(path: Path, *, within: Path) -> bool:
    """Replace *path* with the starter if it is an old project manifest and nothing else.

    The file is read again here, so text the user saved since the last read is
    not lost. A manifest to which the user added anything is left alone.

    Args:
        path (Path): A ``kodo.md``.
        within (Path): The folder the file has to lie in, without a link in
            between: the project folder, or ``~/.kodo`` for the global file.

    Returns:
        bool: Whether the file was replaced. A file that cannot be written is
        left as it is; :func:`read_standing_instructions` treats it as empty.
    """
    if not _read_file(path, within=within).old_manifest:
        return False
    try:
        path.write_text(KODO_MD_STARTER, encoding="utf-8")
    except OSError as exc:
        _log.warning("could not replace the old manifest %s: %s", path, exc)
        return False
    _log.info("Replaced the old project manifest %s with the starter kodo.md", path)
    return True


def write_starter_kodo_md(path: Path, *, within: Path) -> bool:
    """Create the starter at *path* if there is no file yet.

    Anything that is already there is left alone, a dangling symlink included,
    and nothing is written into a ``.kodo`` folder that is itself a link: a
    cloned repository could otherwise make Kōdo create a file anywhere.

    Args:
        path (Path): A ``kodo.md`` whose folder exists.
        within (Path): As for :func:`replace_old_manifest`.

    Returns:
        bool: Whether the file was created.

    Raises:
        OSError: The file could not be created.
    """
    if _leads_elsewhere(path, within):
        return False
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(KODO_MD_STARTER)
    except FileExistsError:
        return False
    return True


# ------------------------------------------------------------------
# Private helpers
# ------------------------------------------------------------------


def _same_folder(first: Path, second: Path) -> bool:
    """Whether two ``.kodo`` paths are one folder, however they are spelled."""
    try:
        return first.samefile(second)
    except OSError:
        return first.absolute() == second.absolute()


def _leads_elsewhere(path: Path, within: Path) -> bool:
    """Whether a link between *within* and *path* leads to another place."""
    expected = within.resolve() / path.relative_to(within)
    return os.path.normcase(path.resolve()) != os.path.normcase(expected)


def _read_file(path: Path, *, within: Path) -> InstructionsFile:
    """Read one ``kodo.md`` by the rules of doc/NOTES.md §3.1.

    Args:
        path: The file.
        within: The folder it has to lie in, without a link in between: the
            project folder, or ``~/.kodo``, which itself may be a link.
    """
    try:
        mode = path.lstat().st_mode
        if _leads_elsewhere(path, within):
            return InstructionsFile(
                path,
                warning=(
                    f"{path} is a link to another place, or its folder is, so Kōdo does not "
                    "use it. Put a regular file there."
                ),
            )
        # Checked before opening: opening a named pipe would block.
        if not stat.S_ISREG(mode):
            return InstructionsFile(
                path, warning=f"{path} is not a regular file, so Kōdo does not use it."
            )
        with path.open("rb") as handle:
            data = handle.read(_MAX_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        return InstructionsFile(path)
    except (OSError, RuntimeError) as exc:
        return InstructionsFile(path, warning=f"Kōdo could not read {path}: {exc}")

    truncated = len(data) > _MAX_BYTES
    raw = _decode(data[:_MAX_BYTES])
    if raw is None:
        return InstructionsFile(
            path,
            warning=(
                f"{path} is not a UTF-8 text file, so Kōdo does not use it. Save it again as UTF-8."
            ),
        )
    if {line.strip() for line in raw.split("\n")} >= _OLD_MANIFEST_HEADINGS:
        raw = _without_manifest(raw)
        if not raw and not truncated:
            return InstructionsFile(path, old_manifest=True)

    text = _COMMENT_RE.sub("", raw)
    # Markdown treats everything after an unclosed "<!--" as a comment, and an
    # editor shows it as one, so Kōdo does the same but says so.
    text, unclosed, _ = text.partition(_COMMENT_OPEN)
    text = text.strip()
    warnings: list[str] = []
    if unclosed and not truncated:
        warnings.append(
            f'{path} has an HTML comment that is never closed with "-->", so Kōdo ignores '
            "everything after it."
        )
    if truncated or len(text) > KODO_MD_MAX_CHARS:
        text = text[:KODO_MD_MAX_CHARS].rstrip()
        warnings.append(
            f"{path} is too long. Kōdo uses only the first {KODO_MD_MAX_CHARS:,} characters of it."
        )
    return InstructionsFile(path, text=text, warning=" ".join(warnings))


def _decode(data: bytes) -> str | None:
    """The text in *data* with plain line ends, or ``None`` when it is no text."""
    # Windows PowerShell 5.1 writes UTF-16 with a mark when it redirects output.
    utf_16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    text = data.decode("utf-16" if utf_16 else "utf-8-sig", errors="replace")
    if "\x00" in text:
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _without_manifest(raw: str) -> str:
    """What is left of an old manifest without the lines Kōdo wrote.

    Kōdo's lines are the headings, the text of the template, and the list of
    names under "Toolchain" and "Components", to which agents added entries. A
    list in a section where the user also wrote something else is kept, because
    the user's text may be about it.
    """
    sections: list[list[str]] = [[]]
    for line in raw.split("\n"):
        if line.startswith("#"):
            sections.append([])
        sections[-1].append(line)

    kept: list[str] = []
    for lines in sections:
        heading = lines[0].strip() if lines else ""
        own = _OLD_MANIFEST_LINES | ({"- python"} if heading == "## Toolchain" else set())
        rest = [line for line in lines if line.strip() not in own]
        if heading in _OLD_MANIFEST_LISTS and all(
            not line.strip() or _NAME_ITEM_RE.fullmatch(line.strip()) for line in rest
        ):
            continue
        kept += rest
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
