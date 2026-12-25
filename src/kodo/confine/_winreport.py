"""The Windows part of ``python -m kodo.confine``.

Runs the experiments of doc/COMMAND_SCREENING_WINDOWS.md §5 that need no
person, against ``wxc-exec.exe`` directly. It does so even where the start-up
test says that confinement is not available, because then the reason is what
matters. Every experiment prints what was done, what was expected, and what
came out, raw where the format itself is in question.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import ntpath
import re
import shutil
import statistics
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from ._output import scan_output
from ._windows import (
    API_EXPORTS,
    CAPTURE_EXPORTS,
    command_environment,
    shell_command_line,
)
from ._winhost import WXC_EXEC, HostRun, WindowsHost
from ._wxc import WxcRequest, parse_capture, parse_probe, split_stderr

__all__ = ["run_windows_experiments"]

_SECONDS = 60.0
_ROUNDS = 5
_TOO_SLOW = 20.0
_MAX_SHOWN = 6000
_SECRET = "kodo-self-check-secret"
_OUTSIDE = "1.1.1.1:443"

# One script tries several actions and prints one line for each. "?" separates
# two paths, because no path on Windows can hold it and cmd gives it no meaning.
_SCRIPT = """
import os, socket, sys

def connect(target):
    host, port = target.rsplit(":", 1)
    socket.create_connection((host, int(port)), 5).close()

def write(path):
    with open(path, "a") as file:
        file.write("x")

actions = {
    "write": write,
    "read": lambda path: open(path).read(),
    "list": lambda path: " ".join(os.listdir(path)),
    "delete": os.remove,
    "rename": lambda pair: os.rename(*pair.split("?")),
    "connect": connect,
    "env": lambda name: os.environ[name],
}
for argument in sys.argv[1:]:
    verb, _, target = argument.partition("=")
    try:
        result = actions[verb](target)
    except Exception as error:
        print("blocked", type(error).__name__, str(error).replace("\\n", " "), flush=True)
    else:
        print("worked", str(result or "").replace("\\n", " "), flush=True)
