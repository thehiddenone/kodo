"""Who may give which grant (doc/COMMAND_SCREENING.md §5.6, §6.3).

Pure checks on one grant and the blocked list of the run it is meant for. The
caller decides what to do with the answer; nothing here asks anybody.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ._address import format_host_port, is_local_name, split_host_port
from ._lists import (
    cache_folder,
    cache_paths,
    covers_home,
    is_under,
    protected_places,
    resolve_path,
    sensitive_paths,
    startup_paths,
)
from ._model import BlockedAction, BlockedOperation, BlockSource, Grant, GrantKind
from ._proxy import DETAIL_KODO_PORT, DETAIL_LOCAL_ADDRESS, DETAIL_UNSUPPORTED

__all__ = ["GrantCheck", "GrantStanding", "check_grant"]


class GrantStanding(StrEnum):
    """Who may give a grant."""

    #: The expert, by its own judgement.
    EXPERT = "expert"
    #: The user: at a prompt, or in advance (§5.6, "Advance permission").
    USER = "user"
    #: The user as well, at a prompt or in advance. Kept apart because the
    #: grant opens a protected place in a workspace root, whose content takes
    #: effect after the sandbox is gone (§5.1).
    USER_PROMPT = "user_prompt"
    #: Nobody, because nothing in the blocked list supports it.
    UNLISTED = "unlisted"
    #: Nobody, whatever the blocked list says.
    NEVER = "never"


@dataclass(frozen=True)
class GrantCheck:
    """The answer for one grant.

    Attributes:
        grant (Grant): The grant to hand to the confined run, not the one that
            was asked about: paths are resolved, hosts have one spelling, and
            ``host`` and ``local_host`` are exchanged where the other one is
            what the target needs.
        standing (GrantStanding): Who may give it.
        reason (str): Why, in one sentence.
    """

    grant: Grant
    standing: GrantStanding
    reason: str

    @property
    def possible(self) -> bool:
        """Whether anybody may give the grant."""
        return self.standing not in (GrantStanding.UNLISTED, GrantStanding.NEVER)

    @property
    def expert_may(self) -> bool:
        """Whether the expert may give the grant by its own judgement."""
        return self.standing is GrantStanding.EXPERT


def check_grant(
    grant: Grant,
    blocked: Iterable[BlockedAction],
    *,
    home: Path,
    workspace_roots: Sequence[str],
    scratch_dirs: Sequence[str] = (),
    path_env: str = "",
    platform: str = sys.platform,
) -> GrantCheck:
    """Check one grant against the blocked list of the run it is meant for.

    Args:
        grant (Grant): The grant that the expert returned or the user is asked
            for.
        blocked (Iterable[BlockedAction]): The blocked list of that run.
        home (Path): The user's home folder.
        workspace_roots (Sequence[str]): The session's workspace roots.
        scratch_dirs (Sequence[str]): The scratch folders of the policy. They
            are exempt from the rule for ``~/.kodo``.
        path_env (str): The value of ``PATH``.
        platform (str): ``sys.platform`` of the host the command runs on.

    Returns:
        GrantCheck: The resolved grant and who may give it.
    """
    entries = tuple(blocked)
    match grant.kind:
        case GrantKind.HOST | GrantKind.LOCAL_HOST:
            return _check_host(grant, entries)
        case GrantKind.WRITE_PATH | GrantKind.READ_PATH:
            places = _Places(home, workspace_roots, scratch_dirs, path_env)
            return _check_path(grant, entries, places)
        case GrantKind.SOCKET:
            places = _Places(home, workspace_roots, scratch_dirs, path_env)
            return _check_socket(grant, entries, places, platform)
        case GrantKind.NETWORK:
            return GrantCheck(
                Grant(GrantKind.NETWORK),
                GrantStanding.USER,
                "Only the user may open the whole network.",
            )
        case GrantKind.UNCONFINED:
            return GrantCheck(
                Grant(GrantKind.UNCONFINED),
                GrantStanding.USER,
                "Only the user may let a command run without the sandbox.",
            )


# -- hosts -------------------------------------------------------------------


def _check_host(grant: Grant, blocked: tuple[BlockedAction, ...]) -> GrantCheck:
    endpoint = split_host_port(grant.target)
    if endpoint is None:
        return GrantCheck(grant, GrantStanding.UNLISTED, "The target is not of the form host:port.")
    target = format_host_port(*endpoint)
    details = {
        entry.detail
        for entry in blocked
        if entry.source is BlockSource.PROXY and split_host_port(entry.target) == endpoint
    }
    if DETAIL_KODO_PORT in details:
        return GrantCheck(
            Grant(grant.kind, target),
            GrantStanding.NEVER,
            f"{target} is a port of Kōdo itself, which is never opened.",
        )
    if not details:
        return GrantCheck(
            Grant(grant.kind, target),
            GrantStanding.UNLISTED,
            f"The proxy recorded no refused connection to {target}.",
        )
    if details == {DETAIL_UNSUPPORTED}:
        return GrantCheck(
            Grant(grant.kind, target),
            GrantStanding.UNLISTED,
            f"The request to {target} was neither http nor https, and the proxy carries nothing "
            "else.",
        )
    if is_local_name(endpoint[0]) or DETAIL_LOCAL_ADDRESS in details:
        return GrantCheck(
            Grant(GrantKind.LOCAL_HOST, target),
            GrantStanding.USER,
            f"{target} is on this machine or in a private network, which only the user may open.",
        )
    return GrantCheck(
        Grant(GrantKind.HOST, target),
        GrantStanding.EXPERT,
        f"The proxy recorded a refused connection to {target}.",
    )


# -- paths -------------------------------------------------------------------


class _Places:
    """The path lists of one check, with every symlink resolved."""

    def __init__(
        self,
        home: Path,
        workspace_roots: Sequence[str],
        scratch_dirs: Sequence[str],
        path_env: str,
    ) -> None:
        self.__home = home
        self.__kodo = resolve_path(str(home / ".kodo"))
        self.__scratch = _resolved(scratch_dirs)
        self.__cache = _resolved(cache_paths(home))
        self.__protected = _resolved(
            place for root in workspace_roots for place in protected_places(root)
        )
        # Only the root is resolved here. If `.git/config` is itself a symlink,
        # the file it leads to is some other file, not the one the expert may
        # open.
        self.__git_configs = tuple(
            os.path.join(root, ".git", "config") for root in _resolved(workspace_roots)
        )
        fixed = startup_paths(home)
        roots = _resolved(workspace_roots)
        on_path = _resolved(p for p in startup_paths(home, path_env) if p not in fixed)
        self.__never_by_expert = (
            *_resolved(fixed),
            *_resolved(sensitive_paths(home)),
            # A PATH folder inside a workspace (`.venv/bin`) is the project's.
            *(p for p in on_path if not any(is_under(p, root) for root in roots)),
        )

    @property
    def home(self) -> Path:
        return self.__home

    def in_scratch(self, path: str) -> bool:
        return any(is_under(path, folder) for folder in self.__scratch)

    def opens_kodo(self, path: str) -> bool:
        """Whether a grant for *path* reaches ``~/.kodo``, from inside or above."""
        if self.in_scratch(path):
            return False
        return _touches(path, self.__kodo) or covers_home(path, self.__home)

    def opens_protected(self, path: str) -> bool:
        return any(_touches(path, place) for place in self.__protected)

    def is_git_config(self, path: str) -> bool:
        return any(_same(path, config) for config in self.__git_configs)

    def is_cache(self, path: str) -> bool:
        return any(is_under(path, cache) for cache in self.__cache) and not any(
            _touches(path, place) for place in self.__never_by_expert
        )


def _resolved(paths: Iterable[str]) -> tuple[str, ...]:
    return tuple(resolve_path(path) for path in paths)


def _same(one: str, other: str) -> bool:
    return is_under(one, other) and is_under(other, one)


def _touches(path: str, place: str) -> bool:
    return is_under(path, place) or is_under(place, path)


def _supports(entry: BlockedAction, kind: GrantKind) -> bool:
    # A guess from the output often cannot tell a refused read from a refused
    # write, so there either one supports either grant.
    wanted = (
        BlockedOperation.FILE_WRITE if kind is GrantKind.WRITE_PATH else BlockedOperation.FILE_READ
    )
    file_operations = (BlockedOperation.FILE_WRITE, BlockedOperation.FILE_READ)
    return entry.operation is wanted or (
        entry.source is BlockSource.OUTPUT and entry.operation in file_operations
    )


def _check_path(grant: Grant, blocked: tuple[BlockedAction, ...], places: _Places) -> GrantCheck:
    if not os.path.isabs(grant.target):
        return GrantCheck(grant, GrantStanding.UNLISTED, "The target is not an absolute path.")
    path = resolve_path(grant.target)
    resolved = Grant(grant.kind, path)
    if places.opens_kodo(path):
        return GrantCheck(
            resolved, GrantStanding.NEVER, f"{path} would open Kōdo's own files under ~/.kodo."
        )
    targets = [
        resolve_path(entry.target)
        for entry in blocked
        if _supports(entry, grant.kind) and os.path.isabs(entry.target)
    ]
    if not any(
        _same(path, target)
        or _same(path, os.path.dirname(target))
        # npm and cargo write into a new folder of their cache at every step, so
        # a grant for one step at a time would never let them finish.
        or (grant.kind is GrantKind.WRITE_PATH and path == cache_folder(target, places.home))
        for target in targets
    ):
        return GrantCheck(
            resolved,
            GrantStanding.UNLISTED,
            f"{path} is neither a blocked path, nor the folder that directly contains one, nor the "
            "cache of the tool that was blocked.",
        )
    if grant.kind is GrantKind.READ_PATH:
        return GrantCheck(
            resolved, GrantStanding.USER, "Only the user may open a sensitive path for reading."
        )
    if places.is_git_config(path):
        return GrantCheck(
            resolved, GrantStanding.EXPERT, "The expert may open .git/config of a workspace root."
        )
    if places.opens_protected(path):
        return GrantCheck(
            resolved,
            GrantStanding.USER_PROMPT,
            f"{path} would open a protected place of the workspace (.kodo, .git/hooks or "
            "the files that hold git's settings).",
        )
    if places.is_cache(path):
        return GrantCheck(
            resolved, GrantStanding.EXPERT, f"{path} is in a folder where build tools keep caches."
        )
    return GrantCheck(
        resolved,
        GrantStanding.USER,
        f"{path} is outside the workspace and is not a cache folder, so only the user may open it.",
    )


def _check_socket(
    grant: Grant, blocked: tuple[BlockedAction, ...], places: _Places, platform: str
) -> GrantCheck:
    if not os.path.isabs(grant.target):
        return GrantCheck(grant, GrantStanding.UNLISTED, "The target is not an absolute path.")
    path = resolve_path(grant.target)
    resolved = Grant(GrantKind.SOCKET, path)
    if places.opens_kodo(path):
        return GrantCheck(
            resolved, GrantStanding.NEVER, f"{path} would open Kōdo's own files under ~/.kodo."
        )
    if platform != "darwin":
        return GrantCheck(
            resolved,
            GrantStanding.UNLISTED,
            "The sandbox of this system cannot open a single socket. The command needs a run "
            "without the sandbox.",
        )
    if not any(
        os.path.isabs(entry.target) and _same(path, resolve_path(entry.target)) for entry in blocked
    ):
        return GrantCheck(
            resolved, GrantStanding.UNLISTED, f"No blocked action names the socket {path}."
        )
    return GrantCheck(resolved, GrantStanding.USER, "Only the user may open a Unix socket.")
