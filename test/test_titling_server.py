"""Lifecycle tests for the titler's dedicated llama-server, driven through ``kodo.titling``.

Everything below the public API is faked at its stdlib/third-party seam, so no
real process, socket, model download or ``os.kill`` is ever touched:

* ``asyncio.create_subprocess_exec`` spawns an entry in an in-memory process
  table instead of a real ``llama-server``;
* ``os.kill`` consults and mutates that table (signal 0 probes it, SIGTERM /
  SIGKILL end an entry) and never reaches the real OS;
* ``aiohttp.ClientSession`` answers the ``/health`` poll from a script;
* ``socket.create_connection`` (the pre-spawn port probe) consults a set of
  ports "in use by someone else";
* ``psutil.Process(pid).create_time()`` reads each entry's start time from
  that table;
* ``asyncio.sleep`` yields without waiting, so grace periods and the 60-second
  health timeout run instantly;
* :class:`kodo.llms.local.LocalModelManager`'s model lookup/download are
  backed by an in-memory "downloaded" set;
* ``openai.AsyncOpenAI`` returns canned completions.

``HOME`` is redirected to ``tmp_path`` so the llama.cpp install record and the
titler's runtime file live in a throwaway ``~/.kodo``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import signal
import socket
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

import aiohttp
import openai
import psutil  # type: ignore[import-untyped]
import pytest

from kodo.llms.local import LocalModelManager
from kodo.titling import (
    DEFAULT_HOUSEKEEPER_LLM_ID,
    HOUSEKEEPER_LLM_OPTIONS,
    generate_greeting,
    generate_project_name,
    generate_title,
    purge_unknown_housekeeper_models,
    start_titling,
    stop_titling,
    titler_home_dir,
    titler_port,
)

_LOGGER = "kodo.titling"
_OTHER_MODEL_ID = next(k for k in HOUSEKEEPER_LLM_OPTIONS if k != DEFAULT_HOUSEKEEPER_LLM_ID)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _Processes:
    """An in-memory process table standing in for ``os.kill`` and process spawning."""

    def __init__(self) -> None:
        self.alive: set[int] = set()
        self.ignores_sigterm: set[int] = set()
        self.commands: list[list[str]] = []
        self.created: dict[int, float] = {}
        self.sigterm_error: Exception | None = None
        self.crash_on_spawn = False
        self.spawn_output = b""
        self.on_spawn: Callable[[Path], None] | None = None
        self.__next_pid = 3_900_001

    def new_pid(self) -> int:
        pid = self.__next_pid
        self.__next_pid += 1
        self.created[pid] = 1_700_000_000.0 + pid
        return pid

    def kill(self, pid: int, sig: int) -> None:
        if pid not in self.alive:
            raise ProcessLookupError(3, "No such process")
        if sig == 0:
            return
        if sig == signal.SIGTERM:
            if self.sigterm_error is not None:
                raise self.sigterm_error
            if pid in self.ignores_sigterm:
                return
        self.alive.discard(pid)

    async def spawn(self, *cmd: str, stdout: IO[bytes], **kwargs: object) -> object:
        self.commands.append(list(cmd))
        stdout.write(self.spawn_output)
        stdout.flush()
        pid = self.new_pid()
        if not self.crash_on_spawn:
            self.alive.add(pid)
        if self.on_spawn is not None:
            self.on_spawn(Path(stdout.name))
        return _Proc(pid)

    def psutil_process(self, pid: int) -> _PsutilProcess:
        if pid not in self.alive:
            raise psutil.NoSuchProcess(pid)
        return _PsutilProcess(self.created[pid])


@dataclass
class _Proc:
    pid: int


@dataclass
class _PsutilProcess:
    started: float

    def create_time(self) -> float:
        return self.started


class _Health:
    """Scripted ``/health`` replies: one per poll, the last one repeating."""

    def __init__(self) -> None:
        self.script: list[int | Exception] = [200]
        self.polls = 0
        self.on_poll: Callable[[], None] | None = None

    def session(self) -> _HealthSession:
        return _HealthSession(self)

    def next_reply(self) -> int | Exception:
        reply = self.script[min(self.polls, len(self.script) - 1)]
        self.polls += 1
        if self.on_poll is not None:
            self.on_poll()
        return reply


class _HealthSession:
    def __init__(self, health: _Health) -> None:
        self.__health = health

    async def __aenter__(self) -> _HealthSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def get(self, url: str, **kwargs: object) -> _HealthResponse:
        return _HealthResponse(self.__health.next_reply())


class _HealthResponse:
    def __init__(self, reply: int | Exception) -> None:
        self.__reply = reply

    async def __aenter__(self) -> _HealthResponse:
        if isinstance(self.__reply, Exception):
            raise self.__reply
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    @property
    def status(self) -> int:
        assert isinstance(self.__reply, int)
        return self.__reply


@dataclass
class _Models:
    """Which housekeeper models count as downloaded, plus a scripted downloader."""

    root: Path
    ready: set[str] = field(default_factory=set)
    downloads: list[str] = field(default_factory=list)
    download_lands = True
    download_gate: asyncio.Event | None = None
    download_error: Exception | None = None

    def path_for(self, model_id: str) -> Path | None:
        return self.root / f"{model_id}.gguf" if model_id in self.ready else None

    async def download(self, model_id: str) -> None:
        self.downloads.append(model_id)
        if self.download_gate is not None:
            await self.download_gate.wait()
        if self.download_error is not None:
            raise self.download_error
        if self.download_lands:
            self.ready.add(model_id)


class _Message:
    def __init__(self, content: str | None) -> None:
        self.content = content


class _Choice:
    def __init__(self, content: str | None) -> None:
        self.message = _Message(content)


class _Completion:
    def __init__(self, content: str | None) -> None:
        self.choices = [_Choice(content)]


class _Completions:
    def __init__(self, replies: list[str | None]) -> None:
        self.__replies = replies

    async def create(self, **kwargs: Any) -> _Completion:
        return _Completion(self.__replies.pop(0) if len(self.__replies) > 1 else self.__replies[0])


class _Chat:
    def __init__(self, replies: list[str | None]) -> None:
        self.completions = _Completions(replies)


class _Client:
    def __init__(self, replies: list[str | None]) -> None:
        self.chat = _Chat(replies)


@dataclass
class _Env:
    kodo_dir: Path
    processes: _Processes
    health: _Health
    models: _Models
    replies: list[str | None]
    ports_in_use: set[int]


def _runtime_file() -> Path:
    return titler_home_dir() / "llama-server.json"


def _write_runtime_file(payload: object) -> None:
    path = _runtime_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")


def _runtime_pid() -> int:
    return int(json.loads(_runtime_file().read_text(encoding="utf-8"))["pid"])


def _runtime_port() -> int:
    return int(json.loads(_runtime_file().read_text(encoding="utf-8"))["port"])


def _launched_port(env: _Env) -> int:
    cmd = env.processes.commands[-1]
    return int(cmd[cmd.index("--port") + 1])


async def _drain_background_tasks() -> None:
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending)


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Env]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    kodo_dir = home / ".kodo"

    # A llama.cpp install record pointing at an (inert) executable file.
    executable = kodo_dir / "llama.cpp" / "b1" / "llama-server"
    executable.parent.mkdir(parents=True)
    executable.write_text("not a real binary", encoding="utf-8")
    (kodo_dir / "llama.cpp" / "llama-meta.json").write_text(
        json.dumps({"build": 1, "executable": str(executable)}), encoding="utf-8"
    )

    processes = _Processes()
    health = _Health()
    models = _Models(root=tmp_path / "models", ready={DEFAULT_HOUSEKEEPER_LLM_ID})
    replies: list[str | None] = ["Draft Title", "Refined Title"]
    ports_in_use: set[int] = set()

    def _connect(address: tuple[str, int], *args: object, **kwargs: object) -> socket.socket:
        if address[1] in ports_in_use:
            return socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raise ConnectionRefusedError(61, "Connection refused")

    real_sleep = asyncio.sleep

    async def _instant_sleep(delay: float, result: object = None) -> object:
        return await real_sleep(0, result)

    async def _download(
        self: LocalModelManager, model_id: str, *args: object, **kw: object
    ) -> None:
        await models.download(model_id)

    monkeypatch.setattr(os, "kill", processes.kill)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", processes.spawn)
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    monkeypatch.setattr(aiohttp, "ClientSession", health.session)
    monkeypatch.setattr(socket, "create_connection", _connect)
    monkeypatch.setattr(psutil, "Process", processes.psutil_process)
    monkeypatch.setattr(
        LocalModelManager, "get_model_path", lambda self, model_id: models.path_for(model_id)
    )
    monkeypatch.setattr(LocalModelManager, "download_model", _download)
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: _Client(replies))

    yield _Env(kodo_dir, processes, health, models, replies, ports_in_use)

    # Fakes are still installed here (monkeypatch tears down after this
    # fixture), so this never signals a real pid.
    models.download_gate = None
    await _drain_background_tasks()
    await stop_titling()


async def _start(env: _Env, model_id: str = DEFAULT_HOUSEKEEPER_LLM_ID) -> None:
    await start_titling(env.kodo_dir, model_id)


async def _titling_works() -> bool:
    return await generate_title("please add a csv export endpoint to the reports page") is not None


# ---------------------------------------------------------------------------
# Happy path + the generate_* capabilities
# ---------------------------------------------------------------------------


async def test_started_titler_serves_titles_and_records_its_runtime(env: _Env) -> None:
    await _start(env)

    assert await generate_title("please add a csv export") == "Refined Title"
    runtime = json.loads(_runtime_file().read_text(encoding="utf-8"))
    assert runtime["model_id"] == DEFAULT_HOUSEKEEPER_LLM_ID
    assert runtime["pid"] in env.processes.alive


async def test_titler_port_is_known_while_the_model_loads_and_until_the_stop(env: _Env) -> None:
    assert titler_port() is None
    while_loading: list[int | None] = []
    env.health.on_poll = lambda: while_loading.append(titler_port())
    await _start(env)

    port = json.loads(_runtime_file().read_text(encoding="utf-8"))["port"]
    assert set(while_loading) == {port}
    assert titler_port() == port

    await stop_titling()
    assert titler_port() is None


async def test_titler_port_is_none_after_a_failed_start(env: _Env) -> None:
    env.processes.crash_on_spawn = True
    with suppress(Exception):
        await _start(env)
    assert titler_port() is None


async def test_project_name_with_empty_completion_is_none(env: _Env) -> None:
    await _start(env)
    env.replies[:] = [""]
    assert await generate_project_name("a todo app") is None


async def test_greeting_with_empty_completion_is_none(env: _Env) -> None:
    await _start(env)
    env.replies[:] = [None]
    assert await generate_greeting() is None


async def test_greeting_and_project_name_ride_the_started_server(env: _Env) -> None:
    await _start(env)
    env.replies[:] = ["<think>hmm</think> Hello from Kodo"]
    assert await generate_greeting() == "Hello from Kodo"
    assert await generate_project_name("a todo app") == "Hello from Kodo"


# ---------------------------------------------------------------------------
# Per-option launch args
# ---------------------------------------------------------------------------

_PREPEND_OVERRIDE = ("--override-kv", "tokenizer.ggml.metaspace.prepend_scheme=str:first")


@pytest.fixture
def with_and_without_extra_args(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """Two catalog ids: the first given ``extra_llama_args`` for this test, the second without.

    No shipped option needs extra args since Nanbeige4.2 left the catalog, so
    the test states that precondition itself rather than borrowing it from
    whichever entry happens to carry some.
    """
    with_args, plain = [k for k in HOUSEKEEPER_LLM_OPTIONS if k != DEFAULT_HOUSEKEEPER_LLM_ID][:2]
    monkeypatch.setitem(
        HOUSEKEEPER_LLM_OPTIONS,
        with_args,
        dataclasses.replace(HOUSEKEEPER_LLM_OPTIONS[with_args], extra_llama_args=_PREPEND_OVERRIDE),
    )
    monkeypatch.setitem(
        HOUSEKEEPER_LLM_OPTIONS,
        plain,
        dataclasses.replace(HOUSEKEEPER_LLM_OPTIONS[plain], extra_llama_args=()),
    )
    return with_args, plain


def test_nanbeige43_titler_needs_no_tokenizer_override() -> None:
    """Nanbeige's own 4.3 GGUF carries the prepend_scheme key bartowski's 4.2 lacked."""
    assert "nanbeige42-3b-titler" not in HOUSEKEEPER_LLM_OPTIONS
    option = HOUSEKEEPER_LLM_OPTIONS["nanbeige43-3b-titler"]
    assert option.repo_id == "Nanbeige/Nanbeige4.3-3B-GGUF"
    assert option.extra_llama_args == ()


async def test_an_option_s_extra_args_end_its_launch_command(
    env: _Env, with_and_without_extra_args: tuple[str, str]
) -> None:
    with_args, _ = with_and_without_extra_args
    env.models.ready = {with_args}

    await _start(env, with_args)

    assert env.processes.commands[-1][-len(_PREPEND_OVERRIDE) :] == list(_PREPEND_OVERRIDE)


@pytest.mark.parametrize(
    "model_id",
    sorted(k for k, option in HOUSEKEEPER_LLM_OPTIONS.items() if not option.extra_llama_args),
)
async def test_an_option_without_extra_args_gets_no_override(env: _Env, model_id: str) -> None:
    env.models.ready = {model_id}

    await _start(env, model_id)

    assert "--override-kv" not in env.processes.commands[-1]


async def test_a_fallback_launches_with_its_own_extra_args_not_the_requested_ones(
    env: _Env, with_and_without_extra_args: tuple[str, str]
) -> None:
    with_args, plain = with_and_without_extra_args

    # The requested option isn't downloaded: the ready one with extra args serves.
    env.models.ready = {with_args}
    await _start(env, plain)
    assert env.processes.commands[-1][-len(_PREPEND_OVERRIDE) :] == list(_PREPEND_OVERRIDE)
    await stop_titling()

    # And the other way round: a plain fallback never inherits the requested option's args.
    env.models.ready = {plain}
    await _start(env, with_args)
    assert "--override-kv" not in env.processes.commands[-1]


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


async def test_health_check_tolerates_errors_and_non_200_until_ready(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.health.script = [503, *([aiohttp.ClientConnectionError("refused")] * 12), 200]

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _start(env)

    assert await _titling_works()
    assert "status=503" in caplog.text
    assert "health check request failed" in caplog.text


async def test_health_check_timeout_leaves_titling_unavailable(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.health.script = [aiohttp.ClientConnectionError("refused")]

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _start(env)

    assert not await _titling_works()
    assert "did not become ready" in caplog.text
    assert not _runtime_file().exists()
    # The unready process is not left running untracked.
    assert env.processes.alive == set()


async def test_crash_before_ready_reports_the_tail_of_the_startup_output(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.processes.crash_on_spawn = True
    env.processes.spawn_output = b"HEAD-MARKER" + b"x" * 5000 + b"TAIL-MARKER"

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _start(env)

    assert not await _titling_works()
    assert "exited before becoming ready" in caplog.text
    assert "TAIL-MARKER" in caplog.text
    assert "HEAD-MARKER" not in caplog.text


async def test_crash_with_an_unreadable_startup_log_still_reports_the_crash(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    def _replace_log_with_directory(log: Path) -> None:
        log.unlink()
        log.mkdir()

    env.processes.crash_on_spawn = True
    env.processes.spawn_output = b"never readable"
    env.processes.on_spawn = _replace_log_with_directory

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _start(env)

    assert not await _titling_works()
    assert "exited before becoming ready" in caplog.text
    assert "never readable" not in caplog.text


async def test_a_200_from_another_server_after_ours_died_is_not_ready(env: _Env) -> None:
    """Our process failing to bind dies while something else still answers /health."""
    env.health.on_poll = env.processes.alive.clear

    await _start(env)

    assert not await _titling_works()
    assert not _runtime_file().exists()


async def test_cancelled_start_leaves_no_process_or_runtime_file(env: _Env) -> None:
    env.health.script = [aiohttp.ClientConnectionError("refused")]
    task = asyncio.create_task(_start(env))
    while env.health.polls < 3:
        await asyncio.sleep(0)
    # Mid-start, the spawned process is already on record for a successor.
    assert _runtime_pid() in env.processes.alive

    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    assert env.processes.alive == set()
    assert not _runtime_file().exists()


# ---------------------------------------------------------------------------
# Port squatters and the cross-process lock
# ---------------------------------------------------------------------------


async def test_titler_moves_to_a_free_port_when_its_port_is_taken(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    await _start(env)
    usual_port = _runtime_port()
    await stop_titling()
    env.ports_in_use.add(usual_port)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _start(env)

    assert await _titling_works()
    assert _runtime_port() != usual_port
    assert _launched_port(env) == _runtime_port()
    assert "already in use" in caplog.text


def _hold_titler_lock() -> Callable[[], None]:
    """Take the titler's cross-process lock as another kodo server would; returns the release."""
    path = titler_home_dir() / "llama-server.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return lambda: os.close(fd)


