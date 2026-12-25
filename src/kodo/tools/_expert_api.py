"""What the engine hands to the security expert's tools for one review.

The two security-note tools belong to :mod:`kodo.tools`; the review they serve
and the texts a permission is quoted from belong to the engine. The engine
passes both over in the :class:`~kodo.tools.ToolContext` of the expert's run
(doc/COMMAND_SCREENING.md §6, §7).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from kodo.confine import is_under

__all__ = ["ReadPolicy", "SecurityReviewLike"]


@dataclass(frozen=True)
class ReadPolicy:
    """Limits on ``read_file`` for one run.

    Attributes:
        refused (tuple[str, ...]): Absolute, resolved paths that may not be
            read; a folder stands for everything in it.
        permitted (tuple[str, ...]): Exceptions inside *refused*.
        max_bytes (int): How much content one call returns.
        max_file_bytes (int): Larger files are not read at all, because the
            tool loads the whole file.
    """

    refused: tuple[str, ...] = ()
    permitted: tuple[str, ...] = ()
    max_bytes: int = 64 * 1024
    max_file_bytes: int = 10 * 1024 * 1024

    def refusal(self, path: Path) -> str:
        """Why *path* may not be read.

        Args:
            path (Path): The resolved path.

        Returns:
            str: One sentence, or ``""`` when it may be read.
        """
        target = str(path)
        if any(is_under(target, place) for place in self.permitted):
            return ""
        if any(is_under(target, place) for place in self.refused):
            return f"{path} is on the list of sensitive paths, which this agent never reads."
        return ""


class SecurityReviewLike(Protocol):
    """The review the security expert is working on, as its note tools see it."""

    @property
    def note_written(self) -> bool:
        """Whether the expert already wrote a note during this review."""
        ...

    def find_sentence(self, source: str, quote: str) -> tuple[str, str]:
        """Check that the user really wrote a permission.

        Args:
            source (str): ``"prompt"``, ``"kodo_md_global"`` or
                ``"kodo_md_project"``.
            quote (str): The sentence, or a part of it.

        Returns:
            tuple[str, str]: The whole sentence around the quote and ``""``,
            or ``""`` and what is wrong, in one sentence.
        """
        ...

    def note_created(self, name: str, text: str) -> None:
        """Remember the note, which is shown in the feed with the decision.

        Args:
            name (str): The name as stored.
            text (str): The text as given.
        """
        ...
