"""Behavior tests for the guide-facing tools in :mod:`kodo.tools`.

Every agent now shares one :class:`~kodo.tools.ToolDispatcher`; these tests
exercise the tools the guide typically holds — the read-only status scan
(``guided_dev_status``), the sub-agent launcher (``run_subagent``, reached via
its per-sub-agent ``run_subagent_<name>`` form), and the terminal tools (``finalize_project``,
``rollback``).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from kodo.findings import apply_findings, read_findings
from kodo.guided_state import append_accepted, append_new_revision
from kodo.runtime import GateOrchestrator, SessionState
from kodo.tools import RootPath, SessionInfo, ToolDispatcher, canonical_tool_call
from kodo.workproducts import record_membership

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_app_state() -> MagicMock:
    state = MagicMock()
    state.send = AsyncMock()
    return state


class _StubServices:
    """Engine-side stub satisfying ``kodo.tools.EngineServices``.

    The sub-agent launchers return canned values; ``rollback`` defaults to a
    no-op but accepts an override so a test can assert it was invoked.
    """

    def __init__(
        self,
        rollback: Callable[[str, str], Awaitable[None]] | None = None,
        *,
        has_workspace: bool = True,
        root_paths: tuple[RootPath, ...] = (),
    ) -> None:
        self._rollback = rollback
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
        return {
            "primary_path": f"specs/stub-{name}.md",
            "paths": [f"specs/stub-{name}.md"],
            "summary": "done",
        }

    async def run_dependency_manager(self, task_input: dict[str, object]) -> dict[str, object]:
        return {"status": "completed", "summary": "done"}

    async def run_web_summarizer(self, task_input: dict[str, object]) -> dict[str, object]:
        return {"themes": []}

    async def run_author_critic_iteration(
        self,
        caller: str,
        author_name: str,
        critic_name: str,
        path: str,
        input_paths: dict[str, str],
        instructions: str,
        for_revision: bool,
    ) -> dict[str, object]:
        return {
            "path": path or f"specs/stub-{author_name}.md",
            "status": "accepted",
            "concerns": [],
        }

    async def rollback(self, root: str, target_sha: str) -> None:
        if self._rollback is not None:
            await self._rollback(root, target_sha)

    async def disable_autonomous_mode(self) -> None:
        return None

    async def create_project(
        self, name: str = "", path: str | None = None, force: bool = False
    ) -> dict[str, object]:
        return {"path": path or f"/tmp/{name}", "name": name}

    async def notify_tool_call_in_progress(self, tool_call_id: str) -> None:
        return None


def _make_dispatcher(
    *,
    project_root: Path | None = None,
    has_workspace: bool = True,
    autonomous: bool = False,
    session: SessionState | None = None,
    rollback_fn: Callable[[str, str], Awaitable[None]] | None = None,
    findings_dir: Path | None = None,
) -> ToolDispatcher:
    if session is None:
        session = SessionState()
    session.autonomous = autonomous
    session.effective_autonomous = autonomous

    root_paths = (RootPath(name="proj", path=str(project_root)),) if project_root else ()
    return ToolDispatcher(
        resolver=MagicMock(),
        gate=GateOrchestrator(_make_app_state(), MagicMock()),
        session=session,
        services=_StubServices(
            rollback=rollback_fn, has_workspace=has_workspace, root_paths=root_paths
        ),
        agent_name="kodo_guide",
        session_id="sess-test",
        findings_dir=findings_dir,
    )


# ---------------------------------------------------------------------------
# guided_dev_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guided_dev_status_no_tracked_files_returns_empty_list(tmp_path: Path) -> None:
    dispatcher = _make_dispatcher(project_root=tmp_path)
    result = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert result == {"files": []}


@pytest.mark.asyncio
async def test_guided_dev_status_merges_the_document_log_with_the_findings_backlog(
    tmp_path: Path,
) -> None:
    """A row's status comes from both stores: the project-scoped evolution log
    and this session's findings backlog for the same document
    (doc/FINDINGS.md §6)."""
    (tmp_path / "specs").mkdir()
    doc = tmp_path / "specs" / "architecture.md"
    doc.write_text("x", encoding="utf-8")
    append_new_revision(
        doc,
        tmp_path,
        commit_hash="sha1",
        author="kodo_architect",
        tool="filesystem",
        summary="create",
        top_agent="kodo_guide",
    )

    findings_dir = tmp_path / "sess" / "findings"
    logical = "proj/specs/architecture.md"
    # A file's backlog lives under the work product that produced it, so the
    # membership log is what maps this row back to its findings. That log is
    # project-scoped, so it is written under the project root itself.
    work_product, _removed = record_membership(
        tmp_path,
        project="proj",
        agent="kodo_architect",
        responsibility_code="",
        paths=[logical],
    )
    dispatcher = _make_dispatcher(project_root=tmp_path, findings_dir=findings_dir)

    # Written, never reviewed.
    result = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert len(result["files"]) == 1
    assert result["files"][0]["path"] == logical
    assert result["files"][0]["work_product"] == work_product.id
    assert result["files"][0]["status"] == "pending_review"
    assert result["files"][0]["last_event"]

    # A critic round raised one finding.
    summary = apply_findings(
        findings_dir,
        work_product.id,
        reviewer="kodo_architect_critic",
        updates=[{"kind": "gap", "description": "x", "locations": [{"path": logical}]}],
        project="proj",
        agent="kodo_architect",
    )
    assert summary.opened == 1
    result = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert result["files"][0]["status"] == "needs_revision"

    # The critic closed it: reviewed since the last revision, nothing open.
    opened_id = read_findings(findings_dir, work_product.id)[0]["id"]
    apply_findings(
        findings_dir,
        work_product.id,
        reviewer="kodo_architect_critic",
        updates=[{"id": opened_id, "state": "fixed"}],
    )
    result = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert result["files"][0]["status"] == "pending_acceptance"

    append_accepted(doc, tmp_path)
    result = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert result["files"][0]["status"] == "accepted"


@pytest.mark.asyncio
async def test_guided_dev_status_reads_pending_review_with_no_session_backlog(
    tmp_path: Path,
) -> None:
    """Findings are session-scoped by design: a document reviewed in another
    session has no backlog here, so it reads as never-reviewed rather than
    inheriting a verdict made under a configuration this session cannot see
    (doc/FINDINGS.md §2)."""
    (tmp_path / "specs").mkdir()
    doc = tmp_path / "specs" / "architecture.md"
    doc.write_text("x", encoding="utf-8")
    append_new_revision(
        doc,
        tmp_path,
        commit_hash="sha1",
        author="kodo_architect",
        tool="filesystem",
        summary="create",
        top_agent="kodo_guide",
    )
    dispatcher = _make_dispatcher(project_root=tmp_path, findings_dir=tmp_path / "empty")
    result = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert result["files"][0]["status"] == "pending_review"


@pytest.mark.asyncio
async def test_guided_dev_status_is_not_gated_on_a_workflow_mode(tmp_path: Path) -> None:
    """The tool grant is the gate; there is no second check on the selection.

    A mode check here would refuse the tool to any new top-level agent that
    legitimately held it, and the grant already decides who can call it.
    """
    dispatcher = _make_dispatcher(project_root=tmp_path)
    result = json.loads(await dispatcher.dispatch("guided_dev_status", {}))
    assert "error" not in result


# ---------------------------------------------------------------------------
# run_subagent (dispatched in canonical form; the model calls a variant)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_subagent_returns_primary_path() -> None:
    dispatcher = _make_dispatcher()
    result = json.loads(
        await dispatcher.dispatch(
            "run_subagent",
            {
                "name": "kodo_narrative_author",
                "task_input": {"instructions": "Build a trading bot"},
            },
        )
    )
    assert result["primary_path"] == "specs/stub-kodo_narrative_author.md"


def test_canonical_tool_call_unwraps_a_per_subagent_variant() -> None:
    """A model calls ``run_subagent_<name>`` with the sub-agent's own fields at
    the top level; the engine folds that into the one canonical shape everything
    downstream (gating, checkpoints, cards, resume) is keyed on."""
    name, payload = canonical_tool_call(
        "run_subagent_kodo_coder",
        {"instructions": "implement it", "input_paths": {"design": "proj/specs/d.md"}},
    )
    assert name == "run_subagent"
    assert payload == {
        "name": "kodo_coder",
        "task_input": {
            "instructions": "implement it",
            "input_paths": {"design": "proj/specs/d.md"},
        },
    }


def test_canonical_tool_call_lifts_max_rounds_out_of_the_task() -> None:
    """``max_rounds`` is the engine's loop budget, not part of the sub-agent's
    task, so it must not be smuggled into ``task_input``."""
    _, payload = canonical_tool_call(
        "run_subagent_kodo_coder", {"instructions": "go", "max_rounds": 3}
    )
    assert payload["max_rounds"] == 3
    assert payload["task_input"] == {"instructions": "go"}


def test_canonical_tool_call_leaves_every_other_call_untouched() -> None:
    """Safe to apply unconditionally to every dispatch."""
    for tool_name in ("read_file", "run_subagent", "return_result"):
        assert canonical_tool_call(tool_name, {"a": 1}) == (tool_name, {"a": 1})


@pytest.mark.asyncio
async def test_variant_call_reaches_the_engine_as_a_targeted_spawn() -> None:
    """End to end through the dispatcher: the variant name selects the sub-agent."""
    services = _StubServices(has_workspace=True)
    dispatcher = ToolDispatcher(
        resolver=MagicMock(),
        gate=GateOrchestrator(_make_app_state(), MagicMock()),
        session=SessionState(),
        services=services,
        agent_name="kodo_guide",
        session_id="sess-test",
    )
    name, payload = canonical_tool_call(
        "run_subagent_kodo_narrative_author", {"instructions": "Build a trading bot"}
    )
    result = json.loads(await dispatcher.dispatch(name, payload))
    assert result["primary_path"] == "specs/stub-kodo_narrative_author.md"


class _DenyingServices(_StubServices):
    """Services whose spawn methods reject every call, as the engine gate does."""

    async def run_subagent(
        self,
        caller: str,
        name: str,
        task_input: dict[str, object],
        max_rounds: int | None = None,
    ) -> dict[str, object]:
        raise PermissionError(f"Agent {caller!r} is not permitted to spawn sub-agent {name!r}.")


def _make_denying_dispatcher() -> ToolDispatcher:
    session = SessionState()
    return ToolDispatcher(
        resolver=MagicMock(),
        gate=GateOrchestrator(_make_app_state(), MagicMock()),
        session=session,
        services=_DenyingServices(has_workspace=True),
        agent_name="kodo_problem_solver",
        session_id="sess-test",
    )


@pytest.mark.asyncio
async def test_run_subagent_denied_returns_error() -> None:
    dispatcher = _make_denying_dispatcher()
    result = json.loads(
        await dispatcher.dispatch(
            "run_subagent",
            {"name": "kodo_narrative_author", "task_input": {"instructions": "go"}},
        )
    )
    assert "primary_path" not in result
    assert "not permitted" in result["error"]


# ---------------------------------------------------------------------------
# finalize_project
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_finalize_project_sets_session_phase_to_done() -> None:
    session = SessionState()
    dispatcher = _make_dispatcher(session=session)
    result = json.loads(await dispatcher.dispatch("finalize_project", {}))
    assert result["status"] == "done"
    assert session.phase == "done"


# ---------------------------------------------------------------------------
# rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rollback_requires_target_sha() -> None:
    dispatcher = _make_dispatcher()
    result = json.loads(await dispatcher.dispatch("rollback", {}))
    assert "error" in result


@pytest.mark.asyncio
async def test_rollback_calls_rollback_fn() -> None:
    called_with: list[tuple[str, str]] = []

    async def _capture_rollback(root: str, sha: str) -> None:
        called_with.append((root, sha))

    dispatcher = _make_dispatcher(rollback_fn=_capture_rollback)
    result = json.loads(
        await dispatcher.dispatch(
            "rollback",
            {
                "intent": "restore the pre-refactor checkpoint",
                "root": "proj",
                "target_sha": "abc123",
            },
        )
    )
    assert result["status"] == "completed"
    assert called_with[0][1] == "abc123"


# ---------------------------------------------------------------------------
# unknown tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_unknown_tool_returns_error() -> None:
    dispatcher = _make_dispatcher()
    result = json.loads(await dispatcher.dispatch("nonexistent_tool", {}))
    assert "error" in result
