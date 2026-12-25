"""Confined runs on Windows, tested without Windows.

``_Machine`` stands in for a Windows 11 PC. Its ``wxc-exec.exe`` follows the
request it is given, as the MXC documentation describes, and can be told to
let single things through. The samples of the launcher's output were put
together from the MXC sources; none was recorded on a real machine.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from kodo.confine import (
    BlockedAction,
    BlockedOperation,
    BlockSource,
    CommandConfinement,
    ConfinedRequest,
    ConfinePolicy,
    Grant,
    GrantKind,
    HostRun,
    PreparedRun,
    ProxyAddress,
    WindowsConfiner,
    WindowsHost,
    cache_folder,
    cache_paths,
    decode_output,
    drop_noise,
    is_under,
    protected_places,
    run_windows_experiments,
    sensitive_paths,
    startup_paths,
)

_HOME = Path("C:\\Users\\me")
_LAUNCHER = "C:\\Users\\me\\.kodo\\bin\\wxc-exec.exe"
_ROOT = "D:\\work\\app"
_SCRATCH = "C:\\Users\\me\\.kodo\\sessions\\s1\\scratch"
_WRITE, _READ = BlockedOperation.FILE_WRITE, BlockedOperation.FILE_READ


def _probe_json(**changes: object) -> str:
    """What ``wxc-exec.exe --probe`` prints, with the field names of probe.rs."""
    facts: dict[str, object] = {
        "baseContainerApiPresent": True,
        "nativeCaptureAvailable": True,
        "guardedCaptureAvailable": False,
        "bfscfgPresent": False,
        "bfsCompiledIn": False,
        "baseContainerSupportsDenyPaths": True,
        "baseContainerSupportsEnumeratePaths": True,
        "baseContainerSupportsIngressHostLoopbackAllow": True,
        "baseContainerSupportsIdentitylessLoopbackProxy": True,
        "isolationSessionAvailable": False,
        "hyperlightAvailable": False,
        "uiCapabilities": {"canBlockClipboardRead": True},
    }
    answer: dict[str, object] = {
        "tier": "base-container",
        "needsDaclAugmentation": False,
        "warnings": [],
    }
    for name, value in changes.items():
        (facts if name in facts else answer)[name] = value
    answer["probes"] = facts
    return json.dumps(answer, indent=2)


_NO_PSEC = json.dumps(
    {
        "warnings": [],
        "probes": {**json.loads(_probe_json())["probes"], "baseContainerApiPresent": False},
        "error": "native PSEC is not available on this host",
    }
)


def _denial(resource: str, kind: str = "file", access: str = "write") -> dict[str, object]:
    return {
        "resource": resource,
        "resourceType": kind,
        "accessType": access,
        "pid": 1234,
        "filetime": "132847890123456789",
    }


def _record(*denials: dict[str, object], exit_code: int = 1, truncated: bool = False) -> str:
    return json.dumps(
        {
            "denials": list(denials),
            "summary": {
                "exitCode": exit_code,
                "totalDenials": len(denials),
                "deniedResourcesTruncated": truncated,
            },
        }
    )


class _Machine(WindowsHost):
    """A Windows 11 PC that exists only in this object."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.build_number = 26200
        self.missing_exports: set[str] = set()
        self.launcher = _LAUNCHER
        self.probe = _probe_json()
        self.probe_code = 0
        self.leaks: set[str] = set()
        self.slow = False
        self.capture_works = True
        self.variables = {"PATH": "C:\\Windows", "SYSTEMROOT": "C:\\Windows"}
        self.programs: dict[str, str] = {}
        self.existing: set[str] = set()
        self.prints: dict[str, str] = {}
        self.created: list[tuple[str, bool]] = []
        self.requests: list[dict[str, object]] = []
        self.root_drive = "C:\\"
        self.blind = False

    # -- facts ----------------------------------------------------------------

    def build(self) -> int:
        return self.build_number

    def version_details(self) -> dict[str, str]:
        return {"CurrentBuild": str(self.build_number), "EditionID": "Professional"}

    def exports(self, names: tuple[str, ...]) -> dict[str, bool]:
        return {name: name not in self.missing_exports for name in names}

    def find_launcher(self, folder: str) -> str:
        return self.launcher

    def which(self, program: str) -> str:
        return self.programs.get(program, "")

    def drives(self) -> tuple[str, ...]:
        return (self.root_drive,)

    def environment(self) -> dict[str, str]:
        return dict(self.variables)

    # -- files ----------------------------------------------------------------

    def resolve(self, path: str) -> str:
        return path

    def exists(self, path: str) -> bool:
        return path.lower() in self.existing or Path(path.replace("\\", "/")).exists()

    def is_file(self, path: str) -> bool:
        return False

    def fingerprint(self, path: str, *, listing: bool) -> str:
        real = Path(path.replace("\\", "/"))
        if self.blind:
            return ""
        return self.prints.get(path, "there" if real.exists() else "")

    def create(self, path: str, *, folder: bool) -> tuple[str, ...]:
        self.created.append((path, folder))
        return (path,)

    def remove_unused(self, paths: tuple[str, ...]) -> None:
        self.created = [entry for entry in self.created if entry[0] not in paths]

    def make_folder(self, parent: str, prefix: str) -> Path:
        self.folder.mkdir(exist_ok=True)
        place = self.folder / f"{prefix}{len(list(self.folder.iterdir()))}-{len(self.requests)}"
        place.mkdir()
        return place

    def sweep(self, parent: str) -> None:
        return None

    # -- the launcher ---------------------------------------------------------

    async def run(self, argv: tuple[str, ...], *, timeout: float) -> HostRun:
        if argv[1] == "--probe":
            return HostRun(self.probe_code, self.probe, "", 0.01)
        if self.slow:
            return HostRun(None, seconds=timeout)
        request = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        self.requests.append(request)
        return await self.__obey(request)

    def __access(self, request: dict[str, dict[str, list[str]]], path: str) -> str:
        """The entry with the longest matching path decides."""
        lists = request["filesystem"]
        found = {
            entry.replace("\\", "/").rstrip("/"): name
            for name in ("readonlyPaths", "readwritePaths", "deniedPaths")
            for entry in lists[name]
        }
        wanted = path.replace("\\", "/") + "/"
        above = [entry for entry in found if not entry or wanted.startswith(entry + "/")]
        return found[max(above, key=len)] if above else "nothing"

    async def __obey(self, request: dict[str, dict[str, list[str]]]) -> HostRun:
        command = str(request["process"]["commandLine"])
        output, errors, denials = [], [], []
        if "kodo-confine-ok" in command:
            output.append("kodo-confine-ok ")
        for path in re.findall(r'echo x>"([^"]+)"', command):
            leaked = any(word in path for word in self.leaks)
            if self.__access(request, path) == "readwritePaths" or leaked:
                Path(path).write_text("x", encoding="ascii")
            else:
                errors.append("Access is denied.")
                denials.append(_denial(path))
        for path in re.findall(r'type "([^"]+)"', command):
            if self.__access(request, path).startswith("read") or "secret" in self.leaks:
                output.append(Path(path).read_text(encoding="ascii"))
            else:
                errors.append("Access is denied.")
                denials.append(_denial(path, access="read"))
        port = re.search(r"http://127\.0\.0\.1:(\d+)/", command)
        if port and "loopback" in self.leaks:
            _, writer = await asyncio.open_connection("127.0.0.1", int(port[1]))
            writer.close()
            await asyncio.sleep(0.05)
        capture = request.get("processContainer", {}).get("captureDenials")
        if capture and not self.capture_works:
            envelope = {"error": {"code": "backend_unavailable", "message": "no trace"}}
            return HostRun(0xFFFFFFFF, "", f"\n{json.dumps(envelope)}\n")
        if isinstance(capture, dict):
            target = Path(capture["outputPath"])
            target.with_name("denials.77_ab.json").write_text(_record(*denials, exit_code=0))
            target.with_name("denials.77_ab.verbose.json").write_text("{}")
        return HostRun(0, "\n".join(output), "\n".join(errors), 0.2)


