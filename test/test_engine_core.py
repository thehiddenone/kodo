"""Tests for ``kodo.runtime._engine._core.WorkflowEngine`` — construction,
session lifecycle, client-facing handlers, and the environment helpers.

Builds a real ``WorkflowEngine`` via its actual ``__init__`` (real
``TransientStore``/``WorkspaceLayout``/``SessionWorkspace``/collaborators,
all rooted under a temp dir so nothing touches the real ``~/.kodo``) with
only the true external boundaries faked: the client sink, the approval
gate, the API key provider, the subagent registry, and the LLM gateway.
This exercises the actual wiring in ``__init__`` rather than re-deriving it
with stubs, catching constructor-level regressions the mixin-level tests
(``test_engine_*.py``) cannot see.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kodo.agents import AgentLoadError, AgentRegistry, SubAgent
from kodo.llms import CLOUD_THINKING_FAMILIES
from kodo.project import SessionWorkspace, WorkspaceLayout
from kodo.runtime import WorkflowEngine
from kodo.runtime._checkpoints import CheckpointState
from kodo.runtime._engine import _core, _greeting
from kodo.runtime._gates import ApprovalResponse
from kodo.state import TransientStore
from kodo.workproducts import WorkProduct

_REAL_REGISTRY = AgentRegistry(Path(__file__).resolve().parents[1] / "src" / "kodo" / "agents")


class _FakeSink:
    def __init__(self) -> None:
        self.sent: list[object] = []

    async def send(self, env: object) -> None:
        self.sent.append(env)


class _FakeGate:
    def __init__(
        self,
        *,
        action: str = "agree",
        feedback: str = "",
        artifact_path: str = "",
        resolved_finding_ids: tuple[str, ...] = (),
    ) -> None:
        self.action = action
        self.feedback = feedback
        self.artifact_path = artifact_path
        self.resolved_finding_ids = resolved_finding_ids
        self.calls: list[tuple[str, str | None, str]] = []
        self.paths: list[list[str]] = []
        # What the user was actually shown to tick off, per gate visit.
        self.findings: list[list[dict[str, object]]] = []
        # The tool_call_id of every question batch fired.
        self.question_calls: list[str] = []

    async def fire_approval(
        self,
        gate_type: str,
        *,
        artifact_id=None,
        summary: str = "",
        paths=None,
        findings=None,
    ) -> ApprovalResponse:
        self.calls.append((gate_type, artifact_id, summary))
        self.paths.append(list(paths or []))
        self.findings.append(list(findings or []))
        return ApprovalResponse(
            action=self.action,
            feedback=self.feedback,
            artifact_path=self.artifact_path,
            resolved_finding_ids=self.resolved_finding_ids,
        )

    async def fire_questions(
        self, questions: list[dict[str, object]], tool_call_id: str = ""
    ) -> list[dict[str, object]]:
        self.question_calls.append(tool_call_id)
        return [{"selected": ["No"], "free_text": None}]


class _FakeKeyProvider:
    async def get_key(self, vendor: str):
        raise AssertionError("not exercised by these tests")


class _FakeRegistry:
    def __init__(self, *, known: dict[str, object] | None = None) -> None:
        self._known = known or {}

    def get(
        self, name: str, autonomous: bool = False, phase: str = "initial", *, context_blocks=()
    ):
        if name not in self._known:
            raise AgentLoadError(f"unknown agent {name!r}")
        return self._known[name]

    def spec_for(self, name: str):
        return None

    def run_subagent_specs(self, caller: str) -> list[object]:
        return []

    # The top-level agent table (doc/TOP_AGENT_PLAN.md §4.1). Delegated to the
    # real registry rather than stubbed: these are resolution *rules* (aliases,
    # the default, the stored spelling), and a fake that invents answers would
    # let a test pass against behaviour the engine does not have.
    def resolve_top_agent(self, value: str) -> str:
        return _REAL_REGISTRY.resolve_top_agent(value)

    def stored_top_agent_value(self, value: str) -> str:
        return _REAL_REGISTRY.stored_top_agent_value(value)

    def default_top_agent(self) -> str:
        return _REAL_REGISTRY.default_top_agent()

    def is_interactive(self, name: str) -> bool:
        return _REAL_REGISTRY.is_interactive(name)

    def knows_top_agent(self, value: str) -> bool:
        return _REAL_REGISTRY.knows_top_agent(value)

    def return_result_specs(self, name: str) -> list[object]:
        return []


def _make_engine(
    tmp_path: Path,
    *,
    gate: _FakeGate | None = None,
    registry: _FakeRegistry | None = None,
    physical_root: Path | None = None,
    settings: dict[str, object] | None = None,
    sandbox_root: Path | None = None,
) -> tuple[WorkflowEngine, TransientStore, _FakeSink, _FakeGate]:
    kodo_dir = tmp_path / "home"
    workspace_layout = WorkspaceLayout(root=kodo_dir)
    transient = TransientStore(kodo_dir)
    session_workspace = SessionWorkspace(physical_root=physical_root or tmp_path)
    sink = _FakeSink()
    gate = gate or _FakeGate()
    engine = WorkflowEngine(
        sink=sink,
        gate=gate,
        key_provider=_FakeKeyProvider(),
        get_settings=lambda: settings or {},
        transient=transient,
        workspace_layout=workspace_layout,
        registry=registry or _FakeRegistry(),
        gateway=SimpleNamespace(release_local=lambda holder: None),
        session_workspace=session_workspace,
        sandbox_root=sandbox_root,
    )
    return engine, transient, sink, gate


async def _cancel_worker(engine: WorkflowEngine) -> None:
    if engine._worker is not None:
        engine._worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await engine._worker


# ---------------------------------------------------------------------------
# __init__ / properties
# ---------------------------------------------------------------------------


def test_init_wires_collaborators_and_defaults(tmp_path: Path) -> None:
    engine, _transient, _sink, gate = _make_engine(tmp_path)

    assert engine.session is engine._session
    assert engine.gate is gate
    assert engine.session_id == ""
    assert engine._worker is None
    assert engine._main_messages == []


def test_session_name_reads_from_transient(tmp_path: Path) -> None:
    engine, transient, _sink, _gate = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)
    assert engine.session_name == transient.session_name


# ---------------------------------------------------------------------------
# _agent_available
# ---------------------------------------------------------------------------


def test_agent_available_true_for_known_agent(tmp_path: Path) -> None:
    registry = _FakeRegistry(known={"kodo_guide": SimpleNamespace(capability="medium")})
    engine, _t, _s, _g = _make_engine(tmp_path, registry=registry)
    assert engine._agent_available("kodo_guide") is True


def test_agent_available_false_for_unknown_agent(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    assert engine._agent_available("nonexistent") is False


# ---------------------------------------------------------------------------
# start() — fresh session
# ---------------------------------------------------------------------------


async def test_start_fresh_session_spawns_worker(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    try:
        await engine.start("session-1", resumed=False)
        assert engine.session_id == "session-1"
        assert engine._worker is not None
        assert not engine._worker.done()
        assert engine._main_messages == []
    finally:
        await _cancel_worker(engine)


def _greetings(sink: _FakeSink) -> list[object]:
    return [e for e in sink.sent if getattr(e, "payload", {}).get("type") == "session.greeting"]


async def _settle() -> None:
    """Let fire-and-forget tasks (the greeter) run to completion."""
    for _ in range(20):
        await asyncio.sleep(0)


async def test_start_fresh_session_greets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _gen() -> str:
        return "Hi there."

    monkeypatch.setattr(_greeting, "generate_greeting", _gen)
    engine, _t, sink, _g = _make_engine(tmp_path)
    try:
        await engine.start("session-1", resumed=False)
        await _settle()
        assert len(_greetings(sink)) == 1
    finally:
        await _cancel_worker(engine)


async def test_start_fresh_session_without_greet_sends_no_greeting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _gen() -> str:
        return "Hi there."

    monkeypatch.setattr(_greeting, "generate_greeting", _gen)
    engine, transient, sink, _g = _make_engine(tmp_path)
    try:
        await engine.start("session-1", resumed=False, greet=False)
        await _settle()
        assert _greetings(sink) == []
        assert not any(ln.get("type") == "greeting" for ln in transient.read_session_lines())
    finally:
        await _cancel_worker(engine)


async def test_agent_run_drops_a_greeting_still_being_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def _slow_gen() -> str:
        await release.wait()
        return "Hi there."

    monkeypatch.setattr(_greeting, "generate_greeting", _slow_gen)
    run_only = next(a.name for a in _REAL_REGISTRY.top_agents() if not a.interactive)
    engine, _t, sink, _g = _make_engine(tmp_path)
    await engine.start("session-1", resumed=False)
    # No worker: the queued prompt must not actually run against the fakes.
    await _cancel_worker(engine)

    assert await engine.handle_agent_run(run_only, "acme/Model-GGUF", "req-1") is None
    release.set()
    await _settle()

    assert _greetings(sink) == []


def _seed_agent_review(kodo_dir: Path, *, answered: bool) -> None:
    """A prior Agent Review session on disk whose review held one concern."""
    seed = TransientStore(kodo_dir)
    seed.attach_session("session-r", resumed=False)
    seed.append_message("user", "acme_x", top_agent="kodo_agent_review")
    seed.append_marker(
        {
            "type": "agent_review",
            "text": "<kodo_warn>**L4**</kodo_warn>",
            "agent": "acme_x",
            "accept": False,
            "concerns": [{"rule": "L4", "quote": "", "location": "## Purpose", "fix": "Add it."}],
            "summary": "1 concern.",
            "question_id": "agent-handoff-1",
        }
    )
    if answered:
        seed.append_marker({"type": "agent_handoff", "question_id": "agent-handoff-1"})


@pytest.mark.parametrize(("answered", "asked"), [(False, ["agent-handoff-1"]), (True, [])])
async def test_resumed_agent_review_session_asks_an_unanswered_builder_question(
    tmp_path: Path, answered: bool, asked: list[str]
) -> None:
    _seed_agent_review(tmp_path / "home", answered=answered)
    engine, _t, _sink, gate = _make_engine(tmp_path)
    try:
        await engine.start("session-r", resumed=True)
        await _settle()
        assert gate.question_calls == asked
    finally:
        await _cancel_worker(engine)


async def test_start_resumed_session_restores_prefs_and_messages(tmp_path: Path) -> None:
    # Seed a prior session on disk, then attach a fresh engine as "resumed".
    kodo_dir = tmp_path / "home"
    seed_transient = TransientStore(kodo_dir)
    seed_transient.attach_session("session-2", resumed=False)
    seed_transient.append_message("user", "hello from before", top_agent="kodo_guide")
    seed_transient.update(
        autonomous=True,
        top_agent="problem_solving",
        edit_control="allow_all",
        command_control="permissive",
    )

    engine, _transient, _s, _g = _make_engine(tmp_path)
    try:
        await engine.start("session-2", resumed=True)

        assert len(engine._main_messages) == 1
        assert engine._session.autonomous is True
        # Seeded as a legacy workflow-mode value; resume resolves it to the
        # agent it names, which is the whole point of keeping the aliases.
        assert engine._session.top_agent == "kodo_problem_solver"
        assert engine._session.edit_control == "allow_all"
        assert engine._session.command_control == "permissive"
        assert engine._compactor.context_tokens > 0
    finally:
        await _cancel_worker(engine)


async def test_start_resumed_with_pending_prompt_schedules_resume_task(tmp_path: Path) -> None:
    kodo_dir = tmp_path / "home"
    seed_transient = TransientStore(kodo_dir)
    seed_transient.attach_session("session-5", resumed=False)
    seed_transient.update(
        pending_prompt={"kind": "approval", "gate_type": "document_review", "summary": "Review x"}
    )

    gate = _FakeGate(action="agree")
    engine, _transient, _s, _g = _make_engine(tmp_path, gate=gate)
    try:
        await engine.start("session-5", resumed=True)
        assert engine._resume_subsession_pending is False
        # Give the fire-and-forget resume task a turn to run.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert gate.calls == [("document_review", None, "Review x")]
    finally:
        await _cancel_worker(engine)


async def test_start_resumed_with_dangling_tool_use_sets_resume_pending(tmp_path: Path) -> None:

    kodo_dir = tmp_path / "home"
    seed_transient = TransientStore(kodo_dir)
    seed_transient.attach_session("session-4", resumed=False)
    seed_transient.append_message(
        "assistant",
        [{"type": "tool_use", "id": "tu_1", "name": "run_command", "input": {}}],
        top_agent="kodo_guide",
    )

    engine, _transient, _s, _g = _make_engine(tmp_path)
    try:
        await engine.start("session-4", resumed=True)
        assert engine._resume_subsession_pending is True
    finally:
        await _cancel_worker(engine)


# ---------------------------------------------------------------------------
# handle_workspace_folders
# ---------------------------------------------------------------------------


async def test_handle_workspace_folders_updates_session_workspace(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    folder = tmp_path / "myproj"
    folder.mkdir()

    await engine.handle_workspace_folders(str(tmp_path), {"myproj": str(folder)})

    assert engine._session_workspace.physical_root == tmp_path.resolve()
    assert "myproj" in engine._session_workspace.folders


async def test_handle_workspace_folders_blank_physical_root_leaves_it_unchanged(
    tmp_path: Path,
) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)
    await engine.handle_workspace_folders("", {})
    assert engine._session_workspace.physical_root == tmp_path.resolve()


async def test_handle_workspace_folders_persists_workspace_shape(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    folder = tmp_path / "myproj"
    folder.mkdir()

    await engine.handle_workspace_folders(
        str(tmp_path), {"myproj": str(folder)}, "/home/dev/dev.code-workspace"
    )

    assert transient.workspace_physical_root == str(tmp_path)
    assert transient.workspace_folders == {"myproj": str(folder)}
    assert transient.workspace_code_file == "/home/dev/dev.code-workspace"
    assert (
        engine._session_workspace.code_workspace_file
        == Path("/home/dev/dev.code-workspace").resolve()
    )


async def test_handle_workspace_folders_defaults_code_file_to_none(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    await engine.handle_workspace_folders(str(tmp_path), {})
    assert transient.workspace_code_file is None
    assert engine._session_workspace.code_workspace_file is None


async def test_handle_workspace_folders_new_folder_is_always_accepted(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()

    await engine.handle_workspace_folders(str(tmp_path), {"a": str(a)})
    await engine.handle_workspace_folders(str(tmp_path), {"a": str(a), "b": str(b)})

    assert transient.workspace_folders == {"a": str(a), "b": str(b)}


async def test_handle_workspace_folders_drops_unlocked_folder_on_removal(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()

    await engine.handle_workspace_folders(str(tmp_path), {"a": str(a), "b": str(b)})
    # Neither folder was ever checkpointed — removing one from the live push
    # drops it, exactly as pushed.
    await engine.handle_workspace_folders(str(tmp_path), {"a": str(a)})

    assert transient.workspace_folders == {"a": str(a)}


async def test_handle_workspace_folders_keeps_locked_folder_after_removal(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()

    await engine.handle_workspace_folders(str(tmp_path), {"a": str(a), "b": str(b)})
    transient.lock_workspace_path(str(b.resolve()))

    # The user removes "b" from the live workspace — it must survive in the
    # remembered folder map because it's locked.
    await engine.handle_workspace_folders(str(tmp_path), {"a": str(a)})

    assert transient.workspace_folders == {"a": str(a), "b": str(b)}


async def test_handle_workspace_folders_locked_folder_name_collision_is_disambiguated(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    old_b = tmp_path / "old_b"
    new_b = tmp_path / "new_b"
    old_b.mkdir()
    new_b.mkdir()

    await engine.handle_workspace_folders(str(tmp_path), {"b": str(old_b)})
    transient.lock_workspace_path(str(old_b.resolve()))

    # A different folder now claims the name "b" the locked folder used to
    # have — the locked folder must still survive, under some other key.
    await engine.handle_workspace_folders(str(tmp_path), {"b": str(new_b)})

    assert transient.workspace_folders["b"] == str(new_b)
    assert str(old_b) in transient.workspace_folders.values()


async def test_handle_workspace_folders_emits_state_event(tmp_path: Path) -> None:
    engine, _t, sink, _g = _make_engine(tmp_path)
    folder = tmp_path / "myproj"
    folder.mkdir()

    await engine.handle_workspace_folders(str(tmp_path), {"myproj": str(folder)})

    state_events = [e for e in sink.sent if e.payload.get("type") == "state"]
    assert state_events
    assert state_events[-1].payload["workspace_connected"] is True


async def test_handle_workspace_folders_workspace_connected_true_when_unlocked(
    tmp_path: Path,
) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    # No folder ever locked — connected regardless of what's pushed (or not).
    await engine.handle_workspace_folders("", {})
    assert engine._session.workspace_connected is True


async def test_handle_workspace_folders_workspace_connected_true_when_locked_folder_present(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    folder = tmp_path / "myproj"
    folder.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"myproj": str(folder)})
    transient.lock_workspace_path(str(folder.resolve()))

    # Re-push the identical, still-matching shape.
    await engine.handle_workspace_folders(str(tmp_path), {"myproj": str(folder)})
    assert engine._session.workspace_connected is True


async def test_handle_workspace_folders_workspace_connected_false_when_locked_folder_missing(
    tmp_path: Path,
) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path)
    folder = tmp_path / "myproj"
    other = tmp_path / "other"
    folder.mkdir()
    other.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"myproj": str(folder)})
    transient.lock_workspace_path(str(folder.resolve()))

    # The window closes the locked folder and opens an unrelated one instead.
    await engine.handle_workspace_folders(str(tmp_path), {"other": str(other)})

    assert engine._session.workspace_connected is False
    state_events = [e for e in sink.sent if e.payload.get("type") == "state"]
    assert state_events[-1].payload["workspace_connected"] is False


async def test_handle_workspace_folders_workspace_connected_false_when_no_folders_pushed(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    folder = tmp_path / "myproj"
    folder.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"myproj": str(folder)})
    transient.lock_workspace_path(str(folder.resolve()))

    # The window closes all folders.
    await engine.handle_workspace_folders("", {})

    assert engine._session.workspace_connected is False


# ---------------------------------------------------------------------------
# Test helper: a validated Kodo project layout on disk
# ---------------------------------------------------------------------------


def _make_project(root: Path) -> None:
    from kodo.project import ProjectLayout

    ProjectLayout(root).init()


# ---------------------------------------------------------------------------
# _resume_pending_prompt
# ---------------------------------------------------------------------------


async def test_resume_pending_prompt_approval_agree_requeues_text(tmp_path: Path) -> None:
    gate = _FakeGate(action="agree")
    engine, _t, _s, _g = _make_engine(tmp_path, gate=gate, registry=_registry_with(_author()))

    await engine._resume_pending_prompt(
        {
            "kind": "approval",
            "gate_type": "document_review",
            "artifact_id": "a.md",
            "summary": "Review a.md",
        }
    )

    assert gate.calls == [("document_review", "a.md", "Review a.md")]
    queued = engine._queue.get_nowait()
    assert "Review a.md" in queued["text"]
    assert "agree" in queued["text"]


async def test_resume_pending_prompt_approval_feedback_includes_feedback_text(
    tmp_path: Path,
) -> None:
    gate = _FakeGate(action="feedback", feedback="needs more detail")
    engine, _t, _s, _g = _make_engine(tmp_path, gate=gate)

    await engine._resume_pending_prompt(
        {"kind": "approval", "gate_type": "document_review", "summary": "Review x"}
    )

    queued = engine._queue.get_nowait()
    assert "needs more detail" in queued["text"]


async def test_resume_pending_prompt_unknown_kind_clears_pending(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine._resume_pending_prompt({"kind": "legacy_question"})

    assert engine._queue.empty()
    assert transient.pending_prompt is None


async def test_resume_pending_prompt_gate_failure_is_swallowed(tmp_path: Path) -> None:
    class _BoomGate(_FakeGate):
        async def fire_approval(self, *a, **k):
            raise RuntimeError("client disconnected")

    engine, _t, _s, _g = _make_engine(tmp_path, gate=_BoomGate())

    await engine._resume_pending_prompt({"kind": "approval", "summary": "x"})

    assert engine._queue.empty()


# ---------------------------------------------------------------------------
# stop()
# ---------------------------------------------------------------------------


async def test_stop_when_not_running_just_resets_phase(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    try:
        await engine.start("s1", resumed=False)
        await engine.stop()
        assert engine._session.phase == "stopped"
        assert engine._session.agent is None
        assert engine._worker is not None
    finally:
        await _cancel_worker(engine)


async def test_stop_while_running_persists_interrupted_turn(tmp_path: Path) -> None:
    from kodo.llms import Message

    engine, transient, _s, _g = _make_engine(tmp_path)
    try:
        await engine.start("s1", resumed=False)
        engine._session.phase = "running"
        engine._session.agent = "kodo_guide"
        engine._main_messages = [Message(role="user", content="go")]

        await engine.stop()

        assert engine._session.phase == "stopped"
        assert any("interrupted" in str(m.content) for m in engine._main_messages)
    finally:
        await _cancel_worker(engine)


async def test_stop_while_in_subsession_closes_it_and_tags_correct_top_agent(
    tmp_path: Path,
) -> None:
    """Stop mid-subsession must not leave it open forever (the bug: neither
    `_close_subsession` nor `_drive_subsession` ever runs to completion when
    the worker task is cancelled, so nothing else closes it out — see
    `_abort_active_subsession`), and must not mistag the interrupted-turn
    notice with the sub-agent's own name (`_drive_subsession` overwrites
    `session.agent` and never restores it before a Stop can land)."""
    from kodo.llms import Message

    engine, transient, sink, _g = _make_engine(tmp_path)
    try:
        await engine.start("s1", resumed=False)
        # Simulate: the guide's turn flushed a dangling run_subagent tool_use
        # to disk (tagged top_agent="kodo_guide") before dispatch, then
        # _open_subsession/_drive_subsession took over -- overwriting
        # session.agent to the sub-agent's own name, exactly as the real
        # _drive_subsession does, and leaving active_subsession set (the
        # sequential _drive_subsession -> _close_subsession await in
        # _spawn_subagent never got to run).
        dangling = Message(
            role="assistant",
            content=[{"type": "tool_use", "id": "tu_1", "name": "run_subagent", "input": {}}],
        )
        engine._main_messages = [Message(role="user", content="go"), dangling]
        transient.append_message("assistant", dangling.content, top_agent="kodo_guide")
        transient.update(
            active_subsession={
                "subsession_id": "sub1",
                "agent": "kodo_investigator",
                "display_name": "Investigator",
                "parent_display_name": "Guide",
            }
        )
        engine._session.phase = "running"
        engine._session.agent = "kodo_investigator"

        await engine.stop()

        assert engine._session.phase == "stopped"
        assert transient.active_subsession is None

        stopped_notices = [
            line for line in transient.read_session_lines() if line.get("kind") == "stopped_notice"
        ]
        assert stopped_notices
        # Tagged with the true top-level entry agent recovered via
        # _last_top_agent(), not "kodo_investigator" (session.agent's stale
        # value while a subsession is active).
        assert stopped_notices[-1]["top_agent"] == "kodo_guide"

        ended = [env for env in sink.sent if env.payload.get("type") == "subsession.ended"]
        assert ended
        assert ended[-1].payload["subsession_id"] == "sub1"
        assert ended[-1].payload["failed"] is True
    finally:
        await _cancel_worker(engine)


# ---------------------------------------------------------------------------
# handle_prompt_submit / mode + control setters
# ---------------------------------------------------------------------------


async def test_handle_prompt_submit_parses_attachments_and_enqueues(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.handle_prompt_submit("hello world", "req-1")

    queued = engine._queue.get_nowait()
    assert queued == {"text": "hello world", "attachments": [], "request_id": "req-1"}
    assert transient.last_prompt == "hello world"


async def test_handle_mode_set_updates_session_and_persists(tmp_path: Path) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.handle_mode_set(True)

    assert engine._session.autonomous is True
    assert transient.autonomous is True
    assert any(e.payload.get("type") == "state" for e in sink.sent)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        # Agent names round-trip.
        ("kodo_problem_solver", "kodo_problem_solver"),
        ("kodo_guide", "kodo_guide"),
        # The pre-``kodo_`` vocabulary resolves to nothing now — aliases went
        # with the rename — so an old value is simply unrecognized and lands on
        # the default like any other unknown name.
        ("problem_solving", "kodo_problem_solver"),
        ("guided", "kodo_problem_solver"),
        # Anything unrecognized lands on the registry's declared default.
        ("bogus", "kodo_problem_solver"),
        ("", "kodo_problem_solver"),
    ],
)
async def test_handle_agent_set_resolves_and_stores_the_agent_name(
    tmp_path: Path, mode: str, expected: str
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.handle_agent_set(mode)

    assert engine._session.top_agent == expected
    assert transient.top_agent == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("review_all", "review_all"),
        ("allow_all", "allow_all"),
        ("smart", "smart"),
        ("garbage", "smart"),
    ],
)
async def test_handle_edit_control_set_normalizes(
    tmp_path: Path, value: str, expected: str
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.handle_edit_control_set(value)

    assert engine._session.edit_control == expected
    assert transient.edit_control == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("defensive", "defensive"),
        ("permissive", "permissive"),
        ("smart", "smart"),
        ("garbage", "smart"),
    ],
)
async def test_handle_command_control_set_normalizes(
    tmp_path: Path, value: str, expected: str
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.handle_command_control_set(value)

    assert engine._session.command_control == expected
    assert transient.command_control == expected


# ---------------------------------------------------------------------------
# add_security_rule (doc/SECURITY_RULES_PLAN.md §2.4)
# ---------------------------------------------------------------------------


async def test_add_security_rule_session_scope_updates_session_and_transient(
    tmp_path: Path,
) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.add_security_rule("session", "git", "push")

    assert engine._session.security_rules == frozenset({("git", "push")})
    assert transient.security_rules == frozenset({("git", "push")})
    assert sink.sent[-1].payload == {
        "type": "security.rule_added",
        "scope": "session",
        "executable": "git",
        "subcommand": "push",
    }


async def test_add_security_rule_session_scope_survives_resume(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)
    await engine.add_security_rule("session", "npm", "publish")

    # A fresh engine resuming the same session id should see the same rule.
    engine2, transient2, _s2, _g2 = _make_engine(tmp_path)
    transient2.attach_session("s1", resumed=True)
    engine2._session.security_rules = transient2.security_rules

    assert engine2._session.security_rules == frozenset({("npm", "publish")})


async def test_add_security_rule_global_scope_does_not_touch_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "real-home"))
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.add_security_rule("global", "docker", "run")

    assert engine._session.security_rules == frozenset()
    assert transient.security_rules == frozenset()
    from kodo.security import global_rules

    assert ("docker", "run") in global_rules()


async def test_add_security_rule_unknown_scope_is_a_noop(tmp_path: Path) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.add_security_rule("bogus", "git", "push")

    assert engine._session.security_rules == frozenset()
    assert transient.security_rules == frozenset()
    assert sink.sent == []


# ---------------------------------------------------------------------------
# add_security_path_rule (doc/SECURITY_RULES_PLAN.md §2.7)
# ---------------------------------------------------------------------------


async def test_add_security_path_rule_session_scope_updates_session_and_transient(
    tmp_path: Path,
) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.add_security_path_rule("session", "cat", "/etc/hosts")

    assert engine._session.security_path_rules == frozenset({("cat", "/etc/hosts")})
    assert transient.security_path_rules == frozenset({("cat", "/etc/hosts")})
    assert sink.sent[-1].payload == {
        "type": "security.rule_added",
        "scope": "session",
        "executable": "cat",
        "subcommand": "/etc/hosts",
    }


async def test_add_security_path_rule_session_scope_survives_resume(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)
    await engine.add_security_path_rule("session", "cd", "/outside/path")

    # A fresh engine resuming the same session id should see the same rule.
    engine2, transient2, _s2, _g2 = _make_engine(tmp_path)
    transient2.attach_session("s1", resumed=True)
    engine2._session.security_path_rules = transient2.security_path_rules

    assert engine2._session.security_path_rules == frozenset({("cd", "/outside/path")})


async def test_add_security_path_rule_global_scope_does_not_touch_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "real-home"))
    engine, transient, _s, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.add_security_path_rule("global", "cat", "/etc/hosts")

    assert engine._session.security_path_rules == frozenset()
    assert transient.security_path_rules == frozenset()
    from kodo.security import global_path_rules

    assert ("cat", "/etc/hosts") in global_path_rules()


async def test_add_security_path_rule_unknown_scope_is_a_noop(tmp_path: Path) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)

    await engine.add_security_path_rule("bogus", "cat", "/etc/hosts")

    assert engine._session.security_path_rules == frozenset()
    assert transient.security_path_rules == frozenset()
    assert sink.sent == []


# ---------------------------------------------------------------------------
# thinking_level: _current_base_llm / handle_thinking_level_set / start() seeding
# ---------------------------------------------------------------------------

# Real hardcoded registry entries (kodo.llms.local_registry) covering both
# thinking families plus a non-thinking model, so _current_base_llm() resolves
# a genuine base_llm without mocking the registry.
_QWEN_MODEL = "unsloth-qwen36-27b-q4-k-xl"  # base_llm=Qwen36-27B, 6 tiers
_GPT_OSS_MODEL = "unsloth-gpt-oss-20b-q4-k-xl"  # base_llm=GPT-OSS-20B, 3 tiers
_NO_THINKING_MODEL = "unsloth-qwen3-coder-next-80b-q4-k-xl"  # base_llm has no family


def test_current_base_llm_resolves_local_model(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _QWEN_MODEL}}
    )
    assert engine._current_base_llm() == "Qwen36-27B"


def test_current_base_llm_is_the_vendor_key_for_cloud_mode(tmp_path: Path) -> None:
    """Every cloud vendor has a thinking family, keyed by its own vendor key as
    a synthetic base_llm (doc/LLM_REGISTRY.md §4.5a)."""
    engine, _t, _s, _g = _make_engine(
        tmp_path, settings={"mode": "cloud", "active_cloud_vendor": "anthropic"}
    )
    assert engine._current_base_llm() == "anthropic"


def test_current_base_llm_empty_for_cloud_vendor_without_a_family(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(
        tmp_path, settings={"mode": "cloud", "active_cloud_vendor": "not-a-vendor"}
    )
    assert engine._current_base_llm() == ""


def test_current_base_llm_empty_for_non_thinking_local_model(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _NO_THINKING_MODEL}}
    )
    assert engine._current_base_llm() == "Qwen3-Coder-Next-80B"


def test_current_base_llm_openrouter_returns_synthetic_identity(tmp_path: Path) -> None:
    """Cloud vendors reuse the base_llm-keyed machinery every local model
    already goes through, via a synthetic identity that is just the vendor key
    (not a real local registry entry) -- doc/LLM_REGISTRY.md §3a/§4.5a."""
    engine, _t, _s, _g = _make_engine(
        tmp_path, settings={"mode": "cloud", "active_cloud_vendor": "openrouter"}
    )
    assert engine._current_base_llm() == "openrouter"


async def test_start_fresh_cloud_session_seeds_the_vendors_own_default_tier(
    tmp_path: Path,
) -> None:
    """Each vendor's default is its own API default, read off the family table
    rather than a shared constant -- an untouched session must reproduce the
    behavior the plugin had before the control existed."""
    for vendor, entry in CLOUD_THINKING_FAMILIES.items():
        engine, transient, _s, _g = _make_engine(
            tmp_path, settings={"mode": "cloud", "active_cloud_vendor": vendor}
        )
        try:
            await engine.start(f"session-{vendor}", resumed=False)
            assert engine._session.thinking_level == entry.default, vendor
            assert transient.thinking_level == entry.default, vendor
        finally:
            await _cancel_worker(engine)


async def test_handle_thinking_level_set_accepts_every_tier_its_vendor_advertises(
    tmp_path: Path,
) -> None:
    """The client only ever sends a tier from the `thinking_families` payload,
    so every advertised tier must be accepted -- and nothing else."""
    for vendor, entry in CLOUD_THINKING_FAMILIES.items():
        engine, _t, _s, _g = _make_engine(
            tmp_path, settings={"mode": "cloud", "active_cloud_vendor": vendor}
        )
        for tier in entry.tiers:
            assert await engine.handle_thinking_level_set(tier), (vendor, tier)
            assert engine._session.thinking_level == tier
        assert not await engine.handle_thinking_level_set("not-a-tier"), vendor


async def test_switching_cloud_vendor_resets_the_tier_to_the_new_vendors_default(
    tmp_path: Path,
) -> None:
    """Vendor tier sets genuinely differ (Kimi has no "medium", Google no
    "max"), so a vendor switch must re-derive rather than carry a tier over."""
    settings: dict[str, object] = {"mode": "cloud", "active_cloud_vendor": "google"}
    engine, _t, _s, _g = _make_engine(tmp_path, settings=settings)
    try:
        await engine.start("session-1", resumed=False)
        assert engine._session.thinking_level == "medium"

        settings["active_cloud_vendor"] = "kimi"
        await engine._sync_thinking_level_to_model()
        assert engine._session.thinking_level == "max"
    finally:
        await _cancel_worker(engine)


async def test_start_fresh_session_seeds_thinking_level_from_family_default(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _GPT_OSS_MODEL}}
    )
    try:
        await engine.start("session-1", resumed=False)
        assert engine._session.thinking_level == "medium"
        assert transient.thinking_level == "medium"
    finally:
        await _cancel_worker(engine)


async def test_start_fresh_session_thinking_level_empty_for_non_thinking_model(
    tmp_path: Path,
) -> None:
    engine, _transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _NO_THINKING_MODEL}}
    )
    try:
        await engine.start("session-1", resumed=False)
        assert engine._session.thinking_level == ""
    finally:
        await _cancel_worker(engine)


async def test_start_resumed_session_restores_valid_persisted_thinking_level(
    tmp_path: Path,
) -> None:
    kodo_dir = tmp_path / "home"
    seed_transient = TransientStore(kodo_dir)
    seed_transient.attach_session("session-2", resumed=False)
    seed_transient.update(thinking_level="huge")

    engine, _transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _QWEN_MODEL}}
    )
    try:
        await engine.start("session-2", resumed=True)
        assert engine._session.thinking_level == "huge"
    finally:
        await _cancel_worker(engine)


async def test_start_resumed_session_re_derives_thinking_level_if_model_changed(
    tmp_path: Path,
) -> None:
    # Persisted tier "huge" is invalid for GPT-OSS's 3-tier scale — simulates
    # the active model having changed to a different family while the session
    # was closed. Resume must self-heal to the new family's default rather
    # than carrying over a meaningless value.
    kodo_dir = tmp_path / "home"
    seed_transient = TransientStore(kodo_dir)
    seed_transient.attach_session("session-3", resumed=False)
    seed_transient.update(thinking_level="huge")

    engine, _transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _GPT_OSS_MODEL}}
    )
    try:
        await engine.start("session-3", resumed=True)
        assert engine._session.thinking_level == "medium"
    finally:
        await _cancel_worker(engine)


async def test_handle_thinking_level_set_accepts_valid_tier(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _QWEN_MODEL}}
    )
    transient.attach_session("s1", resumed=False)

    ok = await engine.handle_thinking_level_set("high")

    assert ok is True
    assert engine._session.thinking_level == "high"
    assert transient.thinking_level == "high"


async def test_handle_thinking_level_set_rejects_invalid_tier(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _GPT_OSS_MODEL}}
    )
    transient.attach_session("s1", resumed=False)
    engine._session.thinking_level = "medium"

    # "unlimited" is a Qwen-family tier, not valid for GPT-OSS's 3-tier scale.
    ok = await engine.handle_thinking_level_set("unlimited")

    assert ok is False
    assert engine._session.thinking_level == "medium"


async def test_handle_thinking_level_set_rejects_nonempty_for_non_thinking_model(
    tmp_path: Path,
) -> None:
    engine, _transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _NO_THINKING_MODEL}}
    )
    ok = await engine.handle_thinking_level_set("medium")
    assert ok is False


async def test_handle_thinking_level_set_accepts_empty_for_non_thinking_model(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "local", "models": {"local": _NO_THINKING_MODEL}}
    )
    transient.attach_session("s1", resumed=False)
    ok = await engine.handle_thinking_level_set("")
    assert ok is True
    assert engine._session.thinking_level == ""


async def test_start_fresh_session_seeds_thinking_level_for_openrouter(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "cloud", "active_cloud_vendor": "openrouter"}
    )
    try:
        await engine.start("session-1", resumed=False)
        assert engine._session.thinking_level == "medium"
        assert transient.thinking_level == "medium"
    finally:
        await _cancel_worker(engine)


async def test_handle_thinking_level_set_accepts_valid_tier_for_openrouter(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "cloud", "active_cloud_vendor": "openrouter"}
    )
    transient.attach_session("s1", resumed=False)

    ok = await engine.handle_thinking_level_set("max")

    assert ok is True
    assert engine._session.thinking_level == "max"
    assert transient.thinking_level == "max"


async def test_handle_thinking_level_set_rejects_invalid_tier_for_openrouter(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(
        tmp_path, settings={"mode": "cloud", "active_cloud_vendor": "openrouter"}
    )
    transient.attach_session("s1", resumed=False)
    engine._session.thinking_level = "medium"

    # "unlimited" is a local Qwen-family tier, not valid for OpenRouter's
    # own low/medium/high/max scale.
    ok = await engine.handle_thinking_level_set("unlimited")

    assert ok is False
    assert engine._session.thinking_level == "medium"


def test_freeze_effective_modes_snapshots_both_toggles(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session.autonomous = True
    engine._session.top_agent = "problem_solving"

    engine._freeze_effective_modes()

    assert engine._session.effective_autonomous is True
    assert engine._session.effective_top_agent == "problem_solving"


# ---------------------------------------------------------------------------
# handle_compact_now / handle_config_changed
# ---------------------------------------------------------------------------


async def test_handle_compact_now_enqueues_compact_task(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    await engine.handle_compact_now()
    assert engine._queue.get_nowait() == {"kind": "compact"}


async def test_handle_config_changed_enqueues_config_changed_task(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    await engine.handle_config_changed()
    assert engine._queue.get_nowait() == {"kind": "config_changed"}


# ---------------------------------------------------------------------------
# Checkpoint handlers (forwarded to the coordinator)
# ---------------------------------------------------------------------------


async def test_checkpoint_handlers_forward_to_coordinator(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    calls: list[tuple[str, tuple]] = []

    class _FakeCoordinator:
        async def undo(self, root, sha, resolution=None):
            calls.append(("undo", (root, sha, resolution)))
            return CheckpointState()

        async def redo(self, root, sha, resolution=None):
            calls.append(("redo", (root, sha, resolution)))
            return CheckpointState()

        async def rollback(self, root, sha, resolution=None):
            calls.append(("rollback", (root, sha, resolution)))
            return CheckpointState()

        async def roll_forward(self, root, sha, resolution=None):
            calls.append(("roll_forward", (root, sha, resolution)))
            return CheckpointState()

        async def state_for(self, root):
            calls.append(("state_for", (root,)))
            return CheckpointState()

    engine._checkpoints = _FakeCoordinator()

    await engine.handle_checkpoint_undo("root1", "sha1")
    await engine.handle_checkpoint_redo("root1", "sha2", "stash")
    await engine.handle_checkpoint_rollback("root1", "sha3")
    await engine.handle_checkpoint_roll_forward("root1", "sha4")
    await engine.handle_checkpoint_list("root1")

    assert [c[0] for c in calls] == ["undo", "redo", "rollback", "roll_forward", "state_for"]
    assert calls[1][1] == ("root1", "sha2", "stash")


# ---------------------------------------------------------------------------
# _root_paths
# ---------------------------------------------------------------------------


def test_root_paths_guided_mode_reports_workspace_folders(tmp_path: Path) -> None:
    """Mode-agnostic since the multi-project rework: Guided reads the same
    live workspace-folder map Problem Solver always has, not a singular
    bound-project field (which no longer exists)."""
    folder = tmp_path / "a"
    folder.mkdir()
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "guided"
    engine._session_workspace.set_folders({"a": folder})

    paths = engine._root_paths()

    assert len(paths) == 1
    assert paths[0].name == "a"
    assert paths[0].path == str(folder.resolve())


def test_root_paths_problem_solving_reports_workspace_folders(tmp_path: Path) -> None:
    folder = tmp_path / "a"
    folder.mkdir()
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    engine._session_workspace.set_folders({"a": folder})

    paths = engine._root_paths()

    assert len(paths) == 1
    assert paths[0].name == "a"


def test_root_paths_empty_when_no_folders(tmp_path: Path) -> None:
    """No fallback to physical_root: a homeless session reports zero roots,
    so ``RootMirrorManager`` never gets handed a root to mirror (doc: the
    checkpoint jail-escape fix — physical_root must never leak in here)."""
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)
    engine._session.top_agent = "problem_solving"

    paths = engine._root_paths()

    assert paths == ()


async def test_root_paths_problem_solving_falls_back_to_bound_dirs_when_no_folders_pushed(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    folder = tmp_path / "a"
    folder.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"a": str(folder)})
    transient.lock_workspace_path(str(folder.resolve()))

    # Window closes the folder entirely — disconnected, but locked.
    await engine.handle_workspace_folders("", {})

    paths = engine._root_paths()
    assert len(paths) == 1
    assert paths[0].name == "a"
    assert paths[0].path == str(folder.resolve())


async def test_root_paths_problem_solving_falls_back_to_bound_dirs_when_live_folders_incompatible(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    folder = tmp_path / "a"
    other = tmp_path / "other"
    folder.mkdir()
    other.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"a": str(folder)})
    transient.lock_workspace_path(str(folder.resolve()))

    # Window switches to an unrelated folder — live folders are non-empty but
    # don't include the bound one.
    await engine.handle_workspace_folders(str(tmp_path), {"other": str(other)})

    paths = engine._root_paths()
    assert len(paths) == 1
    assert paths[0].name == "a"
    assert paths[0].path == str(folder.resolve())


async def test_root_paths_problem_solving_reports_full_live_set_when_connected_and_locked(
    tmp_path: Path,
) -> None:
    """A *compatible* (not just exact-match) live workspace reports every
    open folder, not just the locked subset — regression guard for normal
    connected behaviour."""
    engine, transient, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"a": str(a), "b": str(b)})
    transient.lock_workspace_path(str(a.resolve()))

    paths = engine._root_paths()
    assert {p.name for p in paths} == {"a", "b"}


# ---------------------------------------------------------------------------
# _util_paths
# ---------------------------------------------------------------------------


def test_util_paths_empty_when_nothing_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_core, "kodo_user_dir", lambda: tmp_path / "home")
    engine, _t, _s, _g = _make_engine(tmp_path)
    assert engine._util_paths() == {}


def test_util_paths_includes_found_utils(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_find_util(kodo_dir, name):
        if name == "fd":
            return SimpleNamespace(path=Path("/opt/fd"))
        return None

    monkeypatch.setattr(_core, "find_util", _fake_find_util)
    assert WorkflowEngine._util_paths() == {"fd": Path("/opt/fd")}


# ---------------------------------------------------------------------------
# _make_resolver
# ---------------------------------------------------------------------------


def test_make_resolver_guided_mode_uses_logical_resolver(tmp_path: Path) -> None:
    """Mode-agnostic since the multi-project rework: Guided shares Problem
    Solver's LogicalPathResolver — there is no separate project-confined
    resolver anymore."""
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "guided"

    resolver = engine._make_resolver("sess-1")
    from kodo.tools import LogicalPathResolver

    assert isinstance(resolver, LogicalPathResolver)


def test_make_resolver_problem_solving_uses_logical_resolver(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"

    resolver = engine._make_resolver("sess-1")
    from kodo.tools import LogicalPathResolver

    assert isinstance(resolver, LogicalPathResolver)


def test_make_resolver_logical_resolver_tracks_folders_added_after_construction(
    tmp_path: Path,
) -> None:
    """A resolver built at the start of a turn must still see a project bound
    *after* it was constructed — e.g. by ``scaffold_new_project`` mid-turn, or
    by the user adding a folder to the VS Code window directly (both funnel
    into ``SessionWorkspace.set_folders``). Regression test: the resolver used
    to snapshot the folder map at construction time, so a project bound later
    in the same turn was invisible to it until the *next* turn rebuilt it."""
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    resolver = engine._make_resolver("sess-1")

    project_root = tmp_path / "proj"
    project_root.mkdir()
    with pytest.raises(PermissionError):
        resolver.resolve("proj/foo.py")

    engine._session_workspace.set_folders({"proj": project_root})

    assert resolver.resolve("proj/foo.py") == (project_root / "foo.py").resolve()


async def test_make_resolver_problem_solving_disconnected_confines_to_bound_dirs(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    bound = tmp_path / "bound"
    bound.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"bound": str(bound)})
    transient.lock_workspace_path(str(bound.resolve()))
    # Disconnect: window closes the folder.
    await engine.handle_workspace_folders("", {})

    resolver = engine._make_resolver("sess-1")
    assert resolver.resolve("bound/foo.py") == (bound / "foo.py").resolve()
    # A logical path under a name outside the bound-dirs map is rejected —
    # Problem Solver's resolver only confines *relative* logical paths (an
    # absolute path is always taken as-is, by existing, unrelated design).
    with pytest.raises(PermissionError):
        resolver.resolve("unbound-name/foo.py")


async def test_make_resolver_problem_solving_disconnected_default_cwd_is_first_bound_dir(
    tmp_path: Path,
) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"a": str(a), "b": str(b)})
    transient.lock_workspace_path(str(a.resolve()))
    transient.lock_workspace_path(str(b.resolve()))
    # Disconnect via an empty push.
    await engine.handle_workspace_folders("", {})

    resolver = engine._make_resolver("sess-1")
    # First bound directory, in `workspace_folders`' insertion order — never
    # the live `_session_workspace.physical_root`, which an empty push leaves
    # unchanged (still `tmp_path`, not either bound directory).
    assert resolver.default_cwd == a.resolve()
    assert engine._session_workspace.physical_root == tmp_path.resolve()


# ---------------------------------------------------------------------------
# _run_rollback
# ---------------------------------------------------------------------------


async def test_run_rollback_resets_session_state(tmp_path: Path) -> None:
    from kodo.llms import Message

    project_root = tmp_path / "proj"
    _make_project(project_root)
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._main_messages = [Message(role="user", content="stale")]
    engine._replay_subsessions = [{"subsession_id": "x"}]

    rollback_calls = []

    class _FakeMirrors:
        def set_roots(self, roots) -> None:
            pass

        async def rollback(self, root, sha):
            rollback_calls.append((root, sha))

    engine._checkpoints._mirrors = _FakeMirrors()

    await engine._run_rollback(str(project_root.resolve()), "deadbeef")

    assert rollback_calls == [(str(project_root.resolve()), "deadbeef")]
    assert engine._main_messages == []
    assert engine._replay_subsessions is None


# ---------------------------------------------------------------------------
# _finalize_work_product
# ---------------------------------------------------------------------------


def _work_product(paths: list[str], agent: str = "kodo_architect") -> WorkProduct:
    return WorkProduct(
        id=f"proj/{agent}",
        project="proj",
        agent=agent,
        responsibility_code="",
        paths=tuple(paths),
    )


def _author(
    name: str = "kodo_architect", *, user_review: bool = True, critic: str = "kodo_architect_critic"
) -> SubAgent:
    """A minimal loaded author, for the frontmatter flags finalize reads.

    ``user_review`` decides whether the approval gate fires at all, and
    ``critic`` decides whether approving also closes the backlog — both are
    read off the agent, never off engine policy, which is the whole point of
    the flag.
    """
    return SubAgent(
        name=name,
        tools=frozenset(),
        system_prompt="body",
        source_path=Path(f"subagent_{name}.md"),
        critic=critic,
        user_review=user_review,
    )


def _registry_with(agent: SubAgent) -> _FakeRegistry:
    return _FakeRegistry(known={agent.name: agent})


async def test_finalize_work_product_unresolvable_member_is_skipped(tmp_path: Path) -> None:
    project_root = tmp_path / "proj"
    _make_project(project_root)
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session_workspace.set_folders({"proj": project_root})

    # "../../etc/passwd" names no known bound root as its first segment, so
    # LogicalPathResolver rejects it outright — and with nothing resolvable
    # left, the whole finalize is a no-op rather than an error.
    await engine._finalize_work_product(_work_product(["../../etc/passwd"]))


def _seed_tracked_doc(project_root: Path, rel_path: str) -> Path:
    from kodo.guided_state import append_new_revision

    doc = project_root / rel_path
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("content", encoding="utf-8")
    append_new_revision(
        doc,
        project_root,
        commit_hash="sha-1",
        author="kodo_architect",
        tool="filesystem",
        summary="create",
        top_agent="kodo_guide",
    )
    return doc


async def test_finalize_work_product_autonomous_auto_accepts(tmp_path: Path) -> None:
    from kodo.guided_state import read_history

    project_root = tmp_path / "proj"
    _make_project(project_root)
    engine, _t, _s, gate = _make_engine(tmp_path, registry=_registry_with(_author()))
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = True
    _seed_tracked_doc(project_root, "specs/a.md")

    await engine._finalize_work_product(_work_product(["proj/specs/a.md"]))

    assert gate.calls == []
    history = read_history(project_root / "specs" / "a.md", project_root)
    assert [e["type"] for e in history] == ["new_revision", "accepted"]


async def test_finalize_work_product_interactive_agree_accepts(tmp_path: Path) -> None:
    from kodo.guided_state import read_history

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="agree")
    engine, _t, _s, _g = _make_engine(tmp_path, gate=gate, registry=_registry_with(_author()))
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "specs/a.md")

    await engine._finalize_work_product(_work_product(["proj/specs/a.md"]))

    assert len(gate.calls) == 1
    history = read_history(project_root / "specs" / "a.md", project_root)
    assert [e["type"] for e in history] == ["new_revision", "review_result", "accepted"]


async def test_finalize_work_product_settles_every_member_on_one_decision(
    tmp_path: Path,
) -> None:
    """One sign-off for the whole set. Accepting members one at a time would
    permit exactly the half-accepted, unbuildable state the unit prevents."""
    from kodo.guided_state import read_history

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="agree")
    engine, _t, _s, _g = _make_engine(tmp_path, gate=gate, registry=_registry_with(_author()))
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "src/a.py")
    _seed_tracked_doc(project_root, "src/b.py")

    await engine._finalize_work_product(_work_product(["proj/src/a.py", "proj/src/b.py"]))

    # Exactly one gate fired, and it carried both files.
    assert len(gate.calls) == 1
    assert gate.paths == [["proj/src/a.py", "proj/src/b.py"]]
    for rel in ("src/a.py", "src/b.py"):
        history = read_history(project_root / rel, project_root)
        assert [e["type"] for e in history] == ["new_revision", "review_result", "accepted"]


async def test_finalize_work_product_interactive_feedback_rejects_the_whole_set(
    tmp_path: Path,
) -> None:
    from kodo.guided_state import read_history

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="feedback", feedback="needs work")
    engine, _t, _s, _g = _make_engine(tmp_path, gate=gate, registry=_registry_with(_author()))
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "src/a.py")
    _seed_tracked_doc(project_root, "src/b.py")

    await engine._finalize_work_product(_work_product(["proj/src/a.py", "proj/src/b.py"]))

    for rel in ("src/a.py", "src/b.py"):
        history = read_history(project_root / rel, project_root)
        assert [e["type"] for e in history] == ["new_revision", "review_result"]
        assert history[-1]["comment"] == "needs work"


async def test_rejection_feedback_is_minted_as_a_finding_anchored_to_the_named_file(
    tmp_path: Path,
) -> None:
    """The user's objection reaches the author through the same get_findings
    call as every critic finding, pointing at the file they were looking at."""
    from kodo.findings import read_findings

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="feedback", feedback="wrong", artifact_path="proj/src/b.py")
    engine, transient, _s, _g = _make_engine(
        tmp_path, gate=gate, registry=_registry_with(_author())
    )
    transient.attach_session("s1", resumed=False)
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "src/a.py")
    _seed_tracked_doc(project_root, "src/b.py")
    work_product = _work_product(["proj/src/a.py", "proj/src/b.py"])

    await engine._finalize_work_product(work_product)

    findings = read_findings(engine._findings_dir(), work_product.id)
    assert len(findings) == 1
    assert findings[0]["description"] == "wrong"
    assert findings[0]["locations"] == [
        {"path": "proj/src/b.py", "first_line": None, "last_line": None, "excerpt": ""}
    ]


async def test_finalize_work_product_without_user_review_never_gates(tmp_path: Path) -> None:
    """The flag is opt-in: an author that does not declare it is accepted the
    moment nothing is outstanding, with no gate and no `review_result` — that
    entry means "the user decided", and here no user was asked."""
    from kodo.guided_state import read_history

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="agree")
    engine, _t, _s, _g = _make_engine(
        tmp_path, gate=gate, registry=_registry_with(_author(user_review=False))
    )
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "specs/a.md")

    await engine._finalize_work_product(_work_product(["proj/specs/a.md"]))

    assert gate.calls == []
    history = read_history(project_root / "specs" / "a.md", project_root)
    assert [e["type"] for e in history] == ["new_revision", "accepted"]


async def test_finalize_work_product_unknown_author_fails_open(tmp_path: Path) -> None:
    """An agent that has been renamed or removed leaves work nobody can re-run;
    accepting it beats parking it at a gate forever."""
    from kodo.guided_state import read_history

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="agree")
    engine, _t, _s, _g = _make_engine(tmp_path, gate=gate)
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "specs/a.md")

    await engine._finalize_work_product(_work_product(["proj/specs/a.md"]))

    assert gate.calls == []
    history = read_history(project_root / "specs" / "a.md", project_root)
    assert [e["type"] for e in history] == ["new_revision", "accepted"]


async def test_approval_closes_the_backlog_when_the_author_has_no_critic(
    tmp_path: Path,
) -> None:
    """With no critic there is nobody to verify a fix, so the user's approval of
    the revised work is the verification. Otherwise the finding minted by their
    own earlier rejection would stay outstanding forever."""
    from kodo.findings import read_findings, record_user_feedback

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="agree")
    engine, transient, _s, _g = _make_engine(
        tmp_path, gate=gate, registry=_registry_with(_author(critic=""))
    )
    transient.attach_session("s1", resumed=False)
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "specs/a.md")
    work_product = _work_product(["proj/specs/a.md"])
    record_user_feedback(
        engine._findings_dir(),
        work_product.id,
        "an earlier objection",
        path="proj/specs/a.md",
        project="proj",
        agent="kodo_architect",
    )

    await engine._finalize_work_product(work_product)

    findings = read_findings(engine._findings_dir(), work_product.id)
    assert [f["state"] for f in findings] == ["fixed"]


async def test_approval_leaves_the_backlog_alone_when_a_critic_exists(
    tmp_path: Path,
) -> None:
    """The engine only stands in for a missing critic. Where one exists, closing
    a finding stays its job — the user approved the set, not each fix."""
    from kodo.findings import read_findings, record_user_feedback

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="agree")
    engine, transient, _s, _g = _make_engine(
        tmp_path, gate=gate, registry=_registry_with(_author())
    )
    transient.attach_session("s1", resumed=False)
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "specs/a.md")
    work_product = _work_product(["proj/specs/a.md"])
    record_user_feedback(
        engine._findings_dir(),
        work_product.id,
        "an earlier objection",
        path="proj/specs/a.md",
        project="proj",
        agent="kodo_architect",
    )

    await engine._finalize_work_product(work_product)

    findings = read_findings(engine._findings_dir(), work_product.id)
    assert [f["state"] for f in findings] == ["outstanding"]


async def test_rejection_feedback_naming_no_member_is_left_unanchored(
    tmp_path: Path,
) -> None:
    """An objection about the set as a whole, or one naming something that is
    not a member, must not be pinned to an arbitrary file."""
    from kodo.findings import read_findings

    project_root = tmp_path / "proj"
    _make_project(project_root)
    gate = _FakeGate(action="feedback", feedback="hmm", artifact_path="proj/src/elsewhere.py")
    engine, transient, _s, _g = _make_engine(
        tmp_path, gate=gate, registry=_registry_with(_author())
    )
    transient.attach_session("s1", resumed=False)
    engine._session_workspace.set_folders({"proj": project_root})
    engine._session.effective_autonomous = False
    _seed_tracked_doc(project_root, "src/a.py")
    work_product = _work_product(["proj/src/a.py"])

    await engine._finalize_work_product(work_product)

    findings = read_findings(engine._findings_dir(), work_product.id)
    assert findings[0]["locations"] == []


# ---------------------------------------------------------------------------
# full_history
# ---------------------------------------------------------------------------


async def test_full_history_forwards_to_projector(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)

    async def _fake_full_history():
        return {
            "entries": [{"type": "user_message", "content": "hi", "attachments": []}],
            "subsessions": {},
        }

    engine._history.full_history = _fake_full_history

    history = await engine.full_history()
    assert history == {
        "entries": [{"type": "user_message", "content": "hi", "attachments": []}],
        "subsessions": {},
    }


# ---------------------------------------------------------------------------
# _disable_autonomous
# ---------------------------------------------------------------------------


async def test_disable_autonomous_clears_both_flags_and_notifies(tmp_path: Path) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path)
    transient.attach_session("s1", resumed=False)
    engine._session.autonomous = True
    engine._session.effective_autonomous = True

    await engine._disable_autonomous()

    assert engine._session.autonomous is False
    assert engine._session.effective_autonomous is False
    assert transient.autonomous is False
    revoke_events = [e for e in sink.sent if e.payload.get("type") == "autonomous.changed"]
    assert revoke_events[0].payload["autonomous"] is False


# ---------------------------------------------------------------------------
# handle_project_create / _create_project / _reserve_project_dir
# ---------------------------------------------------------------------------


async def test_create_project_with_explicit_path(tmp_path: Path) -> None:
    engine, _t, sink, _g = _make_engine(tmp_path)
    target = tmp_path / "explicit-proj"

    result = await engine.handle_project_create(name="My Project", path=str(target))

    assert result == {"path": str(target), "name": "My Project", "open_in_editor": False}
    assert (target / ".kodo" / "kodo.md").exists()
    assert "My Project" in engine._session_workspace.folders
    # Nothing asks the editor window to open it.
    assert [e for e in sink.sent if e.kind == "request"] == []


async def test_create_project_without_path_slugifies_name(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)

    result = await engine._create_project("My Cool Project")

    # The human-readable label is preserved; only the on-disk dir is slugified.
    assert result["name"] == "My Cool Project"
    assert Path(result["path"]).name == "my-cool-project"
    assert Path(result["path"]).exists()
    assert (Path(result["path"]) / ".kodo" / "kodo.md").exists()


async def test_create_project_requires_name_or_path(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    with pytest.raises(ValueError, match="requires a non-empty"):
        await engine._create_project("")


async def test_create_project_label_falls_back_to_dir_name_on_collision(tmp_path: Path) -> None:
    (tmp_path / "dup").mkdir()  # forces the reserved dir to be "dup-2"
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)
    engine._session_workspace.set_folders({"dup": tmp_path / "existing"})

    result = await engine._create_project("dup")

    # "dup" is already a folder label, so the new one falls back to its dir name.
    assert result["name"] == "dup-2"


def test_reserve_project_dir_creates_and_returns_unique_path(tmp_path: Path) -> None:
    (tmp_path / "widget").mkdir()
    result = WorkflowEngine._reserve_project_dir(tmp_path, "widget")
    assert result == tmp_path / "widget-2"
    assert result.exists()


async def test_create_project_locks_the_new_directory_immediately(tmp_path: Path) -> None:
    """Unlike every other root, a freshly created project is locked at
    creation time rather than waiting for its first real mutating-tool
    commit — so a disconnected session's own ``get_root_paths`` fallback
    sees it too."""
    engine, transient, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)

    result = await engine._create_project("My Project")

    assert str(Path(result["path"]).resolve()) in transient.workspace_locked_paths


async def test_create_project_scaffolds_and_locks_when_disconnected(tmp_path: Path) -> None:
    """A session locked+disconnected from its live workspace still gets every
    on-disk side effect of a scaffold."""
    engine, transient, sink, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    bound = tmp_path / "bound"
    bound.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"bound": str(bound)})
    transient.lock_workspace_path(str(bound.resolve()))
    # Disconnect.
    await engine.handle_workspace_folders("", {})
    sink.sent.clear()

    result = await engine.handle_project_create(name="", path=str(tmp_path / "new-proj"))

    assert (Path(result["path"]) / ".kodo" / "kodo.md").exists()
    assert str(Path(result["path"]).resolve()) in transient.workspace_locked_paths
    assert [e for e in sink.sent if e.kind == "request"] == []


# ---------------------------------------------------------------------------
# _init_project
# ---------------------------------------------------------------------------


async def test_init_project_scaffolds_empty_directory(tmp_path: Path) -> None:
    engine, _t, sink, _g = _make_engine(tmp_path)
    target = tmp_path / "existing-empty"
    target.mkdir()

    result = await engine._init_project(str(target))

    assert result == {
        "path": str(target),
        "name": "existing-empty",
        "scaffolded": True,
        "already_scaffolded": False,
        "open_in_editor": False,
    }
    assert (target / "specs").is_dir()
    assert (target / "src").is_dir()
    assert (target / "test").is_dir()
    assert (target / ".kodo" / "kodo.md").exists()
    # The checkpoint mirror was git-initialised with its baseline commit.
    assert (target / ".kodo" / "checkpoints" / ".git").exists()
    assert "existing-empty" in engine._session_workspace.folders
    assert [e for e in sink.sent if e.kind == "request"] == []


async def test_init_project_treats_dotfiles_only_as_empty(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    target = tmp_path / "existing-dotfiles-only"
    target.mkdir()
    (target / ".git").mkdir()
    (target / ".gitignore").write_text("node_modules/\n")

    result = await engine._init_project(str(target))

    assert result["scaffolded"] is True
    assert result["already_scaffolded"] is False
    assert (target / "specs").is_dir()
    assert (target / "src").is_dir()
    assert (target / "test").is_dir()


async def test_init_project_preserves_existing_content(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    target = tmp_path / "existing-with-content"
    target.mkdir()
    (target / "README.md").write_text("hello\n")

    result = await engine._init_project(str(target))

    assert result["scaffolded"] is False
    assert result["already_scaffolded"] is False
    assert not (target / "specs").exists()
    assert not (target / "src").exists()
    assert not (target / "test").exists()
    assert (target / "README.md").read_text() == "hello\n"
    assert (target / ".kodo" / "kodo.md").exists()


async def test_init_project_requires_existing_directory(tmp_path: Path) -> None:
    from kodo.project import ProjectLayoutError

    engine, _t, _s, _g = _make_engine(tmp_path)
    missing = tmp_path / "does-not-exist"

    with pytest.raises(ProjectLayoutError, match="does not exist"):
        await engine._init_project(str(missing))


async def test_init_project_is_a_noop_on_a_scaffolded_project(tmp_path: Path) -> None:
    """Pointing scaffold_new_project's ``path`` branch at an already-scaffolded
    directory is a no-op success, not an error — the tool reports
    ``already_scaffolded`` instead of raising."""
    engine, _t, _s, _g = _make_engine(tmp_path)
    target = tmp_path / "already-a-project"
    target.mkdir()
    (target / "main.py").write_text("print()\n", encoding="utf-8")
    first = await engine._init_project(str(target))
    assert first["already_scaffolded"] is False

    result = await engine._init_project(str(target))

    assert result["scaffolded"] is False
    assert result["already_scaffolded"] is True
    assert sorted(p.name for p in target.iterdir()) == [".kodo", "main.py"]


async def test_init_project_lays_out_a_folder_that_only_holds_notes(tmp_path: Path) -> None:
    """A note stored before scaffolding does not make the folder a project."""
    engine, _t, _s, _g = _make_engine(tmp_path)
    target = tmp_path / "fresh"
    note = target / ".kodo" / "notes" / "n.md"
    note.parent.mkdir(parents=True)
    note.write_text("a note", encoding="utf-8")

    result = await engine._init_project(str(target))

    assert (result["scaffolded"], result["already_scaffolded"]) == (True, False)
    assert all((target / name).is_dir() for name in ("specs", "src", "test"))
    assert note.read_text(encoding="utf-8") == "a note"


# ---------------------------------------------------------------------------
# _has_workspace
# ---------------------------------------------------------------------------


def test_has_workspace_guided_tracks_folders(tmp_path: Path) -> None:
    """Mode-agnostic since the multi-project rework: Guided tracks the same
    live workspace-folder map Problem Solver always has."""
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "guided"
    assert engine._has_workspace() is False
    engine._session_workspace.set_folders({"proj": tmp_path})
    assert engine._has_workspace() is True


def test_has_workspace_problem_solving_tracks_folders(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    assert engine._has_workspace() is False
    engine._session_workspace.set_folders({"proj": tmp_path})
    assert engine._has_workspace() is True


async def test_has_workspace_problem_solving_true_when_locked_and_disconnected(
    tmp_path: Path,
) -> None:
    """A locked session is never homeless, even with no live folders pushed —
    its bound directories stand in (unlike an unlocked session, which is
    correctly homeless with nothing pushed)."""
    engine, transient, _s, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    folder = tmp_path / "a"
    folder.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"a": str(folder)})
    transient.lock_workspace_path(str(folder.resolve()))

    await engine.handle_workspace_folders("", {})

    assert engine._has_workspace() is True


# ---------------------------------------------------------------------------
# _bootstrap_project / _bootstrap_project_autonomous / _bootstrap_project_interactive
# ---------------------------------------------------------------------------


async def test_bootstrap_project_autonomous_uses_titler_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)
    engine._session.autonomous = True
    engine._session.effective_autonomous = True
    engine._current_prompt_text = "build me a todo list app"
    home = tmp_path / "home-dir"
    monkeypatch.setattr(_core.Path, "home", staticmethod(lambda: home))

    async def _fake_generate(text: str) -> str:
        assert text == "build me a todo list app"
        return "Todo App"

    monkeypatch.setattr(_core, "generate_project_name", _fake_generate)

    result = await engine._bootstrap_project()

    assert result["name"] == "Todo App"
    assert Path(result["path"]) == home / "kodo-projects" / "todo-app"
    assert (Path(result["path"]) / ".kodo" / "kodo.md").exists()
    assert engine._session_workspace.physical_root == (home / "kodo-projects").resolve()


async def test_bootstrap_project_autonomous_falls_back_to_generic_name_on_titler_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)
    engine._session.autonomous = True
    engine._session.effective_autonomous = True
    engine._current_prompt_text = "anything"
    home = tmp_path / "home-dir"
    monkeypatch.setattr(_core.Path, "home", staticmethod(lambda: home))

    async def _fake_generate(text: str) -> None:
        return None

    monkeypatch.setattr(_core, "generate_project_name", _fake_generate)

    result = await engine._bootstrap_project()

    assert result["name"] == "project"
    assert Path(result["path"]) == home / "kodo-projects" / "project"


async def test_bootstrap_project_autonomous_prefers_agent_supplied_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent-supplied ``name`` is used as-is; the titler is never consulted."""
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)
    engine._session.autonomous = True
    engine._session.effective_autonomous = True
    home = tmp_path / "home-dir"
    monkeypatch.setattr(_core.Path, "home", staticmethod(lambda: home))

    async def _fake_generate(text: str) -> str:
        raise AssertionError("titler should not be consulted when name is given")

    monkeypatch.setattr(_core, "generate_project_name", _fake_generate)

    result = await engine._bootstrap_project("Tic Tac Toe")

    assert result["name"] == "Tic Tac Toe"
    assert Path(result["path"]) == home / "kodo-projects" / "tic-tac-toe"


