"""Behavior tests for the leaf-agent tools in :mod:`kodo.tools`.

Every agent shares one :class:`~kodo.tools.ToolDispatcher`; these tests
exercise the tools a leaf sub-agent typically holds — the file-evolution tools
(``read_file``, ``guided_dev_status``) and the native file-I/O / shell tools —
plus the shared ``tools_for_agent`` resolver.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from kodo.project import SessionWorkspace, session_temp_dir
from kodo.runtime import GateOrchestrator, PermissionResponse, SessionState
from kodo.security import SecurityLayer
from kodo.tools import (
    DISPATCHABLE_TOOLS_BY_NAME,
    LogicalPathResolver,
    RootPath,
    SessionInfo,
    ToolDispatcher,
    tools_for_agent,
)
from kodo.toolspecs import (
    CREATE_FILE,
    GUIDED_DEV_STATUS,
    NO_PROJECT_ERROR,
    READ_FILE,
    requires_intent,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_app_state() -> MagicMock:
    state = MagicMock()
    state.send = AsyncMock()
    captured: dict[str, object] = {}
    state.register_response_future = lambda req_id, f: captured.update({req_id: f})
    state._captured = captured
    return state


def _make_gate(answer: str = "") -> GateOrchestrator:
    """Return a GateOrchestrator whose fire_questions resolves every question
    to the given free-text answer."""
    gate = GateOrchestrator(_make_app_state(), MagicMock())

    async def _instant_questions(
        questions: list[dict[str, object]], tool_call_id: str = ""
    ) -> list[dict[str, object]]:
        return [{"selected": [], "free_text": answer or None} for _ in questions]

    gate.fire_questions = _instant_questions  # type: ignore[method-assign]
    return gate


def _make_allowing_gate() -> GateOrchestrator:
    """A gate whose ``fire_permission`` always answers "allow", recording how
    often it fired and with what reason — the stand-in for a user clicking
    Allow on the security prompt."""
    gate = _make_gate()
    gate.permission_calls = 0  # type: ignore[attr-defined]
    gate.permission_reasons = []  # type: ignore[attr-defined]

    async def _allow(*, reason: str = "", **kwargs: object) -> object:
        gate.permission_calls += 1  # type: ignore[attr-defined]
        gate.permission_reasons.append(reason)  # type: ignore[attr-defined]
        return PermissionResponse(action="allow", feedback="", remember=())

    gate.fire_permission = _allow  # type: ignore[method-assign, assignment]
    return gate


class _FakeResolver:
    """Resolves paths under one fixed root, like the old ``ProjectPathResolver``."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def resolve(self, path: str) -> Path:
        candidate = Path(path)
        return candidate.resolve() if candidate.is_absolute() else (self._root / path).resolve()

    @property
    def default_cwd(self) -> Path:
        return self._root


class _StubServices:
    """Engine-side stub satisfying ``kodo.tools.EngineServices``.

    None of the leaf tools under test invoke these; they exist only to
    satisfy the protocol.
    """

    def __init__(
        self,
        *,
        has_workspace: bool = True,
        root_paths: tuple[RootPath, ...] = (),
    ) -> None:
        self._has_workspace = has_workspace
        self._root_paths = root_paths

    def has_workspace(self) -> bool:
        return self._has_workspace

    def root_paths(self) -> tuple[RootPath, ...]:
        return self._root_paths

    async def command_screening(self) -> None:
        return None

    def session_info(self) -> SessionInfo:
        return SessionInfo(
            session_id="sess-main", session_name="Main", working_dir="", notes_enabled=False
        )

    async def run_subagent(
        self,
        caller: str,
        name: str,
        task_input: dict[str, object],
        max_rounds: int | None = None,
    ) -> dict[str, object]:
        return {}

    async def run_dependency_manager(self, task_input: dict[str, object]) -> dict[str, object]:
        return {"status": "completed", "summary": "done"}

    async def run_web_summarizer(self, task_input: dict[str, object]) -> dict[str, object]:
        return {"themes": []}

    async def rollback(self, root: str, target_sha: str) -> None:
        return None

    async def disable_autonomous_mode(self) -> None:
        return None

    async def create_project(
        self, name: str = "", path: str | None = None, force: bool = False
    ) -> dict[str, object]:
        return {"path": path or f"/tmp/{name}", "name": name}

    async def init_project(self, path: str) -> dict[str, object]:
        return {"path": path, "name": path.rsplit("/", 1)[-1], "scaffolded": True}

    async def notify_tool_call_in_progress(self, tool_call_id: str) -> None:
        return None


_TEST_INTENT = "exercise this tool in a behavior test"


class _IntentDispatcher(ToolDispatcher):
    """Injects a default ``intent`` so cases stay focused on their own behavior.

    The dispatcher-level intent enforcement itself is covered by the dedicated
    intent tests below (which call ``ToolDispatcher.dispatch`` directly).
    """

    async def dispatch(
        self, tool_name: str, tool_input: dict[str, object], tool_use_id: str = ""
    ) -> str:
        spec = DISPATCHABLE_TOOLS_BY_NAME.get(tool_name)
        if spec is not None and requires_intent(spec) and "intent" not in tool_input:
            tool_input = {"intent": _TEST_INTENT, **tool_input}
        return await super().dispatch(tool_name, tool_input, tool_use_id)


def _make_dispatcher(
    tmp_path: Path,
    agent_name: str = "test_agent",
    answer: str = "",
    autonomous: bool = False,
    has_workspace: bool = True,
    services: _StubServices | None = None,
    gate: GateOrchestrator | None = None,
) -> ToolDispatcher:
    session = SessionState()
    session.autonomous = autonomous
    session.effective_autonomous = autonomous

    root_paths = (RootPath(name="proj", path=str(tmp_path)),) if has_workspace else ()
    return _IntentDispatcher(
        resolver=_FakeResolver(tmp_path),
        gate=gate or _make_gate(answer),
        session=session,
        services=services or _StubServices(has_workspace=has_workspace, root_paths=root_paths),
        agent_name=agent_name,
        session_id="sess-test",
    )