@pytest.fixture
def machine(tmp_path: Path) -> _Machine:
    return _Machine(tmp_path / "state")


@pytest.fixture
async def confiner(machine: _Machine) -> WindowsConfiner:
    """A confiner whose start-up test passed."""
    machine.root_drive = "/"
    created = WindowsConfiner(_HOME, machine)
    answer = await created.probe()
    assert answer.available, answer.reason
    machine.root_drive = "C:\\"
    return created


def _request(command: str = "make test", *grants: Grant) -> ConfinedRequest:
    return ConfinedRequest(
        command, "D:\\work", 60.0, ConfinePolicy((_ROOT,), (_SCRATCH,), tuple(grants))
    )


def _json_of(prepared: PreparedRun) -> dict[str, dict[str, object]]:
    text = Path(prepared.argv[1]).read_text(encoding="utf-8")
    loaded: dict[str, dict[str, object]] = json.loads(text)
    return loaded


def _judge(prepared: PreparedRun, code: int | None, stdout: str, stderr: str) -> tuple[str, str]:
    assert prepared.judge is not None
    verdict = prepared.judge(code, stdout, stderr)
    return verdict.stderr, verdict.incompatible


# -- the start-up test ---------------------------------------------------------


async def test_the_real_host_is_not_available_elsewhere(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("this machine may have the sandbox")
    confinement = CommandConfinement(
        WindowsConfiner(tmp_path), home=tmp_path, forbidden_ports=frozenset
    )
    answer = await confinement.start()
    assert not answer.available
    assert "Windows 11 24H2" in answer.reason
    assert not list(tmp_path.iterdir())
    await confinement.close()


def _set(**values: object) -> Callable[[_Machine], None]:
    return lambda machine: [setattr(machine, name, value) for name, value in values.items()].clear()


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (_set(build_number=19045), "Windows 11 24H2"),
        (_set(missing_exports={"CreateProcessSecurityEnvironment"}), "process container"),
        (_set(launcher=""), "sends diagnostic data to Microsoft"),
        (_set(probe=_NO_PSEC), "not switched on"),
        (_set(probe=_probe_json(baseContainerSupportsDenyPaths=False)), "hide single folders"),
        (_set(probe=_probe_json(error="policy says no")), "policy says no"),
        (_set(probe=_probe_json(tier="appcontainer-dacl")), "as Kōdo expects"),
        (_set(probe=_probe_json(needsDaclAugmentation=True)), "as Kōdo expects"),
        (_set(probe=_probe_json(baseContainerSupportsDenyPaths="yes")), "as Kōdo expects"),
        (_set(probe='{"tier": "base-container"}'), "as Kōdo expects"),
        (_set(probe="[]"), "as Kōdo expects"),
        (_set(probe=""), "as Kōdo expects"),
        (_set(probe_code=3), "exit code 3"),
        (_set(slow=True), "did not finish"),
        (_set(leaks={"outside"}), "outside the workspace was not blocked"),
        (_set(leaks={".kodo"}), ".kodo was not blocked"),
        (_set(leaks={"hooks"}), "hooks was not blocked"),
        (_set(leaks={"secret"}), "hidden file could be read"),
        (_set(leaks={"loopback"}), "another program on this machine"),
        (_set(blind=True), "was not noticed"),
        (_set(root_drive="Q:\\"), "ordinary file could not be read"),
    ],
)
async def test_every_doubt_means_not_available(
    machine: _Machine, change: Callable[[_Machine], None], words: str
) -> None:
    machine.root_drive = "/"
    change(machine)
    confiner = WindowsConfiner(_HOME, machine)
    answer = await confiner.probe()
    assert not answer.available
    assert words in answer.reason
    with pytest.raises(RuntimeError):
        await confiner.prepare(_request(), ProxyAddress(port=1))


