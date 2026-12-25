"""Records shared by every part of :mod:`kodo.confine` (doc/COMMAND_SCREENING.md §5).

Plain frozen data: what a confined run may do (:class:`ConfinePolicy`,
:class:`Grant`), what it is (:class:`ConfinedRequest`), and what came out of it
(:class:`ConfinedResult`, :class:`BlockedAction`).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "Availability",
    "BlockSource",
    "BlockedAction",
    "BlockedOperation",
    "ConfinePolicy",
    "ConfinedRequest",
    "ConfinedResult",
    "Grant",
    "GrantKind",
]


class GrantKind(StrEnum):
    """What one grant opens for one rerun of one command (§5.6)."""

    WRITE_PATH = "write_path"
    HOST = "host"
    LOCAL_HOST = "local_host"
    SOCKET = "socket"
    READ_PATH = "read_path"
    NETWORK = "network"
    UNCONFINED = "unconfined"


@dataclass(frozen=True)
class Grant:
    """One more permission for one rerun.

    Attributes:
        kind (GrantKind): What the grant opens.
        target (str): An absolute path for ``write_path``, ``read_path`` and
            ``socket``; ``"host:port"`` for ``host`` and ``local_host``; empty
            for ``network`` and ``unconfined``.
    """

    kind: GrantKind
    target: str = ""


class BlockSource(StrEnum):
    """Where an entry of the blocked list comes from (§5.5)."""

    KERNEL = "kernel"
    PROXY = "proxy"
    RULES = "rules"
    OUTPUT = "output"


class BlockedOperation(StrEnum):
    """What kind of action was blocked, in the same words on every platform."""

    FILE_WRITE = "file_write"
    FILE_READ = "file_read"
    NETWORK = "network"
    NAME_LOOKUP = "name_lookup"
    SIGNAL = "signal"
    OTHER = "other"


@dataclass(frozen=True)
class BlockedAction:
    """One blocked action.

    ``target`` was chosen by the command, so it is untrusted text. Whoever
    builds an entry cuts it with :func:`kodo.confine.clip_target`.

    Attributes:
        source (BlockSource): What the entry rests on.
        operation (BlockedOperation): What kind of action it was.
        target (str): An absolute path, ``"host:port"``, ``"port N"``, a bare
            host for a name lookup found in the output, or ``""`` when nothing
            more is known.
        program (str): The program that tried it, when known.
        detail (str): The platform's own name for the operation or the output
            line the guess rests on.
    """

    source: BlockSource
    operation: BlockedOperation
    target: str = ""
    program: str = ""
    detail: str = ""


@dataclass(frozen=True)
class ConfinePolicy:
    """What one confined run may do, before the platform's own terms (§5.1).

    Every path is absolute. The confiners resolve symlinks themselves.

    Attributes:
        workspace_roots (tuple[str, ...]): The session's workspace roots.
        scratch_dirs (tuple[str, ...]): Temp folders and the session's scratch
            folder: writable, and never a protected place.
        grants (tuple[Grant, ...]): What this run gets on top.
    """

    workspace_roots: tuple[str, ...]
    scratch_dirs: tuple[str, ...] = ()
    grants: tuple[Grant, ...] = ()

    def granted(self, kind: GrantKind) -> tuple[str, ...]:
        """The targets of every grant of *kind*.

        Args:
            kind (GrantKind): The kind to collect.

        Returns:
            tuple[str, ...]: The targets, in the order they were granted.
        """
        return tuple(grant.target for grant in self.grants if grant.kind is kind)


@dataclass(frozen=True)
class ConfinedRequest:
    """One command to run confined.

        Attributes:
            command (str): The shell command line, as the agent wrote it.
            cwd (str): Absolute working directory.
            timeout (float): Seconds after which the process tree is killed.
            policy (ConfinePolicy): What the run may do.
            named_paths (tuple[str, ...]): Paths outside the workspace that the
                rule engine found written in the command line. Those on the
    sensitive list become entries with source ``rules``.
            forbidden_ports (frozenset[int]): Ports of Kōdo's own servers, which
                stay closed even with a ``network`` grant.
                :class:`~kodo.confine.CommandConfinement` fills this in; whatever a
                caller sets is replaced.
    """

    command: str
    cwd: str
    timeout: float
    policy: ConfinePolicy
    named_paths: tuple[str, ...] = ()
    forbidden_ports: frozenset[int] = frozenset()


@dataclass(frozen=True)
class ConfinedResult:
    """What one confined run produced.

    Attributes:
        exit_code (int | None): ``None`` when the run timed out.
        stdout (str): Decoded standard output.
        stderr (str): Decoded standard error.
        timed_out (bool): Whether the timeout killed the run.
        blocked (tuple[BlockedAction, ...]): The blocked list, without noise.
            A lower bound: an empty list does not prove nothing was blocked.
        kernel_source (bool): Whether the operating system's own record was
            read for this run.
        hidden_paths (tuple[str, ...]): Sensitive paths that exist and that the
            command could not read.
        incompatible (str): Why the command cannot run in this sandbox at all
            (Windows, §12), or ``""``. No grant fixes that.
    """

    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    blocked: tuple[BlockedAction, ...] = ()
    kernel_source: bool = False
    hidden_paths: tuple[str, ...] = ()
    incompatible: str = ""

    @property
    def failed(self) -> bool:
        """Whether the command timed out or exited with a non-zero code."""
        return self.timed_out or self.exit_code != 0

    @property
    def needs_review(self) -> bool:
        """Whether the run was blocked, or possibly blocked (§5.5).

        Entries of the ``output`` source count only for a failed run: a command
        that succeeded may well print "Permission denied" about something else.
        """
        firm = any(entry.source is not BlockSource.OUTPUT for entry in self.blocked)
        if firm or self.incompatible:
            return True
        return self.failed and (bool(self.blocked) or not self.kernel_source)


@dataclass(frozen=True)
class Availability:
    """The answer of the start-up test (§5.7).

    Attributes:
        available (bool): Whether commands can run confined on this host.
        mechanism (str): ``"sandbox-exec"``, ``"bwrap"``, ``"mxc"`` or ``""``.
        reason (str): Why not, in one sentence a user can read; ``""`` when
            available.
        kernel_source (bool): Whether the operating system's record of blocked
            actions can be read here.
    """

    available: bool
    mechanism: str = ""
    reason: str = ""
    kernel_source: bool = False