# ---------------------------------------------------------------------------
# Tool spec constants & catalog
# ---------------------------------------------------------------------------


def test_read_file_spec_has_correct_name() -> None:
    assert READ_FILE.name == "read_file"


def test_guided_dev_status_spec_has_correct_name() -> None:
    assert GUIDED_DEV_STATUS.name == "guided_dev_status"


def test_dispatchable_catalog_includes_file_evolution_tools() -> None:
    for name in ("read_file", "guided_dev_status", "ask_user"):
        assert name in DISPATCHABLE_TOOLS_BY_NAME


def test_dispatchable_catalog_includes_fileio_and_shell_tools() -> None:
    for name in (
        "filesystem",
        "edit_file",
        "create_directory",
        "run_command",
    ):
        assert name in DISPATCHABLE_TOOLS_BY_NAME


# ---------------------------------------------------------------------------
# tools_for_agent (takes tool names, not a SubAgent)
# ---------------------------------------------------------------------------


def test_tools_for_agent_returns_specs_for_declared_tools() -> None:
    result = tools_for_agent(frozenset(["read_file", "guided_dev_status"]))
    names = {t.name for t in result}
    assert names == {"read_file", "guided_dev_status"}


def test_tools_for_agent_skips_unknown_tool_names() -> None:
    result = tools_for_agent(frozenset(["read_file", "nonexistent_tool"]))
    names = {t.name for t in result}
    assert "read_file" in names
    assert "nonexistent_tool" not in names


# ---------------------------------------------------------------------------
# read_file dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_file_returns_whole_file(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("line1\nline2\nline3", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(await dispatcher.dispatch("read_file", {"path": "a.md"}))
    assert result["total_lines"] == 3
    assert result["sections"][0]["content"] == "line1\nline2\nline3"


@pytest.mark.asyncio
async def test_read_file_returns_requested_range(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("line1\nline2\nline3", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "read_file", {"path": "a.md", "ranges": [{"start_line": 2, "end_line": 2}]}
        )
    )
    assert result["sections"] == [{"start_line": 2, "end_line": 2, "content": "line2"}]


@pytest.mark.asyncio
async def test_read_file_missing_file_returns_error(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(await dispatcher.dispatch("read_file", {"path": "missing.md"}))
    assert "error" in result


@pytest.mark.asyncio
async def test_read_file_rejects_ranges_and_pattern_together(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("x", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "read_file",
            {"path": "a.md", "ranges": [{"start_line": 1, "end_line": 1}], "pattern": "x"},
        )
    )
    assert "error" in result


# ---------------------------------------------------------------------------
# Native file I/O tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_file_writes_new_file(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch("create_file", {"path": "out.txt", "content": "hello"})
    )
    assert result["status"] == "created"
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "hello"


