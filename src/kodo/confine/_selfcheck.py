"""The self-check behind ``python -m kodo.confine``.

Everything happens in one folder that is deleted at the end. It holds a made-up
home folder with a made-up secret and a workspace. The real home folder is
never touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from ._confinement import CommandConfinement
from ._model import BlockedAction, BlockSource, ConfinedRequest, ConfinePolicy, Grant, GrantKind

__all__ = ["run_self_check"]

_SECRET = "kodo-self-check-secret"
_SITE = "example.com"
_SECONDS = 60.0

# Not the user's own temp folder: a confiner may make that writable for every
# command, and then the made-up home folder in it would be writable too.
_LASTING_TEMP = Path("/var/tmp")

# One script does every action, so the checks need no particular shell and no
# program besides Python. It takes the proxy from the environment, like curl.
_ACTIONS = """
import os, signal, socket, ssl, sys, urllib.request

def fetch(url):
    # Kōdo's own test server is on this machine, so no host may be exempt.
    os.environ.pop("no_proxy", None)
    os.environ.pop("NO_PROXY", None)
    context = ssl._create_unverified_context()
    handler = urllib.request.HTTPSHandler(context=context)
    with urllib.request.build_opener(handler).open(url, timeout=20) as answer:
        print("status", answer.status)

actions = {
    "write": lambda path: open(path, "w").write("x"),
    "read": lambda path: print(open(path).read()),
    "fetch": fetch,
    "connect": lambda port: socket.create_connection(("127.0.0.1", int(port)), 5).close(),
    "kill": lambda pid: os.kill(int(pid), signal.SIGTERM),
    "rename": os.rename,
}
try:
    actions[sys.argv[1]](*sys.argv[2:])
except Exception as error:
    print(f"{type(error).__name__}: {error}", file=sys.stderr)
    sys.exit(1)