async def test_bootstrap_project_interactive_creates_named_subdir_under_picked_folder(
    tmp_path: Path,
) -> None:
    class _FolderGate(_FakeGate):
        async def fire_choose_project_folder(self):  # noqa: ANN201
            from kodo.runtime._gates import ChooseFolderResponse

            return ChooseFolderResponse(path=str(tmp_path / "picked"))

    engine, _t, _s, _g = _make_engine(tmp_path, gate=_FolderGate())
    engine._session.autonomous = False
    engine._session.effective_autonomous = False

    result = await engine._bootstrap_project("Tic Tac Toe")

    assert result["path"] == str(tmp_path / "picked" / "tic-tac-toe")
    assert (tmp_path / "picked" / "tic-tac-toe" / ".kodo" / "kodo.md").exists()
    # The picked folder itself is never scaffolded as a project — only used
    # as the parent (Reading 2: sibling projects, never nested).
    assert not (tmp_path / "picked" / ".kodo").exists()
    assert engine._session_workspace.physical_root == (tmp_path / "picked").resolve()


async def test_bootstrap_project_interactive_cancelled_returns_error(tmp_path: Path) -> None:
    class _FolderGate(_FakeGate):
        async def fire_choose_project_folder(self):  # noqa: ANN201
            from kodo.runtime._gates import ChooseFolderResponse

            return ChooseFolderResponse(path="", error="cancelled")

    engine, _t, _s, _g = _make_engine(tmp_path, gate=_FolderGate())
    engine._session.autonomous = False
    engine._session.effective_autonomous = False

    result = await engine._bootstrap_project()

    assert result == {"error": "cancelled"}


