"""Starting one confined command and ending its whole process tree."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import sys
import time
from collections.abc import Mapping

import psutil  # type: ignore[import-untyped]

from ._marker import SandboxMarker

__all__ = ["MAX_OUTPUT_BYTES", "NO_WINDOW", "CommandProcess", "decode_output"]

_log = logging.getLogger(__name__)

_POSIX = os.name == "posix"
# Without this flag Windows opens a console window for every command when the
# server itself has no console.
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
_PIECE = 64 * 1024
_HEAD_BYTES = 1024 * 1024
_TAIL_BYTES = 3 * 1024 * 1024

#: How much of each output stream is kept: the first 1 MiB and the last 3 MiB.
MAX_OUTPUT_BYTES = _HEAD_BYTES + _TAIL_BYTES

# How long the pipes of a killed command are still read. A process that got
# away could hold them open for ever.
_DRAIN_SECONDS = 5.0
_KILL_ROUNDS = 40
_KILL_PAUSE = 0.05
# psutil works out a start time from the boot time, which can be a little off.
_CLOCK_MARGIN = 2.0

# Marks every process of a run. A program that detached itself (a new session,
# its parent gone) is in no process tree any more, but it still has the
# environment it was started with.
_MARK = "KODO_CONFINED_RUN"


def decode_output(data: bytes, fallback: str = "oem" if sys.platform == "win32" else "") -> str:
    """Decode what a command printed.

    Most programs print UTF-8. On Windows ``cmd`` and older programs print in
    the code page of the console, and both kinds can be mixed in one stream,
    so there each line that is not UTF-8 is decoded on its own.

    Args:
        data (bytes): The raw output.
        fallback (str): Encoding for lines that are not UTF-8, or ``""``.

    Returns:
        str: The text. Bytes that fit no encoding become U+FFFD.
    """
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if not fallback:
            return data.decode("utf-8", errors="replace")
    pieces: list[str] = []
    for line in data.split(b"\n"):
        try:
            pieces.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            pieces.append(line.decode(fallback, errors="replace"))
    return "\n".join(pieces)


class _Kept:
    """The beginning and the end of one output stream."""

    def __init__(self) -> None:
        self.__head = bytearray()
        self.__tail = bytearray()
        self.__dropped = 0

    def add(self, piece: bytes) -> None:
        room = _HEAD_BYTES - len(self.__head)
        if room > 0:
            self.__head += piece[:room]
            piece = piece[room:]
        self.__tail += piece
        # Cut only now and then: every cut moves the whole tail.
        if len(self.__tail) > _TAIL_BYTES + 1024 * 1024:
            self.__cut()

    def text(self) -> str:
        self.__cut()
        gap = b""
        if self.__dropped:
            gap = f"\n[… Kōdo left out {self.__dropped} bytes of output here …]\n".encode()
        # Joined before decoding, so that no character is split at the seam.
        return decode_output(bytes(self.__head + gap + self.__tail))

    def __cut(self) -> None:
        extra = len(self.__tail) - _TAIL_BYTES
        if extra > 0:
            del self.__tail[:extra]
            self.__dropped += extra


class CommandProcess:
    """One spawned command, its output, and everything it started."""

    __process: asyncio.subprocess.Process
    __mark: str
    __sandbox: SandboxMarker
    __started: float
    __stdout: _Kept
    __stderr: _Kept
    __readers: tuple[asyncio.Task[None], ...]

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        mark: str,
        sandbox: SandboxMarker,
        started: float,
    ) -> None:
        """Take over a process that was just spawned. Use :meth:`spawn`.

        Args:
            process (asyncio.subprocess.Process): The process, with both
                output streams piped.
            mark (str): The value of the marker variable in its environment.
            sandbox (SandboxMarker): Recognises the sandbox of this run.
            started (float): A time before the spawn, in seconds.
        """
        self.__process = process
        self.__mark = mark
        self.__sandbox = sandbox
        self.__started = started
        self.__stdout = _Kept()
        self.__stderr = _Kept()
        assert process.stdout is not None and process.stderr is not None
        loop = asyncio.get_running_loop()
        self.__readers = (
            loop.create_task(self.__read(process.stdout, self.__stdout)),
            loop.create_task(self.__read(process.stderr, self.__stderr)),
        )

    @classmethod
    async def spawn(
        cls,
        argv: tuple[str, ...],
        *,
        env: Mapping[str, str],
        cwd: str,
        sandbox: SandboxMarker,
    ) -> CommandProcess:
        """Start *argv* with a closed stdin, in a session of its own.

        Args:
            argv (tuple[str, ...]): The program and its arguments.
            env (Mapping[str, str]): Variables on top of the server's own.
            cwd (str): Directory to start in.
            sandbox (SandboxMarker): Recognises the sandbox of this run.

        Returns:
            CommandProcess: The running command.
        """
        started = time.time()
        mark = secrets.token_hex(16)
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env={**os.environ, **env, _MARK: mark},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=_POSIX,
            creationflags=NO_WINDOW,
        )
        return cls(process, mark, sandbox, started)

    @property
    def exit_code(self) -> int | None:
        """The exit code, or ``None`` while the command runs."""
        return self.__process.returncode

    @property
    def stdout(self) -> str:
        """What was kept of standard output so far."""
        return self.__stdout.text()

    @property
    def stderr(self) -> str:
        """What was kept of standard error so far."""
        return self.__stderr.text()

    async def wait(self) -> None:
        """Wait until the command exited and both output streams are closed."""
        await asyncio.wait(self.__readers)
        await self.__process.wait()

    async def end(self, *, kill: bool) -> None:
        """Release everything, after an optional kill of the whole tree.

        Args:
            kill (bool): Whether to kill the command and all it started.
                ``False`` after a normal end: a program that the command left
                running on purpose then stays.
        """
        if kill:
            await asyncio.to_thread(self.__kill_tree)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_DRAIN_SECONDS):
                    await self.wait()
        for reader in self.__readers:
            reader.cancel()
        await asyncio.gather(*self.__readers, return_exceptions=True)
        # asyncio closes the transport only in a finalizer, which can run after
        # the event loop is gone. On Windows that raises.
        self.__process._transport.close()  # type: ignore[attr-defined]

    @staticmethod
    async def __read(stream: asyncio.StreamReader, kept: _Kept) -> None:
        while piece := await stream.read(_PIECE):
            kept.add(piece)

    def __kill_tree(self) -> None:
        """Kill until nothing of this run is left. Runs in a thread.

        On Windows the command runs in a job object that ``wxc-exec.exe``
        holds. The kernel ends every process in it when that program ends, so
        killing the program is enough even for those that psutil may not see.
        """
        for _ in range(_KILL_ROUNDS):
            # Looked up again in every round: a process can start another one
            # between the lookup and its own end.
            members = self.__members()
            if not members:
                return
            for member in members:
                with contextlib.suppress(psutil.Error):
                    member.kill()
            # Not psutil's own wait: it would collect the exit status that
            # asyncio is waiting for.
            time.sleep(_KILL_PAUSE)
        _log.warning("confined run: some processes of the command could not be killed")

    def __members(self) -> list[psutil.Process]:
        root = self.__process.pid
        # Once the command itself was collected, its pid can name a process
        # that has nothing to do with this run.
        alive = self.__process.returncode is None
        family = {root} if alive else set()
        if alive:
            with contextlib.suppress(psutil.Error):
                family |= {child.pid for child in psutil.Process(root).children(recursive=True)}
        session = root if _POSIX and (alive or not psutil.pid_exists(root)) else None
        members: list[psutil.Process] = []
        for process in psutil.process_iter():
            with contextlib.suppress(psutil.Error, OSError):
                if process.create_time() < self.__started - _CLOCK_MARGIN:
                    continue
                if process.status() == psutil.STATUS_ZOMBIE:
                    continue
                if (
                    process.pid in family
                    or (session is not None and _session_of(process.pid) == session)
                    or self.__sandbox.holds(process.pid)
                    or process.environ().get(_MARK) == self.__mark
                ):
                    members.append(process)
        return members


def _session_of(pid: int) -> int:
    if sys.platform == "win32":
        return 0
    return os.getsid(pid)