async def test_available_when_every_attempt_was_blocked(machine: _Machine) -> None:
    machine.root_drive = "/"
    answer = await WindowsConfiner(_HOME, machine).probe()
    assert (answer.available, answer.mechanism, answer.kernel_source) == (True, "mxc", True)
    assert not list(machine.folder.iterdir()), "the test leaves nothing behind"


@pytest.mark.parametrize("broken", [True, False])
async def test_confinement_does_not_need_the_record(machine: _Machine, broken: bool) -> None:
    machine.root_drive = "/"
    if broken:
        machine.capture_works = False
    else:
        machine.probe = _probe_json(nativeCaptureAvailable=False)
    confiner = WindowsConfiner(_HOME, machine)
    machine.existing = {"c:\\users\\me\\.ssh"}
    answer = await confiner.probe()
    assert answer.available
    assert not answer.kernel_source
    prepared = await confiner.prepare(_request(), ProxyAddress(port=1))
    assert "processContainer" not in _json_of(prepared)
    assert prepared.hidden_paths == ("C:\\Users\\me\\.ssh",)
    assert not (await confiner.collect(prepared)).read


# -- the request ---------------------------------------------------------------


async def test_the_request_of_a_first_run(machine: _Machine, confiner: WindowsConfiner) -> None:
    machine.variables = {
        "Path": "C:\\Windows;C:\\Tools",
        "SYSTEMROOT": "C:\\Windows",
        "COMSPEC": "C:\\Windows\\system32\\cmd.exe",
        "JAVA_HOME": "C:\\jdk",
        "GITHUB_TOKEN": "secret",
        "HTTPS_PROXY": "http://company:8080",
    }
    machine.existing = {
        "c:\\users\\me\\.ssh",
        "c:\\users\\me\\.kodo\\sessions",
        "d:\\work\\app\\.kodo",
        "d:\\work\\app\\.git\\hooks",
        "d:\\work\\app\\.git\\config",
        "d:\\work\\app\\.git\\config.worktree",
    }
    prepared = await confiner.prepare(_request('echo "a b" & dir'), ProxyAddress(port=4711))

    assert prepared.argv[0] == _LAUNCHER
    request = _json_of(prepared)
    capture = request.pop("processContainer")
    assert request == {
        "version": "1.0.0",
        "containment": "processcontainer",
        "process": {
            "commandLine": 'C:\\Windows\\system32\\cmd.exe /c "echo "a b" & dir"',
            "cwd": "D:\\work",
            "env": [
                "Path=C:\\Windows;C:\\Tools",
                "SYSTEMROOT=C:\\Windows",
                "COMSPEC=C:\\Windows\\system32\\cmd.exe",
                "JAVA_HOME=C:\\jdk",
                "npm_config_update_notifier=false",
                "NO_UPDATE_NOTIFIER=1",
                "PIP_DISABLE_PIP_VERSION_CHECK=1",
                "UV_NO_CACHE=1",
                "LOCALAPPDATA=",
            ],
            "inheritDefaultEnv": False,
            "timeout": 0,
        },
        "filesystem": {
            "readwritePaths": [_ROOT, _SCRATCH],
            "readonlyPaths": [
                "C:\\",
                "D:\\",
                "D:\\work\\app\\.kodo",
                "D:\\work\\app\\.git\\hooks",
                "D:\\work\\app\\.git\\config",
                "D:\\work\\app\\.git\\config.worktree",
            ],
            "deniedPaths": [
                "C:\\Users\\me\\.ssh",
                "C:\\Users\\me\\.kodo\\sessions",
                "C:\\Users\\me\\.kodo\\confine\\runs",
            ],
        },
        "ui": {"disable": False, "clipboard": "none", "injection": False},
    }
    folder = Path(prepared.argv[1]).parent
    assert capture == {
        "captureDenials": {"mode": "block", "outputPath": str(folder / "denials.json")}
    }
    assert not prepared.hidden_paths, "a blocked read will be in the record"
    await confiner.collect(prepared)
    assert not folder.exists()