@pytest.mark.asyncio
async def test_create_file_fails_if_already_exists(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("existing", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch("create_file", {"path": "out.txt", "content": "hello"})
    )
    assert "error" in result
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "existing"


@pytest.mark.asyncio
async def test_create_directory_makes_parents(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(await dispatcher.dispatch("create_directory", {"path": "a/b/c"}))
    assert result["status"] == "created"
    assert (tmp_path / "a" / "b" / "c").is_dir()


@pytest.mark.asyncio
async def test_create_directory_succeeds_if_already_exists(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(await dispatcher.dispatch("create_directory", {"path": "a"}))
    assert result["status"] == "created"


@pytest.mark.asyncio
async def test_filesystem_unknown_operation_errors(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(await dispatcher.dispatch("filesystem", {"operation": "frobnicate"}))
    assert "error" in result


@pytest.mark.asyncio
async def test_edit_file_replaces_unique_match(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("alpha beta gamma", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "edit_file",
            {"path": "out.txt", "old_string": "beta", "new_string": "BETA"},
        )
    )
    assert result["status"] == "edited"
    # Only the matched snippet changes; everything else is preserved byte-for-byte.
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "alpha BETA gamma"


@pytest.mark.asyncio
async def test_edit_file_fails_when_match_missing(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("hello world", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "edit_file",
            {"path": "out.txt", "old_string": "nope", "new_string": "x"},
        )
    )
    assert "error" in result
    # Nothing is written on a failed match.
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "hello world"


@pytest.mark.asyncio
async def test_edit_file_fails_when_match_not_unique(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("x x x", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "edit_file",
            {"path": "out.txt", "old_string": "x", "new_string": "y"},
        )
    )
    assert "error" in result
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "x x x"


@pytest.mark.asyncio
async def test_edit_file_fails_if_missing(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "edit_file",
            {"path": "missing.txt", "old_string": "a", "new_string": "b"},
        )
    )
    assert "error" in result


@pytest.mark.asyncio
async def test_delete_file_removes_file(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("content", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch("filesystem", {"operation": "delete_file", "path": "out.txt"})
    )
    assert result["status"] == "deleted"
    assert not (tmp_path / "out.txt").exists()


@pytest.mark.asyncio
async def test_delete_file_rejects_directory(tmp_path: Path) -> None:
    (tmp_path / "dir").mkdir()
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch("filesystem", {"operation": "delete_file", "path": "dir"})
    )
    assert "error" in result
    assert (tmp_path / "dir").is_dir()


@pytest.mark.asyncio
async def test_copy_file_copies_content(tmp_path: Path) -> None:
    (tmp_path / "src.txt").write_text("content", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "filesystem",
            {"operation": "copy_file", "source": "src.txt", "destination": "dst.txt"},
        )
    )
    assert result["status"] == "copied"
    assert (tmp_path / "src.txt").read_text(encoding="utf-8") == "content"
    assert (tmp_path / "dst.txt").read_text(encoding="utf-8") == "content"


@pytest.mark.asyncio
async def test_move_file_renames_file(tmp_path: Path) -> None:
    (tmp_path / "src.txt").write_text("content", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "filesystem",
            {"operation": "move_file", "source": "src.txt", "destination": "dst.txt"},
        )
    )
    assert result["status"] == "moved"
    assert not (tmp_path / "src.txt").exists()
    assert (tmp_path / "dst.txt").read_text(encoding="utf-8") == "content"


# ---------------------------------------------------------------------------
# Native directory operations (filesystem tool)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_dir_removes_tree(tmp_path: Path) -> None:
    (tmp_path / "d" / "sub").mkdir(parents=True)
    (tmp_path / "d" / "sub" / "f.txt").write_text("x", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch("filesystem", {"operation": "delete_dir", "path": "d"})
    )
    assert result["status"] == "deleted"
    assert not (tmp_path / "d").exists()


@pytest.mark.asyncio
async def test_delete_dir_rejects_file(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("x", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch("filesystem", {"operation": "delete_dir", "path": "f.txt"})
    )
    assert "error" in result
    assert (tmp_path / "f.txt").exists()


@pytest.mark.asyncio
async def test_delete_dir_refuses_a_bound_project_root(tmp_path: Path) -> None:
    """A bound root is not deletable, whatever the Command Control posture.

    A sub-agent once issued ``delete_dir`` on its own freshly scaffolded
    project root with an ``intent`` that read "List the project root directory
    to see current state"; permissive posture allowed the High-impact call and
    the session was left bound to a directory that no longer existed.

    The root holds a ``kodo.md``, so the protected-path check asks first; the
    refusal has to hold after the user's Allow too.
    """
    dispatcher = _make_dispatcher(tmp_path, gate=_make_allowing_gate())
    result = json.loads(
        await dispatcher.dispatch("filesystem", {"operation": "delete_dir", "path": str(tmp_path)})
    )
    assert "error" in result
    assert "bound project root" in result["error"]
    assert tmp_path.exists()


@pytest.mark.asyncio
async def test_delete_dir_refuses_an_ancestor_of_a_bound_root(tmp_path: Path) -> None:
    """Deleting the workspace home destroys the root just as thoroughly."""
    root = tmp_path / "workspace" / "proj"
    root.mkdir(parents=True)
    dispatcher = _make_dispatcher(root, gate=_make_allowing_gate())
    result = json.loads(
        await dispatcher.dispatch(
            "filesystem", {"operation": "delete_dir", "path": str(tmp_path / "workspace")}
        )
    )
    assert "error" in result
    assert "contains the bound project root" in result["error"]
    assert root.exists()


@pytest.mark.asyncio
async def test_move_dir_refuses_a_bound_project_root(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path, gate=_make_allowing_gate())
    result = json.loads(
        await dispatcher.dispatch(
            "filesystem",
            {
                "operation": "move_dir",
                "source": str(tmp_path),
                "destination": str(tmp_path.parent / "moved"),
            },
        )
    )
    assert "error" in result
    assert "bound project root" in result["error"]
    assert tmp_path.exists()
    assert not (tmp_path.parent / "moved").exists()


@pytest.mark.asyncio
async def test_delete_dir_still_allows_a_directory_inside_a_bound_root(tmp_path: Path) -> None:
    """The guard is about the root itself — ordinary cleanup is untouched."""
    (tmp_path / "build").mkdir()
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch("filesystem", {"operation": "delete_dir", "path": "build"})
    )
    assert result["status"] == "deleted"
    assert not (tmp_path / "build").exists()


@pytest.mark.asyncio
async def test_copy_dir_copies_tree(tmp_path: Path) -> None:
    (tmp_path / "src" / "sub").mkdir(parents=True)
    (tmp_path / "src" / "sub" / "f.txt").write_text("x", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "filesystem", {"operation": "copy_dir", "source": "src", "destination": "dst"}
        )
    )
    assert result["status"] == "copied"
    assert (tmp_path / "dst" / "sub" / "f.txt").read_text(encoding="utf-8") == "x"
    assert (tmp_path / "src" / "sub" / "f.txt").exists()


@pytest.mark.asyncio
async def test_copy_dir_fails_if_destination_exists(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "dst").mkdir()
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "filesystem", {"operation": "copy_dir", "source": "src", "destination": "dst"}
        )
    )
    assert "error" in result


@pytest.mark.asyncio
async def test_move_dir_relocates_tree(tmp_path: Path) -> None:
    (tmp_path / "src" / "sub").mkdir(parents=True)
    (tmp_path / "src" / "sub" / "f.txt").write_text("x", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch(
            "filesystem", {"operation": "move_dir", "source": "src", "destination": "dst"}
        )
    )
    assert result["status"] == "moved"
    assert not (tmp_path / "src").exists()
    assert (tmp_path / "dst" / "sub" / "f.txt").read_text(encoding="utf-8") == "x"


@pytest.mark.asyncio
async def test_fileio_rejects_path_outside_project_root(tmp_path: Path) -> None:
    # Uses the real LogicalPathResolver (not the fixed-root _FakeResolver):
    # a relative path's first segment must name a bound root, so "../escape.txt"
    # is rejected outright — it names no known root — not via dot-dot-escape
    # detection specifically (there is none; an *absolute* path is always
    # unrestricted, by design).
    workspace = SessionWorkspace(physical_root=tmp_path, folders={"proj": tmp_path})
    dispatcher = _IntentDispatcher(
        resolver=LogicalPathResolver(workspace),
        gate=_make_gate(),
        session=SessionState(),
        services=_StubServices(root_paths=(RootPath(name="proj", path=str(tmp_path)),)),
        agent_name="test_agent",
        session_id="sess-test",
    )
    result = json.loads(
        await dispatcher.dispatch("create_file", {"path": "../escape.txt", "content": "nope"})
    )
    assert "error" in result
    assert not (tmp_path.parent / "escape.txt").exists()


@pytest.mark.asyncio
async def test_fileio_allows_path_under_system_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    monkeypatch.setattr("kodo.tools._paths.system_temp_roots", lambda: (str(scratch_dir),))
    dispatcher = _make_dispatcher(project_root)
    result = json.loads(
        await dispatcher.dispatch(
            "create_file", {"path": str(scratch_dir / "note.txt"), "content": "hi"}
        )
    )
    assert result.get("status") == "created"
    assert (scratch_dir / "note.txt").read_text(encoding="utf-8") == "hi"