# ---------------------------------------------------------------------------
# Scaffolding never touches the editor window: working directory + roots
# ---------------------------------------------------------------------------


def _last_state(sink: _FakeSink) -> dict[str, object]:
    states = [e for e in sink.sent if e.payload.get("type") == "state"]
    assert states, "no state event was emitted"
    return states[-1].payload


async def test_create_project_becomes_the_working_directory(tmp_path: Path) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path, physical_root=tmp_path)

    result = await engine._create_project("My Project")

    state = _last_state(sink)
    assert state["working_dir"] == result["path"]
    assert state["working_dir_name"] == "My Project"
    assert (transient.working_dir, transient.working_dir_name) == (result["path"], "My Project")
    assert [e for e in sink.sent if e.kind == "request"] == []


async def test_init_project_becomes_the_working_directory(tmp_path: Path) -> None:
    engine, _t, sink, _g = _make_engine(tmp_path)
    target = tmp_path / "existing"
    target.mkdir()

    await engine._init_project(str(target))

    assert _last_state(sink)["working_dir"] == str(target)
    assert _last_state(sink)["working_dir_name"] == "existing"


async def test_working_dir_is_the_first_root_before_any_scaffold(tmp_path: Path) -> None:
    engine, _t, sink, _g = _make_engine(tmp_path)
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()

    await engine.handle_workspace_folders(
        str(tmp_path), {"first": str(first), "second": str(second)}
    )

    state = _last_state(sink)
    assert (state["working_dir"], state["working_dir_name"]) == (str(first), "first")


