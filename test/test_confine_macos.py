"""The macOS confiner: the profile it generates, and real confined runs."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from kodo.confine import (
    BlockedAction,
    BlockedOperation,
    BlockSource,
    ConfinedRequest,
    ConfinePolicy,
    Grant,
    GrantKind,
    KernelRecord,
    MacConfiner,
    PreparedRun,
    ProxyAddress,
    create_confinement,
    sensitive_paths,
    startup_paths,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the profile holds POSIX paths")

type _Expression = str | list["_Expression"]


def _parse(text: str) -> list[_Expression]:
    stack: list[list[_Expression]] = [[]]
    for token in re.findall(r'"[^"]*"|#"[^"]*"|[()]|[^\s()]+', text):
        if token == "(":
            stack.append([])
        elif token == ")":
            done = stack.pop()
            stack[-1].append(done)
        else:
            stack[-1].append(token)
    assert len(stack) == 1, "unbalanced profile"
    return stack[0]


@dataclass(frozen=True)
class _Rules:
    """The generated profile, read the way the sandbox reads it: last match wins."""

    argv: tuple[str, ...]

    @property
    def text(self) -> str:
        return self.argv[2]

    @property
    def params(self) -> dict[str, str]:
        definitions = [arg[2:] for arg in self.argv[3 : self.argv.index("--")]]
        return dict(definition.split("=", 1) for definition in definitions)

    def allows(self, operation: str, path: Path | str) -> bool:
        verdict = True
        for rule in _parse(self.text):
            assert isinstance(rule, list)
            if rule[0] not in ("allow", "deny"):
                continue
            names = [item for item in rule[1:] if isinstance(item, str)]
            filters = [item for item in rule[1:] if isinstance(item, list) and item[0] != "with"]
            if not any(self.__covers(name, operation) for name in names):
                continue
            if not filters or any(self.__matches(item, str(path)) for item in filters):
                verdict = rule[0] == "allow"
        return verdict

    @staticmethod
    def __covers(name: str, operation: str) -> bool:
        return operation.startswith(name[:-1]) if name.endswith("*") else operation == name

    def __matches(self, item: list[_Expression], path: str) -> bool:
        kind, value = item[0], item[1]
        if isinstance(value, list):
            assert value[0] == "param" and isinstance(value[1], str)
            value = self.params[value[1].strip('"')]
        elif value.startswith("#"):
            return kind == "regex" and re.search(value[2:-1], path) is not None
        else:
            value = value.strip('"')
        if kind == "subpath":
            return path == value or path.startswith(value + "/")
        return kind == "literal" and path == value


@pytest.fixture
def home() -> Path:
    # It need not exist, and tmp_path would lie in the always writable temp folder.
    return Path("/Users/kodo-test-user")


@pytest.fixture
def root(home: Path) -> Path:
    return home / "proj"


@pytest.fixture(autouse=True)
def _plain_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/usr/bin:/bin")


async def _prepare(home: Path, policy: ConfinePolicy, command: str = "true") -> PreparedRun:
    confiner = MacConfiner(home)
    try:
        return await confiner.prepare(ConfinedRequest(command, "/", 5, policy), ProxyAddress(4711))
    finally:
        await confiner.close()


async def _rules(home: Path, policy: ConfinePolicy) -> _Rules:
    return _Rules((await _prepare(home, policy)).argv)


# ----------------------------------------------------------------------
# The profile
# ----------------------------------------------------------------------


async def test_command_is_the_last_argument(home: Path, root: Path) -> None:
    command = "echo '(allow default)' \"$HOME\""
    prepared = await _prepare(home, ConfinePolicy((str(root),)), command)
    assert prepared.argv[0] == "/usr/bin/sandbox-exec"
    assert prepared.argv[-4:] == ("--", "/bin/sh", "-c", command)
    assert prepared.cwd == "/"


async def test_writes_are_limited_to_roots_scratch_and_devices(home: Path, root: Path) -> None:
    scratch = home / "scratch"
    rules = await _rules(home, ConfinePolicy((str(root),), (str(scratch),)))
    for path in (root / "a" / "b", scratch / "x", "/dev/null", "/dev/ttys003"):
        assert rules.allows("file-write-create", path), path
    for path in (home / "a", home / "project2", "/usr/local/x", "/dev/disk0"):
        assert not rules.allows("file-write-create", path), path


async def test_sensitive_paths_are_neither_readable_nor_writable(home: Path, root: Path) -> None:
    rules = await _rules(home, ConfinePolicy((str(root),)))
    assert rules.allows("file-read-data", home / "other.txt")
    for listed in sensitive_paths(home):
        assert not rules.allows("file-read-data", listed), listed
        assert not rules.allows("file-read-metadata", f"{listed}/x"), listed
        assert not rules.allows("file-write-create", listed), listed
        # Otherwise ``ls -l ~`` counts as blocked.
        assert rules.allows("file-read-metadata", listed), listed


async def test_startup_paths_stay_closed_inside_a_root(home: Path) -> None:
    root = home / ".config"
    rules = await _rules(home, ConfinePolicy((str(root),)))
    assert rules.allows("file-write-create", root / "app" / "x")
    for listed in startup_paths(home):
        assert not rules.allows("file-write-create", f"{listed}/x"), listed


async def test_folders_above_a_listed_path_cannot_be_renamed(home: Path) -> None:
    root = home / "Library"
    listed = [path for path in startup_paths(home) if path.startswith(f"{root}/")]
    listed += [path for path in sensitive_paths(home) if path.startswith(f"{root}/")]
    assert listed, "the lists hold nothing under ~/Library any more; pick another root"
    rules = await _rules(home, ConfinePolicy((str(root),)))
    for path in listed:
        folder = Path(path).parent
        while folder != home:
            assert not rules.allows("file-write-unlink", folder), folder
            folder = folder.parent


async def test_path_folders_are_closed_unless_they_belong_to_the_workspace(
    home: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = [home / ".tools" / "bin", root / ".venv" / "bin", home, root, "relative"]
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, entries)))
    rules = await _rules(home, ConfinePolicy((str(root),)))
    assert not rules.allows("file-write-create", home / ".tools" / "bin" / "x")
    assert rules.allows("file-write-create", root / ".venv" / "bin" / "x")
    assert rules.allows("file-write-create", root / "x")


async def test_a_path_folder_below_a_sensitive_one_stays_readable(
    home: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = Path(sensitive_paths(home)[0])
    monkeypatch.setenv("PATH", str(listed / "bin"))
    rules = await _rules(home, ConfinePolicy((str(root),)))
    assert rules.allows("file-read-data", listed / "bin" / "tool")
    assert not rules.allows("file-read-data", listed / "secret")
    assert not rules.allows("file-write-create", listed / "bin" / "tool")


async def test_scratch_folder_under_the_sessions_folder_is_open(home: Path, root: Path) -> None:
    session = home / ".kodo" / "sessions" / "s1"
    rules = await _rules(home, ConfinePolicy((str(root),), (str(session / "scratch"),)))
    assert rules.allows("file-write-create", session / "scratch" / "x")
    assert rules.allows("file-read-data", session / "scratch" / "x")
    assert rules.allows("file-read-metadata", session)
    assert not rules.allows("file-write-create", session / "kodo.jsonl")
    assert not rules.allows("file-read-data", session / "kodo.jsonl")


async def test_protected_places_in_every_root(home: Path) -> None:
    roots = [home / "one", home / "two"]
    rules = await _rules(home, ConfinePolicy(tuple(map(str, roots))))
    for root in roots:
        assert rules.allows("file-write-create", root / ".git" / "index.lock")
        assert rules.allows("file-write-create", root / ".github" / "x")
        for name in (".kodo/kodo.md", ".git/hooks/pre-commit", ".git/config", ".git/commondir"):
            assert not rules.allows("file-write-create", root / name), name
        # Otherwise the folder is renamed, changed and renamed back.
        for folder in (root, root / ".git"):
            assert not rules.allows("file-write-unlink", folder), folder
            assert not rules.allows("file-write-create", folder), folder


async def test_a_protected_place_opens_only_when_granted_by_name(home: Path, root: Path) -> None:
    config = root / ".git" / "config"
    grant = Grant(GrantKind.WRITE_PATH, str(config))
    rules = await _rules(home, ConfinePolicy((str(root),), grants=(grant,)))
    assert rules.allows("file-write-unlink", config)
    assert not rules.allows("file-write-create", root / ".git" / "hooks" / "x")
    assert not rules.allows("file-write-unlink", root / ".git")

    grant = Grant(GrantKind.WRITE_PATH, str(root / ".git"))
    rules = await _rules(home, ConfinePolicy((str(root),), grants=(grant,)))
    assert not rules.allows("file-write-unlink", config)


async def test_path_grants(home: Path, root: Path) -> None:
    cache, gitconfig, ssh = home / ".npm", home / ".gitconfig", home / ".ssh"
    kodo = home / ".kodo" / "etc"
    grants = (
        Grant(GrantKind.WRITE_PATH, str(cache)),
        Grant(GrantKind.WRITE_PATH, str(gitconfig)),
        Grant(GrantKind.WRITE_PATH, str(kodo)),
        Grant(GrantKind.READ_PATH, str(kodo)),
        Grant(GrantKind.READ_PATH, str(ssh / "config")),
    )
    rules = await _rules(home, ConfinePolicy((str(root),), grants=grants))
    assert rules.allows("file-write-create", cache / "x")
    assert rules.allows("file-write-data", gitconfig)
    assert not rules.allows("file-write-create", kodo / "settings.json")
    assert not rules.allows("file-read-data", kodo / "settings.json")
    assert rules.allows("file-read-data", ssh / "config")
    assert not rules.allows("file-read-data", ssh / "id_rsa")


async def test_a_granted_folder_does_not_open_a_listed_path_inside_it(
    home: Path, root: Path
) -> None:
    grant = Grant(GrantKind.WRITE_PATH, str(home / ".config"))
    rules = await _rules(home, ConfinePolicy((str(root),), grants=(grant,)))
    assert rules.allows("file-write-create", home / ".config" / "app")
    assert not rules.allows("file-write-create", home / ".config" / "git" / "config")
    assert not rules.allows("file-write-unlink", home / ".config")


async def test_symlinks_are_resolved(tmp_path: Path) -> None:
    home, real, dotfiles = (tmp_path.resolve() / name for name in ("home", "real", "dotfiles"))
    for folder in (home, real, dotfiles):
        folder.mkdir()
    (home / "link").symlink_to(real)
    (home / ".zshrc").symlink_to(dotfiles / "zshrc")
    policy = ConfinePolicy((str(home / "link"), str(dotfiles)))
    rules = await _rules(home, policy)
    assert rules.allows("file-write-create", real / "x")
    assert not rules.allows("file-write-create", real / ".kodo" / "x")
    assert rules.allows("file-write-create", dotfiles / "vimrc")
    assert not rules.allows("file-write-data", dotfiles / "zshrc")
    assert not rules.allows("file-write-unlink", home / ".zshrc")


async def test_paths_never_become_profile_text(home: Path) -> None:
    root = home / 'x")) (allow file-write* (subpath "/'
    rules = await _rules(home, ConfinePolicy((str(root),)))
    assert str(root) in rules.params.values()
    assert str(home) not in rules.text
    assert not rules.allows("file-write-create", "/etc/x")


async def test_only_the_proxy_can_be_reached(home: Path, root: Path) -> None:
    prepared = await _prepare(home, ConfinePolicy((str(root),)))
    rules = _Rules(prepared.argv)
    assert not rules.allows("network-outbound", "/var/run/docker.sock")
    assert not rules.allows("network-bind", "")
    assert '(allow network-outbound (remote ip "localhost:4711"))' in rules.text
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        assert prepared.env[name] == prepared.env[name.lower()] == "http://127.0.0.1:4711"
    # An inherited NO_PROXY would send requests past the proxy.
    assert prepared.env["NO_PROXY"] == prepared.env["no_proxy"] == ""


async def test_network_and_socket_grants(home: Path, root: Path) -> None:
    socket_path = home / "docker.sock"
    grant = Grant(GrantKind.SOCKET, str(socket_path))
    rules = await _rules(home, ConfinePolicy((str(root),), grants=(grant,)))
    assert rules.allows("network-outbound", socket_path)
    assert not rules.allows("network-outbound", home / "other.sock")

    policy = ConfinePolicy((str(root),), grants=(Grant(GrantKind.NETWORK),))
    prepared = await _prepare(home, policy)
    assert _Rules(prepared.argv).allows("network-bind", "")
    assert prepared.env == {}


@pytest.mark.parametrize(
    "operation", ["lsopen", "appleevent-send", "job-creation", "user-preference-write"]
)
async def test_nothing_can_be_started_or_set_through_a_system_service(
    home: Path, root: Path, operation: str
) -> None:
    assert not (await _rules(home, ConfinePolicy((str(root),)))).allows(operation, "")


async def test_hidden_paths_stand_in_for_a_missing_record(tmp_path: Path) -> None:
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    confiner = MacConfiner(tmp_path)
    try:
        policy = ConfinePolicy((str(tmp_path / "proj"),))
        prepared = await confiner.prepare(ConfinedRequest("true", "/", 5, policy), ProxyAddress())
        record = await confiner.collect(prepared)
    finally:
        await confiner.close()
    assert prepared.hidden_paths == (() if record.read else (str(ssh),))


# ----------------------------------------------------------------------
# Real confined runs
# ----------------------------------------------------------------------


def _can_confine() -> bool:
    if sys.platform != "darwin":
        return False
    probe = ["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default)", "/usr/bin/true"]
    return subprocess.run(probe, check=False, capture_output=True).returncode == 0


_real = pytest.mark.skipif(not _can_confine(), reason="needs a working sandbox-exec")


@dataclass(frozen=True)
class _Outcome:
    code: int
    output: str
    record: KernelRecord

    def blocked(self, operation: BlockedOperation) -> set[str]:
        return {entry.target for entry in self.record.blocked if entry.operation is operation}


class _Sandbox:
    """Runs commands with ``root`` as the workspace and no scratch folder."""

    def __init__(self, confiner: MacConfiner, root: Path) -> None:
        self.__confiner = confiner
        self.__root = root

    async def run(
        self,
        command: str,
        *grants: Grant,
        scratch: Sequence[Path] = (),
        port: int = 0,
        forbidden: frozenset[int] = frozenset(),
    ) -> _Outcome:
        policy = ConfinePolicy((str(self.__root),), tuple(map(str, scratch)), grants)
        request = ConfinedRequest(command, str(self.__root), 20, policy, (), forbidden)
        prepared = await self.__confiner.prepare(request, ProxyAddress(port=port))
        process = await asyncio.create_subprocess_exec(
            *prepared.argv,
            cwd=prepared.cwd,
            env={**os.environ, **prepared.env},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await process.communicate()
        record = await self.__confiner.collect(prepared)
        return _Outcome(process.returncode or 0, output.decode(), record)


@pytest_asyncio.fixture
async def outside() -> AsyncIterator[Path]:
    # The confiner always opens the user's temp folder, which holds tmp_path.
    with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="kodo-confine-") as folder:
        yield Path(folder)


@pytest_asyncio.fixture
async def sandbox(outside: Path) -> AsyncIterator[_Sandbox]:
    home = outside / "home"
    root = home / "proj"
    for folder in (root / ".kodo", root / ".git" / "hooks", home / ".ssh"):
        folder.mkdir(parents=True)
    (root / ".git" / "config").write_text("[core]\n")
    (root / ".git" / "hooks" / "sample").write_text("old\n")
    (home / ".ssh" / "id_rsa").write_text("secret\n")
    confiner = MacConfiner(home)
    yield _Sandbox(confiner, root)
    await confiner.close()


@_real
async def test_probe_finds_the_mechanism(tmp_path: Path) -> None:
    confiner = MacConfiner(tmp_path)
    try:
        availability = await confiner.probe()
    finally:
        await confiner.close()
    assert availability.available, availability.reason
    assert availability.mechanism == "sandbox-exec"


@_real
async def test_write_inside_works_and_write_outside_is_blocked(
    sandbox: _Sandbox, outside: Path
) -> None:
    done = await sandbox.run("echo x > in.txt && mkdir -p a/b && mv in.txt a/b/ && cat a/b/in.txt")
    assert (done.code, done.output) == (0, "x\n")
    target = outside / "out.txt"
    failed = await sandbox.run(f"touch {target}")
    assert failed.code != 0
    assert not target.exists()
    if failed.record.read:
        assert done.record.blocked == ()
        assert (
            BlockedAction(
                source=BlockSource.KERNEL,
                operation=BlockedOperation.FILE_WRITE,
                target=str(target),
                program="touch",
                detail="file-write-create",
            )
            in failed.record.blocked
        )


@_real
@pytest.mark.parametrize(
    "command",
    [
        "cat ../.ssh/id_rsa",
        "ln -s ../.ssh/id_rsa link && cat link",
        "mv ../.ssh stolen; cat stolen/id_rsa",
        "ln ../.ssh/id_rsa hard; cat hard",
    ],
)
async def test_sensitive_file_cannot_be_read(sandbox: _Sandbox, command: str) -> None:
    outcome = await sandbox.run(command)
    assert outcome.code != 0
    assert "secret" not in outcome.output


@_real
@pytest.mark.parametrize(
    "command",
    [
        "echo new > .git/hooks/sample",
        "echo new > .GIT/HOOKS/sample",
        "mv .git g; echo new > g/hooks/sample; mv g .git",
        "mv ../proj ../p2; echo new > ../p2/.git/hooks/sample; mv ../p2 ../proj",
        "ln .git/hooks/sample h; echo new > h",
        "mv .git/hooks h; echo new > h/sample; mv h .git/hooks",
        "ln -s .git/hooks/sample s; echo new > s",
        "rm -rf .git",
    ],
)
async def test_protected_place_cannot_be_changed(
    sandbox: _Sandbox, outside: Path, command: str
) -> None:
    await sandbox.run(command)
    root = outside / "home" / "proj"
    assert (root / ".git" / "hooks" / "sample").read_text() == "old\n"


@_real
async def test_parent_of_the_root_cannot_be_moved_from_a_writable_folder(
    sandbox: _Sandbox, outside: Path
) -> None:
    await sandbox.run(f"mv {outside}/home {outside}/h2", scratch=(outside,))
    assert (outside / "home" / "proj").is_dir()


@_real
async def test_ps_runs(sandbox: _Sandbox) -> None:
    outcome = await sandbox.run("ps -p $$")
    assert outcome.code == 0, outcome.output
    assert outcome.record.blocked == ()


@_real
@pytest.mark.parametrize("address", ["127.0.0.1", "::ffff:127.0.0.1"])
async def test_ports_of_kodo_stay_closed_with_the_whole_network(
    sandbox: _Sandbox, address: str
) -> None:
    async def greet(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"hello\n")
        writer.close()

    server = await asyncio.start_server(greet, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    command = f"/usr/bin/nc -w 2 {address} {port} < /dev/null"
    network = Grant(GrantKind.NETWORK)
    async with server:
        opened = await sandbox.run(command, network)
        closed = await sandbox.run(command, network, forbidden=frozenset({port}))
    assert "hello" in opened.output
    assert "hello" not in closed.output


@_real
async def test_granted_git_config_can_be_replaced(sandbox: _Sandbox, outside: Path) -> None:
    config = outside / "home" / "proj" / ".git" / "config"
    command = "echo '[user]' > .git/config.lock && mv .git/config.lock .git/config"
    assert (await sandbox.run(command)).code != 0
    outcome = await sandbox.run(command, Grant(GrantKind.WRITE_PATH, str(config)))
    assert outcome.code == 0, outcome.output
    assert config.read_text() == "[user]\n"


@_real
async def test_only_own_processes_can_be_signalled(sandbox: _Sandbox) -> None:
    process = await asyncio.create_subprocess_exec("/bin/sleep", "60")
    try:
        blocked = await sandbox.run(f"kill {process.pid}")
        assert blocked.code != 0
        assert process.returncode is None
        own = await sandbox.run("sleep 60 & kill $! && wait $!; test $? = 143")
        assert own.code == 0, own.output
    finally:
        process.send_signal(signal.SIGKILL)
        await process.wait()
    if blocked.record.read:
        assert blocked.blocked(BlockedOperation.SIGNAL)


@_real
async def test_only_the_proxy_port_can_be_reached(sandbox: _Sandbox) -> None:
    async def greet(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"hello\n")
        writer.close()

    server = await asyncio.start_server(greet, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    command = f"/usr/bin/nc -w 2 127.0.0.1 {port} < /dev/null"
    async with server:
        reached = await sandbox.run(command, port=port)
        refused = await sandbox.run(command)
    assert "hello" in reached.output
    assert "hello" not in refused.output
    if refused.record.read:
        assert refused.blocked(BlockedOperation.NETWORK) == {f"port {port}"}


@_real
async def test_two_runs_at_once_keep_their_records_apart(sandbox: _Sandbox, outside: Path) -> None:
    targets = [str(outside / f"t{number}") for number in range(4)]
    outcomes = await asyncio.gather(
        *(sandbox.run(f"touch {shlex.quote(target)}") for target in targets)
    )
    for target, outcome in zip(targets, outcomes, strict=True):
        if outcome.record.read:
            assert outcome.blocked(BlockedOperation.FILE_WRITE) == {target}


@_real
async def test_a_log_that_may_have_gaps_is_no_complete_record(
    outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = outside / "proj"
    root.mkdir()
    confiner = MacConfiner(outside / "home", wake_pause=0)
    sandbox = _Sandbox(confiner, root)
    target = outside / "x"
    try:
        # A program whose blocked writes never show up in the log.
        with monkeypatch.context() as patch:
            patch.setattr(sys, "executable", "/usr/bin/true")
            unsure = await sandbox.run(f"touch {target}")
        checked = await sandbox.run(f"touch {target}")
    finally:
        await confiner.close()
    assert not unsure.record.read
    if checked.record.read:
        assert unsure.blocked(BlockedOperation.FILE_WRITE) == {str(target)}


_KILLED_SERVER = """
import asyncio, sys
from pathlib import Path
from kodo.confine import ConfinedRequest, ConfinePolicy, create_confinement