# ---------------------------------------------------------------------------
# `temporary`: session-scoped scratch directory
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_file_temporary_resolves_under_session_scratch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    scratch_root = tmp_path / "scratch"
    monkeypatch.setattr("kodo.tools._tool.session_temp_dir", lambda session_id: scratch_root)
    dispatcher = _make_dispatcher(project_root)

    result = json.loads(
        await dispatcher.dispatch(
            "create_file", {"path": "note.txt", "content": "hi", "temporary": True}
        )
    )

    assert result["status"] == "created"
    assert (scratch_root / "note.txt").read_text(encoding="utf-8") == "hi"
    assert not (project_root / "note.txt").exists()
    # The model has no way to know where the scratch directory lives on
    # disk, so the echoed `path` must be the resolved absolute path, not
    # the relative path it passed in — otherwise it can't reuse the value.
    assert result["path"] == str(scratch_root / "note.txt")


@pytest.mark.asyncio
async def test_create_file_without_temporary_still_resolves_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch_root = tmp_path / "scratch"
    monkeypatch.setattr("kodo.tools._tool.session_temp_dir", lambda session_id: scratch_root)
    dispatcher = _make_dispatcher(tmp_path)

    result = json.loads(
        await dispatcher.dispatch("create_file", {"path": "note.txt", "content": "hi"})
    )

    assert result["status"] == "created"
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hi"
    assert not scratch_root.exists()
    # Without `temporary`, `path` is echoed back exactly as given.
    assert result["path"] == "note.txt"


@pytest.mark.asyncio
async def test_create_directory_temporary_resolves_under_session_scratch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    scratch_root = tmp_path / "scratch"
    monkeypatch.setattr("kodo.tools._tool.session_temp_dir", lambda session_id: scratch_root)
    dispatcher = _make_dispatcher(project_root)

    result = json.loads(
        await dispatcher.dispatch("create_directory", {"path": "sub", "temporary": True})
    )

    assert result["status"] == "created"
    assert (scratch_root / "sub").is_dir()
    assert not (project_root / "sub").exists()


@pytest.mark.asyncio
async def test_edit_file_temporary_resolves_under_session_scratch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    (scratch_root / "out.txt").write_text("alpha beta gamma", encoding="utf-8")
    monkeypatch.setattr("kodo.tools._tool.session_temp_dir", lambda session_id: scratch_root)
    dispatcher = _make_dispatcher(project_root)

    result = json.loads(
        await dispatcher.dispatch(
            "edit_file",
            {
                "path": "out.txt",
                "old_string": "beta",
                "new_string": "BETA",
                "temporary": True,
            },
        )
    )

    assert result["status"] == "edited"
    assert (scratch_root / "out.txt").read_text(encoding="utf-8") == "alpha BETA gamma"


@pytest.mark.asyncio
async def test_filesystem_delete_dir_temporary_resolves_under_session_scratch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    scratch_root = tmp_path / "scratch"
    (scratch_root / "d").mkdir(parents=True)
    monkeypatch.setattr("kodo.tools._tool.session_temp_dir", lambda session_id: scratch_root)
    dispatcher = _make_dispatcher(project_root)

    result = json.loads(
        await dispatcher.dispatch(
            "filesystem", {"operation": "delete_dir", "path": "d", "temporary": True}
        )
    )

    assert result["status"] == "deleted"
    assert not (scratch_root / "d").exists()


@pytest.mark.asyncio
async def test_temporary_still_rejects_escape_outside_scratch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same isolation as test_fileio_rejects_path_outside_project_root: blank
    # out the OS-temp carve-out so it can't mask the containment guard, since
    # tmp_path (and thus scratch_root) already lives under the OS temp dir.
    monkeypatch.setattr("kodo.tools._paths.system_temp_roots", lambda: ())
    scratch_root = tmp_path / "scratch"
    monkeypatch.setattr("kodo.tools._tool.session_temp_dir", lambda session_id: scratch_root)
    dispatcher = _make_dispatcher(tmp_path / "project")

    result = json.loads(
        await dispatcher.dispatch(
            "create_file",
            {"path": "../escape.txt", "content": "nope", "temporary": True},
        )
    )

    assert "error" in result
    assert not (tmp_path / "escape.txt").exists()


# ---------------------------------------------------------------------------
# Native shell tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_command_returns_exit_code_and_output(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await dispatcher.dispatch("run_command", {"command": "echo hello", "timeout": 10})
    )
    assert result["exit_code"] == 0
    assert "hello" in result["stdout"]


@pytest.mark.asyncio
async def test_run_command_rejects_working_dir_outside_project_root(tmp_path: Path) -> None:
    # See test_fileio_rejects_path_outside_project_root: uses the real
    # LogicalPathResolver, which rejects ".." as `working_dir` because it
    # names no known bound root — not via dot-dot-escape detection.
    workspace = SessionWorkspace(physical_root=tmp_path, folders={"proj": tmp_path})
    dispatcher = _IntentDispatcher(
        resolver=LogicalPathResolver(workspace),
        gate=_make_gate(),
        session=SessionState(),
        services=_StubServices(root_paths=(RootPath(name="proj", path=str(tmp_path)),)),
        agent_name="test_agent",
        session_id="sess-test",
    )
    result = json.loads(
        await dispatcher.dispatch(
            "run_command", {"command": "pwd", "working_dir": "..", "timeout": 10}
        )
    )
    assert "error" in result


@pytest.mark.asyncio
async def test_run_command_allows_working_dir_under_system_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    monkeypatch.setattr("kodo.tools._paths.system_temp_roots", lambda: (str(scratch_dir),))
    dispatcher = _make_dispatcher(project_root)
    result = json.loads(
        await dispatcher.dispatch(
            "run_command",
            {
                "command": f'"{sys.executable}" -c "pass"',
                "working_dir": str(scratch_dir),
                "timeout": 10,
            },
        )
    )
    assert "error" not in result
    assert result["exit_code"] == 0