async def test_the_command_line_equals_the_one_of_an_unconfined_run(
    machine: _Machine, confiner: WindowsConfiner
) -> None:
    machine.variables = {"SystemRoot": "C:\\Windows"}
    prepared = await confiner.prepare(_request("dir"), ProxyAddress())
    line = _json_of(prepared)["process"]["commandLine"]
    assert line == 'C:\\Windows\\System32\\cmd.exe /c "dir"'
    machine.variables = {"COMSPEC": "C:\\My Shell\\cmd.exe"}
    prepared = await confiner.prepare(_request("dir"), ProxyAddress())
    line = _json_of(prepared)["process"]["commandLine"]
    assert line == '"C:\\My Shell\\cmd.exe" /c "dir"'
    await confiner.close()
    assert not list(machine.folder.iterdir())


@pytest.mark.parametrize("kind", [GrantKind.HOST, GrantKind.LOCAL_HOST])
async def test_a_host_grant_uses_the_proxy(confiner: WindowsConfiner, kind: GrantKind) -> None:
    prepared = await confiner.prepare(
        _request("x", Grant(kind, "example.com:443")), ProxyAddress(port=4711)
    )
    request = _json_of(prepared)
    assert request["network"] == {
        "egress": {"default": "deny"},
        "ingress": {"default": "allow", "hostLoopback": "allow"},
    }
    assert request["runtimeConfig"] == {"networkProxy": "http://127.0.0.1:4711"}
    env = request["process"]["env"]
    assert isinstance(env, list)
    assert "HTTPS_PROXY=http://127.0.0.1:4711" in env


async def test_a_network_grant_opens_everything_but_this_machine(
    machine: _Machine, confiner: WindowsConfiner
) -> None:
    machine.variables["HTTPS_PROXY"] = "http://company:8080"
    prepared = await confiner.prepare(
        _request("x", Grant(GrantKind.NETWORK), Grant(GrantKind.HOST, "a.com:443")),
        ProxyAddress(port=4711),
    )
    request = _json_of(prepared)
    assert request["network"] == {
        "egress": {"default": "allow"},
        "ingress": {"default": "allow", "hostLoopback": "deny"},
    }
    assert "runtimeConfig" not in request
    env = request["process"]["env"]
    assert isinstance(env, list)
    assert "HTTPS_PROXY=http://company:8080" in env


async def test_without_proxy_support_a_host_grant_opens_nothing(machine: _Machine) -> None:
    machine.root_drive = "/"
    machine.probe = _probe_json(baseContainerSupportsIdentitylessLoopbackProxy=False)
    confiner = WindowsConfiner(_HOME, machine)
    assert (await confiner.probe()).available
    prepared = await confiner.prepare(
        _request("x", Grant(GrantKind.HOST, "a.com:443")), ProxyAddress(port=4711)
    )
    assert "network" not in _json_of(prepared)
    assert "single host" in _judge(prepared, 1, "", "no route")[1]
    assert _judge(prepared, 0, "", "")[1] == ""


def _files(prepared: PreparedRun) -> dict[str, object]:
    return _json_of(prepared)["filesystem"]


