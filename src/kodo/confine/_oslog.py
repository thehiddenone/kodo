"""Reading the macOS system log for blocked actions (doc/COMMAND_SCREENING.md §5.2).

The kernel's sandbox extension writes one log message for a blocked action,
with the text of ``(with message "TAG")`` on the last line. :class:`KernelLog`
keeps one ``log stream`` process per server and sorts the messages by tag.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from contextlib import suppress
from dataclasses import dataclass, field

__all__ = ["KernelEvent", "KernelLog", "parse_log_line"]

_LOG = "/usr/bin/log"
_SHELL = "/bin/sh"

# ``log stream`` does not notice that its parent died. The shell does: its
# standard input reaches end of file, and it then ends the stream. It gives up
# its own copy of the output pipe, so the server sees end of file when the
# stream itself dies.
_KEEPER = '"$@" 2>/dev/null & stream=$!; exec >&-; read -r _; kill "$stream"'

_MESSAGE = re.compile(
    r"(?:\d+ duplicate reports? for )?Sandbox: (?P<program>.+?)\((?P<pid>\d+)\) "
    r"deny\(\d+\) (?P<operation>[a-z][a-z0-9*-]*)(?: (?P<target>.*))?",
    re.DOTALL,
)

_HEADER = "Filtering the log data"
_DROPPED = "Messages dropped"
_LOSS_EVENT = "lossEvent"

_READY_SECONDS = 2.0
_MARKER_SECONDS = 1.0
_SHOW_SECONDS = 10.0
_SHOW_MARGIN_SECONDS = 1.0
_STOP_SECONDS = 2.0
_START_PAUSE_SECONDS = 60.0
_MAX_LINE_BYTES = 1 << 20
_MAX_EVENTS = 1000
# In a fast series ``log stream`` leaves messages out without saying so; I saw
# that from about the 30th on. ``log show`` still has them.
_BURST_EVENTS = 20


@dataclass(frozen=True)
class KernelEvent:
    """One blocked action, taken apart from its log message.

    Attributes:
        tag (str): The tag of the profile that blocked it.
        program (str): Name of the program, as the kernel knew it.
        pid (int): Process id.
        operation (str): The sandbox's own name for the action.
        target (str): What the action was aimed at, or ``""``.
    """

    tag: str
    program: str
    pid: int
    operation: str
    target: str = ""


def parse_log_line(line: str) -> KernelEvent | None:
    """Read one line of ``log stream --style ndjson``.

    Args:
        line (str): The line, as printed.

    Returns:
        KernelEvent | None: The blocked action, or ``None`` when the line is
            not a tagged message of the kernel's sandbox extension.
    """
    try:
        record: object = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    sender = record.get("senderImagePath")
    message = record.get("eventMessage")
    if not isinstance(sender, str) or not isinstance(message, str):
        return None
    # Any program can write to the system log, a confined one included.
    if record.get("processID") != 0 or not sender.endswith("/Sandbox"):
        return None
    # A path may itself contain line breaks, so only the last line is the tag.
    text, separator, tag = message.rpartition("\n")
    match = _MESSAGE.fullmatch(text)
    if not separator or not tag or match is None:
        return None
    return KernelEvent(
        tag=tag,
        program=match["program"],
        pid=int(match["pid"]),
        operation=match["operation"],
        target=match["target"] or "",
    )


@dataclass
class _Run:
    started: float
    marker: str
    events: list[KernelEvent] = field(default_factory=list)
    complete: asyncio.Event = field(default_factory=asyncio.Event)
    # The stream was down, or may have lost messages, while this run was open.
    lossy: bool = False

    def add(self, event: KernelEvent) -> None:
        if self.complete.is_set():
            return
        if event.target.endswith(self.marker):
            self.complete.set()
        elif len(self.events) < _MAX_EVENTS:
            self.events.append(event)


class KernelLog:
    """The blocked actions of tagged sandbox profiles, read from the system log.

    One ``log stream`` process serves every run. It starts with the first run,
    is started again when it died, and ends with the server.
    """

    __program: str
    __suffix: str
    __runs: dict[str, _Run]
    __process: asyncio.subprocess.Process | None
    __reader: asyncio.Task[None] | None
    __ready: asyncio.Event
    __lock: asyncio.Lock
    __next_start: float

    def __init__(self, program: str = _LOG) -> None:
        """Prepare the reader; no process is started yet.

        Args:
            program (str): Path of the ``log`` program.
        """
        self.__program = program
        self.__suffix = f"KODO{secrets.token_hex(8)}"
        self.__runs = {}
        self.__process = None
        self.__reader = None
        self.__ready = asyncio.Event()
        self.__lock = asyncio.Lock()
        self.__next_start = float("-inf")

    async def open(self) -> str:
        """Start collecting for one run.

        Returns:
            str: The tag to put into the profile of the run. A blocked action
                on a file with that name marks the end of the run.
        """
        streaming = await self.__ensure_stream()
        tag = f"{secrets.token_hex(8)}{self.__suffix}"
        self.__runs[tag] = _Run(started=time.time(), marker=f"/{tag}", lossy=not streaming)
        return tag

    @property
    def streaming(self) -> bool:
        """Whether the log stream is running."""
        return self.__ready.is_set()

    async def read(self, tag: str) -> tuple[KernelEvent, ...] | None:
        """Everything logged for *tag* before its end marker.

        The caller has already triggered the marker.

        Args:
            tag (str): What :meth:`open` returned.

        Returns:
            tuple[KernelEvent, ...] | None: The events in log order, or
                ``None`` when the log could not be read completely.
        """
        run = self.__runs.get(tag)
        if run is None or time.monotonic() < self.__next_start:
            return None
        if not run.lossy and await self.marked(tag, _MARKER_SECONDS) and not run.lossy:
            return tuple(run.events)
        return await self.__show(tag, run)

    async def marked(self, tag: str, seconds: float) -> bool:
        """Whether the end marker of *tag* arrives on the stream in time.

        Args:
            tag (str): What :meth:`open` returned.
            seconds (float): How long to wait.

        Returns:
            bool: ``True`` when it did.
        """
        with suppress(TimeoutError):
            await asyncio.wait_for(self.__runs[tag].complete.wait(), seconds)
            return True
        return False

    def release(self, tag: str) -> None:
        """Forget *tag*.

        Args:
            tag (str): What :meth:`open` returned.
        """
        self.__runs.pop(tag, None)

    async def close(self) -> None:
        """Stop the stream."""
        async with self.__lock:
            await self.__stop()

    # ------------------------------------------------------------------
    # The stream
    # ------------------------------------------------------------------

    async def __ensure_stream(self) -> bool:
        async with self.__lock:
            if self.streaming:
                return True
            if time.monotonic() < self.__next_start:
                return False
            await self.__stop()
            try:
                self.__process = await asyncio.create_subprocess_exec(
                    _SHELL,
                    "-c",
                    _KEEPER,
                    _SHELL,
                    self.__program,
                    "stream",
                    "--style",
                    "ndjson",
                    "--predicate",
                    self.__predicate(self.__suffix),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    limit=_MAX_LINE_BYTES,
                    start_new_session=True,
                )
            except OSError:
                self.__next_start = time.monotonic() + _START_PAUSE_SECONDS
                return False
            self.__reader = asyncio.create_task(self.__follow(self.__process))
            ready = asyncio.create_task(self.__ready.wait())
            await asyncio.wait(
                {ready, self.__reader},
                timeout=_READY_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            ready.cancel()
            if self.streaming:
                return True
            # Most likely an account that may not read the log.
            self.__next_start = time.monotonic() + _START_PAUSE_SECONDS
            await self.__stop()
            return False

    async def __follow(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None
        try:
            while line := await process.stdout.readline():
                self.__take(line.decode("utf-8", errors="replace"))
        except ValueError:
            pass  # A line over the limit: treated like a dead stream.
        finally:
            self.__ready.clear()
            self.__mark_lossy()

    def __take(self, line: str) -> None:
        if line.startswith(_HEADER):
            self.__ready.set()
            return
        event = parse_log_line(line)
        if event is not None:
            run = self.__runs.get(event.tag)
            if run is not None:
                run.add(event)
                if len(run.events) >= _BURST_EVENTS:
                    self.__mark_lossy()
        elif _is_loss(line):
            self.__mark_lossy()

    def __mark_lossy(self) -> None:
        for run in self.__runs.values():
            if not run.complete.is_set():
                run.lossy = True

    async def __stop(self) -> None:
        process, self.__process = self.__process, None
        reader, self.__reader = self.__reader, None
        if process is not None:
            if process.stdin is not None:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), _STOP_SECONDS)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        self.__ready.clear()

    # ------------------------------------------------------------------
    # The second attempt
    # ------------------------------------------------------------------

    async def __show(self, tag: str, run: _Run) -> tuple[KernelEvent, ...] | None:
        try:
            process = await asyncio.create_subprocess_exec(
                self.__program,
                "show",
                "--start",
                f"@{int(run.started - _SHOW_MARGIN_SECONDS)}",
                "--style",
                "ndjson",
                "--predicate",
                self.__predicate(tag),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return None
        try:
            output, _ = await asyncio.wait_for(process.communicate(), _SHOW_SECONDS)
        except TimeoutError:
            return None
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        # A fresh record: the stream may have delivered part of the run already.
        found = _Run(started=run.started, marker=run.marker)
        for line in output.decode("utf-8", errors="replace").split("\n"):
            event = parse_log_line(line)
            if event is not None and event.tag == tag:
                found.add(event)
            elif _is_loss(line):
                return None
        return tuple(found.events) if found.complete.is_set() else None

    @staticmethod
    def __predicate(ending: str) -> str:
        return (
            'processID == 0 AND senderImagePath ENDSWITH "/Sandbox" '
            f'AND eventMessage ENDSWITH "{ending}"'
        )


def _is_loss(line: str) -> bool:
    if _DROPPED in line:
        return True
    try:
        record: object = json.loads(line)
    except ValueError:
        return False
    return isinstance(record, dict) and record.get("eventType") == _LOSS_EVENT