@pytest.mark.asyncio
async def test_run_command_runs_in_scratch_dir_without_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: with no workspace bound and no ``working_dir``, dispatch
    used to crash the runtime worker with ``NoWorkspaceError: default_cwd read
    before a workspace/project exists`` *after* the user had already allowed
    the call at the permission prompt. ``run_command`` is
    ``requires_project=False``, so it must still run — in the session's private
    scratch directory (``ToolContext.command_cwd``), the same directory the
    security layer was told about."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    dispatcher = _IntentDispatcher(
        resolver=LogicalPathResolver(SessionWorkspace()),
        gate=_make_allowing_gate(),
        session=SessionState(),
        services=_StubServices(has_workspace=False),
        agent_name="test_agent",
        session_id="sess-test",
        security=SecurityLayer(),
    )

    result = json.loads(
        await dispatcher.dispatch(
            "run_command",
            {"command": f'"{sys.executable}" -c "import os; print(os.getcwd())"', "timeout": 10},
        )
    )

    assert "error" not in result
    assert result["exit_code"] == 0
    scratch = session_temp_dir("sess-test")
    assert scratch.is_dir()
    assert Path(result["stdout"].strip()).resolve() == scratch.resolve()


@pytest.mark.asyncio
async def test_run_command_without_workspace_asks_and_is_told_the_scratch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The security layer must judge the workspace-less call against the very
    directory the command will run in — every path resolved there is still
    "outside" (the scratch dir is deliberately not under
    ``system_temp_roots()``), so the guard still asks aggressively rather than
    quietly allowing."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    # In production `~/.kodo/sessions/<id>/tmp` never sits under the OS temp
    # directory, which is exactly why anchoring the analysis there keeps the
    # guard aggressive. Here the redirected HOME *is* pytest's own temp dir, so
    # point the carve-out elsewhere to reproduce the production relationship.
    monkeypatch.setattr(
        "kodo.security._analysis.system_temp_roots", lambda: (str(tmp_path / "othertemp"),)
    )
    seen: dict[str, object] = {}

    class _RecordingSecurity(SecurityLayer):
        async def evaluate(self, **kwargs: object):  # type: ignore[override] # noqa: ANN201
            seen.update(kwargs)
            return await super().evaluate(**kwargs)  # type: ignore[arg-type]

    gate = _make_allowing_gate()
    dispatcher = _IntentDispatcher(
        resolver=LogicalPathResolver(SessionWorkspace()),
        gate=gate,
        session=SessionState(),
        services=_StubServices(has_workspace=False),
        agent_name="test_agent",
        session_id="sess-test",
        security=_RecordingSecurity(),
    )

    result = json.loads(
        await dispatcher.dispatch("run_command", {"command": "cat notes.txt", "timeout": 10})
    )

    assert seen["default_cwd"] == str(session_temp_dir("sess-test"))
    assert seen["roots"] == ()
    # An otherwise read-only command still asks: `notes.txt` resolves against
    # the scratch dir, which is outside every root and outside the OS temp
    # carve-out.
    assert gate.permission_calls == 1
    assert "No workspace is loaded" in str(gate.permission_reasons[0])
    assert "error" not in result


@pytest.mark.asyncio
async def test_run_command_requires_timeout(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(await dispatcher.dispatch("run_command", {"command": "echo hi"}))
    assert "error" in result and "timeout" in result["error"].lower()


@pytest.mark.asyncio
async def test_run_command_kills_on_timeout(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    sleep_cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
    result = json.loads(
        await dispatcher.dispatch("run_command", {"command": sleep_cmd, "timeout": 0.2})
    )
    assert result["exit_code"] is None
    assert "timed out" in result["stderr"].lower()


@pytest.mark.asyncio
async def test_run_command_timeout_kills_backgrounded_child(tmp_path: Path) -> None:
    # Regression: a command that backgrounds a long-lived child which inherits
    # the stdout/stderr pipes used to wedge the post-kill drain forever (killing
    # only the wrapping shell left the grandchild holding the pipes open). With
    # process-group kill + a bounded drain, the call must still return promptly.
    # A Python-spawned grandchild (rather than shell `&`, whose syntax and
    # backgrounding semantics differ between POSIX shells and cmd.exe) inherits
    # the same stdout/stderr pipe on every platform, so this reproduces the
    # regression cross-platform.
    import time

    script = tmp_path / "background_child.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print('started', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    dispatcher = _make_dispatcher(tmp_path)
    start = time.monotonic()
    result = json.loads(
        await dispatcher.dispatch(
            "run_command",
            {"command": f'"{sys.executable}" "{script}"', "timeout": 0.3},
        )
    )
    elapsed = time.monotonic() - start
    assert result["exit_code"] is None
    assert "timed out" in result["stderr"].lower()
    # Must unblock well within the backgrounded child's 30s lifetime
    # (timeout 0.3s + bounded 5s drain, with generous slack).
    assert elapsed < 15


@pytest.mark.asyncio
async def test_run_command_kills_the_whole_tree_when_cancelled(tmp_path: Path) -> None:
    # A Stop cancels the call. The child leaves the shell's process group, so
    # killing that group alone would let it live on.
    import asyncio

    import psutil  # type: ignore[import-untyped]

    pid_file = tmp_path / "pid"
    script = tmp_path / "leaves_the_group.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " start_new_session=True)\n"
        f"path = pathlib.Path({str(pid_file)!r})\n"
        "path.with_suffix('.tmp').write_text(str(child.pid))\n"
        "path.with_suffix('.tmp').replace(path)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    task = asyncio.create_task(
        _make_dispatcher(tmp_path).dispatch(
            "run_command", {"command": f'"{sys.executable}" "{script}"', "timeout": 60}
        )
    )
    async with asyncio.timeout(20):
        while not pid_file.exists():
            await asyncio.sleep(0.02)
        child = psutil.Process(int(pid_file.read_text()))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        while child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_run_command_closes_stdin(tmp_path: Path) -> None:
    # A command that reads stdin must get immediate EOF, not hang on the
    # server's inherited stdin. Reading stdin to EOF via Python is the
    # cross-platform equivalent of POSIX `cat` with no file argument.
    dispatcher = _make_dispatcher(tmp_path)
    read_stdin_cmd = f'"{sys.executable}" -c "import sys; sys.stdin.read()"'
    result = json.loads(
        await dispatcher.dispatch("run_command", {"command": read_stdin_cmd, "timeout": 5})
    )
    assert result["exit_code"] == 0


