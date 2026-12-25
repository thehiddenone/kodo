"""Confined runs on macOS with ``sandbox-exec`` (doc/COMMAND_SCREENING.md §5.2)."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path

from ._confiner import KernelRecord, PreparedRun, ProxyAddress
from ._lists import (
    clip_target,
    covers_home,
    is_under,
    protected_places,
    resolve_path,
    sensitive_paths,
    startup_paths,
)
from ._model import (
    Availability,
    BlockedAction,
    BlockedOperation,
    BlockSource,
    ConfinedRequest,
    ConfinePolicy,
    GrantKind,
)
from ._oslog import KernelEvent, KernelLog

__all__ = ["MacConfiner"]

_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_MECHANISM = "sandbox-exec"
_NESTED_EXIT_CODE = 71
_PROBE_SECONDS = 10.0

# How long the log stays reliable after the last check, how long one line may
# take, when a check has failed, and when to try again (see ``__wake_log``).
_AWAKE_SECONDS = 1.0
_LINE_SECONDS = 0.03
_WAKE_SECONDS = 1.0
_WAKE_PAUSE_SECONDS = 60.0

# Ways out of the sandbox that need neither a file write nor a connection.
_ESCAPES = (
    "appleevent-send",
    "file-mount",
    "job-creation",
    "lsopen",
    "mach-priv-task-port",
    "process-info-setcontrol",
    "user-preference-write",
)

_DEVICES = (
    '(literal "/dev/null") (literal "/dev/zero") (literal "/dev/stdout") (literal "/dev/stderr")',
    '(literal "/dev/tty") (literal "/dev/dtracehelper") (regex #"^/dev/ttys[0-9]+$")',
)

# _CS_DARWIN_USER_TEMP_DIR and _CS_DARWIN_USER_CACHE_DIR; Python has no names for them.
_USER_FOLDER_CONFSTR = (65537, 65538)

_NAME_LOOKUP_SOCKET = "/private/var/run/mDNSResponder"
_PORT = re.compile(r"(?:remote|local):.*:(\d+)")
_RECEIVER = re.compile(r"\[(.+\(\d+\))\]")


class _Profile:
    """Collects rules and the ``-D`` parameters they refer to."""

    __tag: str
    __rules: list[str]
    __params: dict[str, str]

    def __init__(self, tag: str) -> None:
        self.__tag = tag
        self.__rules = ["(version 1)", "(allow default)"]
        self.__params = {}

    def allow(self, operations: str, *filters: str) -> None:
        if filters:
            self.__rules.append(f"(allow {operations} {' '.join(filters)})")

    def deny(self, operations: str, *filters: str) -> None:
        """Deny *operations* for *filters*; nothing when there are none."""
        if filters:
            self.__rules.append(
                f'(deny {operations} {" ".join(filters)} (with message "{self.__tag}"))'
            )

    def deny_all(self, operations: str) -> None:
        self.__rules.append(f'(deny {operations} (with message "{self.__tag}"))')

    def subpath(self, path: str) -> str:
        return f"(subpath {self.__param(path)})"

    def literal(self, path: str) -> str:
        return f"(literal {self.__param(path)})"

    def argv(self, command: tuple[str, ...]) -> tuple[str, ...]:
        definitions = tuple(f"-D{name}={path}" for path, name in self.__params.items())
        profile = "\n".join(self.__rules)
        return (_SANDBOX_EXEC, "-p", profile, *definitions, "--", *command)

    def __param(self, path: str) -> str:
        # A path never becomes profile text: it may hold quotes or brackets.
        name = self.__params.setdefault(path, f"P{len(self.__params)}")
        return f'(param "{name}")'


def _spellings(path: str) -> tuple[str, ...]:
    # The place itself and what it points to: a symlinked ``~/.zshrc`` must be
    # neither replaced nor written through.
    parent, name = os.path.split(os.path.normpath(path))
    return tuple(dict.fromkeys((os.path.join(resolve_path(parent), name), resolve_path(path))))


def _all_spellings(paths: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(real for path in paths for real in _spellings(path)))


def _inside_any(path: str, parents: tuple[str, ...]) -> bool:
    return any(is_under(path, parent) for parent in parents)


def _ancestors(path: str, top: str) -> tuple[str, ...]:
    """The folders between *path* and *top*, *top* included, *path* not."""
    found: list[str] = []
    current = os.path.dirname(path)
    while is_under(current, top):
        found.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return tuple(found)


class MacConfiner:
    """Runs commands under a generated ``sandbox-exec`` profile.

    The profile permits by default and denies what the policy blocks. Blocked
    actions are read back from the system log.
    """

    __home: Path
    __log: KernelLog
    __woken: float
    __next_wake: float
    __wake_pause: float
    __unreliable: set[str]

    def __init__(self, home: Path, *, wake_pause: float = _WAKE_PAUSE_SECONDS) -> None:
        """Prepare the confiner; no process is started yet.

        Args:
            home (Path): The user's home folder.
            wake_pause (float): Seconds before the check of the log is tried
                again after it failed.
        """
        self.__home = home
        self.__log = KernelLog()
        self.__woken = float("-inf")
        self.__next_wake = float("-inf")
        self.__wake_pause = wake_pause
        self.__unreliable = set()

    def proxy_kind(self) -> str:
        """How the mechanism reaches the proxy.

        Returns:
            str: Always ``"tcp"``.
        """
        return "tcp"

    async def probe(self) -> Availability:
        """Test whether commands can run confined on this host.

        Returns:
            Availability: The answer, with a reason a user can read.
        """
        if not os.access(_SANDBOX_EXEC, os.X_OK):
            return Availability(False, reason=f"{_SANDBOX_EXEC} is missing on this Mac.")
        plain = (_SANDBOX_EXEC, "-p", "(version 1) (allow default)", "/usr/bin/true")
        code, _ = await _run_quietly(plain)
        if code == _NESTED_EXIT_CODE:
            return Availability(
                False,
                reason="The Kōdo server already runs inside a sandbox, "
                "and macOS does not start a second one there.",
            )
        if code != 0:
            return Availability(False, reason="sandbox-exec does not start on this Mac.")

        roots = (tempfile.gettempdir(),)
        policy = ConfinePolicy(workspace_roots=roots, scratch_dirs=roots)
        request = ConfinedRequest("echo ok", roots[0], _PROBE_SECONDS, policy)
        try:
            prepared = await self.prepare(request, ProxyAddress(port=1))
            separator = prepared.argv.index("--") + 1
            true_code, _ = await _run_quietly((*prepared.argv[:separator], "/usr/bin/true"))
            echo_code, output = await _run_quietly(prepared.argv)
            record = await self.collect(prepared)
        except OSError as error:
            return Availability(False, reason=f"A test command could not be started: {error}.")
        if true_code != 0 or echo_code != 0 or output.strip() != b"ok":
            return Availability(
                False, reason="A test command failed under the sandbox profile Kōdo uses on macOS."
            )
        return Availability(True, mechanism=_MECHANISM, kernel_source=record.read)

    async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
        """Turn *request* into a ``sandbox-exec`` command line.

        Args:
            request (ConfinedRequest): The command and its policy.
            proxy (ProxyAddress): The port of the proxy of this run.

        Returns:
            PreparedRun: What to spawn. ``hidden_paths`` is filled only when
                the log cannot be read, because otherwise a blocked read is in
                the record of the run.
        """
        reliable = await self.__wake_log()
        tag = await self.__log.open()
        if not reliable:
            self.__unreliable.add(tag)
        policy = request.policy
        proxied = proxy.port > 0 and not policy.granted(GrantKind.NETWORK)
        env = _proxy_variables(proxy.port) if proxied else {}
        profile = self.__profile(policy, proxy.port, request.forbidden_ports, tag)
        hidden = () if reliable else self.__hidden(policy)
        return PreparedRun(
            argv=profile.argv(("/bin/sh", "-c", request.command)),
            env=env,
            cwd=request.cwd,
            token=tag,
            hidden_paths=hidden,
        )

    async def collect(self, prepared: PreparedRun) -> KernelRecord:
        """Read what the log says about the run.

        Args:
            prepared (PreparedRun): What :meth:`prepare` returned.

        Returns:
            KernelRecord: The record; ``read=False`` when the log could not be
                read completely, or when the check before the run failed. In
                the second case it still holds what was found.
        """
        tag = prepared.token
        reliable = tag not in self.__unreliable
        self.__unreliable.discard(tag)
        try:
            await self.__write_marker(tag, "/usr/bin/touch")
            events = await self.__log.read(tag)
        finally:
            self.__log.release(tag)
        if events is None:
            return KernelRecord()
        entries = map(_blocked_action, events)
        return KernelRecord(read=reliable, blocked=tuple(dict.fromkeys(entries)))

    async def close(self) -> None:
        """Stop the log reader."""
        await self.__log.close()

    # ------------------------------------------------------------------
    # The profile
    # ------------------------------------------------------------------

    def __profile(
        self, policy: ConfinePolicy, port: int, forbidden: frozenset[int], tag: str
    ) -> _Profile:
        profile = _Profile(tag)
        roots = _all_spellings(policy.workspace_roots)
        scratch = _all_spellings(policy.scratch_dirs)
        sensitive = _all_spellings(sensitive_paths(self.__home))
        startup = _all_spellings(self.__startup_paths(roots))

        # macOS starts no setuid program in a sandbox. ``ps`` is the one such
        # program that ordinary scripts use, and it only prints.
        profile.allow("process-exec (with no-sandbox)", '(literal "/bin/ps")')
        profile.deny_all("signal")
        profile.allow("signal", "(target same-sandbox)")
        profile.deny_all(" ".join(_ESCAPES))
        # Node and rustup set this for themselves at every start.
        profile.allow("mach-priv-task-port process-info-setcontrol", "(target same-sandbox)")

        if policy.granted(GrantKind.NETWORK):
            # Whoever reaches the Kōdo server can answer a permission prompt.
            # ``localhost`` would leave out the spelling ``::ffff:127.0.0.1``.
            ports = (f'(remote ip "*:{number}")' for number in sorted(forbidden))
            profile.deny("network-outbound", *ports)
        else:
            profile.deny_all("network*")
            # Libraries bind a loopback port only to see whether IPv6 works.
            # Without ``network-inbound`` nobody can connect to it.
            profile.allow("network-bind", '(local tcp "localhost:*")')
            if port > 0:
                profile.allow("network-outbound", f'(remote ip "localhost:{port}")')
            for path in _all_spellings(policy.granted(GrantKind.SOCKET)):
                profile.allow("network-outbound", profile.literal(path))

        profile.deny("file-read*", *map(profile.subpath, sensitive))
        # The names are no secret, and ``ls -l ~`` looks at each of them.
        profile.allow("file-read-metadata", *map(profile.literal, sensitive))
        # A shell looks for each program in every folder on PATH, and Docker
        # Desktop puts one below ``~/.docker``.
        on_path = tuple(entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry)
        granted = self.__granted_paths(policy, GrantKind.READ_PATH)
        readable = scratch + granted + _all_spellings(tuple(filter(os.path.isabs, on_path)))
        for path in readable:
            for closed in sensitive:
                if is_under(path, closed):
                    profile.allow("file-read*", profile.subpath(path))
                    # Resolving a path looks at every folder on the way.
                    on_the_way = _ancestors(path, closed)
                    profile.allow("file-read-metadata", *map(profile.literal, on_the_way))

        granted = self.__granted_paths(policy, GrantKind.WRITE_PATH)
        writable = tuple(dict.fromkeys(roots + scratch + _user_folders() + granted))
        listed = tuple(dict.fromkeys(startup + sensitive))
        profile.deny_all("file-write*")
        profile.allow("file-write*", *map(profile.subpath, writable), *_DEVICES)
        profile.deny("file-write*", *map(profile.subpath, listed))
        reopened = tuple(path for path in scratch + granted if _inside_any(path, listed))
        profile.allow("file-write*", *map(profile.subpath, reopened))

        # From here on denies only, apart from what was granted by name: a
        # later permission would reopen a protected place.
        places = _all_spellings(tuple(p for root in roots for p in protected_places(root)))
        profile.deny("file-write*", *map(profile.subpath, places))
        inside = tuple(path for path in granted if _inside_any(path, places))
        profile.allow("file-write*", *map(profile.subpath, inside))
        # Whoever can rename a folder above a protected place can move the
        # place away, change it, and move it back.
        fixed = dict.fromkeys(roots)
        for path in (*roots, *places, *listed):
            for area in writable:
                if is_under(path, area):
                    fixed.update(dict.fromkeys(_ancestors(path, area)))
        profile.deny(
            "file-write-create file-write-data file-write-unlink", *map(profile.literal, fixed)
        )
        profile.deny("system-fcntl", "(fcntl-command 80 110)")
        return profile

    def __granted_paths(self, policy: ConfinePolicy, kind: GrantKind) -> tuple[str, ...]:
        # Nobody can grant a path in Kōdo's own folder (§6.3).
        kodo = resolve_path(str(self.__home / ".kodo"))
        paths = _all_spellings(policy.granted(kind))
        return tuple(path for path in paths if not is_under(path, kodo))

    def __startup_paths(self, roots: tuple[str, ...]) -> tuple[str, ...]:
        # A folder on PATH that belongs to the workspace (``.venv/bin``) stays
        # writable, and one that holds the workspace cannot be closed at all.
        fixed = startup_paths(self.__home)
        listed = startup_paths(self.__home, os.environ.get("PATH", ""))
        return tuple(
            path
            for path in listed
            if path in fixed
            or not (
                covers_home(path, self.__home)
                or _inside_any(resolve_path(path), roots)
                or any(is_under(root, resolve_path(path)) for root in roots)
            )
        )

    def __hidden(self, policy: ConfinePolicy) -> tuple[str, ...]:
        opened = policy.granted(GrantKind.READ_PATH)
        return tuple(
            path
            for path in sensitive_paths(self.__home)
            if os.path.lexists(path) and not _inside_any(path, opened)
        )

    async def __wake_log(self) -> bool:
        """Wait until blocked actions of third-party programs reach the log.

        After some seconds without one, macOS often leaves the first of them
        out for up to half a second. Programs that come with macOS are not
        affected, so the test uses the interpreter this server runs on.

        Returns:
            bool: Whether such an action was seen in the log just now.
        """
        started = time.monotonic()
        if started - self.__woken < _AWAKE_SECONDS:
            return True
        if started < self.__next_wake:
            return False
        while time.monotonic() - started < _WAKE_SECONDS:
            tag = await self.__log.open()
            try:
                if not self.__log.streaming or not sys.executable:
                    return False
                code = "import sys; open(sys.argv[1], 'w')"
                await self.__write_marker(tag, sys.executable, "-I", "-S", "-c", code)
                if await self.__log.marked(tag, _LINE_SECONDS):
                    self.__woken = time.monotonic()
                    return True
            finally:
                self.__log.release(tag)
        self.__next_wake = time.monotonic() + self.__wake_pause
        return False

    async def __write_marker(self, tag: str, *writer: str) -> None:
        # The server may write to its temp folder, so only the sandbox can be
        # the reason that this write fails, and then it is logged.
        target = os.path.join(resolve_path(tempfile.gettempdir()), tag)
        profile = _Profile(tag)
        profile.deny_all("file-write*")
        profile.allow("file-write*", *_DEVICES)
        with suppress(OSError):
            await _run_quietly(profile.argv((*writer, target)))


def _user_folders() -> tuple[str, ...]:
    # The per-user temp and cache folders of macOS. ``xcrun`` and ``clang``
    # use them whatever TMPDIR says, and compiling fails without the cache.
    if sys.platform != "darwin":
        return ()
    found: list[str] = []
    for name in _USER_FOLDER_CONFSTR:
        with suppress(ValueError, OSError):
            folder = os.confstr(name)
            if folder:
                found.append(resolve_path(folder))
    return tuple(found)


def _proxy_variables(port: int) -> dict[str, str]:
    url = f"http://127.0.0.1:{port}"
    env: dict[str, str] = {}
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env[name] = env[name.lower()] = url
    # A request to a local server goes through the proxy too, so that it is
    # recorded with its host and port and the user can permit it.
    env["NO_PROXY"] = env["no_proxy"] = ""
    env["NODE_USE_ENV_PROXY"] = "1"
    return env


def _blocked_action(event: KernelEvent) -> BlockedAction:
    operation, target = _translate(event.operation, event.target)
    return BlockedAction(
        source=BlockSource.KERNEL,
        operation=operation,
        target=clip_target(target),
        program=clip_target(event.program),
        detail=event.operation,
    )


def _translate(operation: str, target: str) -> tuple[BlockedOperation, str]:
    if operation.startswith("file-write"):
        return BlockedOperation.FILE_WRITE, target
    if operation.startswith("file-read"):
        return BlockedOperation.FILE_READ, target
    if operation.startswith("network"):
        if target == _NAME_LOOKUP_SOCKET:
            return BlockedOperation.NAME_LOOKUP, ""
        port = _PORT.fullmatch(target)
        return BlockedOperation.NETWORK, f"port {port[1]}" if port else target
    if operation == "signal":
        receiver = _RECEIVER.search(target)
        return BlockedOperation.SIGNAL, receiver[1] if receiver else target
    return BlockedOperation.OTHER, target


async def _run_quietly(argv: tuple[str, ...]) -> tuple[int, bytes]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), _PROBE_SECONDS)
    except TimeoutError:
        return -1, b""
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    return process.returncode or 0, output
