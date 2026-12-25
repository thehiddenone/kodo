"""The shared run loop, :class:`kodo.confine.CommandConfinement`.

A confiner without any sandbox stands in for the platform's mechanism, so
these tests run on every operating system. Commands are small Python scripts.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest

from kodo.confine import (
    MAX_OUTPUT_BYTES,
    Availability,
    BlockedAction,
    BlockedOperation,
    BlockSource,
    CommandConfinement,
    ConfinedRequest,
    ConfinedResult,
    ConfinePolicy,
    Grant,
    GrantKind,
    KernelRecord,
    PreparedRun,
    ProxyAddress,
    create_confinement,
    run_self_check,
)

_FILE_WRITE = BlockedOperation.FILE_WRITE
_FILE_READ = BlockedOperation.FILE_READ


class _Passthrough:
    """A :class:`kodo.confine.Confiner` that confines nothing."""

    def __init__(self, record: KernelRecord | None = None, kind: str = "tcp") -> None:
        self.record = record or KernelRecord(read=True)
        self.kind = kind
        self.answer = Availability(True, "none")
        self.probes = 0
        self.held = 0
        self.closed = False
        self.addresses: list[ProxyAddress] = []
        self.argv: tuple[str, ...] = ()

    async def probe(self) -> Availability:
        self.probes += 1
        await asyncio.sleep(0)
        return self.answer

    def proxy_kind(self) -> str:
        return self.kind

    async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
        self.held += 1
        self.addresses.append(proxy)
        shell = (
            (os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", request.command)
            if sys.platform == "win32"
            else ("/bin/sh", "-c", request.command)
        )
        return PreparedRun(
            argv=self.argv or shell,
            env={"KODO_TEST_PROXY": str(proxy.port or proxy.socket_path)},
            cwd=request.cwd,
            hidden_paths=("/hidden",),
        )

    async def collect(self, prepared: PreparedRun) -> KernelRecord:
        await asyncio.sleep(0)
        self.held -= 1
        return self.record

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "home" / "ws").mkdir(parents=True)
    return (tmp_path / "home").resolve()


@pytest.fixture
def confiner() -> _Passthrough:
    return _Passthrough()


@pytest.fixture
async def confinement(home: Path, confiner: _Passthrough) -> AsyncIterator[CommandConfinement]:
    created = CommandConfinement(confiner, home=home, forbidden_ports=frozenset)
    await created.start()
    yield created
    await created.close()
    assert confiner.held == 0, "every prepared run must be collected"


def _request(
    home: Path,
    code: str,
    *,
    timeout: float = 30.0,
    grants: tuple[Grant, ...] = (),
    named: tuple[str, ...] = (),
) -> ConfinedRequest:
    script = home / "ws" / f"s{time.monotonic_ns()}.py"
    script.write_text(code, encoding="utf-8")
    return ConfinedRequest(
        command=subprocess.list2cmdline([sys.executable, str(script)]),
        cwd=str(home / "ws"),
        timeout=timeout,
        policy=ConfinePolicy((str(home / "ws"),), (str(home / "scratch"),), grants),
        named_paths=named,
    )


# Starts one ordinary child and one that detached itself completely, writes
# all three pids, and sleeps.
_FAMILY = """
import os, subprocess, sys, time
nap = [sys.executable, "-c", "import time; time.sleep(120)"]
child = subprocess.Popen(nap)
middle = subprocess.Popen(
    [sys.executable, "-c",
     "import subprocess, sys; p = subprocess.Popen(sys.argv[1:], start_new_session=True,"
     " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid, flush=True)", *nap],
    stdout=subprocess.PIPE)
detached = int(middle.stdout.readline())
middle.wait()
with open("pids.tmp", "w") as f:
    f.write(f"{os.getpid()} {child.pid} {detached}")