# ---------------------------------------------------------------------------
# Unknown tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_unknown_tool_returns_error(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(await dispatcher.dispatch("no_such_tool", {}))
    assert "error" in result


# ---------------------------------------------------------------------------
# intent enforcement (first-degree mutators)
# ---------------------------------------------------------------------------

# Every tool whose own dispatch mutates content on disk; second-degree
# mutators (run_subagent, toolchain_deps) and
# toolchain_build (runs the project's own generated scripts) are exempt.
_INTENT_TOOLS = (
    "filesystem",
    "edit_file",
    "create_file",
    "create_directory",
    "run_command",
    "scaffold_new_project",
    "rollback",
)


def test_mutating_specs_declare_intent_first_required_and_visible() -> None:
    for name in _INTENT_TOOLS:
        spec = DISPATCHABLE_TOOLS_BY_NAME[name]
        assert requires_intent(spec), name
        props = spec.input_schema["properties"]
        assert isinstance(props, dict), name
        # `intent` is the TOP field — first in the schema, so first in the
        # tool-call detail box — and always shown.
        assert next(iter(props)) == "intent", name
        assert spec.input_visibility.get("intent") == "always", name


def test_non_mutating_and_second_degree_tools_do_not_require_intent() -> None:
    for name in DISPATCHABLE_TOOLS_BY_NAME:
        if name not in _INTENT_TOOLS:
            assert not requires_intent(DISPATCHABLE_TOOLS_BY_NAME[name]), name


# ---------------------------------------------------------------------------
# requires_project gate
# ---------------------------------------------------------------------------

# Driven by the spec registry rather than a hardcoded tool name, so this
# keeps testing whichever tools actually declare requires_project=True as
# specs evolve, instead of silently asserting stale behavior for a tool
# whose spec has since changed (see e.g. create_file, which used to require
# a project and no longer does).
_REQUIRES_PROJECT_TOOLS = tuple(
    sorted(name for name, spec in DISPATCHABLE_TOOLS_BY_NAME.items() if spec.requires_project)
)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", _REQUIRES_PROJECT_TOOLS)
async def test_requires_project_tool_rejected_without_workspace(
    tool_name: str, tmp_path: Path
) -> None:
    """Every requires_project=True tool must be turned away by the generic
    gate before it ever reaches its own dispatch logic. The gate check runs
    before arg/intent validation, so an empty payload is enough to prove it —
    no need to construct a valid call for each tool."""
    dispatcher = _make_dispatcher(tmp_path, has_workspace=False)
    result = json.loads(await dispatcher.dispatch(tool_name, {}))
    assert result == {"error": NO_PROJECT_ERROR}, tool_name


@pytest.mark.asyncio
async def test_run_subagent_reaches_the_engine_without_a_project(tmp_path: Path) -> None:
    """A sub-agent spawn is not project-gated (doc/AGENT_BUILDER.md §6.1): Agent
    Builder runs with no project open and must still reach its critic."""
    spawned: list[str] = []

    class _Recording(_StubServices):
        async def run_subagent(
            self,
            caller: str,
            name: str,
            task_input: dict[str, object],
            max_rounds: int | None = None,
        ) -> dict[str, object]:
            spawned.append(name)
            return {"accept": True, "concerns": [], "summary": "no concerns"}

    dispatcher = _make_dispatcher(
        tmp_path, has_workspace=False, services=_Recording(has_workspace=False)
    )
    result = json.loads(
        await dispatcher.dispatch(
            "run_subagent", {"name": "kodo_agent_critic", "task_input": {"name": "acme_x"}}
        )
    )

    assert result != {"error": NO_PROJECT_ERROR}
    assert spawned == ["kodo_agent_critic"]