async def test_working_dir_is_empty_without_roots(tmp_path: Path) -> None:
    engine, _t, sink, _g = _make_engine(tmp_path)

    await engine.handle_workspace_folders("", {})

    state = _last_state(sink)
    assert (state["working_dir"], state["working_dir_name"]) == ("", "")


async def test_working_dir_survives_a_later_folder_push(tmp_path: Path) -> None:
    engine, _t, sink, _g = _make_engine(tmp_path, physical_root=tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    result = await engine._create_project("My Project")

    await engine.handle_workspace_folders(str(tmp_path), {"other": str(other)})

    assert _last_state(sink)["working_dir"] == result["path"]


async def test_unopened_project_survives_a_push_from_a_window_without_it(tmp_path: Path) -> None:
    """The window never added the scaffolded project, so its pushes do not
    carry it; the agent must keep both the window's folders and the project."""
    engine, _t, _s, _g = _make_engine(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"other": str(other)})
    result = await engine._create_project("My Project")

    await engine.handle_workspace_folders(str(tmp_path), {"other": str(other)})

    assert engine._session.workspace_connected is True
    assert {rp.path for rp in engine._root_paths()} == {str(other), result["path"]}


async def test_project_opened_in_the_window_is_no_longer_held_for_it(tmp_path: Path) -> None:
    """Once a push includes the project, the window owns it: a later push that
    drops it again (the user closed the folder) is the ordinary locked-folder-
    missing case."""
    engine, _t, _s, _g = _make_engine(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"other": str(other)})
    result = await engine._create_project("My Project")
    await engine.handle_workspace_folders(
        str(tmp_path), {"other": str(other), "My Project": str(result["path"])}
    )

    await engine.handle_workspace_folders(str(tmp_path), {"other": str(other)})

    assert engine._session.workspace_connected is False


