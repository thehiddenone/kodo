"""Which DwarfStar commits kodo builds: one pinned commit per DwarfStar branch a model needs.

DwarfStar has no releases, and not every model it runs is on one branch: Amazon
Ergo exists only on DwarfStar's ``ergo`` branch, which lacks months of ``main``
(doc/DS4_BACKEND.md D33). So kodo pins one commit per *branch* it needs
(:data:`DS4_BUILDS`): every model runs on :data:`DS4_MAIN_BUILD` unless its
:class:`~kodo.llms.ds4.Ds4ModelSpec` names another build. Each build lives in
its own ``~/.kodo/ds4/<commit[:12]>/`` directory, side by side, and installing
DwarfStar always installs every pinned build (D43).

The branch is a build's identity across pin moves: a ``main`` build of an
older commit is the ``main`` build, out of date, and an install replaces it.
Moving a pin is a code change that comes with the new tarball's SHA-256 and
size (GitHub's generated archives have been byte-stable since 2023; a mismatch
fails the install rather than building unverified source).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "DS4_BUILDS",
    "DS4_COMMIT",
    "DS4_ERGO_BUILD",
    "DS4_MAIN_BUILD",
    "DS4_TARBALL_SHA256",
    "DS4_TARBALL_SIZE",
    "Ds4Build",
]

_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Ds4Build:
    """One pinned DwarfStar commit, built from GitHub's source tarball.

    Attributes:
        branch: The DwarfStar branch the commit is on (``"main"``,
            ``"ergo"``): the build's identity across pin moves.
        commit: The full 40-hex commit.
        tarball_sha256: SHA-256 of GitHub's ``archive/<commit>.tar.gz``.
        tarball_size: Its size in bytes. GitHub streams archives without a
            Content-Length, so download progress is measured against this.

    Raises:
        ValueError: If the commit or checksum isn't full-length lower-case
            hex, or the size isn't positive.
    """

    branch: str
    commit: str
    tarball_sha256: str
    tarball_size: int

    def __post_init__(self) -> None:
        """Refuse a pin that isn't a full commit with a full checksum."""
        if not self.branch:
            raise ValueError("a DwarfStar build names its branch")
        if not _HEX40.fullmatch(self.commit):
            raise ValueError(f"{self.branch}: {self.commit!r} is not a full commit hash")
        if not _HEX64.fullmatch(self.tarball_sha256):
            raise ValueError(f"{self.branch}: {self.tarball_sha256!r} is not a SHA-256")
        if self.tarball_size <= 0:
            raise ValueError(f"{self.branch}: tarball size must be positive")

    @property
    def short_commit(self) -> str:
        """str: The commit's first 12 characters, also its directory under ``~/.kodo/ds4``."""
        return self.commit[:12]

    @property
    def label(self) -> str:
        """str: How messages name it, like the settings panel: ``DwarfStar-ergo c980180a044d``."""
        return f"DwarfStar-{self.branch} {self.short_commit}"


#: The DwarfStar build every model runs on unless its spec names another
#: (antirez/ds4 ``main``, 2026-12-19; two tarball downloads agreed).
DS4_MAIN_BUILD = Ds4Build(
    branch="main",
    commit="dd23541a2df726dae82fbba1cbb4fb233a6e5f02",
    tarball_sha256="b16525aa9f6f7385ead55d4bb43c46d236d46313727ed7b36dedd60f4d031889",
    tarball_size=16721471,
)

#: DwarfStar's ``ergo`` branch head (2026-12-02, "Read installed GGUF sizes
#: from filesystem metadata"), the only DwarfStar that loads Amazon Ergo; it
#: is 46 commits ahead of and 117 behind ``main``, so only the Ergo entry runs
#: on it. Three tarball downloads agreed (2026-12-20).
DS4_ERGO_BUILD = Ds4Build(
    branch="ergo",
    commit="c980180a044d720ca3188ed25d21c7306e40553d",
    tarball_sha256="fd56d16fd442f8d8f2f3d18c15cfba591d785240bd67ee5c86191043d9964b46",
    tarball_size=18710033,
)

#: Every build kodo pins, :data:`DS4_MAIN_BUILD` first. One per branch. A
#: directory under ``~/.kodo/ds4`` of any other commit is left over from an
#: older kodo and is deleted by the next build.
DS4_BUILDS: tuple[Ds4Build, ...] = (DS4_MAIN_BUILD, DS4_ERGO_BUILD)

#: The main build's commit, tarball SHA-256 and size, by their pre-D33 names
#: (the settings panel's ``pinned_commit`` is still the main build's).
DS4_COMMIT = DS4_MAIN_BUILD.commit
DS4_TARBALL_SHA256 = DS4_MAIN_BUILD.tarball_sha256
DS4_TARBALL_SIZE = DS4_MAIN_BUILD.tarball_size
