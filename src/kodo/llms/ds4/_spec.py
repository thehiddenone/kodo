"""What a ready-to-run DwarfStar model is: one GGUF on Hugging Face, maybe split into shards."""

from __future__ import annotations

from dataclasses import dataclass

from ._build import DS4_MAIN_BUILD, Ds4Build

__all__ = [
    "Ds4ModelSpec",
]


@dataclass(frozen=True)
class Ds4ModelSpec:
    """A DwarfStar GGUF published on Hugging Face, pinned to one commit.

    A single-file model is downloaded as is. A split one (Hugging Face caps a
    file at 50 GB, so big models ship as ``-0000N-of-0000M`` shards) is merged
    back into the one file DwarfStar loads while it downloads (:mod:`._merge`).

    Attributes:
        repo_id: The Hugging Face repo.
        revision: The repo commit the files are read at.
        files: The file, or every shard, first shard first. The catalog
            entry's ``filename`` is ``files[0]``.
        output_filename: The runnable file's name in the model directory.
        size: The runnable file's size in bytes.
        sha256: The runnable file's SHA-256, as its publisher lists it. A
            merged file is checked against it before it is used.
        build: The DwarfStar build that loads it (doc/DS4_BACKEND.md D33):
            the main build unless only another DwarfStar branch supports
            the model.
    """

    repo_id: str
    revision: str
    files: tuple[str, ...]
    output_filename: str
    size: int
    sha256: str
    build: Ds4Build = DS4_MAIN_BUILD

    @property
    def is_split(self) -> bool:
        """bool: Whether the model ships as shards that must be merged."""
        return len(self.files) > 1