async def test_scaffold_into_a_folderless_window_keeps_a_usable_root(tmp_path: Path) -> None:
    """A window with no folders has never pushed a physical root, so nothing is
    remembered. The scaffold itself must remember the root and the folder, or
    the now-locked session would read as disconnected with no bound roots."""
    engine, transient, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)

    result = await engine._create_project("My Project")

    assert engine._is_workspace_connected() is True
    assert [rp.path for rp in engine._root_paths()] == [result["path"]]
    assert result["path"] in transient.workspace_folders.values()

    # The folder-less window reconnects and pushes its (still empty) shape.
    await engine.handle_workspace_folders("", {})

    assert engine._session.workspace_connected is True
    assert [rp.path for rp in engine._root_paths()] == [result["path"]]


async def test_handle_project_create_with_parent_places_the_project_under_it(
    tmp_path: Path,
) -> None:
    """The Create Project command in a window with no workspace sends the
    folder the user picked as ``parent``."""
    engine, _t, sink, _g = _make_engine(tmp_path, physical_root=tmp_path / "elsewhere")
    parent = tmp_path / "picked"
    parent.mkdir()

    result = await engine.handle_project_create(name="My App", parent=str(parent))

    assert Path(str(result["path"])) == parent / "my-app"
    assert (parent / "my-app" / ".kodo" / "kodo.md").exists()
    assert _last_state(sink)["working_dir"] == result["path"]


