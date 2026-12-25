"""Real confined runs on Linux.

Skipped where ``bwrap`` does not work, which includes every ordinary Docker
container. ``scripts/confine_linux_check.sh`` runs this file in containers
that allow it, with ``KODO_CONFINE_REQUIRED=1`` so that nothing is skipped.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import signal
import socket
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from kodo.confine import (
    BlockedAction,
    ConfinedRequest,
    ConfinePolicy,
    Grant,
    GrantKind,
    LinuxConfiner,
    ProxyAddress,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="bwrap is a Linux program")

_PYTHON = shlex.quote(sys.executable)


@dataclass(frozen=True)
class _Outcome:
    code: int | None
    stdout: str
    stderr: str
    blocked: tuple[BlockedAction, ...]


class _Sandbox:
    """A home folder with secrets, a workspace root, and a way to run commands."""

    def __init__(self, base: Path, confiner: LinuxConfiner) -> None:
        self.home = base / "home"
        self.root = self.home / "project"
        self.confiner = confiner

    async def run(
        self,
        command: str,
        *grants: Grant,
        root: Path | None = None,
        scratch: tuple[Path, ...] = (),
        proxy: str = "",
        timeout: float = 30,
    ) -> _Outcome:
        folder = root or self.root
        policy = ConfinePolicy((str(folder),), tuple(map(str, scratch)), grants)
        request = ConfinedRequest(command, str(folder), timeout, policy)
        prepared = await self.confiner.prepare(request, ProxyAddress(socket_path=proxy))
        process = await asyncio.create_subprocess_exec(
            *prepared.argv,
            cwd=prepared.cwd,
            env={**os.environ, "LC_ALL": "C", **prepared.env},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        code: int | None = None
        try:
            async with asyncio.timeout(timeout):
                await process.wait()
            code = process.returncode
        except TimeoutError:
            os.killpg(process.pid, signal.SIGKILL)
        out, err = await process.communicate()
        record = await self.confiner.collect(prepared)
        return _Outcome(code, out.decode(), err.decode(), record.blocked)

    async def python(self, code: str, *grants: Grant, proxy: str = "") -> _Outcome:
        return await self.run(f"{_PYTHON} -c {shlex.quote(code)}", *grants, proxy=proxy)


@pytest.fixture
async def sandbox(tmp_path: Path) -> AsyncIterator[_Sandbox]:
    home = tmp_path / "home"
    (home / "project/.git/hooks").mkdir(parents=True)
    (home / "project/.git/config").write_text("[core]\n")
    (home / ".ssh").mkdir()
    (home / ".ssh/id_rsa").write_text("secret")
    (home / ".netrc").write_text("secret")
    confiner = LinuxConfiner(home)
    answer = await confiner.probe()
    if not answer.available:
        if os.environ.get("KODO_CONFINE_REQUIRED"):
            pytest.fail(answer.reason)
        pytest.skip(answer.reason)
    yield _Sandbox(tmp_path, confiner)
    await confiner.close()
    # pytest cannot remove a folder it may not list.
    (home / ".kodo/confine/empty-folder").chmod(0o700)


@pytest.fixture
async def proxy_path(tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[str]:
    """A proxy that answers every request itself with the request line."""

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")[0]
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(line) + line)
        await writer.drain()
        writer.close()

    path = str(tmp_path_factory.mktemp("proxy") / "p.sock")
    server = await asyncio.start_unix_server(answer, path)
    yield path
    server.close()


async def test_writes_stay_inside_the_root(sandbox: _Sandbox) -> None:
    inside = await sandbox.run("echo a > f && mkdir d && mv f d/g && cat d/g")
    outside = await sandbox.run(f"echo a > {sandbox.home}/f")

    assert (inside.code, inside.stdout) == (0, "a\n")
    assert outside.code != 0
    assert "Read-only file system" in outside.stderr
    assert not (sandbox.home / "f").exists()


async def test_reading_a_secret_fails_and_cannot_be_undone(sandbox: _Sandbox) -> None:
    for command in ("cat ~/.ssh/id_rsa", "ls ~/.ssh", "cat ~/.netrc"):
        read = await sandbox.run(command.replace("~", str(sandbox.home)))
        assert read.code != 0, command
        assert "Permission denied" in read.stderr, command
    for command in ("chmod 700 ~/.ssh", "chmod 600 ~/.netrc", "mv ~/.netrc x", "umount ~/.ssh"):
        assert (await sandbox.run(command.replace("~", str(sandbox.home)))).code != 0, command


async def test_read_grant(sandbox: _Sandbox) -> None:
    key = sandbox.home / ".ssh/id_rsa"
    opened = await sandbox.run(f"cat {key}; cat {sandbox.home}/.netrc", _grant("read", key))

    assert opened.stdout == "secret"
    assert opened.code != 0


async def test_protected_places_cannot_be_changed_or_moved(sandbox: _Sandbox) -> None:
    for command in (
        "echo x > .kodo/kodo.md",
        "echo x > .git/hooks/pre-commit",
        "echo x > .git/config",
        "rm -rf .git/hooks",
        "mv .git/config c",
        "mv .git g",
        "mv .kodo k",
    ):
        result = await sandbox.run(command)
        assert result.code != 0, command
        assert result.blocked == (), command


async def test_new_git_redirect_is_reported_and_taken_away(sandbox: _Sandbox) -> None:
    result = await sandbox.run("echo ../../evil > .git/commondir")
    redirect = sandbox.root / ".git/commondir"

    assert [entry.target for entry in result.blocked] == [str(redirect)]
    assert not redirect.exists()


async def test_moving_a_parent_of_the_root_is_reported(sandbox: _Sandbox) -> None:
    scratch = sandbox.home / "tmp"
    deep = scratch / "a/project"
    (deep / ".git/hooks").mkdir(parents=True)
    result = await sandbox.run(
        f"cd {scratch} && mv a b && mkdir -p a/project/.git/hooks && "
        "echo x > a/project/.git/hooks/pre-commit",
        root=deep,
        scratch=(scratch,),
    )

    assert result.code == 0, "the kernel lets a parent of a mount point be renamed"
    assert [entry.target for entry in result.blocked] == [str(deep)]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
async def test_git(sandbox: _Sandbox) -> None:
    fresh = sandbox.home / "fresh"
    fresh.mkdir()
    init = await sandbox.run("git init -q . && git add -A && git status --short", root=fresh)
    assert init.code == 0
    assert [entry.target for entry in init.blocked] == [str(fresh / ".git")]

    add = "git remote add o https://example.com/x && git remote"
    refused = await sandbox.run(add, root=fresh)
    assert refused.code != 0
    assert "could not write config file" in refused.stderr
    granted = await sandbox.run(add, _grant("write", fresh / ".git/config"), root=fresh)
    assert (granted.code, granted.stdout, granted.blocked) == (0, "o\n", ())


async def test_scratch_folder_below_a_hidden_folder(sandbox: _Sandbox) -> None:
    sessions = sandbox.home / ".kodo/sessions"
    scratch = sessions / "one/scratch"
    scratch.mkdir(parents=True)
    (sessions / "two").mkdir()
    (sessions / "two/log").write_text("secret")

    result = await sandbox.run(
        f"echo a > {scratch}/f && cat {scratch}/f; ls {sessions}; cat {sessions}/two/log",
        scratch=(scratch,),
    )

    assert result.stdout == "a\n"
    assert result.code != 0


async def test_unix_sockets_are_refused(sandbox: _Sandbox) -> None:
    path = str(sandbox.home / "docker.sock")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path)
        listener.listen()
        refused = await sandbox.python(
            f"import socket; socket.socket(socket.AF_UNIX).connect({path!r})"
        )
        datagram = await sandbox.python(
            "import socket; socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)"
        )
    pair = await sandbox.python(
        "import socket; a, b = socket.socketpair(); a.send(b'x'); print(b.recv(1))"
    )

    assert "PermissionError" in refused.stderr
    assert "PermissionError" in datagram.stderr
    assert pair.stdout == "b'x'\n"


async def test_namespaces_and_mounts_are_refused(sandbox: _Sandbox) -> None:
    for command in ("unshare -U true", "unshare -m true", "mount -t tmpfs none ."):
        assert (await sandbox.run(command)).code != 0, command


async def test_threads_and_child_processes_work(sandbox: _Sandbox) -> None:
    result = await sandbox.python(
        "import subprocess, threading\n"
        "threads = [threading.Thread(target=print, args=('t',)) for _ in range(3)]\n"
        "[t.start() for t in threads]; [t.join() for t in threads]\n"
        "print(subprocess.run(['echo', 'child'], capture_output=True, text=True).stdout)"
    )

    assert result.code == 0, result.stderr
    assert result.stdout.split() == ["t", "t", "t", "child"]


async def test_exit_codes(sandbox: _Sandbox) -> None:
    assert (await sandbox.run("exit 7")).code == 7
    assert (await sandbox.run("kill -SEGV $$")).code == 128 + signal.SIGSEGV
    assert (await sandbox.run("no-such-program")).code == 127


async def test_requests_reach_the_proxy_and_nothing_else_does(
    sandbox: _Sandbox, proxy_path: str
) -> None:
    fetch = (
        "import urllib.request; "
        "print(urllib.request.urlopen('http://example.com/x', timeout=9).read().decode())"
    )
    through = await sandbox.python(fetch, proxy=proxy_path)
    direct = await sandbox.python(
        "import socket; socket.create_connection(('1.1.1.1', 443), timeout=5)", proxy=proxy_path
    )

    assert through.stdout == "GET http://example.com/x HTTP/1.1\n", through.stderr
    assert "Network is unreachable" in direct.stderr


async def test_command_cannot_touch_the_relay(sandbox: _Sandbox, proxy_path: str) -> None:
    result = await sandbox.python(
        "import glob, os, signal, urllib.request\n"
        "for number in (signal.SIGKILL, signal.SIGSTOP, signal.SIGINT, signal.SIGTERM):\n"
        "    try: os.kill(1, number)\n"
        "    except OSError: pass\n"
        "for name in glob.glob('/proc/[0-9]*/cmdline'):\n"
        "    argv = open(name, 'rb').read().split(b'\\0')\n"
        "    if len(argv) > 3 and argv[3].endswith(b'_inside.py'):\n"
        "        try: open(name.replace('cmdline', 'mem'), 'rb'); print('open')\n"
        "        except OSError: print('refused')\n"
        "print(urllib.request.urlopen('http://example.com/', timeout=9).status)",
        proxy=proxy_path,
    )

    assert result.stdout.split() == ["refused", "200"], result.stderr


async def test_nothing_survives_the_run(sandbox: _Sandbox) -> None:
    # A number of seconds no other process on the machine sleeps for.
    seconds = f"9{os.getpid()}"
    ended = await sandbox.run(f"(setsid sleep {seconds} >/dev/null 2>&1 &); sleep {seconds} & true")
    assert ended.code == 0
    timed_out = await sandbox.run(f"trap '' TERM; setsid sleep {seconds} & wait", timeout=0.5)
    assert timed_out.code is None

    for _ in range(50):
        left = [line for line in _command_lines() if seconds in line]
        if not left:
            break
        await asyncio.sleep(0.05)
    assert left == []


def _command_lines() -> list[str]:
    lines = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                lines.append((entry / "cmdline").read_bytes().decode(errors="replace"))
            except OSError:
                continue
    return lines


def _grant(kind: str, path: Path) -> Grant:
    return Grant(GrantKind.WRITE_PATH if kind == "write" else GrantKind.READ_PATH, str(path))