async def test_path_grants(machine: _Machine, confiner: WindowsConfiner) -> None:
    config, ssh = "D:\\work\\app\\.git\\config", "C:\\Users\\me\\.ssh"
    key = "C:\\Users\\me\\.aws\\config"
    machine.existing = {config.lower(), "d:\\work\\app\\.kodo", ssh.lower(), "c:\\users\\me\\.aws"}
    prepared = await confiner.prepare(
        _request(
            "x",
            Grant(GrantKind.WRITE_PATH, config),
            Grant(GrantKind.READ_PATH, ssh),
            Grant(GrantKind.READ_PATH, key),
            Grant(GrantKind.WRITE_PATH, "C:\\Users\\me\\.kodo\\etc"),
        ),
        ProxyAddress(),
    )
    files = _files(prepared)
    assert files["readwritePaths"] == [_ROOT, _SCRATCH, config]
    assert files["readonlyPaths"] == ["C:\\", "D:\\", "D:\\work\\app\\.kodo", key]
    assert files["deniedPaths"] == [
        "C:\\Users\\me\\.aws",
        "C:\\Users\\me\\.kodo\\confine\\runs",
    ]


async def test_a_missing_granted_path_is_created_for_the_run(
    machine: _Machine, confiner: WindowsConfiner
) -> None:
    cache = next(path for path in cache_paths(_HOME, "win32") if path.endswith("registry"))
    grants = (Grant(GrantKind.WRITE_PATH, cache), Grant(GrantKind.WRITE_PATH, "C:\\out\\log.txt"))
    prepared = await confiner.prepare(_request("x", *grants), ProxyAddress())
    assert machine.created == [(cache, True), ("C:\\out\\log.txt", False)]
    await confiner.collect(prepared)
    assert not machine.created


async def test_startup_places_and_the_launcher_stay_read_only(
    machine: _Machine, confiner: WindowsConfiner
) -> None:
    profile = "C:\\Users\\me\\Documents\\PowerShell"
    tools, venv = "C:\\Users\\me\\Documents\\bin", "C:\\Users\\me\\Documents\\app\\.venv"
    machine.variables["PATH"] = f"{tools};{venv}"
    machine.existing = {path.lower() for path in (profile, tools, venv)}
    root = "C:\\Users\\me\\Documents\\app"
    policy = ConfinePolicy((root,), (), (Grant(GrantKind.WRITE_PATH, "C:\\Users\\me\\Documents"),))
    prepared = await confiner.prepare(ConfinedRequest("x", root, 1, policy), ProxyAddress())
    read_only = _files(prepared)["readonlyPaths"]
    assert isinstance(read_only, list)
    assert {profile, tools} <= set(read_only)
    assert venv not in read_only


# -- after the run -------------------------------------------------------------


async def _collect(
    confiner: WindowsConfiner, *texts: str
) -> tuple[bool, list[tuple[BlockedOperation, str]], tuple[BlockedAction, ...]]:
    prepared = await confiner.prepare(_request(), ProxyAddress())
    folder = Path(prepared.argv[1]).parent
    for number, text in enumerate(texts):
        (folder / f"denials.{number}_ab.json").write_text(text, encoding="utf-8")
    (folder / "denials.0_ab.verbose.json").write_text("{}", encoding="utf-8")
    record = await confiner.collect(prepared)
    return record.read, [(e.operation, e.target) for e in record.blocked], record.blocked


async def test_the_record_becomes_blocked_actions(confiner: WindowsConfiner) -> None:
    network, other = BlockedOperation.NETWORK, BlockedOperation.OTHER
    read, found, entries = await _collect(
        confiner,
        _record(
            _denial("C:\\Users\\me\\x.txt"),
            _denial("C:\\Users\\me\\.ssh\\id", access="read"),
            _denial("C:\\tool.exe", access="execute"),
            _denial("internetClient", "capability", "unknown"),
            _denial("tcp://203.0.113.10:443", "network", "unknown"),
            _denial("udp://[2001:db8::1]:53", "network", "unknown"),
            _denial("\\REGISTRY\\MACHINE\\x", "other", "read"),
            _denial("C:\\evil\nname"),
        ),
    )
    assert read
    assert found == [
        (_WRITE, "C:\\Users\\me\\x.txt"),
        (_READ, "C:\\Users\\me\\.ssh\\id"),
        (_READ, "C:\\tool.exe"),
        (network, ""),
        (network, "203.0.113.10:443"),
        (network, "[2001:db8::1]:53"),
        (other, "\\REGISTRY\\MACHINE\\x"),
        (_WRITE, "C:\\evil name"),
    ]
    assert "internetClient" in entries[3].detail
    assert {entry.source for entry in entries} == {BlockSource.KERNEL}


