"""The run loop that every platform shares (doc/COMMAND_SCREENING.md §5)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import importlib
import logging
import os
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from pathlib import Path

from ._confiner import Confiner, KernelRecord, PreparedRun
from ._lists import clip_target, covers_home, is_under, resolve_path, sensitive_paths
from ._marker import SandboxMarker, end_stale_runs
from ._model import (
    Availability,
    BlockedAction,
    BlockedOperation,
    BlockSource,
    ConfinedRequest,
    ConfinedResult,
    GrantKind,
)
from ._noise import drop_lone_reads, drop_noise
from ._output import scan_output
from ._process import CommandProcess
from ._proxy import RunProxy

__all__ = ["CommandConfinement", "create_confinement"]

_log = logging.getLogger(__name__)

# The confiners have limits of their own. These two only keep a fault in one
# of them from holding a session for ever.
_PROBE_SECONDS = 60.0
_COLLECT_SECONDS = 30.0
# Linux allows 107 bytes; `/kodo-proxy-xxxxxxxx/proxy.sock` takes 31 of them.
_MAX_SOCKET_PARENT = 70

# Keep tools from blocked actions that the command does not need. npm and pip ask
# their server now and then for a newer version of themselves. uv stops when it
# cannot write to its cache, even for a script without dependencies.
_QUIET = {
    "npm_config_update_notifier": "false",
    "NO_UPDATE_NOTIFIER": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "UV_NO_CACHE": "1",
}

_NETWORK_GRANTS = frozenset({GrantKind.HOST, GrantKind.LOCAL_HOST, GrantKind.NETWORK})

_NOT_TESTED = Availability(False, reason="Kōdo has not tested the sandbox on this machine yet.")


class CommandConfinement:
    """Runs commands inside the operating system's sandbox.

    One object per server process. Several runs may be active at a time; each
    has its own proxy.
    """

    __confiner: Confiner | None
    __home: Path
    __forbidden_ports: Callable[[], frozenset[int]]
    __missing: str
    __availability: Availability
    __tested: bool
    __test: asyncio.Task[None] | None
    __runs: set[asyncio.Task[ConfinedResult]]
    __closed: bool

    def __init__(
        self,
        confiner: Confiner | None,
        *,
        home: Path,
        forbidden_ports: Callable[[], frozenset[int]],
        missing: str = "Kōdo has no sandbox for this operating system.",
    ) -> None:
        """Create the confinement without testing it. Call :meth:`start` next.

        Args:
            confiner (Confiner | None): The mechanism of this operating
                system, or ``None`` when there is none.
            home (Path): The user's home folder.
            forbidden_ports (Callable[[], frozenset[int]]): The ports of the
                Kōdo server and of the llama-server. The proxy never connects
                to them on this machine. Asked again for every request.
            missing (str): The reason to give when *confiner* is ``None``.
        """
        self.__confiner = confiner
        self.__home = home
        self.__forbidden_ports = forbidden_ports
        self.__missing = missing
        self.__availability = _NOT_TESTED
        self.__tested = False
        self.__test = None
        self.__runs = set()
        self.__closed = False

    @property
    def availability(self) -> Availability:
        """The answer of the start-up test, or "not tested yet" before it."""
        return self.__availability

    @property
    def tested(self) -> bool:
        """Whether the start-up test has given its answer."""
        return self.__tested

    async def start(self) -> Availability:
        """Test the sandbox once, and wait for the answer.

        All callers wait for the same test, which takes at most a minute. One
        that is cancelled does not stop it for the others.

        On macOS this also ends confined commands of a server that was killed.

        Returns:
            Availability: Whether commands can run confined on this host. When
            :meth:`close` came first there is no answer, and :attr:`tested`
            stays false.
        """
        if not self.__tested and not self.__closed:
            if self.__test is None:
                self.__test = asyncio.get_running_loop().create_task(self.__run_test())
            await asyncio.wait({self.__test})
        return self.__availability

    def reason_for(self, roots: Iterable[str]) -> str:
        """Why a session with these workspace roots gets no confined runs.

        Args:
            roots (Iterable[str]): The absolute paths of the workspace roots.

        Returns:
            str: One sentence for the user, or ``""`` when commands of that
            session can run confined.
        """
        if not self.__availability.available:
            return self.__availability.reason
        for root in roots:
            if covers_home(root, self.__home):
                return (
                    f"The workspace folder {clip_target(root)} contains your home folder, so the "
                    "sandbox could not protect your personal files."
                )
        return ""

    async def run(
        self,
        request: ConfinedRequest,
        on_start: Callable[[], Awaitable[None]] | None = None,
    ) -> ConfinedResult:
        """Run one command confined and report what was blocked.

        When the timeout expires, or the caller is cancelled, the whole
        process tree is killed. A cancelled call returns only after that.

        Args:
            request (ConfinedRequest): The command and what it may do.
            on_start (Callable[[], Awaitable[None]] | None): Awaited once,
                just before the command is spawned.

        Returns:
            ConfinedResult: Exit code, output, and the blocked list.

        Raises:
            RuntimeError: Confined runs are not available for this request, or
                the server shut down during the run.
            ValueError: The policy holds an ``unconfined`` grant.
            OSError: The command could not be spawned.
        """
        confiner = self.__confiner
        reason = self.reason_for(request.policy.workspace_roots)
        if self.__closed or confiner is None or reason:
            raise RuntimeError(reason or "Confined runs were stopped with the server.")
        if any(grant.kind is GrantKind.UNCONFINED for grant in request.policy.grants):
            raise ValueError("An 'unconfined' grant means a run without the sandbox.")
        run = asyncio.get_running_loop().create_task(self.__run(confiner, request, on_start))
        self.__runs.add(run)
        run.add_done_callback(self.__runs.discard)
        try:
            # Cancelling this await cancels the task and waits until its
            # clean-up is done.
            return await run
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if self.__closed and not (current is not None and current.cancelling()):
                raise RuntimeError("Confined runs were stopped with the server.") from None
            raise

    async def close(self) -> None:
        """Stop the test, kill every running command and stop the helpers of the mechanism."""
        if self.__closed:
            return
        self.__closed = True
        if self.__test is not None and not self.__test.done():
            self.__test.cancel()
            await asyncio.wait({self.__test})
        runs = tuple(self.__runs)
        for run in runs:
            run.cancel()
        await asyncio.gather(*runs, return_exceptions=True)
        if self.__confiner is not None:
            await self.__confiner.close()

    # -- one run ------------------------------------------------------------

    async def __run_test(self) -> None:
        try:
            await asyncio.to_thread(end_stale_runs)
        except Exception:
            _log.exception("The commands of an earlier server could not be ended")
        self.__availability = await self.__probe()
        self.__tested = True

    async def __probe(self) -> Availability:
        if self.__confiner is None:
            return Availability(False, reason=self.__missing)
        try:
            async with asyncio.timeout(_PROBE_SECONDS):
                return await self.__confiner.probe()
        except TimeoutError:
            return Availability(False, reason="The test of the sandbox did not finish in time.")
        except Exception:
            _log.exception("The test of the sandbox failed")
            return Availability(False, reason="The test of the sandbox failed; see the server log.")

    async def __run(
        self,
        confiner: Confiner,
        request: ConfinedRequest,
        on_start: Callable[[], Awaitable[None]] | None,
    ) -> ConfinedResult:
        proxy = RunProxy(request.policy.grants, forbidden_ports=self.__forbidden_ports)
        request = dataclasses.replace(request, forbidden_ports=self.__forbidden_ports())
        marker = SandboxMarker()
        if marker.path:
            folders = (*request.policy.scratch_dirs, marker.path)
            policy = dataclasses.replace(request.policy, scratch_dirs=folders)
            request = dataclasses.replace(request, policy=policy)
        socket_dir = ""
        prepared: PreparedRun | None = None
        process: CommandProcess | None = None
        record = KernelRecord()
        finished = False

        async def spawn(ready: PreparedRun) -> None:
            nonlocal process
            process = await CommandProcess.spawn(
                ready.argv,
                env={**_QUIET, **ready.env},
                cwd=ready.cwd or request.cwd,
                sandbox=marker,
            )

        async def clean_up() -> None:
            nonlocal record
            try:
                if process is not None:
                    await process.end(kill=not finished)
            finally:
                if prepared is not None:
                    record = await _collect(confiner, prepared)
                await proxy.close()
                marker.remove()
                if socket_dir:
                    shutil.rmtree(socket_dir, ignore_errors=True)

        try:
            if confiner.proxy_kind() == "unix":
                socket_dir = _make_socket_dir(self.__home)
                address = await proxy.start(os.path.join(socket_dir, "proxy.sock"))
            else:
                address = await proxy.start()
            prepared = await confiner.prepare(request, address)
            if on_start is not None:
                await on_start()
            # Not interrupted, because a cancellation in the middle of a spawn
            # would leave a process that nobody knows about.
            await _uninterrupted(spawn(prepared))
            assert process is not None
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(request.timeout):
                    await process.wait()
                    finished = True
        finally:
            await _uninterrupted(clean_up())
        # In a thread: the search for messages takes about half a second when
        # both streams are full.
        return await asyncio.to_thread(
            self.__result, request, prepared, process, not finished, record, proxy
        )

    def __result(
        self,
        request: ConfinedRequest,
        prepared: PreparedRun,
        process: CommandProcess,
        timed_out: bool,
        record: KernelRecord,
        proxy: RunProxy,
    ) -> ConfinedResult:
        stdout, stderr = process.stdout, process.stderr
        exit_code = None if timed_out else process.exit_code
        opened = [resolve_path(p) for p in request.policy.granted(GrantKind.READ_PATH)]
        opened += [resolve_path(p) for p in request.policy.scratch_dirs]
        sensitive = [resolve_path(p) for p in sensitive_paths(self.__home)]
        guesses: tuple[BlockedAction, ...] = ()
        failed = timed_out or exit_code != 0
        if failed:
            unreadable = (*sensitive, *sensitive_paths(self.__home), *prepared.hidden_paths)
            guesses = scan_output(stdout, stderr, request.cwd, unreadable=unreadable)
        blocked = _merge(
            drop_noise(record.blocked, self.__home),
            proxy.refused,
            _named_sensitive(request.named_paths, sensitive, opened),
            guesses,
        )
        # A command that failed although it could reach its server may have
        # failed for want of the login.
        kinds = {grant.kind for grant in request.policy.grants}
        hidden = prepared.hidden_paths
        if not failed or not kinds & _NETWORK_GRANTS:
            kept = drop_lone_reads(blocked, self.__home)
            left_out = [entry.target for entry in blocked if entry not in kept]
            hidden = tuple(dict.fromkeys((*hidden, *left_out)))
            blocked = kept
        return ConfinedResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            blocked=blocked,
            kernel_source=record.read,
            hidden_paths=hidden,
            incompatible=record.incompatible,
        )


async def _collect(confiner: Confiner, prepared: PreparedRun) -> KernelRecord:
    try:
        async with asyncio.timeout(_COLLECT_SECONDS):
            return await confiner.collect(prepared)
    except Exception:
        # The command has run, so its result is worth more than the record.
        _log.exception("confined run: the record of blocked actions could not be read")
        return KernelRecord()


async def _uninterrupted[T](work: Coroutine[object, object, T]) -> T:
    """Finish *work* even when the caller is cancelled, then pass that on."""
    task = asyncio.get_running_loop().create_task(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception:
            break  # `task.result()` below raises it
    if cancelled is not None:
        with contextlib.suppress(Exception):
            task.result()
        raise cancelled
    return task.result()


def _make_socket_dir(home: Path) -> str:
    """A new folder for the socket of one run, in a place no confined command can write.

    Another run could otherwise delete the socket, or put its own there. A Unix
    socket path must be short, so a home folder with a long path falls back to
    the temp folder.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime and os.access(runtime, os.W_OK | os.X_OK):
        return tempfile.mkdtemp(prefix="kodo-proxy-", dir=runtime)
    parent = home / ".kodo" / "confine"
    if len(os.fsencode(parent)) <= _MAX_SOCKET_PARENT:
        with contextlib.suppress(OSError):
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            return tempfile.mkdtemp(prefix="kodo-proxy-", dir=parent)
    return tempfile.mkdtemp(prefix="kodo-proxy-")