async def test_start_waits_while_another_server_holds_the_titler_lock(env: _Env) -> None:
    release = _hold_titler_lock()
    try:
        task = asyncio.create_task(_start(env))
        for _ in range(20):
            await asyncio.sleep(0)
        assert env.processes.commands == []
    finally:
        release()

    await task

    assert len(env.processes.commands) == 1
    assert await _titling_works()


async def test_a_titler_lock_held_too_long_leaves_titling_unavailable(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    release = _hold_titler_lock()
    try:
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            await _start(env)
    finally:
        release()

    assert env.processes.commands == []
    assert not await _titling_works()
    assert "llama-server.lock" in caplog.text


async def test_the_titler_lock_is_released_after_a_start(env: _Env) -> None:
    await _start(env)

    _hold_titler_lock()()


# ---------------------------------------------------------------------------
# Runtime file from a previous kodo run
# ---------------------------------------------------------------------------


async def test_unparseable_runtime_file_is_replaced_by_a_fresh_server(env: _Env) -> None:
    _write_runtime_file("{definitely not json")

    await _start(env)

    assert await _titling_works()
    assert len(env.processes.commands) == 1
    assert _runtime_pid() in env.processes.alive


async def test_runtime_file_for_a_dead_process_is_not_adopted(env: _Env) -> None:
    dead_pid = env.processes.new_pid()
    _write_runtime_file({"pid": dead_pid, "port": 8043, "model_id": DEFAULT_HOUSEKEEPER_LLM_ID})

    await _start(env)

    assert await _titling_works()
    assert len(env.processes.commands) == 1
    assert _runtime_pid() != dead_pid


async def test_runtime_file_whose_pid_was_reused_is_neither_adopted_nor_signaled(
    env: _Env,
) -> None:
    stranger = env.processes.new_pid()
    env.processes.alive.add(stranger)
    _write_runtime_file(
        {
            "pid": stranger,
            "created": env.processes.created[stranger] - 3600.0,
            "port": 8043,
            "model_id": _OTHER_MODEL_ID,
        }
    )

    await _start(env)

    assert stranger in env.processes.alive
    assert len(env.processes.commands) == 1
    assert _runtime_pid() != stranger
    assert await _titling_works()


async def test_runtime_file_with_a_matching_start_time_is_adopted(env: _Env) -> None:
    survivor = env.processes.new_pid()
    env.processes.alive.add(survivor)
    _write_runtime_file(
        {
            "pid": survivor,
            "created": env.processes.created[survivor],
            "port": 8043,
            "model_id": DEFAULT_HOUSEKEEPER_LLM_ID,
        }
    )

    await _start(env)

    assert env.processes.commands == []
    assert await _titling_works()


async def test_runtime_file_without_a_start_time_is_matched_by_pid(env: _Env) -> None:
    """A file written before start times were recorded still lets kodo adopt its titler."""
    survivor = env.processes.new_pid()
    env.processes.alive.add(survivor)
    _write_runtime_file({"pid": survivor, "port": 8043, "model_id": DEFAULT_HOUSEKEEPER_LLM_ID})

    await _start(env)

    assert env.processes.commands == []
    assert await _titling_works()


async def test_a_spawned_titler_records_its_start_time(env: _Env) -> None:
    await _start(env)

    runtime = json.loads(_runtime_file().read_text(encoding="utf-8"))
    assert runtime["created"] == env.processes.created[runtime["pid"]]


async def test_orphan_running_another_model_that_ignores_sigterm_is_killed(env: _Env) -> None:
    orphan = env.processes.new_pid()
    env.processes.alive.add(orphan)
    env.processes.ignores_sigterm.add(orphan)
    _write_runtime_file({"pid": orphan, "port": 8043, "model_id": _OTHER_MODEL_ID})

    await _start(env)

    assert orphan not in env.processes.alive
    assert await _titling_works()
    assert _runtime_pid() != orphan


# ---------------------------------------------------------------------------
# Restart / stop
# ---------------------------------------------------------------------------


async def test_start_titling_respawns_a_server_that_died(env: _Env) -> None:
    await _start(env)
    env.processes.alive.clear()
    assert not await _titling_works()

    await _start(env)

    assert len(env.processes.commands) == 2
    assert await _titling_works()


async def test_stop_titling_after_the_server_died_clears_it(env: _Env) -> None:
    await _start(env)
    env.processes.alive.clear()

    await stop_titling()

    assert not await _titling_works()


async def test_stop_titling_kills_a_server_that_ignores_sigterm(env: _Env) -> None:
    await _start(env)
    pid = _runtime_pid()
    env.processes.ignores_sigterm.add(pid)

    await stop_titling()

    assert pid not in env.processes.alive
    assert not _runtime_file().exists()
    assert not await _titling_works()


async def test_stop_titling_swallows_a_stop_failure(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    await _start(env)
    env.processes.sigterm_error = RuntimeError("signal delivery exploded")

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stop_titling()

    assert "failed to stop titler llama-server" in caplog.text
    assert not await _titling_works()


# ---------------------------------------------------------------------------
# Model availability
# ---------------------------------------------------------------------------


async def test_download_that_never_lands_leaves_titling_unavailable(env: _Env) -> None:
    env.models.ready.clear()
    env.models.download_lands = False

    await _start(env)

    assert env.models.downloads == [DEFAULT_HOUSEKEEPER_LLM_ID]
    assert env.processes.commands == []
    assert not await _titling_works()


async def test_background_download_for_a_pending_switch_is_not_duplicated(env: _Env) -> None:
    await _start(env)
    gate = asyncio.Event()
    env.models.download_gate = gate

    await _start(env, _OTHER_MODEL_ID)
    await _start(env, _OTHER_MODEL_ID)
    gate.set()
    await _drain_background_tasks()

    assert env.models.downloads == [_OTHER_MODEL_ID]
    # The original model kept serving the whole time.
    assert len(env.processes.commands) == 1
    assert await _titling_works()

    # Once landed, explicitly re-selecting the model swaps the server over.
    await _start(env, _OTHER_MODEL_ID)
    assert len(env.processes.commands) == 2
    assert json.loads(_runtime_file().read_text(encoding="utf-8"))["model_id"] == _OTHER_MODEL_ID


async def test_failed_background_download_is_logged_and_retried_on_the_next_call(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    await _start(env)
    env.models.download_error = OSError("connection reset")

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _start(env, _OTHER_MODEL_ID)
        await _drain_background_tasks()

    assert "failed to download" in caplog.text
    assert await _titling_works()

    # The failure did not leave the model marked as "already downloading".
    env.models.download_error = None
    await _start(env, _OTHER_MODEL_ID)
    await _drain_background_tasks()
    assert env.models.downloads == [_OTHER_MODEL_ID, _OTHER_MODEL_ID]
    assert _OTHER_MODEL_ID in env.models.ready


# ---------------------------------------------------------------------------
# Retired-model purge
# ---------------------------------------------------------------------------

# Was a catalog entry until Nanbeige4.3 3B replaced it; any id not in the
# catalog behaves the same.
_RETIRED_ID = "nanbeige42-3b-titler"


def _seed_downloaded(*model_ids: str) -> None:
    """Record each id as fully downloaded in the titler cache, with a file on disk."""
    root = titler_home_dir()
    state: dict[str, object] = {}
    for model_id in model_ids:
        filename = f"{model_id}.gguf"
        (root / model_id).mkdir(parents=True)
        (root / model_id / filename).write_bytes(b"GGUF")
        state[model_id] = {
            "model_id": model_id,
            "repo_id": f"someone/{model_id}",
            "revision": "main",
            "commit_hash": None,
            "files": [
                {
                    "filename": filename,
                    "role": "main",
                    "repo_id": f"someone/{model_id}",
                    "revision": "main",
                    "size": 4,
                    "etag": "etag",
                    "downloaded_bytes": 4,
                    "status": "completed",
                    "error": "",
                    "bytes_per_second": None,
                }
            ],
            "created_at": "2026-08-10T03:57:44+00:00",
            "updated_at": "2026-08-10T03:58:22+00:00",
        }
    (root / "manager-state.json").write_text(json.dumps(state), encoding="utf-8")


def _cached_ids() -> set[str]:
    return {record.model_id for record in LocalModelManager(titler_home_dir()).list_models()}


def test_the_retired_id_is_not_in_the_catalog() -> None:
    assert _RETIRED_ID not in HOUSEKEEPER_LLM_OPTIONS


async def test_start_titling_deletes_a_model_that_left_the_catalog(env: _Env) -> None:
    _seed_downloaded(DEFAULT_HOUSEKEEPER_LLM_ID, _OTHER_MODEL_ID, _RETIRED_ID)

    await _start(env)

    assert _cached_ids() == {DEFAULT_HOUSEKEEPER_LLM_ID, _OTHER_MODEL_ID}
    assert not (titler_home_dir() / _RETIRED_ID).exists()
    assert (titler_home_dir() / _OTHER_MODEL_ID / f"{_OTHER_MODEL_ID}.gguf").is_file()
    assert await _titling_works()


async def test_the_purge_runs_even_when_llama_cpp_is_not_installed(env: _Env) -> None:
    (env.kodo_dir / "llama.cpp" / "llama-meta.json").unlink()
    _seed_downloaded(DEFAULT_HOUSEKEEPER_LLM_ID, _RETIRED_ID)

    await _start(env)

    assert env.processes.commands == []
    assert _cached_ids() == {DEFAULT_HOUSEKEEPER_LLM_ID}


async def test_an_orphan_serving_a_retired_model_is_stopped_and_its_model_deleted(
    env: _Env,
) -> None:
    orphan = env.processes.new_pid()
    env.processes.alive.add(orphan)
    _write_runtime_file(
        {
            "pid": orphan,
            "created": env.processes.created[orphan],
            "port": 8043,
            "model_id": _RETIRED_ID,
        }
    )
    _seed_downloaded(DEFAULT_HOUSEKEEPER_LLM_ID, _RETIRED_ID)

    await _start(env)

    assert orphan not in env.processes.alive
    assert _cached_ids() == {DEFAULT_HOUSEKEEPER_LLM_ID}


async def test_purge_returns_what_it_removed_and_is_idempotent(env: _Env) -> None:
    _seed_downloaded(DEFAULT_HOUSEKEEPER_LLM_ID, _RETIRED_ID, "qwen3-06b-titler")

    assert await purge_unknown_housekeeper_models() == [_RETIRED_ID, "qwen3-06b-titler"]
    assert await purge_unknown_housekeeper_models() == []
    assert _cached_ids() == {DEFAULT_HOUSEKEEPER_LLM_ID}


async def test_purge_keeps_a_retired_model_a_live_titler_still_serves(env: _Env) -> None:
    survivor = env.processes.new_pid()
    env.processes.alive.add(survivor)
    _write_runtime_file(
        {
            "pid": survivor,
            "created": env.processes.created[survivor],
            "port": 8043,
            "model_id": _RETIRED_ID,
        }
    )
    _seed_downloaded(_RETIRED_ID, "qwen3-06b-titler")

    assert await purge_unknown_housekeeper_models() == ["qwen3-06b-titler"]
    assert _cached_ids() == {_RETIRED_ID}

    # Once that titler is gone, the next purge takes its model too.
    env.processes.alive.discard(survivor)
    assert await purge_unknown_housekeeper_models() == [_RETIRED_ID]


async def test_purge_removes_nothing_while_a_titler_of_unrecorded_model_runs(env: _Env) -> None:
    survivor = env.processes.new_pid()
    env.processes.alive.add(survivor)
    _write_runtime_file({"pid": survivor, "created": env.processes.created[survivor], "port": 8043})
    _seed_downloaded(DEFAULT_HOUSEKEEPER_LLM_ID, _RETIRED_ID)

    assert await purge_unknown_housekeeper_models() == []
    assert _cached_ids() == {DEFAULT_HOUSEKEEPER_LLM_ID, _RETIRED_ID}


async def test_a_purge_that_cannot_get_the_titler_lock_is_skipped_without_raising(
    env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    _seed_downloaded(DEFAULT_HOUSEKEEPER_LLM_ID, _RETIRED_ID)
    release = _hold_titler_lock()
    try:
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            assert await purge_unknown_housekeeper_models() == []
    finally:
        release()

    assert "failed to remove retired housekeeper models" in caplog.text
    assert _cached_ids() == {DEFAULT_HOUSEKEEPER_LLM_ID, _RETIRED_ID}
