"""Kōdo's own control files, which no file tool changes without asking.

The stored "always allow" rules, the settings, the sessions and the security
notes decide what Kōdo permits, and the two ``kodo.md`` files hold the user's
standing instructions. An agent that could edit them unseen could allow its own
commands, so :class:`~kodo.tools.ToolDispatcher` checks every file tool that
writes against this list, in every Command Control posture
(doc/SECURITY.md §2c).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from pathlib import Path

from kodo.confine import is_under
from kodo.project import ProjectLayout
from kodo.toolspecs import CREATE_DIRECTORY, ToolSpec

__all__ = ["is_writing_file_tool", "protected_paths", "protected_target"]

_HOME_PLACES = ("security_notes", "etc", "sessions", "kodo.md")

# The inputs a file tool takes paths in.
_PATH_KEYS = ("path", "source", "destination")

# ``filesystem`` operations, by what they do to a folder above a protected path.
_REMOVED_FOLDERS = frozenset({("delete_dir", "path"), ("move_dir", "source")})
_FOLDER_TRANSFERS = frozenset({"copy_dir", "move_dir"})
_FILE_TRANSFERS = frozenset({"copy_file", "move_file"})


def protected_paths(home: Path, folders: Iterable[Path]) -> tuple[Path, ...]:
    """The files and folders a file tool may change only after a prompt.

    Args:
        home (Path): The user's home folder.
        folders (Iterable[Path]): The session's working directory and
            workspace roots.

    Returns:
        tuple[Path, ...]: Absolute paths; a folder stands for everything in it.
        A path that goes through a symlink is listed in both spellings, so
        that the link itself is protected as well as the file behind it.
    """
    kodo_dir = home / ".kodo"
    listed = [kodo_dir / name for name in _HOME_PLACES]
    listed.extend(ProjectLayout(folder).kodo_md for folder in folders)
    return tuple(dict.fromkeys(p for path in listed for p in (path, path.resolve())))


def is_writing_file_tool(spec: ToolSpec) -> bool:
    """Whether *spec* is a file tool that writes.

    A file tool is recognised by its ``temporary`` input, which every one of
    them has; ``modifies_files`` leaves out the ones that only search.

    Args:
        spec (ToolSpec): The tool being called.

    Returns:
        bool: ``True`` for a tool :func:`protected_target` can judge.
    """
    properties = spec.input_schema.get("properties")
    return spec.modifies_files and isinstance(properties, dict) and "temporary" in properties


def protected_target(
    spec: ToolSpec,
    tool_input: dict[str, object],
    *,
    resolve: Callable[[str], Path],
    protected: tuple[Path, ...],
    scratch: Path | None = None,
) -> Path | None:
    """The protected path that a file-tool call would change.

    A path inside a protected folder always counts, also as the source of a
    copy. A folder above one counts only when the call removes or moves it, or
    brings a protected path along in the tree it puts there.

    Args:
        spec (ToolSpec): The tool being called.
        tool_input (dict[str, object]): The arguments of the call.
        resolve (Callable[[str], Path]): Resolves a path the way the tool will.
            An input it refuses is skipped: the tool returns the same error
            without writing anything.
        protected (tuple[Path, ...]): The result of :func:`protected_paths`.
        scratch (Path | None): The session's scratch folder for a
            ``temporary`` call. Nothing in it is protected.

    Returns:
        Path | None: The first protected path the call touches, or ``None``.
    """
    targets: dict[str, Path] = {}
    for key in _PATH_KEYS:
        if key not in tool_input:
            continue
        try:
            targets[key] = resolve(str(tool_input[key]))
        except (OSError, ValueError):
            continue
    operation = str(tool_input.get("operation", ""))
    source = targets.get("source")
    destination = targets.get("destination")
    if operation in _FILE_TRANSFERS and source and destination and destination.is_dir():
        # A file sent to an existing folder lands in it under its own name.
        targets["destination"] = (destination / source.name).resolve()
    if spec.name == CREATE_DIRECTORY.name and "path" in targets and targets["path"].is_dir():
        return None  # Already there: nothing changes.
    for key, target in targets.items():
        if scratch is not None and _is_in(target, scratch.resolve()):
            continue
        for path in protected:
            if _is_in(target, path):
                return path
            if not _is_in(path, target):
                continue
            if (operation, key) in _REMOVED_FOLDERS:
                return path
            below = Path(*path.parts[len(target.parts) :])
            if (
                operation in _FOLDER_TRANSFERS
                and key == "destination"
                and source is not None
                and os.path.lexists(source / below)
            ):
                return path
    return None


def _is_in(path: Path, folder: Path) -> bool:
    return is_under(str(path), str(folder))