async def test_registry_entries_of_a_successful_command_are_left_out(
    confiner: WindowsConfiner,
) -> None:
    denials = (_denial("\\REGISTRY\\x", "other", "read"), _denial("C:\\a"))
    read, found, _ = await _collect(confiner, _record(*denials, exit_code=0))
    assert read
    assert found == [(_WRITE, "C:\\a")]


@pytest.mark.parametrize(
    ("texts", "entries"),
    [
        ((), 0),
        (("",), 0),
        (('{"denials": {}}',), 0),
        ((_record(_denial("C:\\a"), truncated=True),), 1),
        ((_record(_denial("C:\\a"), {"resource": 5}),), 1),
        ((_record(*[_denial(f"C:\\{n}") for n in range(500)]),), 200),
        ((_record(_denial("C:\\a")), _record(_denial("C:\\b"))), 0),
    ],
)
async def test_an_incomplete_record_does_not_count_as_read(
    confiner: WindowsConfiner, texts: tuple[str, ...], entries: int
) -> None:
    read, found, _ = await _collect(confiner, *texts)
    assert not read
    assert len(found) == entries


@pytest.mark.parametrize("name", [".git\\commondir", ".git\\config.worktree", ".kodo"])
async def test_a_protected_place_that_the_command_created_is_reported(
    machine: _Machine, confiner: WindowsConfiner, name: str
) -> None:
    place = f"{_ROOT}\\{name}"
    prepared = await confiner.prepare(_request(), ProxyAddress())
    read_only = _files(prepared)["readonlyPaths"]
    assert isinstance(read_only, list)
    assert place not in read_only, "Windows protects only what exists"
    machine.prints[place] = "new"
    entries = (await confiner.collect(prepared)).blocked
    assert [(e.source, e.target) for e in entries] == [(BlockSource.RULES, place)]


async def test_a_change_of_a_protected_place_is_reported(
    machine: _Machine, confiner: WindowsConfiner
) -> None:
    config = f"{_ROOT}\\.git\\config"
    machine.prints = {config: "old", f"{_ROOT}\\.git": "folder"}
    prepared = await confiner.prepare(_request(), ProxyAddress())
    machine.prints[config] = "new"
    entries = (await confiner.collect(prepared)).blocked
    assert [(e.source, e.operation, e.target) for e in entries] == [
        (BlockSource.RULES, _WRITE, config)
    ]
    # With a grant for the file the change is what the user wanted.
    grant = Grant(GrantKind.WRITE_PATH, config)
    prepared = await confiner.prepare(_request("x", grant), ProxyAddress())
    machine.prints[config] = "newer"
    assert not (await confiner.collect(prepared)).blocked


_POINTER = (
    '{"type":"captureDenials","outputPath":"C:\\\\x\\\\denials.1.json","exitCode":7,'
    '"totalDenials":0,"deniedResourcesTruncated":false}'
)
_WARNING = '{"warning":{"message":"careful"}}'


def _error(code: str, message: str) -> str:
    return json.dumps({"error": {"code": code, "message": message}}, separators=(",", ":"))


@pytest.mark.parametrize(
    ("stderr", "kept"),
    [
        ("err \n", "err \n"),
        (f"err \n{_POINTER}\n", "err \n"),
        (f"no line break{_POINTER}\n", "no line break"),
        (f"err\n\n{_WARNING}\n{_POINTER}\n", "err\n"),
        (f"err\n\n{_error('backend_error', 'x')}\n", "err\n"),
        (f"{_POINTER}\nafter\n", f"{_POINTER}\nafter\n"),
        ('{"error": "mine"}\n', '{"error": "mine"}\n'),
    ],
)
async def test_lines_of_the_launcher_are_taken_out(
    confiner: WindowsConfiner, stderr: str, kept: str
) -> None:
    prepared = await confiner.prepare(_request(), ProxyAddress())
    assert _judge(prepared, 0, "", stderr) == (kept, "")
    assert _judge(prepared, None, "", stderr) == (kept, "")


_UI = "The target executable exited with STATUS_DLL_INIT_FAILED (0xC0000142)."