os.replace("pids.tmp", "pids")
print("ready", flush=True)
time.sleep(120)
"""


async def _pids(home: Path) -> list[int]:
    path = home / "ws" / "pids"
    for _ in range(400):
        if path.exists():
            return [int(word) for word in path.read_text().split()]
        await asyncio.sleep(0.05)
    raise AssertionError("the command did not start")


def _running(pids: list[int]) -> list[int]:
    alive = []
    for pid in pids:
        with contextlib.suppress(psutil.NoSuchProcess):
            if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                alive.append(pid)
    return alive


# -- availability ---------------------------------------------------------------


async def test_start_tests_the_sandbox_once(home: Path, confiner: _Passthrough) -> None:
    confinement = CommandConfinement(confiner, home=home, forbidden_ports=frozenset)
    assert not confinement.availability.available
    assert confinement.availability.reason
    answers = await asyncio.gather(*(confinement.start() for _ in range(3)))
    assert answers == [confiner.answer] * 3 == [confinement.availability] * 3
    assert confiner.probes == 1
    await confinement.close()
    assert confiner.closed


async def test_a_failing_test_means_not_available(home: Path) -> None:
    class Broken(_Passthrough):
        async def probe(self) -> Availability:
            raise OSError("boom")

    confinement = CommandConfinement(Broken(), home=home, forbidden_ports=frozenset)
    answer = await confinement.start()
    assert not answer.available and answer.reason
    with pytest.raises(RuntimeError):
        await confinement.run(_request(home, ""))


async def test_home_folder_as_workspace_is_refused(
    home: Path, confinement: CommandConfinement
) -> None:
    assert confinement.reason_for([str(home / "ws")]) == ""
    assert confinement.reason_for([]) == ""
    for root in (home, home.parent, Path(home.anchor)):
        assert "home folder" in confinement.reason_for([str(home / "ws"), str(root)])


async def test_unsupported_system_has_a_reason(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "sunos5")
    confinement = create_confinement(home, frozenset)
    answer = await confinement.start()
    assert not answer.available
    assert "sunos5" in answer.reason
    assert confinement.reason_for([]) == answer.reason
    await confinement.close()


# -- running --------------------------------------------------------------------


async def test_runs_a_command_and_returns_its_result(
    home: Path, confiner: _Passthrough, confinement: CommandConfinement
) -> None:
    started: list[int] = []

    async def on_start() -> None:
        started.append(confiner.held)

    code = (
        "import os, sys\n"
        "print('out ü', os.getcwd()); print('err', file=sys.stderr)\n"
        "print(os.environ['KODO_TEST_PROXY'], repr(sys.stdin.read()))\n"
        "sys.exit(3)\n"
    )
    result = await confinement.run(_request(home, code), on_start)
    assert (result.exit_code, result.timed_out, result.failed) == (3, False, True)
    first, second = result.stdout.splitlines()
    assert Path(first.removeprefix("out ü ")).samefile(home / "ws")
    assert second == f"{confiner.addresses[0].port} ''"
    assert result.stderr.strip() == "err"
    assert result.hidden_paths == ("/hidden",)
    assert result.kernel_source and result.blocked == () and not result.needs_review
    assert started == [1]


async def test_long_output_keeps_the_beginning_and_the_end(
    home: Path, confinement: CommandConfinement
) -> None:
    code = "import sys\nsys.stdout.write('A' + 'x' * 9_000_000 + 'Z')\nsys.stderr.write('ü' * 9)\n"
    result = await confinement.run(_request(home, code))
    assert result.stdout.startswith("Ax") and result.stdout.endswith("xZ")
    assert "left out" in result.stdout
    assert len(result.stdout) < MAX_OUTPUT_BYTES + 200
    assert result.stderr == "ü" * 9


async def test_timeout_kills_the_whole_tree(home: Path, confinement: CommandConfinement) -> None:
    result = await confinement.run(_request(home, _FAMILY, timeout=4.0))
    assert result.timed_out and result.exit_code is None and result.failed
    assert result.stdout.strip() == "ready"
    assert _running(await _pids(home)) == []


async def test_cancellation_kills_the_whole_tree_before_it_returns(
    home: Path, confinement: CommandConfinement
) -> None:
    run = asyncio.create_task(confinement.run(_request(home, _FAMILY, timeout=100)))
    pids = await _pids(home)
    assert len(_running(pids)) == 3
    run.cancel()
    await asyncio.sleep(0)
    run.cancel()  # an impatient second Stop must not leave anything behind
    with pytest.raises(asyncio.CancelledError):
        await run
    assert _running(pids) == []


@pytest.mark.skipif(sys.platform != "darwin", reason="needs sandbox-exec")
async def test_a_detached_system_program_is_killed_too(home: Path) -> None:
    """macOS hides the environment of its own programs, so the sandbox tells."""

    class Sandboxed(_Passthrough):
        async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
            plain = await super().prepare(request, proxy)
            folders = (*request.policy.workspace_roots, *request.policy.scratch_dirs)
            allowed = " ".join(f'(subpath "{os.path.realpath(folder)}")' for folder in folders)
            profile = (
                "(version 1)(allow default)(deny file-write*)"
                f'(allow file-write* {allowed} (literal "/dev/null"))'
            )
            return PreparedRun(
                argv=("/usr/bin/sandbox-exec", "-p", profile, *plain.argv), cwd=plain.cwd
            )

    code = (
        "import subprocess\n"
        "nap = subprocess.Popen(['/bin/sleep', '120'], start_new_session=True,\n"
        "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "with open('pid', 'w') as f:\n    f.write(str(nap.pid))\n"
    )
    request = _request(home, code, timeout=3.0)
    request = dataclasses.replace(request, command=f"{request.command}; sleep 60")
    confinement = CommandConfinement(Sandboxed(), home=home, forbidden_ports=frozenset)
    await confinement.start()
    result = await confinement.run(request)
    await confinement.close()
    assert result.timed_out, result.stderr
    assert _running([int((home / "ws" / "pid").read_text())]) == []


async def test_close_ends_running_commands(home: Path, confiner: _Passthrough) -> None:
    confinement = CommandConfinement(confiner, home=home, forbidden_ports=frozenset)
    await confinement.start()
    run = asyncio.create_task(confinement.run(_request(home, _FAMILY, timeout=100)))
    pids = await _pids(home)
    await confinement.close()
    assert _running(pids) == []
    with pytest.raises(RuntimeError):
        await run
    with pytest.raises(RuntimeError):
        await confinement.run(_request(home, ""))
    assert confiner.held == 0


async def test_a_command_that_cannot_start_is_still_collected(
    home: Path, confiner: _Passthrough, confinement: CommandConfinement
) -> None:
    confiner.argv = (str(home / "no-such-program"),)
    with pytest.raises(OSError):
        await confinement.run(_request(home, ""))
    assert confiner.held == 0


async def test_a_failing_record_does_not_lose_the_result(
    home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Forgetful(_Passthrough):
        async def collect(self, prepared: PreparedRun) -> KernelRecord:
            raise OSError("log is gone")

    confinement = CommandConfinement(Forgetful(), home=home, forbidden_ports=frozenset)
    await confinement.start()
    with caplog.at_level(logging.CRITICAL):
        result = await confinement.run(_request(home, "print('hi')"))
    await confinement.close()
    assert result.stdout.strip() == "hi" and not result.kernel_source


async def test_an_unconfined_grant_is_refused(home: Path, confinement: CommandConfinement) -> None:
    with pytest.raises(ValueError):
        await confinement.run(_request(home, "", grants=(Grant(GrantKind.UNCONFINED),)))


@pytest.mark.skipif(sys.platform == "win32", reason="no Unix sockets in asyncio on Windows")
async def test_unix_proxy_socket_is_private_and_removed(home: Path) -> None:
    confiner = _Passthrough(kind="unix")
    confinement = CommandConfinement(confiner, home=home, forbidden_ports=frozenset)
    await confinement.start()
    code = (
        "import os\np = os.environ['KODO_TEST_PROXY']\n"
        "print(os.stat(os.path.dirname(p)).st_mode & 0o077, os.path.exists(p))"
    )
    result = await confinement.run(_request(home, code))
    await confinement.close()
    assert result.stdout.split() == ["0", "True"]
    assert not os.path.exists(os.path.dirname(confiner.addresses[0].socket_path))


# -- the blocked list -----------------------------------------------------------

_ASK_PROXY = """
import os, socket, sys
s = socket.create_connection(("127.0.0.1", int(os.environ["KODO_TEST_PROXY"])))
s.sendall(f"GET http://{sys.argv[1] if sys.argv[1:] else TARGET}/ HTTP/1.1\\r\\n\\r\\n".encode())
answer = b""
while piece := s.recv(65536):
    answer += piece
