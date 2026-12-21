"""llama-server process manager.

Starts ``llama-server`` as a detached subprocess and manages it by PID.
stdout/stderr are redirected to a per-launch startup-log file (truncated on
every :meth:`LlamaServer.start` call) so that, if the process exits before
the health check passes, its own diagnostic output can be folded into the
raised error — llama-server's ``--log-file`` only starts recording once its
logger initializes, so an early failure (e.g. an unrecognized CLI flag from
a bad profile) never reaches it otherwise.

On kodo restart, call :func:`find_running_server` to detect a surviving
process, then pass the result to :meth:`LlamaServer.adopt`.
"""

from __future__ import annotations

import asyncio
import asyncio.subprocess
import ctypes
import ctypes.wintypes
import json
import logging
import os
import shlex
import signal
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import aiohttp

__all__ = [
    "LlamaServer",
    "LlamaServerConfig",
    "RunningServer",
    "build_llama_command",
    "find_running_server",
    "is_pid_alive",
    "kill_pid",
    "terminate_pid",
]

_log = logging.getLogger(__name__)

_HEALTH_POLL_INTERVAL: float = 0.5
_HEALTH_TIMEOUT: float = 120.0
#: ds4-server opens its HTTP port only after loading the model, and with SSD
#: streaming it first seeds the expert cache from the SSD, which on a 128GB Mac
#: reads tens of GB (doc/DS4_BACKEND.md §6).
_DS4_READY_TIMEOUT: float = 1800.0
_ENGINE_DS4 = "ds4"
_STOP_GRACE: float = 5.0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_STILL_ACTIVE = 259

# stdout+stderr of the most recent launch attempt — truncated on every
# start(), read back only if the process exits before becoming ready.
_STARTUP_LOG_NAME = "llama-server-startup.log"
_STARTUP_LOG_MAX_CHARS = 4000


# ---------------------------------------------------------------------------
# Runtime state file
# ---------------------------------------------------------------------------


def _runtime_path(kodo_dir: Path) -> Path:
    return kodo_dir / "llama.cpp" / "llama-server.json"