async def test_handle_project_create_rejects_a_relative_parent(tmp_path: Path) -> None:
    from kodo.project import ProjectLayoutError

    engine, _t, _s, _g = _make_engine(tmp_path)

    with pytest.raises(ProjectLayoutError, match="absolute"):
        await engine.handle_project_create(name="My App", parent="relative/dir")


async def test_unopened_project_is_relabelled_when_the_window_takes_its_label(
    tmp_path: Path,
) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)
    result = await engine._create_project("My Project")
    other = tmp_path / "other"
    other.mkdir()

    await engine.handle_workspace_folders(str(tmp_path), {"My Project": str(other)})

    assert engine._session_workspace.folders == {
        "My Project": other,
        "My Project (2)": Path(str(result["path"])),
    }


async def test_handle_project_create_without_any_folder_is_refused(tmp_path: Path) -> None:
    from kodo.project import ProjectLayoutError

    engine, _t, _s, _g = _make_engine(tmp_path)
    engine._session_workspace = SessionWorkspace()

    with pytest.raises(ProjectLayoutError, match="no folder"):
        await engine.handle_project_create(name="My App")


async def test_init_project_reports_an_already_open_folder_as_open_in_editor(
    tmp_path: Path,
) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    target = tmp_path / "already-open"
    target.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"already-open": str(target)})

    result = await engine._init_project(str(target))

    assert result["open_in_editor"] is True