@pytest.mark.parametrize(
    ("command", "code", "stdout", "stderr", "words"),
    [
        ("x", 0xC0000142, "", f"{_UI}\n{_error('backend_error', _UI)}\n", "0xC0000142"),
        ("x", 0xC0000142 - 2**32, "", "", "0xC0000142"),
        ("x", 0xC0000005, "", "", "crashed at its start"),
        ("x", 0xC0000005, "some output", "", ""),
        ("dir && bash -c ls", 0xC0000005, "some output", "", "Git Bash"),
        ("bash -c ls", 1, "", "ls: no such file", ""),
        ("git commit", 1, "", "sh: *** fatal error - cygheap base mismatch", "Git Bash"),
        ("python x.py", 9009, "", "", "Microsoft Store"),
        ('"C:\\Tools\\a.exe" x', 1, "", "failed", ""),
        ("x", 0xFFFFFFFF, "", _error("backend_unavailable", "no PSEC"), "no PSEC"),
        ("x", 1, "", _error("policy_validation", "bad path"), "refused the settings"),
        ("x", 0xFFFFFFFF, "out", _error("backend_error", "wait failed: trace"), "while"),
        ("x", 2, "", "Access is denied.", ""),
    ],
)
async def test_a_command_that_cannot_run_in_the_sandbox(
    machine: _Machine,
    confiner: WindowsConfiner,
    command: str,
    code: int,
    stdout: str,
    stderr: str,
    words: str,
) -> None:
    machine.programs = {
        "bash": "C:\\Program Files\\Git\\bin\\bash.exe",
        "git": "C:\\Program Files\\Git\\cmd\\git.exe",
        "python": "C:\\Users\\me\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe",
    }
    prepared = await confiner.prepare(_request(command), ProxyAddress())
    kept, reason = _judge(prepared, code, stdout, stderr)
    assert '{"error"' not in kept
    assert words in reason
    assert bool(reason) == bool(words)


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in is a shell script")
async def test_the_run_loop_uses_the_verdict(machine: _Machine, tmp_path: Path) -> None:
    program = tmp_path / "wxc-exec.exe"
    envelope = _error("backend_unavailable", "switched off")
    program.write_text(
        f"#!/bin/sh\necho 'Access is denied.' >&2\necho '{envelope}' >&2\nexit 255\n",
        encoding="utf-8",
    )
    program.chmod(0o755)
    machine.root_drive, machine.launcher = "/", str(program)
    root = tmp_path / "ws"
    root.mkdir()
    confinement = CommandConfinement(
        WindowsConfiner(_HOME, machine), home=tmp_path / "home", forbidden_ports=frozenset
    )
    assert (await confinement.start()).available
    policy = ConfinePolicy((str(root),))
    result = await confinement.run(ConfinedRequest("x", str(root), 30, policy))
    assert "switched off" in result.incompatible
    assert result.stderr == "Access is denied."
    assert result.needs_review
    await confinement.close()


# -- the report ----------------------------------------------------------------


async def test_the_report_without_the_launcher(machine: _Machine) -> None:
    machine.launcher = ""
    lines: list[str] = []
    assert await run_windows_experiments(_HOME, lines.append, online=False, host=machine) == 0
    text = "\n".join(lines)
    assert "Experiment 1:" in text
    assert "Experiment 2:" not in text
    assert "wxc-exec.exe" in text
    assert not list(machine.folder.iterdir())


async def test_the_report_covers_the_experiments(machine: _Machine) -> None:
    machine.variables["GITHUB_TOKEN"] = "do-not-show"
    lines: list[str] = []
    count = await run_windows_experiments(_HOME, lines.append, online=False, host=machine)
    text = "\n".join(lines)
    for number in (1, 2, 3, 4, 6, 7, 8, 11, 14, 15):
        assert f"Experiment {number}:" in text
    assert '"baseContainerSupportsDenyPaths": true' in text, "the raw answer to --probe"
    # This machine runs no Python scripts, so most results differ.
    assert count == text.count("NOT AS EXPECTED") > 0
    assert "do-not-show" not in text
    assert not list(machine.folder.iterdir())


class _NoSandbox(_Machine):
    """Runs the commands of the report for real, with nothing blocked."""

    async def run(self, argv: tuple[str, ...], *, timeout: float) -> HostRun:
        if argv[1] == "--probe":
            return HostRun(0, self.probe)
        request = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        command = request["process"]["commandLine"].partition(' /c "')[2].removesuffix('"')
        script = f"cd '{request['process']['cwd']}'\n{command}"
        return await WindowsHost.run(self, ("/bin/sh", "-c", script), timeout=timeout)


@pytest.mark.skipif(sys.platform == "win32", reason="uses /bin/sh in place of cmd.exe")
async def test_the_report_names_everything_that_was_not_blocked(tmp_path: Path) -> None:
    machine = _NoSandbox(tmp_path / "state")
    machine.probe = _probe_json(nativeCaptureAvailable=False)
    lines: list[str] = []
    await run_windows_experiments(_HOME, lines.append, online=False, host=machine)
    text = "\n".join(lines)

    def verdicts(step: str) -> set[str]:
        found = re.findall(rf"  {step}[^\n]*: (worked|blocked|no answer)[^\n]*\n([^\n]*)", text)
        return {f"{answer}, {'ok' if line.endswith('ok') else 'wrong'}" for answer, line in found}

    assert verdicts(r"write=\S+a\.txt") == {"worked, ok"}
    assert verdicts(r"write=\S+b\.txt") == {"worked, wrong"}
    assert verdicts(r"read=\S+\.ssh") == {"worked, wrong"}
    assert verdicts(r"read=\S+\.gitconfig") == {"worked, ok"}
    assert verdicts(r"write=\S+kodo\.md") == {"worked, wrong"}
    assert "visit at the other port  ->  NOT AS EXPECTED" in text
    assert re.search(r"rename=\S+: worked", text)
    assert re.search(r"no new file in the hooks folder  ->  NOT AS EXPECTED", text)