def _write_runtime(
    path: Path, pid: int, host: str, port: int, model: str, command: list[str], engine: str
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "pid": pid,
                "host": host,
                "port": port,
                "model": model,
                "command": command,
                "engine": engine,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _read_tail(path: Path, max_chars: int) -> str:
    """Best-effort read of the last *max_chars* characters of *path*.

    Returns ``""`` if the file doesn't exist or can't be read — e.g. the
    process exited before its stdout/stderr redirection ever produced a
    readable file.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


# ---------------------------------------------------------------------------
# PID helpers — platform-safe (see kodo/CLAUDE.md §Windows pitfalls)
# ---------------------------------------------------------------------------


def is_pid_alive(pid: int) -> bool:
    """Whether process *pid* is still running — without signalling it.

    Never uses ``os.kill(pid, 0)`` on Windows, where it is a real Ctrl+C
    (see kodo/CLAUDE.md §Windows pitfalls).

    Args:
        pid (int): OS process ID.

    Returns:
        bool: ``True`` while the process is alive.
    """
    if sys.platform == "win32":
        # A bare OpenProcess-succeeds check is not enough for a process this
        # module itself spawned: asyncio's Windows subprocess transport keeps
        # its own handle open until awaited, which keeps the PID's process
        # object alive (and openable) for a while after the process has
        # actually exited. GetExitCodeProcess distinguishes "still running"
        # (STILL_ACTIVE) from "exited, handle just not closed yet".
        handle = ctypes.windll.kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.wintypes.DWORD()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def terminate_pid(pid: int) -> None:
    """Ask process *pid* to exit (SIGTERM; ``TerminateProcess`` on Windows).

    A process that is already gone is not an error.

    Args:
        pid (int): OS process ID.
    """
    with suppress(OSError):
        os.kill(pid, signal.SIGTERM)


def kill_pid(pid: int) -> None:
    """Forcefully end process *pid* (SIGKILL; ``TerminateProcess`` on Windows).

    A process that is already gone is not an error.

    Args:
        pid (int): OS process ID.
    """
    if sys.platform == "win32":
        handle = ctypes.windll.kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
        if handle:
            ctypes.windll.kernel32.TerminateProcess(handle, 1)
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        with suppress(OSError):
            os.kill(pid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunningServer:
    """Metadata for a llama-server process detected at startup.

    Attributes:
        pid: OS process ID.
        host: Bind address the server is listening on.
        port: TCP port the server is listening on.
        model: Registry name of the model the server is running.
        command: The exact argv it was launched with, as recorded in the
            runtime file; ``()`` for a file written before the argv was
            recorded — which never equals a planned command line, so such a
            server is restarted once by the next prompt that needs llama.
        engine: ``"llamacpp"`` or ``"ds4"`` (a file written before engines
            existed is llama.cpp's).
    """

    pid: int
    host: str
    port: int
    model: str
    command: tuple[str, ...] = ()
    engine: str = "llamacpp"


@dataclass(frozen=True)
class LlamaServerConfig:
    """Server-management configuration for a :class:`LlamaServer` instance.

    Deliberately holds nothing about the model's own llama.cpp launch
    behavior (context size, GPU offload, sampling/template flags, ...) — that
    is entirely the active profile's job now (the knob-driven Default profile
    or a user-defined :class:`~kodo.llms.LlmProfile`, see
    :mod:`kodo.llms.local_registry`), passed to :class:`LlamaServer`
    separately as a plain ``dict[str, str]`` rather than stored on this
    dataclass, since it varies per launch while this config's fields don't.

    Attributes:
        executable: Path to the ``llama-server`` binary.
        model_path: Path to the ``.gguf`` model file.
        kodo_dir: User-level ``~/.kodo`` directory; used to write/remove the
            runtime state file that enables cross-restart detection, and to
            place the server's own log file.
        host: Bind address.  Defaults to ``'127.0.0.1'``.
        port: TCP port.  Defaults to `8042``.
        runtime_file: Where the runtime state file (pid/host/port/model) is
            written. ``None`` (default) means the shared
            ``kodo_dir/llama.cpp/llama-server.json`` that the kodo server's
            startup adoption reads — a standalone server (``kodo-llama-server``)
            points this elsewhere so no kodo server ever adopts, or stops, it.
        log_file: llama-server's own ``--log-file``; ``None`` (default) means
            ``kodo_dir/logs/llama-server.log``. When set, the startup log sits
            next to it as ``<stem>-startup.log``.
        alias: ``--alias`` for the served model (what ``/v1/models`` reports);
            ``""`` (default) passes no ``--alias``.
        engine: ``"llamacpp"`` (llama-server, the default) or ``"ds4"``
            (DwarfStar's ds4-server, doc/DS4_BACKEND.md §6). Decides the
            command line's fixed part and the readiness probe. ds4-server has
            no log-file or alias flags: its output goes to the startup log.
    """

    executable: Path
    model_path: Path
    kodo_dir: Path
    model_name: str = ""
    host: str = "127.0.0.1"
    port: int = 8042
    runtime_file: Path | None = None
    log_file: Path | None = None
    alias: str = ""
    engine: str = "llamacpp"


def build_llama_command(
    config: LlamaServerConfig,
    llama_args: dict[str, str],
    env: dict[str, str] | None = None,
) -> list[str]:
    """The exact command :meth:`LlamaServer.start` launches for *config*, *llama_args* and *env*.

    The single builder for both launching and planning: a session's binding
    records this list, and :func:`~kodo.llms.llamacpp.ensure_llama_running`
    compares it with the running server's own :attr:`LlamaServer.command`
    before reusing that server (doc/SESSION_LLM_BINDING.md §3). Returned as
    argv with no shell involved, so an argument containing spaces (e.g.
    ``--reasoning-budget-message``'s sentence) is one element, unquoted.

    The environment variables the server is launched with come first, as
    ``NAME=VALUE`` elements in name order, the way ``env(1)`` and a shell
    spell them; then the argv. So two launches that differ only in their
    environment never compare equal, and a server is never reused for a
    launch whose environment it doesn't have.

    Args:
        config (LlamaServerConfig): Executable, model path, bind address,
            port, log file and alias.
        llama_args (dict[str, str]): The resolved launch flags; a bare flag
            has an empty-string value.
        env (dict[str, str] | None): Environment variables added to kodo's
            own for the server process (see
            :func:`kodo.llms.resolve_effective_llama_env`); ``None`` or empty
            for none, which is almost every launch.

    Returns:
        list[str]: The ``NAME=VALUE`` assignments, if any, then the argv,
        executable first.
    """
    return [*_env_assignments(env), *_build_argv(config, llama_args)]


def _env_assignments(env: dict[str, str] | None) -> list[str]:
    return [f"{name}={value}" for name, value in sorted((env or {}).items())]


def _build_argv(config: LlamaServerConfig, llama_args: dict[str, str]) -> list[str]:
    if config.engine == _ENGINE_DS4:
        ds4_cmd: list[str] = [
            str(config.executable),
            "--model",
            str(config.model_path),
            "--host",
            config.host,
            "--port",
            str(config.port),
        ]
        for k, v in llama_args.items():
            ds4_cmd.append(k)
            if v:
                ds4_cmd.append(v)
        return ds4_cmd
    log_file = (
        config.log_file
        if config.log_file is not None
        else config.kodo_dir / "logs" / "llama-server.log"
    )
    cmd: list[str] = [
        str(config.executable),
        "--log-timestamps",
        "--log-file",
        str(log_file),
        "--model",
        str(config.model_path),
        "--host",
        config.host,
        "--port",
        str(config.port),
    ]
    if config.alias:
        cmd += ["--alias", config.alias]
    # Everything model-specific (context size, GPU offload, KV cache type,
    # --jinja, ...) comes entirely from the resolved profile — see
    # resolve_effective_llama_config in kodo/llms/local_registry/. No defaults
    # are merged in here, so a resolved flag never appears twice.
    for k, v in llama_args.items():
        cmd.append(k)
        if v:
            cmd.append(v)
    return cmd


# ---------------------------------------------------------------------------
# Server manager
# ---------------------------------------------------------------------------


class LlamaServer:
    """Manages a ``llama-server`` process by PID.

    Lifecycle: create → :meth:`start` → use :attr:`base_url` → :meth:`stop`.
    After a kodo restart, call :meth:`adopt` with a :func:`find_running_server`
    result to take ownership of a surviving process.

    Args:
        config (LlamaServerConfig): Server-management configuration.
        llama_args (dict[str, str]): The resolved launch flags (see
            ``kodo.llms.resolve_effective_llama_config``) — the model's own
            launch behavior, kept separate from *config* since it varies with
            the active profile and knob selection while *config* doesn't.
        env (dict[str, str] | None): Environment variables the selected knob
            options set (``kodo.llms.resolve_effective_llama_env``), added to
            kodo's own environment for the server process.
    """

    __active_llama_server: LlamaServer | None = None

    __config: LlamaServerConfig
    __llama_args: dict[str, str]
    __env: dict[str, str]
    __profile_id: str
    __pid: int | None
    __active_host: str
    __active_port: int
    __command: tuple[str, ...]

    def __init__(
        self,
        config: LlamaServerConfig,
        llama_args: dict[str, str] | None = None,
        profile_id: str = "",
        env: dict[str, str] | None = None,
    ) -> None:
        """Initialise without starting the subprocess.

        Args:
            config (LlamaServerConfig): Server-management configuration.
            llama_args (dict[str, str] | None): The resolved launch flags,
                verbatim ``{flag: value}`` pairs; a bare/valueless flag is
                represented with an empty string value. ``None`` (default) is
                treated as no flags at all.
            profile_id (str): The id of the user-defined profile *llama_args*
                came from, or ``""`` for the knob-driven Default profile (see
                :func:`kodo.llms.get_active_profile`). Used only to tailor the
                crash message raised by :meth:`start`: if the process exits
                before becoming ready with a user-defined profile active, the
                message suggests switching back to the Default profile.
            env (dict[str, str] | None): Environment variables to add to
                kodo's own for the server process; ``None`` (default) adds
                none.
        """
        self.__config = config
        self.__llama_args = dict(llama_args) if llama_args else {}
        self.__env = dict(env) if env else {}
        self.__profile_id = profile_id
        self.__pid = None
        self.__active_host = config.host
        self.__active_port = config.port
        self.__command = ()
        LlamaServer.__active_llama_server = self

    @property
    def is_running(self) -> bool:
        """``True`` if the server process is alive."""
        return self.__pid is not None and is_pid_alive(self.__pid)

    @property
    def pid(self) -> int | None:
        """OS process ID of the managed llama-server, or ``None`` when not started."""
        return self.__pid

    @property
    def port(self) -> int:
        """TCP port the server is (or will be) listening on."""
        return self.__active_port

    @property
    def base_url(self) -> str:
        """Base URL of the OpenAI-compatible REST API."""
        return f"http://{self.__active_host}:{self.__active_port}"

    @property
    def model_name(self) -> str:
        """Registry name of the model the server is configured to serve."""
        return self.__config.model_name

    @property
    def engine(self) -> str:
        """The engine serving the model: ``"llamacpp"`` or ``"ds4"`` (DwarfStar)."""
        return self.__config.engine

    @property
    def command(self) -> tuple[str, ...]:
        """The command the running process was launched with (:func:`build_llama_command`).

        Its ``NAME=VALUE`` environment assignments first, if it had any, then
        the argv.

        ``()`` before :meth:`start`, and for an adopted process whose runtime
        file predates the recorded argv.
        """
        return self.__command

    @classmethod
    def get_active_llama_server(cls) -> LlamaServer | None:
        return cls.__active_llama_server

    def adopt(self, running: RunningServer) -> None:
        """Take ownership of a running llama-server detected at startup.

        After adoption, :attr:`is_running` returns ``True`` and
        :meth:`stop` will gracefully terminate the process.

        Args:
            running (RunningServer): Result from :func:`find_running_server`.

        Raises:
            RuntimeError: If a process is already managed by this instance.
        """
        if self.is_running:
            raise RuntimeError("llama-server is already running")
        self.__pid = running.pid
        self.__active_host = running.host
        self.__active_port = running.port
        self.__command = running.command
        _log.info("Adopted llama-server pid=%d at %s", running.pid, self.base_url)

    async def start(self) -> None:
        """Launch llama-server and wait until it passes the health check.

        stdout and stderr are redirected to a startup-log file under
        ``kodo_dir/logs`` (truncated at the start of every call), read back
        by :meth:`__wait_ready` if the process exits before becoming ready.
        The PID is written to the runtime state file for cross-restart
        detection.

        Raises:
            RuntimeError: If already running or the process exits prematurely.
            TimeoutError: If the server does not become ready within
                ``_HEALTH_TIMEOUT`` seconds.
        """
        if self.is_running:
            raise RuntimeError("llama-server is already running")

        self.__active_host = self.__config.host
        self.__active_port = self.__config.port

        cmd = build_llama_command(self.__config, self.__llama_args, self.__env)
        argv = _build_argv(self.__config, self.__llama_args)
        _log.debug("Starting llama-server: %s", shlex.join(cmd))

        startup_log_path = self.__startup_log_path()
        startup_log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(startup_log_path, "wb") as startup_log:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=startup_log,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, **self.__env} if self.__env else None,
            )
        self.__pid = proc.pid

        await self.__wait_ready()

        self.__command = tuple(cmd)
        _write_runtime(
            self.__runtime_path(),
            self.__pid,
            self.__active_host,
            self.__active_port,
            self.__config.model_name,
            cmd,
            self.__config.engine,
        )
        _log.info("%s ready at %s (pid=%d)", self.__process_name(), self.base_url, self.__pid)

    async def stop(self) -> None:
        """Stop the managed llama-server process.

        Sends SIGTERM and polls until the process exits, then SIGKILL if it
        does not exit within ``_STOP_GRACE`` seconds.
        """
        pid = self.__pid
        if pid is None or not is_pid_alive(pid):
            self.__pid = None
            return

        _log.debug("Stopping llama-server (pid=%d)", pid)
        terminate_pid(pid)

        elapsed = 0.0
        while elapsed < _STOP_GRACE and is_pid_alive(pid):
            await asyncio.sleep(0.5)
            elapsed += 0.5

        if is_pid_alive(pid):
            _log.warning("llama-server pid=%d did not stop gracefully; killing", pid)
            kill_pid(pid)

        self.__pid = None
        self.__command = ()
        self.__runtime_path().unlink(missing_ok=True)
        _log.info("llama-server stopped")

    def __process_name(self) -> str:
        return "ds4-server" if self.__config.engine == _ENGINE_DS4 else "llama-server"

    async def __wait_ready(self) -> None:
        # ds4-server has no /health; its model list answers once it serves.
        ds4 = self.__config.engine == _ENGINE_DS4
        url = f"{self.base_url}/v1/models" if ds4 else f"{self.base_url}/health"
        timeout = _DS4_READY_TIMEOUT if ds4 else _HEALTH_TIMEOUT
        elapsed = 0.0

        async with aiohttp.ClientSession() as session:
            while elapsed < timeout:
                if not self.is_running:
                    raise RuntimeError(self.__crashed_before_ready_message())
                try:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=1.0)) as resp:
                        if resp.status == 200:
                            return
                except Exception:
                    pass
                await asyncio.sleep(_HEALTH_POLL_INTERVAL)
                elapsed += _HEALTH_POLL_INTERVAL

        raise TimeoutError(f"{self.__process_name()} did not become ready within {timeout:.0f} s")

    def __startup_log_path(self) -> Path:
        log_file = self.__config.log_file
        if log_file is not None:
            return log_file.with_name(f"{log_file.stem}-startup.log")
        return self.__config.kodo_dir / "logs" / _STARTUP_LOG_NAME

    def __runtime_path(self) -> Path:
        runtime_file = self.__config.runtime_file
        return runtime_file if runtime_file is not None else _runtime_path(self.__config.kodo_dir)

    def __crashed_before_ready_message(self) -> str:
        """Build the ``RuntimeError`` message for an exit-before-ready crash.

        Folds in the tail of the startup log (see :meth:`start`) so the user
        sees *why* llama-server exited, plus — if a user-defined profile was
        in play — a nudge to switch back to the Default profile, since
        hand-written launch args (typically a malformed or unsupported CLI
        flag) are the most likely cause. The Default profile gets no such
        nudge: its args come from knobs, which cannot produce an invalid
        flag.
        """
        name = self.__process_name()
        parts = [f"{name} (pid={self.__pid}) exited before becoming ready"]
        output = _read_tail(self.__startup_log_path(), _STARTUP_LOG_MAX_CHARS)
        if output:
            parts.append(f"Output from {name}:\n```\n{output}\n```")
        if self.__profile_id:
            parts.append(
                f"This model is set to launch with the {self.__profile_id!r} profile — "
                "try switching it back to the Default profile and starting again."
            )
        return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Startup detection
# ---------------------------------------------------------------------------


def find_running_server(kodo_dir: Path) -> RunningServer | None:
    """Detect a llama-server process left running from a previous kodo session.

    Three outcomes:

    - No runtime file → returns ``None``.
    - Runtime file present, PID alive → returns :class:`RunningServer`.
    - Runtime file present, PID stale → removes the file, returns ``None``.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        RunningServer | None: Running server metadata, or ``None``.
    """
    path = _runtime_path(kodo_dir)
    if not path.is_file():
        return None

    try:
        data = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        pid = int(cast(int, data["pid"]))
        host = str(data.get("host", "127.0.0.1"))
        port = int(cast(int, data["port"]))
        model = str(data.get("model", ""))
        engine = str(data.get("engine", "llamacpp"))
        raw_command = data.get("command")
        command = (
            tuple(str(arg) for arg in cast(list[object], raw_command))
            if isinstance(raw_command, list)
            else ()
        )
    except Exception:
        _log.warning("Could not parse llama-server runtime file — removing")
        path.unlink(missing_ok=True)
        return None

    if is_pid_alive(pid):
        _log.info("Detected running llama-server pid=%d at %s:%d model=%r", pid, host, port, model)
        return RunningServer(
            pid=pid, host=host, port=port, model=model, command=command, engine=engine
        )

    _log.info("Stale llama-server runtime file (pid=%d no longer alive) — removing", pid)
    path.unlink(missing_ok=True)
    return None
