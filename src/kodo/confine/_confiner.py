"""The seam between the platform-neutral run loop and one sandbox mechanism.

:class:`~kodo.confine.CommandConfinement` owns everything the platforms share:
the proxy, the subprocess, the timeout, the output patterns, and merging the
blocked list. A :class:`Confiner` turns one policy into a command line for its
mechanism and reads back what the operating system recorded.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from ._model import Availability, BlockedAction, ConfinedRequest

__all__ = [
    "QUIET_VARIABLES",
    "Confiner",
    "KernelRecord",
    "PreparedRun",
    "ProxyAddress",
    "RunVerdict",
]

#: Keep tools from blocked actions that the command does not need. npm and pip
#: ask their server now and then for a newer version of themselves. uv stops when
#: it cannot write to its cache, even for a script without dependencies.
#: The run loop sets these for the program it starts. A confiner whose launcher
#: gives the command an environment of its own has to put them there itself.
QUIET_VARIABLES = {
    "npm_config_update_notifier": "false",
    "NO_UPDATE_NOTIFIER": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "UV_NO_CACHE": "1",
}


@dataclass(frozen=True)
class ProxyAddress:
    """Where this run's proxy listens: exactly one of the two is set.

    Attributes:
        port (int): A port on ``127.0.0.1`` (macOS, Windows), or 0.
        socket_path (str): A Unix socket (Linux), or ``""``.
    """

    port: int = 0
    socket_path: str = ""


@dataclass(frozen=True)
class KernelRecord:
    """What the operating system recorded about one run.

    Attributes:
        read (bool): Whether the record could be read completely.
        blocked (tuple[BlockedAction, ...]): The entries, noise included.
        incompatible (str): Why the command cannot run in this sandbox at all,
            or ``""``. Becomes :attr:`ConfinedResult.incompatible`.
    """

    read: bool = False
    blocked: tuple[BlockedAction, ...] = ()
    incompatible: str = ""


@dataclass(frozen=True)
class RunVerdict:
    """What the exit code and the output of one run say about the sandbox.

    Attributes:
        stderr (str): Standard error without the lines that the sandbox's own
            launcher added.
        incompatible (str): Why the command cannot run in this sandbox at all,
            or ``""``. Becomes :attr:`ConfinedResult.incompatible`.
    """

    stderr: str
    incompatible: str = ""


@dataclass(frozen=True)
class PreparedRun:
    """One ready-to-spawn confined command.

    Attributes:
        argv (tuple[str, ...]): The program and its arguments.
        env (dict[str, str]): Variables to set on top of the server's own
            environment (the proxy variables among them).
        cwd (str): Directory to spawn in.
        token (str): The confiner's own handle for :meth:`Confiner.collect`.
        hidden_paths (tuple[str, ...]): Sensitive paths that exist and are
            hidden from the command.
        judge (Callable[[int | None, str, str], RunVerdict] | None): Called
            once after :meth:`Confiner.collect`, in a thread, with the exit
            code (``None`` after a timeout), standard output and standard
            error. For a mechanism whose launcher writes to the command's
            standard error, as on Windows.
    """

    argv: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    token: str = ""
    hidden_paths: tuple[str, ...] = ()
    judge: Callable[[int | None, str, str], RunVerdict] | None = None


class Confiner(Protocol):
    """One operating system's sandbox mechanism."""

    async def probe(self) -> Availability:
        """Test once whether commands can run confined on this host.

        Runs trivial commands under the real mechanism. Never raises.

        Returns:
            Availability: The answer, with a reason a user can read.
        """
        ...

    def proxy_kind(self) -> str:
        """``"tcp"`` or ``"unix"``: how this mechanism can reach the proxy."""
        ...

    async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
        """Turn *request* into a command line for this mechanism.

        Args:
            request (ConfinedRequest): The command and its policy, with every
                grant except ``host`` and ``local_host``, which only the proxy
                acts on.
            proxy (ProxyAddress): Where this run's proxy listens.

        Returns:
            PreparedRun: What to spawn.
        """
        ...

    async def collect(self, prepared: PreparedRun) -> KernelRecord:
        """Read what the operating system recorded, after the command exited.

        Called exactly once per :meth:`prepare`, also after a timeout or a
        cancellation, and also releases whatever *prepared* holds.

        Args:
            prepared (PreparedRun): What :meth:`prepare` returned.

        Returns:
            KernelRecord: The record; ``read=False`` when there is none.
        """
        ...

    async def close(self) -> None:
        """Stop helper processes. Called once, at server shutdown."""
        ...
