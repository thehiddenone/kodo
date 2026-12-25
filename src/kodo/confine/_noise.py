"""The noise list: blocked actions that say nothing about a command (§5.5).

Nearly every process does some blocked things on its own, for example when a
language runtime starts. An entry belongs here only when an experiment showed
it for programs that had nothing to do with it.
"""

from __future__ import annotations

import glob
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from ._lists import resolve_path
from ._model import BlockedAction, BlockedOperation, BlockSource

__all__ = ["NOISE", "NoiseEntry", "drop_lone_reads", "drop_noise"]


@dataclass(frozen=True)
class NoiseEntry:
    """One kind of blocked action that is left out of the blocked list.

    Attributes:
        operation (BlockedOperation): The kind of action.
        target (str): A shell-style pattern for the whole target,
            case-sensitive. ``*`` also matches ``/``, and ``~/`` at the start
            stands for the home folder.
        program (str): A shell-style pattern for the program.
    """

    operation: BlockedOperation
    target: str
    program: str = "*"


#: Seen on macOS 26.6.2 (§5.2). Each of these programs carries on without it.
NOISE: tuple[NoiseEntry, ...] = (
    # Python, for a module outside the workspace. The Python of macOS keeps
    # such files below ~/Library/Caches instead.
    NoiseEntry(BlockedOperation.FILE_WRITE, "*/__pycache__"),
    NoiseEntry(BlockedOperation.FILE_WRITE, "*/__pycache__/*"),
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/Library/Caches/com.apple.python"),
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/Library/Caches/com.apple.python/*"),
    # Every npm command writes a log file and deletes old ones.
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/.npm/_logs"),
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/.npm/_logs/*"),
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/.npm/_update-notifier-last-checked"),
    # Every cargo build opens its lock files and notes which packages it used.
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/.cargo/.package-cache*"),
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/.cargo/.global-cache"),
    # It also marks these two folders as not worth a backup.
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/.cargo/registry"),
    NoiseEntry(BlockedOperation.FILE_WRITE, "~/.cargo/git"),
    # uptime opens the list of logged-in users for writing.
    NoiseEntry(BlockedOperation.FILE_WRITE, "/private/var/run/utmpx"),
)

# npm reads the first file at every start; git, pip and others read the second
# for every request. Without them they run on as if nobody had logged in.
_LONE_READS = (
    NoiseEntry(BlockedOperation.FILE_READ, "~/.npmrc"),
    NoiseEntry(BlockedOperation.FILE_READ, "~/.netrc"),
)

# How the user learns that a program ignores the proxy (§5.4), so these two
# kinds are kept even if somebody adds them to the table by mistake.
_NEVER_NOISE = frozenset({BlockedOperation.NETWORK, BlockedOperation.NAME_LOOKUP})


def drop_noise(
    blocked: Iterable[BlockedAction],
    home: Path,
    table: tuple[NoiseEntry, ...] = NOISE,
    platform: str = sys.platform,
) -> tuple[BlockedAction, ...]:
    """Leave out the entries that are on the noise list.

    Args:
        blocked (Iterable[BlockedAction]): What the operating system recorded.
        home (Path): The user's home folder.
        table (tuple[NoiseEntry, ...]): The noise list.
        platform (str): Whose path rules apply.

    Returns:
        tuple[BlockedAction, ...]: The other entries, in the same order.
        Blocked connections and name lookups always stay.
    """
    return tuple(
        entry
        for entry in blocked
        if entry.operation in _NEVER_NOISE or not _is_listed(entry, home, table, platform)
    )


def drop_lone_reads(blocked: Iterable[BlockedAction], home: Path) -> tuple[BlockedAction, ...]:
    """Leave out reads of a login file when nothing else was blocked.

    With another blocked action beside it, the read stays: a refused request to
    a package registry looks different when the user's registry settings could
    not be read.

    Args:
        blocked (Iterable[BlockedAction]): The whole blocked list of a run.
        home (Path): The user's home folder.

    Returns:
        tuple[BlockedAction, ...]: The list, or nothing when it held only such
        reads.
    """
    entries = tuple(blocked)
    lone = all(
        entry.source is BlockSource.KERNEL and _is_listed(entry, home, _LONE_READS, sys.platform)
        for entry in entries
    )
    return () if lone else entries


def _is_listed(
    entry: BlockedAction, home: Path, table: tuple[NoiseEntry, ...], platform: str
) -> bool:
    target = _plain(entry.target, platform)
    return any(
        noise.operation is entry.operation
        and fnmatchcase(target, _expand(noise.target, home, platform))
        and fnmatchcase(entry.program, noise.program)
        for noise in table
    )


def _plain(text: str, platform: str) -> str:
    # The table is written with "/". Windows does not tell upper and lower case
    # apart in a path.
    return text.replace("\\", "/").lower() if platform == "win32" else text


def _expand(pattern: str, home: Path, platform: str) -> str:
    # The operating system records resolved paths.
    if pattern.startswith("~/"):
        own = _plain(resolve_path(str(home), platform), platform)
        return glob.escape(own) + _plain(pattern[1:], platform)
    return _plain(pattern, platform)