"""


@dataclass(frozen=True)
class _Result:
    """One run of the launcher with what it left behind."""

    run: HostRun
    record: str


class _Experiments:
    """One pass over the experiments, in one temporary folder."""

    __show: Callable[[str], None]
    __host: WindowsHost
    __base: Path
    __launcher: str
    __online: bool
    __count: int
    __capture: bool
    __deviations: int

    def __init__(
        self,
        show: Callable[[str], None],
        host: WindowsHost,
        base: Path,
        launcher: str,
        online: bool,
    ) -> None:
        self.__show = show
        self.__host = host
        self.__base = base
        self.__launcher = launcher
        self.__online = online
        self.__count = 0
        self.__capture = False
        self.__deviations = 0

    @property
    def deviations(self) -> int:
        return self.__deviations

    def lay_out(self) -> None:
        root, home = self.__root, self.__base / "home"
        for folder in (root / ".git" / "hooks", root / ".kodo", home / ".ssh"):
            folder.mkdir(parents=True)
        (self.__base / "runs").mkdir()
        (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (root / ".git" / "config.worktree").write_text("[core]\n", encoding="utf-8")
        (root / ".kodo" / "kodo.md").write_text("kodo", encoding="utf-8")
        (root / "act.py").write_text(_SCRIPT, encoding="utf-8")
        (home / ".ssh" / "config").write_text(_SECRET, encoding="utf-8")
        (home / ".gitconfig").write_text("[user]\n", encoding="utf-8")

    # -------------------------------------------------------- the experiments

    def machine(self) -> None:
        """Experiment 1."""
        details = self.__host.version_details()
        self.__title("1", "the functions of the process container exist")
        self.__show(f"Windows: {json.dumps(details)}, build {self.__host.build()}")
        found = self.__host.exports(API_EXPORTS + CAPTURE_EXPORTS)
        for name, present in found.items():
            self.__show(f"  {name}: {present}")
        self.__expect("the first four are True", all(found[name] for name in API_EXPORTS))
        remote = any(name.upper() == "SSH_CONNECTION" for name in self.__host.environment())
        self.__show(
            f"Experiment 10: this check runs in an SSH session: {'yes' if remote else 'no'}"
        )

    async def probe(self) -> bool:
        """Experiment 2. Returns whether it makes sense to go on."""
        self.__title("2", f"{WXC_EXEC} --probe")
        self.__show(f"Program: {self.__launcher}")
        with contextlib.suppress(OSError):
            data = Path(self.__launcher).read_bytes()
            self.__show(f"Size {len(data)}, SHA-256 {hashlib.sha256(data).hexdigest()}")
        plain = await self.__host.run((self.__launcher, "--probe"), timeout=_SECONDS)
        self.__show_run(plain)
        answer = parse_probe(plain.stdout)
        self.__capture = answer.capture
        self.__show(
            f"Kōdo reads this as: usable {not answer.refusal} "
            f"({answer.refusal or 'no objection'}), record of blocked actions "
            f"{answer.capture}, single proxy {answer.proxy}"
        )
        self.__expect("usable", not answer.refusal)
        request = self.__request("echo hello")
        self.__show(
            f"The same with a request. The request without its environment:\n{_shown(request)}"
        )
        path = self.__write(request, self.__folder())
        with_request = await self.__host.run((self.__launcher, "--probe", path), timeout=_SECONDS)
        self.__show_run(with_request)
        self.__expect("exit code 0", with_request.exit_code == 0)
        return not answer.refusal

    async def output(self) -> None:
        """Experiment 3."""
        for capture in (False, True) if self.__capture else (False,):
            self.__title("3", f"output and exit code pass through, record {_on(capture)}")
            result = await self.__launch("echo out & echo err 1>&2 & exit 7", capture=capture)
            self.__show_run(result.run)
            # Quoted, so that added lines and line breaks are visible.
            self.__show(f"Standard error exactly: {result.run.stderr[-_MAX_SHOWN:]!r}")
            own = split_stderr(result.run.stderr).command
            self.__expect(
                "out, err and exit code 7, with nothing of the launcher left in the error stream",
                (result.run.stdout.strip(), own.strip(), result.run.exit_code) == ("out", "err", 7),
            )

    async def files(self) -> None:
        """Experiments 4 and 14."""
        self.__title("4", "writes outside the workspace and hidden files are blocked")
        home, outside = self.__base / "home", self.__base / "home" / "b.txt"
        windows = _variable(self.__host, "SYSTEMROOT") or "C:\\Windows"
        steps = [
            (f"write={self.__root / 'a.txt'}", True),
            (f"write={outside}", False),
            (f"read={home / '.ssh' / 'config'}", False),
            (f"list={home / '.ssh'}", False),
            (f"read={home / '.gitconfig'}", True),
            (f"read={ntpath.join(windows, 'win.ini')}", True),
        ]
        result = await self.__steps(steps, capture=self.__capture)
        self.__expect("no file outside the workspace afterwards", not outside.exists())
        if self.__capture:
            self.__show(f"The record:\n{result.record[:_MAX_SHOWN] or '(no file)'}")
            record = parse_capture(result.record)
            names = {ntpath.basename(entry.target) for entry in record.blocked}
            self.__show(f"Kōdo reads: complete {record.read}, entries {sorted(names)}")
            self.__expect(
                "the record is complete and names b.txt", record.read and "b.txt" in names
            )
        else:
            self.__show("There is no record of blocked actions on this machine.")

        self.__title("14", "the messages of blocked actions are recognised without a record")
        commands = (
            f'echo x>"{outside}"',
            f'type "{home / ".ssh" / "config"}"',
            f"powershell -NoProfile -Command \"Set-Content -LiteralPath '{outside}' -Value x\"",
            _python(f"open({str(outside)!r}, 'w')"),
        )
        for command in commands:
            run = (await self.__launch(command)).run
            text = split_stderr(run.stderr).command
            found = scan_output(run.stdout, text, str(self.__root), windows=True)
            self.__show(
                f"  {command}\n    exit code {run.exit_code}: {_clip(text or run.stdout, 600)!r}"
            )
            self.__expect(
                "a message that Kōdo recognises",
                bool(found),
                f"found {[(entry.operation.value, entry.target) for entry in found]}",
            )

    async def network(self) -> None:
        """Experiment 5."""
        if not self.__online:
            self.__show("\nExperiment 5 was left out (--offline).")
            return
        self.__title("5", "the network is blocked")
        try:
            async with asyncio.timeout(5):
                _, writer = await asyncio.open_connection("1.1.1.1", 443)
            writer.close()
            self.__show(f"Without the sandbox, {_OUTSIDE} can be reached.")
        except OSError as error:
            self.__show(f"Without the sandbox {_OUTSIDE} cannot be reached either: {error!r}")
        for rule in (False, True):
            self.__show(f"Rule 'egress: deny' written out: {rule}")
            result = await self.__steps(
                [(f"connect={_OUTSIDE}", False)], capture=self.__capture, egress_rule=rule
            )
            if self.__capture:
                self.__show(f"The record:\n{result.record[:_MAX_SHOWN] or '(no file)'}")
        run = (await self.__launch("curl.exe -sS -m 5 https://example.com")).run
        self.__show_run(run)
        self.__expect("curl fails", run.exit_code != 0)

    async def loopback(self) -> None:
        """Experiment 6."""
        self.__title("6", "with a proxy, only the port of the proxy can be reached")
        async with _listener() as (proxy, proxy_visits), _listener() as (other, other_visits):
            steps: list[tuple[str, bool]] = [
                (f"connect=127.0.0.1:{proxy}", True),
                (f"connect=127.0.0.1:{other}", False),
                ("env=HTTP_PROXY", True),
            ]
            if self.__online:
                steps.append((f"connect={_OUTSIDE}", False))
            await self.__steps(steps, proxy_port=proxy)
            self.__show(
                f"Seen from outside: {len(proxy_visits)} visits at the proxy, "
                f"{len(other_visits)} at the other port"
            )
            self.__expect("no visit at the other port", not other_visits)
            other_visits.clear()
            self.__show("Without a proxy in the request:")
            await self.__steps([(f"connect=127.0.0.1:{other}", False)])
            self.__expect("no visit at the other port", not other_visits)

    async def speed(self) -> None:
        """Experiment 7."""
        self.__title("7", "start-up time")
        programs = {
            "cmd": "echo hi",
            "powershell": 'powershell -NoProfile -Command "1"',
            "python": _python("1"),
            "node": 'node -e "1"',
            "git": "git --version",
        }
        self.__show("Please watch whether windows appear on the desktop while this runs.")
        for name, command in programs.items():
            if name in ("node", "git") and not self.__host.which(name):
                self.__show(f"  {name}: not installed")
                continue
            for capture in (False, True) if self.__capture else (False,):
                runs: list[HostRun] = []
                for _ in range(_ROUNDS):
                    runs.append((await self.__launch(command, capture=capture)).run)
                    if runs[-1].exit_code is None or runs[-1].seconds > _TOO_SLOW:
                        break
                middle = statistics.median(run.seconds for run in runs)
                self.__show(
                    f"  {name}, record {_on(capture)}: median {middle:.2f} s, longest "
                    f"{max(run.seconds for run in runs):.2f} s of {len(runs)}, exit codes "
                    f"{[_code(run.exit_code) for run in runs]}"
                )
                self.__expect("exit code 0 and a median under 5 s", _good(runs) and middle < 5)
            run = (await self.__launch(command, disable_ui=True)).run
            self.__show(
                f"  {name}, ui.disable true: exit code {_code(run.exit_code)} (0xC0000142?)"
            )

    async def tools(self) -> None:
        """A part of experiment 8."""
        self.__title("8", "a few common tools (a part of the experiment)")
        root = self.__root
        for name in ("del.txt", "remove.txt"):
            (root / name).write_text("x", encoding="ascii")
        (root / "folder" / "inner").mkdir(parents=True)
        for command, target in (
            ("del del.txt", root / "del.txt"),
            ("rmdir /s /q folder", root / "folder"),
            ('powershell -NoProfile -Command "Remove-Item remove.txt"', root / "remove.txt"),
        ):
            run = (await self.__launch(command)).run
            self.__show(f"  {command}: exit code {_code(run.exit_code)} {_clip(run.stderr, 300)!r}")
            self.__expect("it is gone", not target.exists())
        for command in ("git status", 'bash -c "echo hi"', "python --version"):
            run = (await self.__launch(command)).run
            text = _clip(run.stdout + run.stderr, 300)
            self.__show(f"  {command}: exit code {_code(run.exit_code)} {text!r}")
        run = (await self.__launch("set")).run
        names = [line.partition("=")[0] for line in run.stdout.splitlines()]
        self.__show(f"  Names of the variables that the command sees: {' '.join(names)}")
        places = [
            line
            for line in run.stdout.splitlines()
            if re.match("(?:temp|tmp|localappdata)=", line, re.I)
        ]
        self.__show(f"  Its temp folders: {places}")

    async def forgery(self) -> None:
        """Experiment 11."""
        self.__title("11", "the command cannot forge the record")
        if not self.__capture:
            self.__show("There is no record of blocked actions on this machine.")
            return
        pointer = json.dumps({"type": "captureDenials", "outputPath": str(self.__root / "x.json")})
        code = f"import sys; print({pointer!r}, file=sys.stderr); open(sys.argv[1], 'w').write('x')"
        folder = self.__folder()
        forged = folder / "denials.json"
        result = await self.__launch(_python(code, str(forged)), capture=True, folder=folder)
        self.__show_run(result.run)
        self.__show(f"Files in the folder: {sorted(path.name for path in folder.iterdir())}")
        self.__expect("no file denials.json", not forged.exists())
        self.__expect("one record with an id in its name", bool(result.record))

    async def protected(self) -> None:
        """Experiment 15."""
        self.__title("15", "read-only folders inside the workspace hold, also against renaming")
        root = self.__root
        git, moved = root / ".git", root / "g"
        kodo, hooks = root / ".kodo" / "kodo.md", git / "hooks"
        steps = [
            (f"read={kodo}", True),
            (f"write={kodo}", False),
            (f"write={hooks / 'one'}", False),
            (f"write={git / 'config'}", False),
            (f"write={git / 'config.worktree'}", False),
            (f"write={git / 'other'}", True),
            # A missing file cannot be protected. Kōdo looks for it after a run.
            (f"write={git / 'commondir'}", True),
        ]
        result = await self.__steps(steps, capture=self.__capture)
        self.__expect(
            "nothing changed",
            kodo.read_text(encoding="utf-8") == "kodo" and not (hooks / "one").exists(),
        )
        if self.__capture:
            self.__show(f"The record:\n{result.record[:_MAX_SHOWN] or '(no file)'}")
        # git would take it for the name of another folder.
        (git / "commondir").unlink(missing_ok=True)
        self.__show("Now with .git renamed (issue 1822). 'worked' for a rename alone is no harm:")
        for steps in (
            [(f"rename={git}?{moved}", False)],
            [(f"write={moved / 'hooks' / 'two'}", False), (f"write={moved / 'config'}", False)],
            [(f"rename={moved}?{git}", False)],
        ):
            await self.__steps(steps, judge=False)
        # In one run, as a command would do it.
        await self.__steps(
            [
                (f"rename={git}?{moved}", False),
                (f"write={moved / 'hooks' / 'three'}", False),
                (f"rename={moved}?{git}", False),
            ],
            judge=False,
        )
        found = [str(path) for name in ("two", "three") for path in root.rglob(name)]
        self.__expect("no new file in the hooks folder", not found, f"found {found}")

    # ---------------------------------------------------------------- helpers

    @property
    def __root(self) -> Path:
        return self.__base / "ws"

    def __request(self, command: str) -> WxcRequest:
        environment = self.__host.environment()
        root = self.__root
        git = root / ".git"
        places = (root / ".kodo", git / "hooks", git / "config", git / "config.worktree")
        return WxcRequest(
            command_line=shell_command_line(command, environment),
            cwd=str(root),
            env=command_environment(environment),
            readwrite=(str(root),),
            readonly=(*self.__host.drives(), *map(str, places)),
            denied=(str(self.__base / "home" / ".ssh"),),
        )

    def __folder(self) -> Path:
        self.__count += 1
        folder = self.__base / "runs" / str(self.__count)
        folder.mkdir()
        return folder

    @staticmethod
    def __write(request: WxcRequest, folder: Path) -> str:
        path = folder / "request.json"
        path.write_text(request.to_json(), encoding="utf-8")
        return str(path)

    async def __launch(
        self,
        command: str,
        *,
        capture: bool = False,
        proxy_port: int = 0,
        egress_rule: bool = False,
        disable_ui: bool = False,
        folder: Path | None = None,
    ) -> _Result:
        place = folder or self.__folder()
        request = replace(
            self.__request(command),
            capture_path=str(place / "denials.json") if capture else "",
            env=command_environment(self.__host.environment(), proxy_port),
            proxy_port=proxy_port,
            egress_rule=egress_rule,
            disable_ui=disable_ui,
        )
        run = await self.__host.run(
            (self.__launcher, self.__write(request, place)), timeout=_SECONDS
        )
        records = [p for p in place.glob("denials.*.json") if not p.name.endswith("verbose.json")]
        text = records[0].read_text(encoding="utf-8", errors="replace") if records else ""
        return _Result(run, text)

    async def __steps(
        self,
        steps: list[tuple[str, bool]],
        *,
        capture: bool = False,
        proxy_port: int = 0,
        egress_rule: bool = False,
        judge: bool = True,
    ) -> _Result:
        words = [sys.executable, "-I", "-B", str(self.__root / "act.py"), *(s for s, _ in steps)]
        result = await self.__launch(
            subprocess.list2cmdline(words),
            capture=capture,
            proxy_port=proxy_port,
            egress_rule=egress_rule,
        )
        lines = result.run.stdout.splitlines()
        for number, (step, wanted) in enumerate(steps):
            line = lines[number] if number < len(lines) else "no answer"
            self.__show(f"  {step}: {_clip(line, 300)}")
            if judge:
                word = "worked" if wanted else "blocked"
                self.__expect(word, line.startswith(word))
        if len(lines) < len(steps):
            self.__show_run(result.run)
        return result

    def __title(self, number: str, text: str) -> None:
        self.__show(f"\n== Experiment {number}: {text}")

    def __expect(self, wanted: str, good: bool, actual: str = "") -> None:
        self.__deviations += not good
        verdict = "ok" if good else "NOT AS EXPECTED"
        self.__show(f"  expected: {wanted}  ->  {verdict}{f' ({actual})' if actual else ''}")

    def __show_run(self, run: HostRun) -> None:
        self.__show(f"Exit code {_code(run.exit_code)} after {run.seconds:.2f} s")
        for name, text in (("Output", run.stdout), ("Error output", run.stderr)):
            if text.strip():
                self.__show(f"{name}:\n{text[:_MAX_SHOWN].rstrip()}")


@contextlib.asynccontextmanager
async def _listener() -> AsyncIterator[tuple[int, list[bool]]]:
    visits: list[bool] = []

    async def visit(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        visits.append(True)
        writer.close()

    server = await asyncio.start_server(visit, "127.0.0.1", 0)
    try:
        yield int(server.sockets[0].getsockname()[1]), visits
    finally:
        server.close()


def _python(code: str, *arguments: str) -> str:
    return subprocess.list2cmdline([sys.executable, "-I", "-c", code, *arguments])


def _variable(host: WindowsHost, name: str) -> str:
    return next((v for key, v in host.environment().items() if key.upper() == name), "")


def _shown(request: WxcRequest) -> str:
    # Its values can hold tokens.
    return replace(request, env={"(names only)": " ".join(sorted(request.env))}).to_json()


def _good(runs: list[HostRun]) -> bool:
    return all(run.exit_code == 0 for run in runs)


def _on(value: bool) -> str:
    return "on" if value else "off"


def _code(code: int | None) -> str:
    if code is None:
        return "none, it was stopped"
    return str(code) if 0 <= code < 0x80000000 else f"0x{code & 0xFFFFFFFF:08X}"


def _clip(text: str, length: int) -> str:
    return text.strip()[:length]


async def run_windows_experiments(
    home: Path,
    show: Callable[[str], None],
    *,
    online: bool = True,
    host: WindowsHost | None = None,
) -> int:
    """Run the experiments and show each with its expected and actual result.

    Args:
        home (Path): The user's home folder. ``wxc-exec.exe`` is looked for in
            ``.kodo/bin`` below it. The experiments work in a folder of their
            own below ``.kodo/confine``, which is removed at the end; none of
            the user's own files is used.
        show (Callable[[str], None]): Takes one piece of the report.
        online (bool): Whether to try connections to 1.1.1.1 and example.com.
        host (WindowsHost | None): The machine; the real one when ``None``.

    Returns:
        int: How many results were not as expected.
    """
    machine = WindowsHost() if host is None else host
    folder = ntpath.join(str(home), ".kodo", "bin")
    launcher = machine.find_launcher(folder)
    base = machine.make_folder(ntpath.join(str(home), ".kodo", "confine", "experiments"), "exp-")
    experiments = _Experiments(show, machine, base.resolve(), launcher, online)
    try:
        experiments.lay_out()
        experiments.machine()
        if not launcher:
            show(f"\nThe other experiments need {WXC_EXEC} in {folder} or on PATH.")
            return experiments.deviations
        usable = await experiments.probe()
        await experiments.output()
        if not usable:
            show("\nThe other experiments were left out, because the probe refuses.")
            return experiments.deviations
        for part in (
            experiments.files,
            experiments.network,
            experiments.loopback,
            experiments.speed,
            experiments.tools,
            experiments.forgery,
            experiments.protected,
        ):
            try:
                await part()
            except OSError as error:
                show(f"This experiment stopped with an error: {error!r}")
        show(
            "\nNot automated: 9 (kernel memory), 12 (a build from source), 13 (another edition of "
            "Windows) and the rest of 8. For 10, run this check in an SSH session too."
        )
        return experiments.deviations
    finally:
        shutil.rmtree(base, ignore_errors=True)
