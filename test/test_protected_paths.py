"""Kōdo's own control files ask before any file tool changes them (doc/SECURITY.md §2c)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

from kodo.project import SessionWorkspace
from kodo.runtime import SessionState
from kodo.security import SandboxSecurityLayer, SecurityLayer
from kodo.tools import (
    DISPATCHABLE_TOOLS_BY_NAME,
    LogicalPathResolver,
    RootPath,
    ToolDispatcher,
    protected_paths,
)

_PATH_KEYS = ("path", "source", "destination")

# (tool, path input) of every file tool that writes, read off the specs.
_WRITER_INPUTS = tuple(
    (name, key)
    for name, spec in sorted(DISPATCHABLE_TOOLS_BY_NAME.items())
    if spec.modifies_files and "temporary" in spec.input_schema["properties"]  # type: ignore[operator]
    for key in _PATH_KEYS
    if key in spec.input_schema["properties"]  # type: ignore[operator]
)

_POSTURES = ("permissive", "defensive", "smart")


def test_the_file_tools_that_write_are_covered() -> None:
    assert {name for name, _ in _WRITER_INPUTS} >= {
        "create_file",
        "edit_file",
        "create_directory",
        "filesystem",
    }
    assert {key for name, key in _WRITER_INPUTS if name == "filesystem"} == set(_PATH_KEYS)


class _Gate:
    def __init__(self, action: str = "deny") -> None:
        self.action = action
        self.fired: list[dict[str, object]] = []

    async def fire_permission(self, **kwargs: object):  # noqa: ANN201
        self.fired.append(kwargs)

        class _Response:
            action = self.action
            feedback = ""
            remember: tuple[str | None, ...] = ()

        return _Response()


class _Services:
    def __init__(self, root: Path) -> None:
        self.__root = root

    def has_workspace(self) -> bool:
        return True

    def root_paths(self) -> tuple[RootPath, ...]:
        return (RootPath(name="proj", path=str(self.__root)),)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    for name in ("etc", "sessions/s1/tmp", "security_notes", "notes"):
        (path / ".kodo" / name).mkdir(parents=True)
    (path / ".kodo" / "kodo.md").write_text("mine", encoding="utf-8")
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "proj"
    (path / ".kodo").mkdir(parents=True)
    (path / ".kodo" / "kodo.md").write_text("project", encoding="utf-8")
    return path


def _dispatcher(
    root: Path,
    gate: _Gate,
    *,
    command_control: str = "smart",
    autonomous: bool = False,
    security: SecurityLayer | None = None,
) -> ToolDispatcher:
    session = SessionState()
    session.command_control = command_control
    session.edit_control = "allow_all"
    session.autonomous = autonomous
    session.effective_autonomous = autonomous
    return ToolDispatcher(
        resolver=LogicalPathResolver(SessionWorkspace(root.parent, {"proj": root})),
        gate=gate,  # type: ignore[arg-type]
        security=security or SecurityLayer(),
        session=session,
        services=_Services(root),  # type: ignore[arg-type]
        agent_name="tester",
        session_id="s1",
    )


async def _call(
    dispatcher: ToolDispatcher, tool: str, *, recovered: bool = False, **tool_input: object
) -> dict[str, object]:
    raw = await dispatcher.dispatch(tool, {"intent": "test", **tool_input}, "tu_1", recovered)
    result = json.loads(raw)
    assert isinstance(result, dict)
    return result


def _named_paths(home: Path, root: Path) -> tuple[Path, ...]:
    return (
        home / ".kodo" / "etc" / "security_rules.json",
        home / ".kodo" / "sessions" / "other" / "transient.json",
        home / ".kodo" / "security_notes" / "proj-0123" / "a.md",
        home / ".kodo" / "kodo.md",
        root / ".kodo" / "kodo.md",
    )


@pytest.mark.parametrize("command_control", _POSTURES)
@pytest.mark.parametrize(("tool", "key"), _WRITER_INPUTS)
async def test_every_writing_file_tool_asks_in_every_posture(
    tool: str, key: str, command_control: str, home: Path, root: Path
) -> None:
    for target in _named_paths(home, root):
        gate = _Gate("deny")
        dispatcher = _dispatcher(root, gate, command_control=command_control)
        result = await _call(dispatcher, tool, **{key: str(target)})
        assert "DENIED" in str(result["error"]), target
        assert len(gate.fired) == 1, target
        assert "Kōdo's own files" in str(gate.fired[0]["reason"])


# ----------------------------------------------------------------------
# Folders above a protected path
# ----------------------------------------------------------------------


@pytest.mark.parametrize("command_control", _POSTURES)
async def test_removing_or_moving_a_folder_above_asks(
    command_control: str, home: Path, root: Path, tmp_path: Path
) -> None:
    for folder in (home / ".kodo", home, root / ".kodo", root):
        for call in (
            {"operation": "delete_dir", "path": str(folder)},
            {
                "operation": "move_dir",
                "source": str(folder),
                "destination": str(tmp_path / "elsewhere"),
            },
        ):
            gate = _Gate("deny")
            dispatcher = _dispatcher(root, gate, command_control=command_control)
            await _call(dispatcher, "filesystem", **call)
            assert len(gate.fired) == 1, call
            assert "Kōdo's own files" in str(gate.fired[0]["reason"])


@pytest.mark.parametrize("autonomous", [False, True])
async def test_harmless_uses_of_a_folder_above_do_not_ask(
    home: Path, root: Path, tmp_path: Path, autonomous: bool
) -> None:
    gate = _Gate("deny")
    dispatcher = _dispatcher(root, gate, autonomous=autonomous)
    for folder in ("proj", str(root / ".kodo"), str(home / ".kodo" / "etc")):
        assert (await _call(dispatcher, "create_directory", path=folder))["status"] == "created"
    copied = await _call(
        dispatcher,
        "filesystem",
        operation="copy_dir",
        source="proj",
        destination=str(tmp_path / "backup"),
    )
    assert copied["status"] == "copied"
    assert gate.fired == []


@pytest.mark.parametrize("operation", ["copy_dir", "move_dir"])
async def test_a_tree_that_brings_a_protected_file_asks(
    operation: str, home: Path, tmp_path: Path
) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    call = {
        "operation": operation,
        "source": str(tree),
        "destination": str(bare / ".kodo"),
    }
    gate = _Gate("deny")
    (tree / "kodo.md").write_text("planted", encoding="utf-8")
    await _call(_dispatcher(bare, gate), "filesystem", **call)
    assert len(gate.fired) == 1
    (tree / "kodo.md").rename(tree / "other.md")
    assert "error" not in await _call(_dispatcher(bare, gate), "filesystem", **call)
    assert len(gate.fired) == 1


@pytest.mark.parametrize("operation", ["copy_file", "move_file"])
async def test_a_file_sent_to_the_folder_of_a_protected_file_asks(
    operation: str, home: Path, root: Path
) -> None:
    (root / "kodo.md").write_text("planted", encoding="utf-8")
    (root / "other.md").write_text("fine", encoding="utf-8")
    gate = _Gate("deny")
    dispatcher = _dispatcher(root, gate)
    call = {"operation": operation, "destination": "proj/.kodo"}
    await _call(dispatcher, "filesystem", source="proj/kodo.md", **call)
    assert len(gate.fired) == 1
    assert (root / ".kodo" / "kodo.md").read_text(encoding="utf-8") == "project"
    assert "error" not in await _call(dispatcher, "filesystem", source="proj/other.md", **call)
    assert len(gate.fired) == 1


@pytest.mark.parametrize(("tool", "key"), _WRITER_INPUTS)
async def test_autonomous_mode_refuses_without_a_prompt(
    tool: str, key: str, home: Path, root: Path
) -> None:
    gate = _Gate("allow")
    dispatcher = _dispatcher(root, gate, autonomous=True)
    result = await _call(dispatcher, tool, **{key: str(home / ".kodo" / "etc" / "x.json")})
    assert "cannot be changed in Autonomous mode" in str(result["error"])
    assert "headless" not in str(result["error"])
    assert gate.fired == []


async def test_allow_runs_the_call(home: Path, root: Path) -> None:
    gate = _Gate("allow")
    result = await _call(
        _dispatcher(root, gate),
        "edit_file",
        path="proj/.kodo/kodo.md",
        old_string="project",
        new_string="changed",
    )
    assert "error" not in result
    assert (root / ".kodo" / "kodo.md").read_text(encoding="utf-8") == "changed"
    assert len(gate.fired) == 1


async def test_other_paths_do_not_ask(home: Path, root: Path) -> None:
    gate = _Gate("deny")
    dispatcher = _dispatcher(root, gate)
    for path in ("proj/src/a.txt", "proj/.kodo/notes/a.md", str(home / ".kodo" / "notes" / "a.md")):
        result = await _call(dispatcher, "create_file", path=path, content="x")
        assert result["status"] == "created", path
    assert gate.fired == []


async def test_reading_does_not_ask(home: Path, root: Path) -> None:
    gate = _Gate("deny")
    result = await _call(_dispatcher(root, gate), "read_file", path="proj/.kodo/kodo.md")
    assert "error" not in result
    assert gate.fired == []


async def test_a_path_that_climbs_out_of_the_workspace_is_followed(home: Path, root: Path) -> None:
    gate = _Gate("deny")
    await _call(
        _dispatcher(root, gate), "create_file", path="proj/../home/.kodo/etc/x.json", content="{}"
    )
    assert len(gate.fired) == 1


async def test_a_symlink_in_the_workspace_is_followed(home: Path, root: Path) -> None:
    try:
        (root / "innocent").symlink_to(home / ".kodo" / "etc", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    gate = _Gate("deny")
    await _call(_dispatcher(root, gate), "create_file", path="proj/innocent/x.json", content="{}")
    assert len(gate.fired) == 1
    assert not (home / ".kodo" / "etc" / "x.json").exists()


@pytest.mark.skipif(sys.platform not in ("darwin", "win32"), reason="case matters on this system")
async def test_another_spelling_of_the_folder_is_recognised(home: Path, root: Path) -> None:
    gate = _Gate("deny")
    await _call(
        _dispatcher(root, gate),
        "create_file",
        path=str(home / ".KODO" / "Etc" / "x.json"),
        content="{}",
    )
    assert len(gate.fired) == 1


@pytest.mark.parametrize("autonomous", [False, True])
async def test_a_temporary_call_is_exempt(home: Path, root: Path, autonomous: bool) -> None:
    gate = _Gate("deny")
    result = await _call(
        _dispatcher(root, gate, autonomous=autonomous),
        "create_file",
        path="scratch.txt",
        content="x",
        temporary=True,
    )
    assert result["status"] == "created"
    assert gate.fired == []


async def test_a_temporary_call_may_remove_the_scratch_folder(home: Path, root: Path) -> None:
    gate = _Gate("deny")
    result = await _call(
        _dispatcher(root, gate), "filesystem", operation="delete_dir", path=".", temporary=True
    )
    assert result["status"] == "deleted"
    assert gate.fired == []


async def test_a_temporary_call_does_not_reach_a_workspace_in_the_temp_folder(
    home: Path, root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``temporary`` also accepts absolute paths under the OS temp folder."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    gate = _Gate("deny")
    call = {
        "path": str(root / ".kodo" / "kodo.md"),
        "old_string": "project",
        "new_string": "changed",
        "temporary": True,
    }
    assert "DENIED" in str((await _call(_dispatcher(root, gate), "edit_file", **call))["error"])
    assert len(gate.fired) == 1
    refused = await _call(_dispatcher(root, gate, autonomous=True), "edit_file", **call)
    assert "Autonomous mode" in str(refused["error"])
    assert (root / ".kodo" / "kodo.md").read_text(encoding="utf-8") == "project"


async def test_one_prompt_covers_a_recovered_call_and_the_layers_own_ask(
    home: Path, root: Path
) -> None:
    gate = _Gate("deny")
    await _call(
        _dispatcher(root, gate),
        "filesystem",
        recovered=True,
        operation="delete_dir",
        path=str(home / ".kodo" / "etc"),
    )
    assert len(gate.fired) == 1
    reason = str(gate.fired[0]["reason"])
    assert "recovered" in reason
    assert "Kōdo's own files" in reason
    assert "Recursively deletes" in reason
    assert gate.fired[0]["recovered"] is True


@pytest.mark.parametrize("autonomous", [False, True])
async def test_the_headless_posture_keeps_its_own_answer(
    home: Path, root: Path, autonomous: bool
) -> None:
    gate = _Gate("allow")
    dispatcher = _dispatcher(
        root,
        gate,
        autonomous=autonomous,
        security=SandboxSecurityLayer(root, windows=os.name == "nt"),
    )
    outside = await _call(
        dispatcher, "create_file", path=str(home / ".kodo" / "etc" / "x.json"), content="{}"
    )
    assert str(outside["error"]).startswith("Blocked by the headless sandbox:")
    inside = await _call(
        dispatcher,
        "edit_file",
        path="proj/.kodo/kodo.md",
        old_string="project",
        new_string="changed",
    )
    assert "error" not in inside
    assert gate.fired == []


def test_the_protected_set_follows_its_arguments(tmp_path: Path) -> None:
    home, one, two = tmp_path / "h", tmp_path / "one", tmp_path / "two"
    protected = protected_paths(home, (one, two))
    for expected in (
        home / ".kodo" / "etc",
        home / ".kodo" / "sessions",
        home / ".kodo" / "security_notes",
        home / ".kodo" / "kodo.md",
        one / ".kodo" / "kodo.md",
        two / ".kodo" / "kodo.md",
    ):
        assert expected in protected