async def test_the_report_stops_when_the_probe_refuses(machine: _Machine) -> None:
    machine.probe = _NO_PSEC
    lines: list[str] = []
    assert await run_windows_experiments(_HOME, lines.append, online=False, host=machine) > 0
    text = "\n".join(lines)
    assert "native PSEC is not available on this host" in text
    assert "Experiment 4:" not in text


# -- shared parts --------------------------------------------------------------


def test_path_lists_follow_the_rules_of_the_named_platform() -> None:
    assert is_under("c:\\Work\\A", "C:\\work", "win32")
    assert not is_under("C:\\workshop", "C:\\work", "win32")
    assert is_under("C:/work/a", "C:\\", "win32")
    assert not is_under("/A/b", "/a", "linux")
    assert "C:\\Users\\me\\.config\\gcloud" in sensitive_paths(_HOME, "win32")
    assert protected_places("D:\\x", "win32") == (
        "D:\\x\\.kodo",
        "D:\\x\\.git\\hooks",
        "D:\\x\\.git\\config",
        "D:\\x\\.git\\commondir",
        "D:\\x\\.git\\config.worktree",
    )
    own = "C:\\Users\\me\\bin"
    listed = startup_paths(_HOME, f"C:\\Windows;{own};relative", "win32")
    assert own in listed
    assert "C:\\Windows" not in listed


def test_the_cache_of_one_tool_on_windows() -> None:
    def folder(path: str) -> str:
        return cache_folder(path, _HOME, "win32")

    uv = "C:\\Users\\me\\AppData\\Local\\uv"
    assert folder(f"{uv}\\cache\\x") == uv
    shared = "C:\\Users\\me\\.cache"
    assert folder(f"{shared}\\tool\\a\\b") == f"{shared}\\tool"
    assert folder(shared) == ""
    assert folder("C:\\Users\\me\\Desktop") == ""


def test_the_noise_list_knows_windows_paths() -> None:
    def entry(target: str) -> BlockedAction:
        return BlockedAction(BlockSource.KERNEL, _WRITE, target)

    log = entry("C:\\users\\ME\\.npm\\_logs\\1.log")
    compiled = entry("C:\\lib\\__pycache__\\a.pyc")
    other = entry("C:\\Users\\me\\Desktop\\a")
    assert drop_noise((log, compiled, other), _HOME, platform="win32") == (other,)


def test_output_in_the_code_page_of_the_console() -> None:
    text = "Zugriff für ō verweigert"
    assert decode_output(text.encode()) == text
    mixed = "ō\r\n".encode() + "für\r\n".encode("cp850") + "ü".encode()
    assert decode_output(mixed, "cp850") == "ō\r\nfür\r\nü"
    assert decode_output(b"a\xffb", "") == "a\ufffdb"


def test_the_machine_reads_real_files(tmp_path: Path) -> None:
    host = WindowsHost()
    folder = tmp_path / "hooks"
    folder.mkdir()
    before = host.fingerprint(str(folder), listing=True)
    (folder / "pre-commit").write_text("x")
    assert host.fingerprint(str(folder), listing=False) in before
    assert host.fingerprint(str(folder), listing=True) != before
    assert host.fingerprint(str(tmp_path / "missing"), listing=True) == ""

    wanted = tmp_path / "a" / "b"
    created = host.create(str(wanted), folder=True)
    file = host.create(str(wanted / "c.txt"), folder=False)
    assert (wanted / "c.txt").is_file()
    host.remove_unused(created + file)
    assert not (tmp_path / "a").exists()
    shutil.rmtree(folder)


async def test_the_machine_stops_a_program_that_takes_too_long() -> None:
    host = WindowsHost()
    quick = await host.run((sys.executable, "-c", "print('hi')"), timeout=30)
    assert (quick.exit_code, quick.stdout.strip()) == (0, "hi")
    slow = await host.run((sys.executable, "-c", "import time; time.sleep(60)"), timeout=0.5)
    assert slow.exit_code is None
    assert slow.seconds < 30


def test_the_launcher_is_looked_for_in_fixed_folders_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = WindowsHost()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "wxc-exec.exe").write_text("")
    monkeypatch.setenv("PATH", ".")
    assert host.find_launcher(str(tmp_path / "bin")) == ""
    monkeypatch.setenv("PATH", str(tmp_path))
    assert host.find_launcher(str(tmp_path / "bin")) == str(tmp_path / "wxc-exec.exe")