async def test_rescaffolding_an_unopened_project_is_not_open_in_editor(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path, physical_root=tmp_path)
    created = await engine._create_project("My Project")

    again = await engine._init_project(str(created["path"]))

    assert again["open_in_editor"] is False
    assert again["name"] == "My Project"


async def test_init_project_keeps_an_already_registered_folder_label(tmp_path: Path) -> None:
    engine, _t, _s, _g = _make_engine(tmp_path)
    target = tmp_path / "already-open"
    target.mkdir()
    engine._session_workspace.set_folders({"already-open": target})

    result = await engine._init_project(str(target))

    assert result["name"] == "already-open"
    # No duplicate entry was created under a different label.
    assert list(engine._session_workspace.folders) == ["already-open"]


async def test_init_project_locks_the_directory_immediately(tmp_path: Path) -> None:
    engine, transient, _s, _g = _make_engine(tmp_path)
    target = tmp_path / "existing-empty"
    target.mkdir()

    await engine._init_project(str(target))

    assert str(target.resolve()) in transient.workspace_locked_paths


async def test_init_project_scaffolds_and_locks_when_disconnected(tmp_path: Path) -> None:
    engine, transient, sink, _g = _make_engine(tmp_path)
    engine._session.top_agent = "problem_solving"
    bound = tmp_path / "bound"
    bound.mkdir()
    await engine.handle_workspace_folders(str(tmp_path), {"bound": str(bound)})
    transient.lock_workspace_path(str(bound.resolve()))
    # Disconnect.
    await engine.handle_workspace_folders("", {})
    sink.sent.clear()

    target = tmp_path / "new-existing-dir"
    target.mkdir()
    result = await engine._init_project(str(target))

    assert (Path(result["path"]) / ".kodo" / "kodo.md").exists()
    assert str(target.resolve()) in transient.workspace_locked_paths
    assert [e for e in sink.sent if e.kind == "request"] == []


