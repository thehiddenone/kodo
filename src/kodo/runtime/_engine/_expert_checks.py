"""Who may give a grant that the security expert returned (doc/COMMAND_SCREENING.md §6.3).

Answered without a model. The expert reads text that the command under review
chose, so nothing here depends on the expert resisting that text. The check of
a quoted permission is in :mod:`._expert_quotes`.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from kodo.confine import (
    BlockedAction,
    BlockedOperation,
    BlockSource,
    Grant,
    GrantCheck,
    GrantKind,
    cache_folder,
    check_grant,
    is_under,
    resolve_path,
)
from kodo.tools import ReviewRequest

__all__ = [
    "GrantRules",
    "describe_grant",
    "git_config_grants",
    "join_words",
]

# From this many blocked files in one folder on, the user is asked for the
# folder: a build tool writes hundreds of files into its cache.
_FOLDER_FROM = 4
_MAX_NEEDED = 20

_PATH_KIND = {
    BlockedOperation.FILE_WRITE: GrantKind.WRITE_PATH,
    BlockedOperation.FILE_READ: GrantKind.READ_PATH,
}
_NETWORK_OPERATIONS = (BlockedOperation.NETWORK, BlockedOperation.NAME_LOOKUP)
_NETWORK_KINDS = (GrantKind.HOST, GrantKind.LOCAL_HOST, GrantKind.SOCKET)


class GrantRules:
    """Who may give which grant for one reviewed run."""

    __request: ReviewRequest
    __blocked: tuple[BlockedAction, ...]
    __home: Path

    def __init__(self, request: ReviewRequest) -> None:
        """Bind the rules to one review.

        Args:
            request (ReviewRequest): The review, with the last run.
        """
        self.__request = request
        self.__blocked = request.result.blocked if request.result is not None else ()
        self.__home = Path.home()

    def check(self, grant: Grant) -> GrantCheck:
        """Check one grant against the blocked list.

        Args:
            grant (Grant): The grant.

        Returns:
            GrantCheck: The grant as it is given to the sandbox, and who may
            give it.
        """
        return check_grant(
            grant,
            self.__blocked,
            home=self.__home,
            workspace_roots=self.__request.workspace_roots,
            scratch_dirs=self.__request.scratch_dirs,
            path_env=os.environ.get("PATH", ""),
        )

    def needed(self) -> tuple[GrantCheck, ...]:
        """The grants that would open what was blocked, as far as grants can.

        They tell the expert what it can return, and fill the prompt for the
        user when the expert named nothing. A signal to another process is left
        out, because no grant but a run without the sandbox permits it. A
        blocked connection that names no host leads to the whole network.

        Returns:
            tuple[GrantCheck, ...]: At most 20 grants that somebody may give.
        """
        files = {(e.operation, e.target) for e in self.__blocked if e.operation in _PATH_KIND}
        folders = Counter((operation, os.path.dirname(target)) for operation, target in files)
        found: dict[Grant, GrantCheck] = {}
        for entry in self.__blocked:
            kind = _candidate_kind(entry)
            if kind is None:
                continue
            checked = self.check(Grant(kind, entry.target))
            folder = os.path.dirname(entry.target)
            wider = [folder] if folders[(entry.operation, folder)] >= _FOLDER_FROM else []
            if kind is GrantKind.WRITE_PATH:
                # One file is not enough for a tool that fills its cache.
                wider.append(cache_folder(entry.target, self.__home))
            for place in filter(None, wider):
                whole = self.check(Grant(kind, place))
                if whole.possible and whole.standing is checked.standing:
                    checked = whole
            if checked.possible:
                found.setdefault(checked.grant, checked)
        if any(e.operation in _NETWORK_OPERATIONS for e in self.__blocked) and not any(
            grant.kind in _NETWORK_KINDS for grant in found
        ):
            network = self.check(Grant(GrantKind.NETWORK))
            found[network.grant] = network
        return tuple(found.values())[:_MAX_NEEDED]


# The git commands that write `.git/config` as part of what they are for. Only
# options stand between `git` and the subcommand, so that a commit message with
# one of these words in it does not match.
_GIT_CONFIG_RE = re.compile(
    r"\bgit(?:\s+-[Cc]\s+\S+|\s+-\S+)*\s+(?:"
    r"(?:config|remote|submodule)\b"
    r"|push\s(?:[^|&;\n]*\s)?(?:-u|--set-upstream)\b"
    r"|branch\s(?:[^|&;\n]*\s)?(?:-u|--set-upstream-to|-t|--track)\b)"
)


def git_config_grants(request: ReviewRequest) -> tuple[Grant, ...]:
    """What an allowed git command needs in its first run (§5.1).

    The sandbox protects ``.git/config``, because a line in it can name a
    program that a later ``git status`` runs. A command the expert allowed and
    that exists to change this file would only be stopped there and reviewed a
    second time.

    Args:
        request (ReviewRequest): A review before the run.

    Returns:
        tuple[Grant, ...]: ``.git/config`` of the workspace folder the command
        runs in, or of every one when it runs outside them all; empty for any
        other command.
    """
    if _GIT_CONFIG_RE.search(request.command) is None:
        return ()
    roots = [resolve_path(root) for root in request.workspace_roots]
    around = [root for root in roots if is_under(resolve_path(request.cwd), root)]
    configs = [os.path.join(root, ".git", "config") for root in around or roots]
    # A link would open whatever file it leads to.
    return tuple(
        Grant(GrantKind.WRITE_PATH, config)
        for config in configs
        if os.path.isfile(config) and resolve_path(config) == config
    )


def _candidate_kind(entry: BlockedAction) -> GrantKind | None:
    if entry.source is BlockSource.PROXY:
        return GrantKind.HOST
    if not os.path.isabs(entry.target):
        return None
    if entry.operation is BlockedOperation.NETWORK:
        return GrantKind.SOCKET
    return _PATH_KIND.get(entry.operation)


_GRANT_WORDS = {
    GrantKind.WRITE_PATH: "write to {}",
    GrantKind.READ_PATH: "read {}",
    GrantKind.HOST: "reach {}",
    GrantKind.LOCAL_HOST: "reach {}",
    GrantKind.SOCKET: "use the socket {}",
    GrantKind.NETWORK: "use the whole network",
    GrantKind.UNCONFINED: "run without the sandbox",
}


def describe_grant(grant: Grant) -> str:
    """What a grant permits, as the end of "The command needs to …".

    Args:
        grant (Grant): The grant.

    Returns:
        str: A phrase that starts with a verb.
    """
    return _GRANT_WORDS[grant.kind].format(f"`{grant.target}`")


def join_words(items: Iterable[str]) -> str:
    """Join phrases as in "a, b and c".

    Args:
        items (Iterable[str]): The phrases.

    Returns:
        str: One phrase.
    """
    parts = list(items)
    if len(parts) < 2:
        return "".join(parts)
    return f"{', '.join(parts[:-1])} and {parts[-1]}"
