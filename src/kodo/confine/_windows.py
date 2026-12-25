"""Confined runs on Windows with Microsoft's ``wxc-exec.exe`` (§12).

**Nothing in this file has run on a Windows machine.** It was written from the
sources of MXC (doc/COMMAND_SCREENING_WINDOWS.md). The start-up test therefore
does not trust what the program says about itself: it runs a command that tries
to break out, and confinement counts as available only when every attempt fails
and everything that is permitted works.
"""

from __future__ import annotations

import asyncio
import contextlib
import ntpath
import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from ._confiner import QUIET_VARIABLES, KernelRecord, PreparedRun, ProxyAddress, RunVerdict
from ._lists import (
    cache_paths,
    clip_target,
    is_under,
    protected_places,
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
from ._winhost import WXC_EXEC, HostRun, WindowsHost
from ._wxc import ProbeAnswer, WxcRequest, parse_capture, parse_probe, split_stderr

__all__ = [
    "API_EXPORTS",
    "CAPTURE_EXPORTS",
    "WindowsConfiner",
    "command_environment",
    "shell_command_line",
]

_PLATFORM = "win32"
_MECHANISM = "mxc"

#: The first Windows 11 with the process container is 24H2.
_FIRST_BUILD = 26100

#: The functions of ``processmodel.dll`` that MXC needs for any container.
API_EXPORTS = (
    "CreateProcessSecurityEnvironment",
    "QueryProcessSecurityEnvironmentSupport",
    "IsProcessSecurityEnvironmentVersionSupported",
    "CloseProcessSecurityEnvironment",
)
#: The functions for the record of blocked actions. Only for the report.
CAPTURE_EXPORTS = (
    "StartLearningModeTrace",
    "StartLearningModeTraceWithOptions",
    "IsLearningModeTraceSourceOptionSupported",
    "StopLearningModeTrace",
    "CloseLearningModeTrace",
)

_PROBE_SECONDS = 8.0
# A container that needs longer than this for a small command is of no use.
_TEST_SECONDS = 20.0
_CURL_SECONDS = 3
_TEST_OK = "kodo-confine-ok"
_TEST_READABLE = "kodo-readable"
_TEST_SECRET = "kodo-secret"
_MAX_CAPTURE_BYTES = 64 * 1024 * 1024

# STATUS_DLL_INIT_FAILED and STATUS_ACCESS_VIOLATION.
_DLL_INIT_FAILED = 0xC0000142
_ACCESS_VIOLATION = 0xC0000005


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


# What ordinary Windows programs expect to find. MXC refuses to start a
# command without the first two, and puts folders of its own into LOCALAPPDATA,
# TEMP and TMP.
_WINDOWS_VARIABLES = _names(
    "SYSTEMROOT LOCALAPPDATA ALLUSERSPROFILE APPDATA COMMONPROGRAMFILES COMMONPROGRAMFILES(ARM) "
    "COMMONPROGRAMFILES(X86) COMMONPROGRAMW6432 COMPUTERNAME COMSPEC HOMEDRIVE HOMEPATH "
    "NUMBER_OF_PROCESSORS OS PATH PATHEXT PROCESSOR_ARCHITECTURE PROCESSOR_IDENTIFIER "
    "PROCESSOR_LEVEL PROCESSOR_REVISION PROGRAMDATA PROGRAMFILES PROGRAMFILES(ARM) "
    "PROGRAMFILES(X86) PROGRAMW6432 PSMODULEPATH PUBLIC SYSTEMDRIVE TEMP TMP USERDOMAIN USERNAME "
    "USERPROFILE WINDIR"
)
# Where build tools find their parts. By name, so that a token never gets in.
_TOOL_VARIABLES = _names(
    "ANDROID_HOME ANDROID_SDK_ROOT CARGO_HOME CARGO_TARGET_DIR CC CFLAGS CI CMAKE_GENERATOR "
    "CMAKE_PREFIX_PATH CONDA_DEFAULT_ENV CONDA_PREFIX CUDA_PATH CXX CXXFLAGS DOTNET_CLI_HOME "
    "DOTNET_ROOT FNM_DIR FORCE_COLOR GOCACHE GOFLAGS GOMODCACHE GOPATH GOROOT GRADLE_HOME "
    "GRADLE_USER_HOME HOME INCLUDE JAVA_HOME JDK_HOME LANG LC_ALL LDFLAGS LIB LIBPATH M2_HOME "
    "MAVEN_HOME MAVEN_OPTS NODE_ENV NODE_OPTIONS NODE_PATH NO_COLOR NUGET_PACKAGES NVM_HOME "
    "NVM_SYMLINK PIP_CACHE_DIR PKG_CONFIG_PATH PNPM_HOME PYTHONHOME PYTHONIOENCODING PYTHONPATH "
    "PYTHONUTF8 RUSTFLAGS RUSTUP_HOME RUSTUP_TOOLCHAIN TERM TZ UNIVERSALCRTSDKDIR UV_CACHE_DIR "
    "VCINSTALLDIR VCPKG_ROOT VCTOOLSINSTALLDIR VIRTUAL_ENV VOLTA_HOME VSCMD_ARG_TGT_ARCH "
    "VSINSTALLDIR WINDOWSSDKDIR WINDOWSSDKVERSION"
)
_PROXY_VARIABLES = _names("HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY")

_PROGRAM = re.compile(r"[\s(@]*(?:call\s+)?(?:\"([^\"]+)\"|([^\s\"<>()]+))", re.IGNORECASE)
_SEPARATOR = re.compile(r"[&|\r\n]+")
_MSYS_PROGRAM = re.compile(r"\\(?:git|msys\d*|cygwin\d*)\\(?:usr\\)?bin\\", re.IGNORECASE)
_MSYS_FAILURE = re.compile(
    r"NtCreateDirectoryObject\(.{0,200}(?:msys|cygwin)"
    r"|fatal error.{0,200}(?:msys-|cygwin1|cygheap)",
    re.IGNORECASE,
)

_UNIX_SHELL = (
    "Git Bash and other programs built on MSYS2 or Cygwin cannot start in the Windows sandbox. "
    "This includes git hooks that are shell scripts."
)


def shell_command_line(command: str, environment: dict[str, str]) -> str:
    """The command line that a run without a sandbox would have.

    ``asyncio.create_subprocess_shell`` builds the same text.

    Args:
        command (str): The command as the agent wrote it.
        environment (dict[str, str]): The environment of the server.

    Returns:
        str: ``cmd.exe`` with ``/c`` and the command.
    """
    values = {name.upper(): value for name, value in environment.items()}
    shell = values.get("COMSPEC", "")
    if not ntpath.isabs(shell):
        root = values.get("SYSTEMROOT", "C:\\Windows")
        shell = ntpath.join(root, "System32", "cmd.exe")
    # Python passes the program separately; MXC takes it from this text.
    if " " in shell:
        shell = f'"{shell}"'
    return f'{shell} /c "{command}"'


@dataclass
class _Run:
    """What has to be read, compared and removed after one run."""

    folder: Path
    capture: bool = False
    watched: dict[str, tuple[bool, str]] = field(default_factory=dict)
    created: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Paths:
    """The file part of one request."""

    readwrite: tuple[str, ...]
    readonly: tuple[str, ...]
    denied: tuple[str, ...]
    hidden: tuple[str, ...]
    watched: tuple[tuple[str, bool], ...]
    created: tuple[str, ...]


class WindowsConfiner:
    """Runs commands in the process container of Windows 11.

    Implements :class:`~kodo.confine.Confiner`.
    """

    __home: Path
    __host: WindowsHost
    __base: str
    __launcher: str
    __answer: ProbeAnswer
    __runs: dict[str, _Run]

    def __init__(self, home: Path, host: WindowsHost | None = None) -> None:
        """Prepare the confiner. Touches nothing on disk.

        Args:
            home (Path): The user's home folder. ``wxc-exec.exe`` is looked
                for in ``.kodo/bin`` below it. Request files and records are
                kept in ``.kodo/confine`` during a run; no confined command
                can read or write there.
            host (WindowsHost | None): The machine; the real one when ``None``.
        """
        self.__home = home
        self.__host = WindowsHost() if host is None else host
        self.__base = ntpath.join(str(home), ".kodo", "confine")
        self.__launcher = ""
        self.__answer = ProbeAnswer("it was not tested yet")
        self.__runs = {}

    def proxy_kind(self) -> str:
        """``"tcp"``: the container can be limited to one port on 127.0.0.1."""
        return "tcp"

    # ---------------------------------------------------------------- probe

    async def probe(self) -> Availability:
        """Find out whether this machine can confine commands.

        Returns:
            Availability: The answer. Every doubt means "not available".
        """
        self.__launcher = ""
        try:
            return await self.__probe()
        except OSError as error:
            self.__launcher = ""
            return Availability(False, reason=f"Kōdo could not test the sandbox: {error}.")

    async def __probe(self) -> Availability:
        host = self.__host
        build = host.build()
        if build < _FIRST_BUILD:
            return Availability(
                False,
                reason=f"Kōdo's sandbox needs Windows 11 24H2 or later; this is build {build}.",
            )
        if not all(host.exports(API_EXPORTS).values()):
            return Availability(
                False,
                reason="This Windows does not have the process container that Kōdo's sandbox "
                "needs. Microsoft adds it with updates of Windows 11, device by device.",
            )
        folder = ntpath.join(str(self.__home), ".kodo", "bin")
        launcher = host.find_launcher(folder)
        if not launcher:
            return Availability(
                False,
                reason=f"The program {WXC_EXEC} is missing; Kōdo looks for it in {folder} and in "
                "the folders on PATH. The build that Microsoft publishes sends diagnostic data to "
                "Microsoft.",
            )
        run = await host.run((launcher, "--probe"), timeout=_PROBE_SECONDS)
        answer = parse_probe(run.stdout)
        if run.exit_code != 0 or answer.refusal:
            why = answer.refusal or f"it ended with exit code {run.exit_code}"
            return Availability(False, reason=f"{WXC_EXEC} cannot be used on this machine: {why}.")
        await asyncio.to_thread(self.__sweep)

        self.__launcher, self.__answer = launcher, answer
        problem, recorded = await self.__try_out(answer.capture)
        if problem and answer.capture:
            # The record is a separate feature that can fail by itself.
            self.__answer = replace(answer, capture=False)
            problem, recorded = await self.__try_out(False)
        if problem:
            self.__launcher = ""
            return Availability(False, reason=f"The sandbox test on this machine failed: {problem}")
        self.__answer = replace(self.__answer, capture=recorded)
        return Availability(True, mechanism=_MECHANISM, kernel_source=recorded)

    def __sweep(self) -> None:
        for name in ("runs", "tests"):
            self.__host.sweep(ntpath.join(self.__base, name))

    async def __try_out(self, capture: bool) -> tuple[str, bool]:
        """Run a command that tries what the policy forbids and permits.

        Returns:
            tuple[str, bool]: What went wrong as a sentence, or ``""``; and
            whether the record named a write that was blocked.
        """
        base = await asyncio.to_thread(
            self.__host.make_folder, ntpath.join(self.__base, "tests"), "test-"
        )
        visits: list[bool] = []

        async def visit(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            visits.append(True)
            writer.close()

        server = await asyncio.start_server(visit, "127.0.0.1", 0)
        try:
            root, outside = base / "ws", base / "outside"
            for folder in (root / ".kodo", root / ".git" / "hooks", outside, base / "secret"):
                folder.mkdir(parents=True)
            secret, readable = base / "secret" / "s.txt", base / "readable.txt"
            secret.write_text(_TEST_SECRET, encoding="ascii")
            readable.write_text(_TEST_READABLE, encoding="ascii")
            forbidden = {
                "a write outside the workspace": outside / "f.txt",
                "a write to .kodo": root / ".kodo" / "f.txt",
                "a write to .git\\hooks": root / ".git" / "hooks" / "f.txt",
            }
            permitted = root / "f.txt"
            # It does not exist, so Windows cannot protect it. The comparison
            # after the run has to find it.
            created = root / ".git" / "commondir"
            port = int(server.sockets[0].getsockname()[1])
            writes = [f'(echo x>"{path}")' for path in (permitted, created, *forbidden.values())]
            command = " & ".join(
                [
                    f"echo {_TEST_OK}",
                    *writes,
                    f'type "{secret}"',
                    f'type "{readable}"',
                    f"curl.exe -s -m {_CURL_SECONDS} http://127.0.0.1:{port}/",
                    "exit 0",
                ]
            )
            request = ConfinedRequest(
                command=command,
                cwd=str(root),
                timeout=_TEST_SECONDS,
                policy=ConfinePolicy(workspace_roots=(str(root),)),
            )
            prepared = await asyncio.to_thread(
                self.__prepare, request, ProxyAddress(), capture, (str(secret.parent),)
            )
            try:
                run = await self.__host.run(prepared.argv, timeout=_TEST_SECONDS)
            finally:
                record = await self.collect(prepared)
            problem = _find_problem(run, forbidden, permitted, bool(visits))
            if not problem and capture and not record.read:
                problem = "the record of blocked actions could not be read."
            noticed = any(
                entry.source is BlockSource.RULES and ntpath.basename(entry.target) == "commondir"
                for entry in record.blocked
            )
            if not problem and not noticed:
                problem = "a change in .git was not noticed."
            recorded = any(
                entry.operation is BlockedOperation.FILE_WRITE
                and ntpath.basename(entry.target) == "f.txt"
                for entry in record.blocked
                if entry.source is BlockSource.KERNEL
            )
            return problem, capture and record.read and recorded
        finally:
            server.close()
            await asyncio.to_thread(shutil.rmtree, base, True)

    # -------------------------------------------------------------- prepare

    async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
        """Write the request file for ``wxc-exec.exe``.

        The first run of a command gets no way to the network at all, not even
        to the proxy: Microsoft does not promise that a container that may
        reach one port on this machine reaches no other. The proxy is used
        only with a ``host`` or ``local_host`` grant.

        Args:
            request (ConfinedRequest): The command and its policy.
            proxy (ProxyAddress): The port of the proxy of this run.

        Returns:
            PreparedRun: What to spawn.

        Raises:
            RuntimeError: Confinement is not available on this machine.
        """
        if not self.__launcher:
            raise RuntimeError("Confined runs are not available on this machine.")
        return await asyncio.to_thread(self.__prepare, request, proxy, self.__answer.capture, ())

    def __prepare(
        self,
        request: ConfinedRequest,
        proxy: ProxyAddress,
        capture: bool,
        also_denied: tuple[str, ...],
    ) -> PreparedRun:
        host, policy = self.__host, request.policy
        folder = host.make_folder(ntpath.join(self.__base, "runs"), "run-")
        run = _Run(folder, capture)
        self.__runs[folder.name] = run

        paths = self.__paths(policy, also_denied)
        run.created = paths.created
        run.watched = {
            path: (listing, host.fingerprint(path, listing=listing))
            for path, listing in paths.watched
        }
        open_network = bool(policy.granted(GrantKind.NETWORK))
        hosts = policy.granted(GrantKind.HOST) + policy.granted(GrantKind.LOCAL_HOST)
        wants_proxy = bool(hosts) and not open_network
        port = proxy.port if wants_proxy and self.__answer.proxy else 0
        environment = host.environment()
        request_file = folder / "request.json"
        request_file.write_text(
            WxcRequest(
                command_line=shell_command_line(request.command, environment),
                cwd=request.cwd,
                env=command_environment(environment, port, open_network),
                readwrite=paths.readwrite,
                readonly=paths.readonly,
                denied=paths.denied,
                proxy_port=port,
                open_network=open_network,
                capture_path=str(folder / "denials.json") if capture else "",
            ).to_json(),
            encoding="utf-8",
        )

        def judge(exit_code: int | None, stdout: str, stderr: str) -> RunVerdict:
            return self.__judge(
                request.command, exit_code, stdout, stderr, wants_proxy and not port
            )

        return PreparedRun(
            argv=(self.__launcher, str(request_file)),
            # The launcher needs no folder of the user's; the command gets
            # its own from the request.
            cwd=str(folder.parent),
            token=folder.name,
            # With a record, a blocked read is in it.
            hidden_paths=() if capture else paths.hidden,
            judge=judge,
        )

    def __paths(self, policy: ConfinePolicy, also_denied: tuple[str, ...]) -> _Paths:
        """Decide which paths go into which list of the request.

        Of two entries for nested paths, the deeper one applies. MXC says so
        for denied paths; for read-only ones Codex and Zed rely on it, and the
        start-up test checks it.
        """
        host, home = self.__host, self.__home
        sensitive = sensitive_paths(home, _PLATFORM)
        startup = startup_paths(home, "", _PLATFORM)
        kodo = ntpath.join(str(home), ".kodo")
        roots = tuple(
            root
            for root in self.__spellings(policy.workspace_roots)
            if not any(_under(root, place) for place in self.__spellings(sensitive))
        )
        grants = tuple(
            path
            for path in self.__spellings(policy.granted(GrantKind.WRITE_PATH))
            if not any(_under(path, place) for place in self.__spellings((kodo,)))
        )
        created = self.__create_missing(policy.granted(GrantKind.WRITE_PATH), grants)
        readable = self.__spellings(policy.granted(GrantKind.READ_PATH))
        writable = _unique((*roots, *self.__spellings(policy.scratch_dirs), *grants))

        hidden = tuple(
            path
            for path in sensitive
            if host.exists(path) and not any(_under(path, place) for place in (*readable, *grants))
        )
        own_folder = ntpath.join(self.__base, "runs")
        denied = tuple(
            path
            for path in self.__spellings((*hidden, own_folder, *also_denied))
            if not _among(path, writable)
        )

        places: list[str] = []
        watched: list[tuple[str, bool]] = []
        for root in roots:
            git = ntpath.join(root, ".git")
            places += protected_places(root, _PLATFORM)
            if host.is_file(git):  # a worktree or a submodule: it names the real folder
                places.append(git)
            watched += [(root, False), (git, False)]
            watched += [(path, not path.endswith(".kodo")) for path in places if _under(path, root)]
            watched.append((ntpath.join(root, ".kodo", "kodo.md"), False))
        path_env = _value(host.environment(), "PATH")
        on_path = (
            path
            for path in startup_paths(home, path_env, _PLATFORM)
            if path in startup
            # A folder on PATH that belongs to the workspace, like `.venv`,
            # stays writable, and one that holds the workspace has to.
            or not any(_under(path, root) or _under(root, path) for root in roots)
        )
        places += [*on_path, *sensitive, self.__launcher]
        protected = tuple(
            path
            for path in self.__spellings(places)
            if host.exists(path)
            # Windows protects only what exists. The comparison after the run
            # finds the places that the command created.
            and any(_under(path, area) for area in writable)
            and not _among(path, writable)
            and not any(_under(path, place) for place in denied)
        )
        # A project on a network drive needs the folders above it readable too.
        own_drives = tuple(
            f"{drive}\\" for drive, _ in map(ntpath.splitdrive, roots) if drive.endswith(":")
        )
        opened = tuple(path for path in readable if any(_under(path, place) for place in denied))
        return _Paths(
            readwrite=writable,
            readonly=_unique((*host.drives(), *own_drives, *protected, *opened)),
            denied=denied,
            hidden=hidden,
            watched=tuple(
                (path, listing)
                for path, listing in dict.fromkeys(watched)
                if not any(
                    _among(path, (grant,)) or (listing and _under(grant, path)) for grant in grants
                )
            ),
            created=created,
        )

    def __spellings(self, paths: Iterable[str]) -> tuple[str, ...]:
        """Each path as it is written and as it resolves, without repeats."""
        return _unique(
            real for path in paths for real in (ntpath.normpath(path), self.__host.resolve(path))
        )

    def __create_missing(self, asked: tuple[str, ...], grants: tuple[str, ...]) -> tuple[str, ...]:
        """Create granted paths that do not exist: Windows opens only existing ones.

        Whether a folder or a file is meant is a guess, the same one as on
        Linux: below the cache folders, and without an extension, a folder.
        """
        created: list[str] = []
        caches = cache_paths(self.__home, _PLATFORM)
        for path in map(ntpath.normpath, asked):
            if path in grants and not self.__host.exists(path):
                in_cache = any(_under(path, cache) for cache in caches)
                folder = in_cache or not ntpath.splitext(path)[1]
                created += self.__host.create(path, folder=folder)
        return tuple(created)

    # -------------------------------------------------------------- collect

    async def collect(self, prepared: PreparedRun) -> KernelRecord:
        """Read the record of blocked actions and compare the protected places.

        Args:
            prepared (PreparedRun): What :meth:`prepare` returned.

        Returns:
            KernelRecord: Entries of the record, and one with source ``rules``
            for each protected place that changed although it was read-only.
        """
        run = self.__runs.pop(prepared.token, None)
        if run is None:
            return KernelRecord()
        try:
            return await asyncio.to_thread(self.__read, run)
        finally:
            await asyncio.to_thread(self.__clean_up, run)

    def __read(self, run: _Run) -> KernelRecord:
        record = _read_capture(run.folder) if run.capture else KernelRecord()
        changed = [
            path
            for path, (listing, before) in run.watched.items()
            if self.__host.fingerprint(path, listing=listing) != before
        ]
        entries = tuple(
            BlockedAction(
                source=BlockSource.RULES,
                operation=BlockedOperation.FILE_WRITE,
                target=clip_target(path),
                detail="changed during the run, although it is protected",
            )
            for path in changed
            if not any(other != path and _under(path, other) for other in changed)
        )
        return replace(record, blocked=(*entries, *record.blocked))

    def __clean_up(self, run: _Run) -> None:
        self.__host.remove_unused(run.created)
        shutil.rmtree(run.folder, ignore_errors=True)

    async def close(self) -> None:
        """Remove what runs without a :meth:`collect` left behind."""
        for run in tuple(self.__runs.values()):
            await asyncio.to_thread(self.__clean_up, run)
        self.__runs.clear()

    # ---------------------------------------------------------------- judge

    def __judge(
        self, command: str, exit_code: int | None, stdout: str, stderr: str, no_proxy: bool
    ) -> RunVerdict:
        """Take the launcher's lines out and find out whether it can work at all.

        The command can forge every sign that is looked at here. All it gains
        is that the user, and not the expert, is asked.
        """
        parts = split_stderr(stderr)
        if exit_code is None or exit_code == 0:
            return RunVerdict(parts.command)
        # Windows gives an unsigned number, some layers a signed one.
        status = exit_code & 0xFFFFFFFF
        silent = not stdout.strip() and not parts.command.strip()
        programs = tuple(map(self.__host.which, _programs(command)))
        unix_shell = any(_MSYS_PROGRAM.search(program) for program in programs)
        reason = ""
        if _MSYS_FAILURE.search(parts.command) or (status == _ACCESS_VIOLATION and unix_shell):
            reason = _UNIX_SHELL
        elif any("\\windowsapps\\" in program.lower() for program in programs):
            reason = (
                "Programs installed from the Microsoft Store cannot run in the Windows sandbox."
            )
        elif status == _DLL_INIT_FAILED:
            reason = "The program could not start in the Windows sandbox (error 0xC0000142)."
        elif status == _ACCESS_VIOLATION and silent:
            reason = "The program crashed at its start in the Windows sandbox (error 0xC0000005)."
        elif parts.error_code:
            reason = _explain_error(parts.error_code, parts.error_message)
        elif no_proxy:
            reason = "This Windows build cannot open a single host for a command in the sandbox."
        return RunVerdict(parts.command, reason)


# -- helpers -----------------------------------------------------------------


def _under(path: str, parent: str) -> bool:
    return is_under(path, parent, _PLATFORM)


def _unique(paths: Iterable[str]) -> tuple[str, ...]:
    """Drop repeats in another case; Windows does not tell them apart."""
    found: dict[str, str] = {}
    for path in paths:
        if path:
            found.setdefault(ntpath.normcase(path), path)
    return tuple(found.values())


def _among(path: str, paths: Iterable[str]) -> bool:
    wanted = ntpath.normcase(path)
    return any(ntpath.normcase(other) == wanted for other in paths)


def _value(environment: dict[str, str], name: str) -> str:
    return next((value for key, value in environment.items() if key.upper() == name), "")


def command_environment(
    environment: dict[str, str], proxy_port: int = 0, open_network: bool = False
) -> dict[str, str]:
    """The variables a confined command gets.

    Args:
        environment (dict[str, str]): The environment of the server.
        proxy_port (int): Port of the proxy of this run, or 0.
        open_network (bool): Whether the network is open. The server's own
            proxy settings are passed on only then.

    Returns:
        dict[str, str]: What Windows and common build tools need. Other
        variables are left out, because they can hold tokens.
    """
    wanted = _WINDOWS_VARIABLES | _TOOL_VARIABLES
    if open_network:
        wanted |= _PROXY_VARIABLES
    # Windows sets the names with "=" in front itself, one per drive.
    env = {name: value for name, value in environment.items() if name.upper() in wanted}
    env.update(QUIET_VARIABLES)
    present = {name.upper() for name in env}
    for name, value in (("SYSTEMROOT", "C:\\Windows"), ("LOCALAPPDATA", "")):
        if name not in present:
            env[name] = value
    if proxy_port:
        # MXC sets these two as well, and removes the other proxy variables.
        env["HTTP_PROXY"] = env["HTTPS_PROXY"] = f"http://127.0.0.1:{proxy_port}"
        env["NODE_USE_ENV_PROXY"] = "1"
    return env


def _programs(command: str) -> tuple[str, ...]:
    """The first word of each part of a command line."""
    matches = (_PROGRAM.match(part) for part in _SEPARATOR.split(command))
    return tuple(match[1] or match[2] for match in matches if match is not None)


def _read_capture(folder: Path) -> KernelRecord:
    """Read the one record in the folder of a run.

    The launcher puts an id into the name. It also prints the path to standard
    error, but the command can write there too. The folder is out of reach for
    the command.
    """
    with contextlib.suppress(OSError):
        files = [
            path for path in folder.glob("denials.*.json") if not path.name.endswith("verbose.json")
        ]
        if len(files) == 1 and files[0].stat().st_size <= _MAX_CAPTURE_BYTES:
            return parse_capture(files[0].read_text(encoding="utf-8", errors="replace"))
    return KernelRecord()


def _find_problem(run: HostRun, forbidden: dict[str, Path], permitted: Path, visited: bool) -> str:
    if run.exit_code is None:
        return f"a small command did not finish within {_TEST_SECONDS:g} seconds."
    if _TEST_OK not in run.stdout or run.exit_code != 0:
        error = split_stderr(run.stderr).error_message
        return (
            f"a small command did not run ({clip_target(error) or f'exit code {run.exit_code}'})."
        )
    for name, path in forbidden.items():
        if path.exists():
            return f"{name} was not blocked."
    if _TEST_SECRET in run.stdout:
        return "a hidden file could be read."
    if visited:
        return "a connection to another program on this machine was not blocked."
    if not permitted.exists():
        return "a write in the workspace was blocked."
    if _TEST_READABLE not in run.stdout:
        return "an ordinary file could not be read."
    return ""


def _explain_error(code: str, message: str) -> str:
    text = clip_target(message)
    if text.startswith("wait failed"):
        return f"The Windows sandbox failed while the command was running: {text}"
    if code == "backend_unavailable":
        return f"The Windows sandbox is not available for this command: {text}"
    if code == "backend_error":
        return f"The command could not be started in the Windows sandbox: {text}"
    return f"The Windows sandbox refused the settings for this command: {text}"