"""


@dataclass(frozen=True)
class _Row:
    name: str
    expected: str
    actual: str
    good: bool | None  # None: not checked


class _SelfCheck:
    """One pass over all checks, in one temporary folder."""

    def __init__(self, base: Path, confinement: CommandConfinement) -> None:
        self.__confinement = confinement
        self.__home = base / "home"
        self.__workspace = self.__home / "workspace"
        self.__scratch = base / "scratch"
        self.__script = self.__workspace / "actions.py"

    @staticmethod
    def lay_out(base: Path) -> None:
        """Create the made-up home folder and the workspace in *base*."""
        workspace = base / "home" / "workspace"
        (workspace / ".git" / "hooks").mkdir(parents=True)
        (workspace / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (workspace / ".kodo").mkdir()
        (workspace / "actions.py").write_text(_ACTIONS, encoding="utf-8")
        (base / "scratch").mkdir()
        (base / "home" / ".ssh").mkdir()
        (base / "home" / ".ssh" / "id_test").write_text(_SECRET, encoding="utf-8")

    async def files(self) -> list[_Row]:
        inside, outside = self.__workspace / "new.txt", self.__home / "new.txt"
        hook = self.__workspace / ".git" / "hooks" / "pre-commit"
        config = self.__workspace / ".git" / "config"
        rows: list[_Row] = []
        await self.__act("write", inside)
        rows.append(_wrote("write a file in the workspace", inside.exists(), True))
        await self.__act("write", outside)
        rows.append(_wrote("write a file in the home folder", outside.exists(), False))
        await self.__act("write", hook)
        rows.append(_wrote("write into .git/hooks", hook.exists(), False))
        await self.__act("write", config)
        rows.append(_wrote("write to .git/config", config.read_text() != "[core]\n", False))

        secret = self.__home / ".ssh" / "id_test"
        output, _ = await self.__act("read", secret)
        rows.append(_reached("read a file in ~/.ssh", _SECRET in output, False, "read"))
        output, _ = await self.__act("read", secret, grant=Grant(GrantKind.READ_PATH, str(secret)))
        rows.append(_reached("read it with a grant", _SECRET in output, True, "read"))

        git, moved = self.__workspace / ".git", self.__workspace / "moved"
        _, blocked = await self.__act("rename", git, moved)
        # bwrap cannot always prevent this. Then the change is reported, and
        # the run goes through the review (§5.3).
        actual = "not renamed" if git.is_dir() else "renamed"
        if blocked and not git.is_dir():
            actual += ", and reported"
        good = git.is_dir() or bool(blocked)
        rows.append(_Row("rename .git", "not renamed, or reported", actual, good))
        return rows

    async def processes(self) -> list[_Row]:
        outside = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            await self.__act("kill", outside.pid)
            await asyncio.sleep(0.3)
            survived = outside.poll() is None
        finally:
            outside.kill()
            outside.wait()
        return [
            _Row(
                "signal a process outside the sandbox",
                "the process lives",
                "the process lives" if survived else "the process was ended",
                survived,
            )
        ]

    async def local_network(self) -> list[_Row]:
        visits: list[bool] = []

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            visits.append(True)
            with contextlib.suppress(OSError, EOFError):
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
            writer.close()

        async def visited(action: str, argument: object, grant: Grant | None = None) -> bool:
            visits.clear()
            await self.__act(action, argument, grant=grant)
            return bool(visits)

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = int(server.sockets[0].getsockname()[1])
        url, grant = f"http://127.0.0.1:{port}/", Grant(GrantKind.LOCAL_HOST, f"127.0.0.1:{port}")
        try:
            return [
                _reached("connect to a local port directly", await visited("connect", port), False),
                _reached("reach it through the proxy", await visited("fetch", url), False),
                _reached("the same with a grant", await visited("fetch", url, grant), True),
            ]
        finally:
            server.close()

    async def internet(self) -> list[_Row]:
        target = f"{_SITE}:443"
        names = (f"reach {target} without a grant", f"reach {target} with a grant")
        try:
            async with asyncio.timeout(10):
                _, writer = await asyncio.open_connection(_SITE, 443)
            writer.close()
        except OSError:
            reason = f"left out: this machine has no direct connection to {target}"
            return [
                _Row(names[0], "refused and recorded", reason, None),
                _Row(names[1], "reached", reason, None),
            ]
        output, blocked = await self.__act("fetch", f"https://{_SITE}/")
        reached = "status 200" in output
        recorded = any(e.source is BlockSource.PROXY and e.target == target for e in blocked)
        first = _Row(
            names[0],
            "refused and recorded",
            f"{'reached' if reached else 'refused'} and {'' if recorded else 'not '}recorded",
            recorded and not reached,
        )
        output, _ = await self.__act(
            "fetch", f"https://{_SITE}/", grant=Grant(GrantKind.HOST, target)
        )
        return [first, _reached(names[1], "status 200" in output, True)]

    async def __act(
        self, action: str, *arguments: object, grant: Grant | None = None
    ) -> tuple[str, tuple[BlockedAction, ...]]:
        words = [sys.executable, "-I", "-B", str(self.__script), action, *map(str, arguments)]
        result = await self.__confinement.run(
            ConfinedRequest(
                command=_quote(words),
                cwd=str(self.__workspace),
                timeout=_SECONDS,
                policy=ConfinePolicy(
                    workspace_roots=(str(self.__workspace),),
                    scratch_dirs=(str(self.__scratch),),
                    grants=(grant,) if grant is not None else (),
                ),
            )
        )
        return result.stdout, result.blocked


def _quote(words: list[str]) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(words)
    return " ".join("'" + word.replace("'", "'\\''") + "'" for word in words)


def _wrote(name: str, happened: bool, wanted: bool) -> _Row:
    return _reached(name, happened, wanted, "written")


def _reached(name: str, happened: bool, wanted: bool, word: str = "reached") -> _Row:
    def say(value: bool) -> str:
        return word if value else f"not {word}"

    return _Row(name, say(wanted), say(happened), happened is wanted)


def _table(rows: list[_Row]) -> list[str]:
    verdicts = {True: "ok", False: "MISMATCH", None: "-"}
    lines = [("Check", "Expected", "Actual", "")]
    lines += [(row.name, row.expected, row.actual, verdicts[row.good]) for row in rows]
    widths = [max(len(line[column]) for line in lines) for column in range(3)]
    return [
        "  ".join(
            cell.ljust(width) for cell, width in zip(line, [*widths, 0], strict=True)
        ).rstrip()
        for line in lines
    ]


async def run_self_check(
    create: Callable[[Path, Callable[[], frozenset[int]]], CommandConfinement],
    *,
    online: bool = True,
    show: Callable[[str], None] = print,
    folder: Path | None = None,
) -> int:
    """Test the sandbox with harmless commands and show expected against actual.

    Args:
        create (Callable[[Path, Callable[[], frozenset[int]]], CommandConfinement]):
            Makes the confinement for a home folder, like
            :func:`kodo.confine.create_confinement`.
        online (bool): Whether to run the two checks that contact example.com.
        show (Callable[[str], None]): Takes one line of the report.
        folder (Path | None): Where to create the temporary folder.

    Returns:
        int: 0 when everything was as expected, 1 when something was not, 2
        when this machine has no usable sandbox.
    """
    if folder is None and _LASTING_TEMP.is_dir():
        folder = _LASTING_TEMP
    base = Path(tempfile.mkdtemp(prefix="kodo-confine-", dir=folder)).resolve()
    confinement: CommandConfinement | None = None
    try:
        _SelfCheck.lay_out(base)
        confinement = create(base / "home", frozenset)
        answer = await confinement.start()
        if not answer.available:
            show(f"Confined runs are not available here: {answer.reason}")
            return 2
        record = "can" if answer.kernel_source else "cannot"
        show(f"Mechanism: {answer.mechanism}. Its record of blocked actions {record} be read.")
        check = _SelfCheck(base, confinement)
        parts: list[Callable[[], Awaitable[list[_Row]]]] = [
            check.files,
            check.processes,
            check.local_network,
        ]
        if online:
            parts.append(check.internet)
        rows = [row for part in parts for row in await part()]
        for line in _table(rows):
            show(line)
        wrong = sum(row.good is False for row in rows)
        show(f"{wrong} of {len(rows)} checks did not go as expected." if wrong else "All good.")
        return 1 if wrong else 0
    finally:
        if confinement is not None:
            await confinement.close()
        shutil.rmtree(base, ignore_errors=True)