# ---------------------------------------------------------------------------
# What the note tools learn about the session (doc/NOTES.md §5.4, §9)
# ---------------------------------------------------------------------------

_NOTE: dict[str, object] = {
    "name": "A note",
    "category": "coding",
    "keywords": ["k"],
    "text": "Text.",
    "scope": "project",
}


async def _dispatch_as_sub_agent(
    engine: WorkflowEngine, tool: str, payload: dict[str, object]
) -> dict[str, object]:
    """Run one tool call the way a sub-agent run does: under its own session id."""
    dispatcher = engine._make_dispatcher("kodo_developer", "subsession-1")
    result = json.loads(await dispatcher.dispatch(tool, payload))
    assert isinstance(result, dict)
    return result


async def test_a_note_from_a_sub_agent_carries_the_main_session_and_its_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    engine, transient, _s, _g = _make_engine(tmp_path)
    try:
        await engine.start("session-1", resumed=False)
        project = tmp_path / "proj"
        project.mkdir()
        await engine.handle_workspace_folders(str(tmp_path), {"proj": str(project)})
        # Read at the moment of the call, so a title given meanwhile is used.
        transient.set_session_name("Named meanwhile")

        note = await _dispatch_as_sub_agent(engine, "create_note", _NOTE)

        assert note["session_id"] == "session-1"
        assert note["session_name"] == "Named meanwhile"
        assert Path(str(note["path"])).parent == project.resolve() / ".kodo" / "notes"
    finally:
        await _cancel_worker(engine)


async def test_a_sandboxed_engine_switches_notes_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    engine, _t, _s, _g = _make_engine(tmp_path, sandbox_root=tmp_path)
    for scope in ("global", "project"):
        refused = await _dispatch_as_sub_agent(engine, "create_note", {**_NOTE, "scope": scope})
        # The tool's own refusal, not a denial by the sandbox.
        assert refused == {"error": "Notes are switched off in this run."}
    found = await _dispatch_as_sub_agent(engine, "check_notes", {"keywords": ["k"]})
    assert found == {"notes": [], "total": 0, "locations": []}
    assert not list(tmp_path.rglob("*.md"))