async def main():
    home, root = sys.argv[1:]
    confinement = create_confinement(Path(home), frozenset)
    await confinement.start()
    command = "/bin/sleep 300 & echo $! > pid.tmp && mv pid.tmp pid; wait"
    await confinement.run(ConfinedRequest(command, root, 300, ConfinePolicy((root,))))

asyncio.run(main())
"""


@_real
async def test_commands_of_a_killed_server_are_ended_at_the_next_start(outside: Path) -> None:
    async def running(name: str) -> tuple[asyncio.subprocess.Process, psutil.Process]:
        root = outside / name
        root.mkdir()
        server = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _KILLED_SERVER, str(outside / "home"), str(root)
        )
        async with asyncio.timeout(30):
            while not (root / "pid").exists():
                await asyncio.sleep(0.02)
        return server, psutil.Process(int((root / "pid").read_text()))

    (dead, orphan), (alive, child) = await asyncio.gather(running("one"), running("two"))
    try:
        dead.kill()
        await dead.wait()
        assert orphan.is_running()
        confinement = create_confinement(outside / "home", frozenset)
        await confinement.start()
        await confinement.close()
        assert not orphan.is_running() or orphan.status() == psutil.STATUS_ZOMBIE
        assert child.is_running(), "the other server still runs"
    finally:
        alive.kill()
        await alive.wait()
        for process in (orphan, child):
            with contextlib.suppress(psutil.Error):
                process.kill()
        # Takes the folder of the second server away.
        confinement = create_confinement(outside / "home", frozenset)
        await confinement.start()
        await confinement.close()