@pytest.mark.asyncio
async def test_requires_project_tool_temporary_bypasses_gate_without_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No shipped tool currently combines requires_project=True with
    `temporary` support, so this forces create_file's registered spec into
    that shape for the duration of the test — exercising the gate's bypass
    branch directly instead of assuming some real tool has this combination."""
    forced_spec = dataclasses.replace(CREATE_FILE, requires_project=True)
    monkeypatch.setitem(DISPATCHABLE_TOOLS_BY_NAME, CREATE_FILE.name, forced_spec)

    scratch_root = tmp_path / "scratch"
    monkeypatch.setattr("kodo.tools._tool.session_temp_dir", lambda session_id: scratch_root)
    dispatcher = _make_dispatcher(tmp_path, has_workspace=False)
    result = json.loads(
        await dispatcher.dispatch(
            "create_file", {"path": "foo.py", "content": "x = 1\n", "temporary": True}
        )
    )
    assert result["status"] == "created"


@pytest.mark.asyncio
async def test_requires_project_tool_dispatches_normally_with_workspace(tmp_path: Path) -> None:
    assert GUIDED_DEV_STATUS.requires_project, (
        "this test's fixture assumes guided_dev_status requires a project; "
        "update the test if that spec ever changes"
    )
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "a.md").write_text("x", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path, has_workspace=True, agent_name="kodo_guide")
    result = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert "error" not in result


@pytest.mark.asyncio
async def test_requires_project_gate_reads_has_workspace_live_within_one_turn(
    tmp_path: Path,
) -> None:
    """A project bound mid-turn (e.g. by ``scaffold_new_project``) must unblock
    every later ``requires_project`` call in the *same* dispatcher instance —
    regression test for the bug where ``has_workspace`` was snapshotted once
    at dispatcher-creation time and never revisited for the rest of the turn,
    even after a project genuinely came into existence."""
    assert GUIDED_DEV_STATUS.requires_project, (
        "this test's fixture assumes guided_dev_status requires a project; "
        "update the test if that spec ever changes"
    )
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "a.md").write_text("x", encoding="utf-8")

    services = _StubServices(has_workspace=False)
    dispatcher = _IntentDispatcher(
        resolver=_FakeResolver(tmp_path),
        gate=_make_gate(),
        session=SessionState(),
        services=services,
        agent_name="kodo_guide",
        session_id="sess-test",
    )

    rejected = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert rejected == {"error": NO_PROJECT_ERROR}

    # Simulate scaffold_new_project flipping the session's live workspace state
    # mid-turn — no dispatcher reconstruction, exactly as production doesn't
    # rebuild ToolDispatcher between tool-call rounds within one turn.
    services._has_workspace = True
    services._root_paths = (RootPath(name="proj", path=str(tmp_path)),)

    allowed = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert "error" not in allowed


# ---------------------------------------------------------------------------
# scaffold_new_project: no-`path` (create/bootstrap) branch
# ---------------------------------------------------------------------------


class _BootstrapTrackingServices(_StubServices):
    def __init__(self, *, has_workspace: bool = False) -> None:
        super().__init__(has_workspace=has_workspace)
        self.bootstrap_calls = 0
        self.bootstrap_names: list[str] = []

    async def bootstrap_project(self, name: str = "") -> dict[str, object]:
        self.bootstrap_calls += 1
        self.bootstrap_names.append(name)
        return {"path": "/tmp/bootstrapped", "name": "Bootstrapped"}


def _make_scaffold_new_project_dispatcher(
    tmp_path: Path, services: _StubServices
) -> ToolDispatcher:
    session = SessionState()
    return _IntentDispatcher(
        resolver=_FakeResolver(tmp_path),
        gate=_make_gate(),
        session=session,
        services=services,
        agent_name="test_agent",
        session_id="sess-test",
    )


@pytest.mark.asyncio
async def test_scaffold_new_project_bootstraps_when_no_workspace_and_no_path(
    tmp_path: Path,
) -> None:
    services = _BootstrapTrackingServices(has_workspace=False)
    dispatcher = _make_scaffold_new_project_dispatcher(tmp_path, services)

    result = json.loads(await dispatcher.dispatch("scaffold_new_project", {}))

    assert services.bootstrap_calls == 1
    assert result == {
        "path": "/tmp/bootstrapped",
        "name": "Bootstrapped",
        "scaffolded": True,
        "already_scaffolded": False,
        "open_in_editor": False,
    }


@pytest.mark.asyncio
async def test_scaffold_new_project_still_requires_name_or_path_when_workspace_exists(
    tmp_path: Path,
) -> None:
    services = _BootstrapTrackingServices(has_workspace=True)
    dispatcher = _make_scaffold_new_project_dispatcher(tmp_path, services)

    result = json.loads(await dispatcher.dispatch("scaffold_new_project", {}))

    assert services.bootstrap_calls == 0
    assert "requires a non-empty" in result["error"]


@pytest.mark.asyncio
async def test_scaffold_new_project_bootstraps_even_with_explicit_name_when_no_workspace(
    tmp_path: Path,
) -> None:
    """A homeless session bootstraps regardless of whether the agent supplied
    a ``name`` — a name alone gives ``create_project`` nowhere to place the
    project until a workspace root is resolved (the checkpoint jail-escape
    fix: no silent fallback to a default parent directory)."""
    services = _BootstrapTrackingServices(has_workspace=False)
    dispatcher = _make_scaffold_new_project_dispatcher(tmp_path, services)

    result = json.loads(await dispatcher.dispatch("scaffold_new_project", {"name": "My App"}))

    assert services.bootstrap_calls == 1
    assert services.bootstrap_names == ["My App"]
    assert result == {
        "path": "/tmp/bootstrapped",
        "name": "Bootstrapped",
        "scaffolded": True,
        "already_scaffolded": False,
        "open_in_editor": False,
    }


# ---------------------------------------------------------------------------
# scaffold_new_project: `path`-given (existing-directory) branch
# ---------------------------------------------------------------------------


class _InitTrackingServices(_StubServices):
    def __init__(self, *, has_workspace: bool = False) -> None:
        super().__init__(has_workspace=has_workspace)
        self.init_calls = 0
        self.init_paths: list[str] = []

    async def init_project(self, path: str) -> dict[str, object]:
        self.init_calls += 1
        self.init_paths.append(path)
        return {
            "path": path,
            "name": "Existing",
            "scaffolded": False,
            "already_scaffolded": True,
        }


@pytest.mark.asyncio
async def test_scaffold_new_project_with_path_calls_init_project_even_without_workspace(
    tmp_path: Path,
) -> None:
    """Unlike the no-`path` bootstrap fork, a `path`-given call never needs a
    bound workspace — `EngineServices.init_project` works on a standalone
    directory — and it goes through `init_project`, not `create_project`/
    `bootstrap_project`."""
    services = _InitTrackingServices(has_workspace=False)
    dispatcher = _make_scaffold_new_project_dispatcher(tmp_path, services)
    target = tmp_path / "existing-project"

    result = json.loads(await dispatcher.dispatch("scaffold_new_project", {"path": str(target)}))

    assert services.init_calls == 1
    assert services.init_paths == [str(target)]
    assert result == {
        "path": str(target),
        "name": "Existing",
        "scaffolded": False,
        "already_scaffolded": True,
        "open_in_editor": False,
    }


# ---------------------------------------------------------------------------
# Regression: security gate must not crash reading `default_cwd` before any
# workspace/project exists (`AssertionError: default_cwd read before a
# workspace/project exists`, kodo/tools/_paths.py `LogicalPathResolver
# .default_cwd`). The unit tests above never reproduced this because
# `_make_dispatcher`/`_make_scaffold_new_project_dispatcher` both pass
# `security=None` (disabling `__security_gate` entirely) and use the fixed-root
# `_FakeResolver`, whose `default_cwd` never asserts. Production always wires a
# real `SecurityLayer` and a real `LogicalPathResolver` — the combination that
# crashed. Originally reproduced only in Problem Solver mode with no workspace
# bound yet; since the 2026-07 multi-project rework Guided mode shares the same
# `LogicalPathResolver`, so the same crash class is now reachable there too
# (covered by the `_guided` variant below).
# ---------------------------------------------------------------------------


class _AssertNeverCalledSecurity:
    """A ``SecurityLike`` that fails the test if ``evaluate`` is ever reached."""

    async def evaluate(self, **kwargs: object) -> None:  # noqa: ANN401
        raise AssertionError("security.evaluate should not be called")


@pytest.mark.asyncio
async def test_scaffold_new_project_bypasses_security_gate_without_workspace_and_no_path() -> None:
    """scaffold_new_project's no-`path` bootstrap fork has no agent-chosen
    location for the security layer to judge — the gate must be skipped
    entirely, not merely survive reading ``default_cwd`` (covered separately
    below)."""
    services = _BootstrapTrackingServices(has_workspace=False)
    dispatcher = _IntentDispatcher(
        resolver=LogicalPathResolver(SessionWorkspace()),
        gate=_make_gate(),
        session=SessionState(),
        services=services,
        agent_name="test_agent",
        session_id="sess-test",
        security=_AssertNeverCalledSecurity(),  # type: ignore[arg-type]
    )

    result = json.loads(await dispatcher.dispatch("scaffold_new_project", {}))

    assert services.bootstrap_calls == 1
    assert result == {
        "path": "/tmp/bootstrapped",
        "name": "Bootstrapped",
        "scaffolded": True,
        "already_scaffolded": False,
        "open_in_editor": False,
    }


class _AlwaysAllowSecurity:
    """A ``SecurityLike`` whose ``evaluate`` is reached and always allows —
    used to prove the gate runs (as opposed to ``_AssertNeverCalledSecurity``,
    which proves it doesn't)."""

    def __init__(self) -> None:
        self.evaluate_calls = 0

    async def evaluate(self, **kwargs: object) -> object:  # noqa: ANN401
        self.evaluate_calls += 1

        class _Decision:
            action = "allow"
            reason = ""
            parts: tuple[object, ...] = ()

        return _Decision()


@pytest.mark.asyncio
async def test_scaffold_new_project_with_path_does_not_bypass_security_gate_without_workspace(
    tmp_path: Path,
) -> None:
    """Unlike the no-`path` bootstrap fork, a `path`-given call DOES have an
    agent-chosen location, so the security gate must still run even with no
    workspace bound — the bypass in `ToolDispatcher.dispatch` is conditioned
    on `not tool_input.get("path")`, not just `not has_workspace`."""
    services = _InitTrackingServices(has_workspace=False)
    security = _AlwaysAllowSecurity()
    dispatcher = _IntentDispatcher(
        resolver=LogicalPathResolver(SessionWorkspace()),
        gate=_make_gate(),
        session=SessionState(),
        services=services,
        agent_name="test_agent",
        session_id="sess-test",
        security=security,  # type: ignore[arg-type]
    )
    target = tmp_path / "existing-project"

    await dispatcher.dispatch("scaffold_new_project", {"path": str(target)})

    assert security.evaluate_calls == 1
    assert services.init_calls == 1


@pytest.mark.asyncio
async def test_security_gate_default_cwd_read_guarded_without_workspace() -> None:
    """Any non-``requires_project`` tool (not just ``scaffold_new_project``) must
    survive dispatch before a workspace exists: ``default_cwd`` is only ever
    consulted for ``run_command`` (which resolves it via
    ``ToolContext.command_cwd``, scratch-dir fallback and all — see the
    run_command tests above), but it used to be read unconditionally for
    every tool, crashing on ``LogicalPathResolver``'s assert."""
    services = _StubServices(has_workspace=False)
    dispatcher = _IntentDispatcher(
        resolver=LogicalPathResolver(SessionWorkspace()),
        gate=_make_gate(),
        session=SessionState(),
        services=services,
        agent_name="test_agent",
        session_id="sess-test",
        security=SecurityLayer(),
    )

    result = json.loads(await dispatcher.dispatch("disable_autonomous_mode", {"reason": "loop"}))

    assert result == {"status": "disabled"}


@pytest.mark.asyncio
async def test_security_gate_default_cwd_read_guarded_without_workspace_guided() -> None:
    """Guided-mode analog of the test above — since the multi-project rework,
    Guided mode also resolves through `LogicalPathResolver` (no separate
    project-confined resolver), so a homeless Guided session can hit the same
    `default_cwd` assert a homeless Problem Solver session could."""
    services = _StubServices(has_workspace=False)
    dispatcher = _IntentDispatcher(
        resolver=LogicalPathResolver(SessionWorkspace()),
        gate=_make_gate(),
        session=SessionState(),
        services=services,
        agent_name="test_agent",
        session_id="sess-test",
        security=SecurityLayer(),
    )

    result = json.loads(await dispatcher.dispatch("disable_autonomous_mode", {"reason": "loop"}))

    assert result == {"status": "disabled"}


@pytest.mark.asyncio
async def test_missing_or_blank_intent_is_rejected_before_dispatch(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    for extra in ({}, {"intent": "   "}, {"intent": 7}):
        payload: dict[str, object] = {
            **extra,
            "path": "never.txt",
            "content": "hi",
        }
        # Call the real ToolDispatcher.dispatch, bypassing the test-only
        # intent injection, to exercise the generic enforcement.
        result = json.loads(await ToolDispatcher.dispatch(dispatcher, "create_file", payload))
        assert "intent" in result["error"]
        # Rejected before the handler ran — nothing was written.
        assert not (tmp_path / "never.txt").exists()


@pytest.mark.asyncio
async def test_present_intent_dispatches_normally(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(tmp_path)
    result = json.loads(
        await ToolDispatcher.dispatch(
            dispatcher,
            "create_file",
            {
                "intent": "create the fixture file this test asserts on",
                "path": "made.txt",
                "content": "hi",
            },
        )
    )
    assert result["status"] == "created"
    assert (tmp_path / "made.txt").read_text(encoding="utf-8") == "hi"