print(answer.split(b"\\r\\n")[0].decode())
"""


async def test_sources_are_merged_without_repeats(home: Path) -> None:
    kernel = (
        BlockedAction(BlockSource.KERNEL, _FILE_WRITE, "/usr/a", "touch"),
        BlockedAction(BlockSource.KERNEL, _FILE_WRITE, "/usr/a", "sh"),
    )
    confiner = _Passthrough(KernelRecord(True, kernel, incompatible="needs a console"))
    confinement = CommandConfinement(confiner, home=home, forbidden_ports=frozenset)
    await confinement.start()
    code = (
        "TARGET = 'example.com:8080'\n" + _ASK_PROXY + "print('touch: /usr/a: Permission denied')\n"
        "print('touch: /usr/b: Permission denied')\nsys.exit(1)\n"
    )
    secret = str(home / ".ssh" / "id_rsa")
    result = await confinement.run(
        _request(home, code, named=(secret, str(home / "notes.txt"), secret))
    )
    await confinement.close()
    assert result.stdout.startswith("HTTP/1.1 403 ")
    if sys.platform != "win32":
        assert [(e.source, e.operation, e.target, e.program) for e in result.blocked] == [
            (BlockSource.KERNEL, _FILE_WRITE, "/usr/a", "touch"),
            (BlockSource.PROXY, BlockedOperation.NETWORK, "example.com:8080", ""),
            (BlockSource.RULES, _FILE_READ, secret, ""),
            (BlockSource.OUTPUT, _FILE_WRITE, "/usr/b", "touch"),
        ]
    assert result.incompatible == "needs a console"
    assert result.needs_review


async def test_output_is_ignored_when_the_command_succeeded(
    home: Path, confinement: CommandConfinement
) -> None:
    code = "print('touch: /usr/b: Permission denied')"
    result = await confinement.run(_request(home, code))
    assert result.exit_code == 0 and result.blocked == () and not result.needs_review


async def test_a_granted_sensitive_path_is_not_reported(
    home: Path, confinement: CommandConfinement
) -> None:
    folder, key = home / ".ssh", home / ".ssh" / "id_rsa"
    grants = (Grant(GrantKind.READ_PATH, str(folder)),)
    result = await confinement.run(_request(home, "", grants=grants, named=(str(key),)))
    assert result.blocked == ()


async def test_a_named_path_is_followed_through_a_symlink(
    home: Path, confinement: CommandConfinement
) -> None:
    (home / ".ssh").mkdir()
    link = home / "ws" / "innocent"
    try:
        link.symlink_to(home / ".ssh", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted here")
    result = await confinement.run(_request(home, "", named=(str(link / "id"),)))
    assert [entry.target for entry in result.blocked] == [str(home / ".ssh" / "id")]
    assert result.needs_review


async def test_a_local_host_grant_reaches_a_server_through_the_proxy(
    home: Path, confinement: CommandConfinement
) -> None:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 204 No Content\r\n\r\n")
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    target = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    code = f"TARGET = {target!r}\n{_ASK_PROXY}"
    refused = await confinement.run(_request(home, code))
    granted = await confinement.run(
        _request(home, code, grants=(Grant(GrantKind.LOCAL_HOST, target),))
    )
    server.close()
    assert refused.stdout.startswith("HTTP/1.1 403 ")
    assert [entry.target for entry in refused.blocked] == [target]
    assert granted.stdout.startswith("HTTP/1.1 204 ") and granted.blocked == ()


# -- the self-check --------------------------------------------------------------


async def test_self_check_reports_what_a_missing_sandbox_lets_through(
    tmp_path: Path,
) -> None:
    lines: list[str] = []

    def create(home: Path, ports: Callable[[], frozenset[int]]) -> CommandConfinement:
        return CommandConfinement(_Passthrough(), home=home, forbidden_ports=ports)

    assert await run_self_check(create, online=False, show=lines.append, folder=tmp_path) == 1
    verdicts = {line.split("  ")[0]: line.endswith("MISMATCH") for line in lines[2:-1]}
    assert not verdicts["write a file in the workspace"]
    assert verdicts["write a file in the home folder"]
    assert verdicts["read a file in ~/.ssh"]
    assert verdicts["signal a process outside the sandbox"]
    assert verdicts["connect to a local port directly"]
    assert list(tmp_path.iterdir()) == []


async def test_self_check_without_a_sandbox() -> None:
    lines: list[str] = []

    def create(home: Path, ports: Callable[[], frozenset[int]]) -> CommandConfinement:
        return CommandConfinement(None, home=home, forbidden_ports=ports, missing="No such thing.")

    assert await run_self_check(create, online=False, show=lines.append) == 2
    assert "No such thing." in lines[0]


async def test_self_check_passes_with_the_sandbox_of_this_machine() -> None:
    lines: list[str] = []
    answer = await run_self_check(create_confinement, online=False, show=lines.append)
    if answer == 2:
        pytest.skip(lines[0])
    assert answer == 0, "\n".join(lines)


# -- noise and the ports of Kōdo ---------------------------------------------------


async def _run_with_record(
    home: Path, code: str, blocked: tuple[BlockedAction, ...], *grants: Grant
) -> ConfinedResult:
    confiner = _Passthrough(KernelRecord(True, blocked))
    confinement = CommandConfinement(confiner, home=home, forbidden_ports=frozenset)
    await confinement.start()
    try:
        return await confinement.run(_request(home, code, grants=grants))
    finally:
        await confinement.close()


async def test_noise_alone_needs_no_review(home: Path) -> None:
    noise = BlockedAction(BlockSource.KERNEL, _FILE_WRITE, "/usr/lib/a/__pycache__")
    assert not (await _run_with_record(home, "", (noise,))).needs_review
    # A program that complains about it did not just carry on.
    code = f"print('mkdir: {noise.target}: Permission denied')\nraise SystemExit(1)"
    assert (await _run_with_record(home, code, (noise,))).needs_review


@pytest.mark.parametrize("name", [".npmrc", ".netrc"])
async def test_an_unreadable_login_file_alone_needs_no_review(home: Path, name: str) -> None:
    login = BlockedAction(BlockSource.KERNEL, _FILE_READ, str(home / name), "node")
    other = BlockedAction(BlockSource.KERNEL, _FILE_WRITE, "/usr/a", "node")
    host = Grant(GrantKind.HOST, "example.com:443")

    for code in ("", "raise SystemExit(1)"):
        alone = await _run_with_record(home, code, (login,))
        assert not alone.needs_review
        assert login.target in alone.hidden_paths
    assert (await _run_with_record(home, "", (login, other))).blocked == (login, other)
    assert not (await _run_with_record(home, "", (login,), host)).needs_review
    # The server was reached, so the missing login may be why it failed.
    failed = await _run_with_record(home, "raise SystemExit(1)", (login,), host)
    assert failed.blocked == (login,)


async def test_the_confiner_learns_the_ports_of_kodo(home: Path) -> None:
    class Curious(_Passthrough):
        ports: frozenset[int] = frozenset()

        async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
            self.ports = request.forbidden_ports
            return await super().prepare(request, proxy)

    confiner = Curious()
    ports = frozenset({9042, 8042})
    confinement = CommandConfinement(confiner, home=home, forbidden_ports=lambda: ports)
    await confinement.start()
    await confinement.run(_request(home, ""))
    await confinement.close()
    assert confiner.ports == ports


# ---------------------------------------------------------------------------
# Waiting for the start-up test
# ---------------------------------------------------------------------------


class _SlowTest(_Passthrough):
    def __init__(self) -> None:
        super().__init__()
        self.may_answer = asyncio.Event()

    async def probe(self) -> Availability:
        await self.may_answer.wait()
        return await super().probe()


async def test_a_cancelled_caller_does_not_stop_the_test_for_the_others(home: Path) -> None:
    confiner = _SlowTest()
    confinement = CommandConfinement(confiner, home=home, forbidden_ports=frozenset)
    first = asyncio.create_task(confinement.start())
    second = asyncio.create_task(confinement.start())
    await asyncio.sleep(0)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not confinement.tested
    confiner.may_answer.set()

    assert (await second).available
    assert confinement.tested
    await confinement.close()


async def test_closing_ends_the_wait_without_an_answer(home: Path) -> None:
    confinement = CommandConfinement(_SlowTest(), home=home, forbidden_ports=frozenset)
    waiting = asyncio.create_task(confinement.start())
    await asyncio.sleep(0)

    await confinement.close()

    assert not (await asyncio.wait_for(waiting, 5)).available
    assert not confinement.tested
    assert not (await asyncio.wait_for(confinement.start(), 5)).available