def _named_sensitive(
    named: Iterable[str], sensitive: Iterable[str], opened: Iterable[str]
) -> tuple[BlockedAction, ...]:
    places, free = tuple(sensitive), tuple(opened)
    found: list[BlockedAction] = []
    for name in named:
        path = resolve_path(name)
        if any(is_under(path, place) for place in places) and not any(
            is_under(path, folder) for folder in free
        ):
            found.append(
                BlockedAction(
                    source=BlockSource.RULES,
                    operation=BlockedOperation.FILE_READ,
                    target=clip_target(path),
                    detail="a sensitive path in the command line",
                )
            )
    return tuple(found)


def _merge(*sources: Iterable[BlockedAction]) -> tuple[BlockedAction, ...]:
    """One list, the most reliable source first, each action once."""
    merged: dict[tuple[BlockedOperation, str], BlockedAction] = {}
    for source in sources:
        for entry in source:
            target = entry.target
            if os.path.isabs(target):
                target = resolve_path(target)
            merged.setdefault((entry.operation, target), entry)
    return tuple(merged.values())


_CONFINERS = {
    "darwin": ("._macos", "MacConfiner"),
    "linux": ("._linux", "LinuxConfiner"),
    "win32": ("._windows", "WindowsConfiner"),
}


def create_confinement(
    home: Path, forbidden_ports: Callable[[], frozenset[int]]
) -> CommandConfinement:
    """Create the confinement for this operating system.

    Args:
        home (Path): The user's home folder.
        forbidden_ports (Callable[[], frozenset[int]]): The ports of the Kōdo
            server and of the llama-server.

    Returns:
        CommandConfinement: Not tested yet. On a system without a mechanism
        its test answers "not available" with the reason.
    """
    confiner: Confiner | None = None
    missing = f"Kōdo has no sandbox for this operating system ({sys.platform})."
    module_name, class_name = _CONFINERS.get(sys.platform, ("", ""))
    if module_name:
        try:
            module = importlib.import_module(module_name, __package__)
            confiner = getattr(module, class_name)(home=home)
        except ModuleNotFoundError:
            _log.info("There is no %s in this build", class_name)
        except Exception:
            _log.exception("%s could not be created", class_name)
            missing = "The sandbox of this system could not be set up; see the server log."
    return CommandConfinement(confiner, home=home, forbidden_ports=forbidden_ports, missing=missing)
