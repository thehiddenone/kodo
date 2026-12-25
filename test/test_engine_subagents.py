"""Tests for ``kodo.runtime._engine._subagents.SubagentMixin``.

``_run_author_critic_iteration`` already has focused coverage in
``test_engine_document_flow.py``; this file covers the rest of the
sub-agent dispatch surface: the spawn gate, the ungated
dependency-manager/web_search entry points, the subsession lifecycle
(open/drive/close/replay), and ``_render_task_input``/``_display_name``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from kodo.agents import AgentLoadError, AgentRegistry
from kodo.llms import Message, UnrecoverableError
from kodo.plan import PlanConflictError, abandon_plan, create_plan, read_plan, step_plan
from kodo.runtime import WorkflowEngine
from kodo.runtime._engine._prompt_context import PromptContext
from kodo.runtime._engine._session_notes import SessionNotes
from kodo.runtime._engine._watchdog import _MAX_CONSECUTIVE_NUDGES
from kodo.runtime._session import SessionState
from kodo.tools import SessionInfo
from kodo.toolspecs import SCHEMA_COMPLIANCE_KEY

_REAL_REGISTRY = AgentRegistry(Path(__file__).resolve().parents[1] / "src" / "kodo" / "agents")

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeRegistry:
    def __init__(
        self,
        *,
        allowed: dict[str, frozenset[str]] | None = None,
        planners: frozenset[str] = frozenset(),
    ) -> None:
        self._allowed = allowed or {}
        self._planners = planners

    def allowed_subagents(self, name: str) -> frozenset[str]:
        return self._allowed.get(name, frozenset())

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

    def get(
        self, name: str, autonomous: bool = False, phase: str = "initial", *, context_blocks=()
    ):
        if name == "unknown_agent":
            raise AgentLoadError(f"no such agent {name!r}")
        return SimpleNamespace(
            name=name,
            capability="medium",
            tools=frozenset(),
            system_prompt="sys",
            display_name="" if name != "kodo_architect" else "The Architect",
            critic="",
            user_review=False,
            planner=name in self._planners,
            role="",
            is_critic=False,
        )

    def run_subagent_specs(self, caller: str) -> list[object]:
        return []

    def return_result_specs(self, name: str) -> list[object]:
        return []

    def spec_for(self, name: str) -> object | None:
        return None


class _FakeTransient:
    def __init__(self) -> None:
        self.subsession_messages: dict[str, list[tuple]] = {}
        self.markers: list[dict[str, object]] = []
        self.updates: list[dict[str, object]] = []
        self.web_search_notes: list[tuple[str, list[str]]] = []
        self._rehydrate: dict[str, list[dict[str, object]]] = {}
        self.active_subsession: dict[str, object] | None = None

    def append_subsession_message(
        self, subsession_id, role, content, kind=None, detail=None
    ) -> None:
        self.subsession_messages.setdefault(subsession_id, []).append((role, content, kind))

    def append_marker(self, marker: dict[str, object]) -> None:
        self.markers.append(marker)

    def update(self, **kwargs: object) -> None:
        self.updates.append(kwargs)
        if "active_subsession" in kwargs:
            self.active_subsession = kwargs["active_subsession"]  # type: ignore[assignment]

    def read_subsession_messages(self, subsession_id: str) -> list[dict[str, object]]:
        return self._rehydrate.get(subsession_id, [])

    def write_web_search_notes(self, tool_call_id: str, notes: list[str]) -> None:
        self.web_search_notes.append((tool_call_id, list(notes)))


class _FakeEmitters:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.nudges: list[tuple[str, list[str], str, str]] = []
        self.cyclic_critical_messages: list[str] = []
        self.think_in_tool_call_critical_messages: list[str] = []
        self.tool_call_cyclic_critical_messages: list[str] = []
        self.errors: list[tuple[str, bool]] = []
        self.plan_states: list[tuple[dict[str, object], str]] = []
        self.plan_issues: list[str] = []

    async def emit_plan_state(self, plan: dict[str, object], reason: str, issue: str = "") -> None:
        self.plan_states.append((plan, reason))
        self.plan_issues.append(issue)

    async def emit_error(self, message: str, *, recoverable: bool = True) -> None:
        self.errors.append((message, recoverable))

    async def emit_state(self) -> None:
        self.events.append(("state",))

    async def emit_agent_started(self, name: str) -> None:
        self.events.append(("started", name))

    async def emit_agent_finished(self, name: str) -> None:
        self.events.append(("finished", name))

    async def emit_context_stats(self) -> None:
        self.events.append(("context_stats",))

    async def emit_web_search_note(self, tool_call_id: str, text: str) -> None:
        self.events.append(("note", tool_call_id, text))

    async def emit_nudge(self, ui_text: str, reasons: list[str], mode: str, source: str) -> None:
        self.nudges.append((ui_text, reasons, mode, source))

    async def emit_cyclic_thinking_critical(self, message: str) -> None:
        self.cyclic_critical_messages.append(message)

    async def emit_think_in_tool_call_critical(self, message: str) -> None:
        self.think_in_tool_call_critical_messages.append(message)

    async def emit_tool_call_cyclic_critical(self, message: str) -> None:
        self.tool_call_cyclic_critical_messages.append(message)


class _FakeSink:
    def __init__(self) -> None:
        self.sent: list[object] = []

    async def send(self, env: object) -> None:
        self.sent.append(env)


class _FakeCompactor:
    """Stands in for `ContextCompactor`'s subsession-gauge surface only --
    nothing here exercises the main-context side."""

    def __init__(self) -> None:
        self.subsession_context_notes: list[tuple[int, str]] = []
        self.cleared_count = 0

    def note_subsession_context(self, tokens: int, model_key: str) -> None:
        self.subsession_context_notes.append((tokens, model_key))

    def clear_subsession_context(self) -> None:
        self.cleared_count += 1


class _FakeDispatcher:
    def __init__(self, *, returned_output: dict[str, object] | None = None) -> None:
        self.stop_requested = False
        self.returned_output = returned_output

    async def dispatch(self, name, args, call_id, recovered) -> str:
        return "unused"


def _make_engine(
    *,
    allowed: dict[str, frozenset[str]] | None = None,
    dispatcher_output: dict[str, object] | None = None,
    planners: frozenset[str] = frozenset(),
    session_dir: Path | None = None,
) -> WorkflowEngine:
    engine = object.__new__(WorkflowEngine)
    engine._registry = _FakeRegistry(allowed=allowed, planners=planners)
    engine._replay_subsessions = None
    engine._transient = _FakeTransient()
    # Left unset by default, so `_plan_dir()` answers None (AttributeError) exactly
    # as it does on a bare host with no store — only a plan test binds one.
    if session_dir is not None:
        engine._transient.session_dir = session_dir
    engine._session = SessionState(session_id="s1")
    engine._emitters = _FakeEmitters()
    engine._sink = _FakeSink()
    engine._compactor = _FakeCompactor()
    # Reading kodo.md and notes is covered by test_engine_prompt_context.py.
    session_info = SessionInfo("s1", "", working_dir="", notes_enabled=False)
    engine._prompt_context = PromptContext(
        registry=engine._registry,
        emitters=engine._emitters,
        global_kodo_md=Path("unused"),
        session_info=lambda: session_info,
        notes=SessionNotes(
            session_info=lambda: session_info, get_settings=dict, transient=engine._transient
        ),
    )
    engine._cycle_streak = False
    engine._think_tag_streak = False
    engine._tool_call_cycle_streak = False
    engine._orch_session_id = "s1"
    # _make_cyclic_thinking_handler (doc/STUCK_DETECTION.md §2.7) reads
    # settings/routing.residence eagerly at construction time (unlike
    # _make_stall_handler's lazy check) so it can return None -- attach
    # nothing -- for a disabled/out-of-scope turn; these fakes just need to
    # exist, no test in this file feeds it any thinking deltas.
    engine._get_settings = lambda: {
        "stuck_detection": {
            "active": "local_only",
            "scope": "top_level_and_subagents",
            "auto_unstuck_interactive": False,
        }
    }

    async def _resolve_plugin(capability: str, force_model_key: str | None = None):
        return (
            SimpleNamespace(name="fake-plugin"),
            "model-x",
            SimpleNamespace(residence="local"),
        )

    engine._resolve_plugin = _resolve_plugin

    dispatcher = _FakeDispatcher(returned_output=dispatcher_output)
    engine._last_dispatcher = dispatcher
    engine._make_dispatcher = lambda agent_name, session_id, deadline=None, findings_key="": (
        dispatcher
    )

    engine.run_agent_turn_calls: list[dict[str, object]] = []

    async def _run_agent_turn(**kwargs):
        engine.run_agent_turn_calls.append(kwargs)
        return ([], [])

    engine._run_agent_turn = _run_agent_turn

    return engine


# ---------------------------------------------------------------------------
# _assert_can_spawn
# ---------------------------------------------------------------------------


def test_assert_can_spawn_allows_permitted_agent() -> None:
    engine = _make_engine(allowed={"kodo_guide": frozenset({"kodo_investigator"})})
    engine._assert_can_spawn("kodo_guide", "kodo_investigator")  # must not raise


def test_assert_can_spawn_rejects_unpermitted_agent() -> None:
    engine = _make_engine(allowed={"kodo_guide": frozenset({"kodo_investigator"})})
    with pytest.raises(PermissionError, match="not permitted to spawn"):
        engine._assert_can_spawn("kodo_guide", "kodo_planner")


def test_assert_can_spawn_rejects_direct_only_agent() -> None:
    engine = _make_engine(allowed={"kodo_guide": frozenset({"kodo_compactor"})})
    with pytest.raises(PermissionError, match="engine-driven only"):
        engine._assert_can_spawn("kodo_guide", "kodo_compactor")


def test_assert_can_spawn_checks_every_name() -> None:
    engine = _make_engine(allowed={"kodo_guide": frozenset({"kodo_architect"})})
    with pytest.raises(PermissionError):
        engine._assert_can_spawn("kodo_guide", "kodo_architect", "critic")


# ---------------------------------------------------------------------------
# _run_subagent (gated) / _run_dependency_manager / _run_web_search_agent (ungated)
# ---------------------------------------------------------------------------


async def test_run_subagent_denies_when_not_permitted() -> None:
    engine = _make_engine(allowed={"kodo_guide": frozenset()})
    with pytest.raises(PermissionError):
        await engine._run_subagent("kodo_guide", "kodo_investigator", {})


async def test_run_subagent_spawns_when_permitted() -> None:
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_investigator"})},
        dispatcher_output={"result": "ok"},
    )
    result = await engine._run_subagent(
        "kodo_guide", "kodo_investigator", {"instructions": "go look"}
    )
    assert result == {"result": "ok"}


# ---------------------------------------------------------------------------
# `planner: true` → the engine initializes the session's plan (doc/PLANNING.md §2)
# ---------------------------------------------------------------------------


async def test_a_planner_result_initializes_the_session_plan(tmp_path: Path) -> None:
    """The whole point of the flag: the engine reads `tasks`/`codebase_context`
    off the result and records them, with nothing written by any model."""
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        session_dir=tmp_path,
        dispatcher_output={
            "plan_warranted": True,
            "codebase_context": "the parser lives in src/parse.py",
            "tasks": [{"title": "Extract parser"}, {"title": "Rewire CLI"}],
        },
    )
    await engine._run_subagent(
        "kodo_guide", "kodo_planner", {"instructions": "split the parser out"}
    )
    plan = read_plan(tmp_path / "plan")
    assert plan is not None
    assert [t["title"] for t in plan["tasks"]] == ["Extract parser", "Rewire CLI"]
    assert plan["created_by"] == "kodo_planner"
    assert plan["context"] == "the parser lives in src/parse.py"
    # The user is shown the plan the moment it exists — a plan they cannot see is
    # one they cannot object to before the work starts.
    assert [reason for _, reason in engine._emitters.plan_states] == ["created"]


async def test_a_planner_result_with_no_tasks_creates_no_plan(tmp_path: Path) -> None:
    """`plan_warranted: false` is not a field the engine reads — "it gave me no
    tasks" is the same fact, and the session is simply left with no plan."""
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        session_dir=tmp_path,
        dispatcher_output={
            "plan_warranted": False,
            "codebase_context": "one indivisible change",
            "tasks": [],
        },
    )
    await engine._run_subagent("kodo_guide", "kodo_planner", {"instructions": "tiny fix"})
    assert read_plan(tmp_path / "plan") is None
    assert engine._emitters.plan_states == []


async def test_a_non_planner_result_never_creates_a_plan(tmp_path: Path) -> None:
    """Gated on the declaration, not on the shape of the result: an agent that
    happens to return a `tasks` array is not thereby a planner."""
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_investigator"})},
        session_dir=tmp_path,
        dispatcher_output={"tasks": [{"title": "not a plan"}], "codebase_context": "x"},
    )
    await engine._run_subagent("kodo_guide", "kodo_investigator", {"instructions": "look"})
    assert read_plan(tmp_path / "plan") is None


async def test_replanning_over_an_unfinished_plan_raises_out_of_run_subagent(
    tmp_path: Path,
) -> None:
    """The one hard failure — it must propagate, not become part of the result,
    because the worker turns it into a stopped session (doc/PLANNING.md §4)."""
    plan_dir = tmp_path / "plan"
    create_plan(
        plan_dir, created_by="kodo_planner", context="c", tasks=[{"title": "half-done work"}]
    )
    step_plan(plan_dir)  # task 1 now in progress — the plan is live and unfinished
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        session_dir=tmp_path,
        dispatcher_output={"codebase_context": "c2", "tasks": [{"title": "replacement"}]},
    )
    with pytest.raises(PlanConflictError, match="half-done work"):
        await engine._run_subagent("kodo_guide", "kodo_planner", {"instructions": "re-plan"})
    # The live plan is untouched: a refused supersede changes nothing.
    live = read_plan(plan_dir)
    assert live is not None
    assert [t["title"] for t in live["tasks"]] == ["half-done work"]


async def test_replanning_after_the_plan_completes_supersedes_it(tmp_path: Path) -> None:
    plan_dir = tmp_path / "plan"
    create_plan(
        plan_dir, created_by="kodo_planner", context="c", tasks=[{"title": "finished work"}]
    )
    step_plan(plan_dir)
    step_plan(plan_dir)
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        session_dir=tmp_path,
        dispatcher_output={"codebase_context": "c2", "tasks": [{"title": "next phase"}]},
    )
    await engine._run_subagent(
        "kodo_guide", "kodo_planner", {"instructions": "plan the next phase"}
    )
    live = read_plan(plan_dir)
    assert live is not None
    assert [t["title"] for t in live["tasks"]] == ["next phase"]


async def test_unusable_tasks_are_reported_to_the_caller(tmp_path: Path) -> None:
    """The silent-failure case. `normalize_output` type-checks nothing, so a
    planner answering with bare strings is "compliant" and yields no plan — the
    caller must be told, or it meets a contradictory "there is no plan" later."""
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        session_dir=tmp_path,
        dispatcher_output={"codebase_context": "c", "tasks": ["step one", "step two"]},
    )
    result = await engine._run_subagent("kodo_guide", "kodo_planner", {"instructions": "go"})
    assert read_plan(tmp_path / "plan") is None
    assert "none were usable" in str(result["plan_issue"])
    # No widget: there is no plan to render.
    assert engine._emitters.plan_states == []


async def test_a_partially_usable_plan_is_created_and_flagged(tmp_path: Path) -> None:
    """The plan is real but short, so the warning rides on the very widget that is
    missing the tasks — as well as going back to the caller."""
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        session_dir=tmp_path,
        dispatcher_output={
            "codebase_context": "c",
            "tasks": [{"title": "a"}, {"no_title": 1}, {"title": "c"}],
        },
    )
    result = await engine._run_subagent("kodo_guide", "kodo_planner", {"instructions": "go"})
    plan = read_plan(tmp_path / "plan")
    assert plan is not None
    assert [t["title"] for t in plan["tasks"]] == ["a", "c"]
    assert "only 2 were usable" in str(result["plan_issue"])
    assert [reason for _, reason in engine._emitters.plan_states] == ["created"]
    assert "only 2 were usable" in engine._emitters.plan_issues[0]


async def test_reporting_no_tasks_is_not_an_issue(tmp_path: Path) -> None:
    """`plan_warranted: false` is a legitimate answer, not a failure — nothing is
    flagged and the caller's result stays clean."""
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        session_dir=tmp_path,
        dispatcher_output={"codebase_context": "c", "tasks": []},
    )
    result = await engine._run_subagent("kodo_guide", "kodo_planner", {"instructions": "go"})
    assert "plan_issue" not in result


async def test_a_planner_may_supersede_an_abandoned_plan(tmp_path: Path) -> None:
    """The escape route, end to end through the engine hook."""
    plan_dir = tmp_path / "plan"
    create_plan(plan_dir, created_by="kodo_planner", context="c", tasks=[{"title": "half-done"}])
    step_plan(plan_dir)
    abandon_plan(plan_dir, "user redirected")
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        session_dir=tmp_path,
        dispatcher_output={"codebase_context": "c2", "tasks": [{"title": "next phase"}]},
    )
    await engine._run_subagent("kodo_guide", "kodo_planner", {"instructions": "re-plan"})
    live = read_plan(plan_dir)
    assert live is not None
    assert [t["title"] for t in live["tasks"]] == ["next phase"]
    assert live["abandoned"] is False


async def test_a_planner_with_no_session_store_is_a_no_op() -> None:
    """A bare host (no `session_dir`) cannot hold a plan; the spawn still succeeds
    and returns its result rather than failing on the bookkeeping."""
    engine = _make_engine(
        allowed={"kodo_guide": frozenset({"kodo_planner"})},
        planners=frozenset({"kodo_planner"}),
        dispatcher_output={"codebase_context": "c", "tasks": [{"title": "a"}]},
    )
    result = await engine._run_subagent("kodo_guide", "kodo_planner", {"instructions": "go"})
    assert result["tasks"] == [{"title": "a"}]
    assert engine._emitters.plan_states == []


async def test_run_dependency_manager_is_ungated() -> None:
    engine = _make_engine(dispatcher_output={"ok": True})
    result = await engine._run_dependency_manager({"action": "add"})
    assert result == {"ok": True}
    # No allow-list was consulted — the fixed depsmgr agent name was used.
    assert engine.run_agent_turn_calls[0]["agent_name"] == "kodo_toolchain_depsmgr"


async def test_run_web_search_agent_returns_themes_and_note() -> None:
    engine = _make_engine()

    async def _run_silent_tool_loop_turn(*args, on_round_text=None, **kwargs):
        if on_round_text is not None:
            await on_round_text("found something")
        return {"themes": ["a", "b"], "note": "summary note"}

    engine._run_silent_tool_loop_turn = _run_silent_tool_loop_turn

    result = await engine._run_web_search_agent({"query": "x", "timeout": 30}, "tc_1")

    assert result == {"themes": ["a", "b"], "note": "summary note"}
    assert engine._emitters.events == [("note", "tc_1", "found something")]
    assert engine._transient.web_search_notes == [("tc_1", ["found something"])]


async def test_run_web_search_agent_times_out_with_no_result() -> None:
    engine = _make_engine()

    async def _run_silent_tool_loop_turn(*args, on_round_text=None, **kwargs):
        return None

    engine._run_silent_tool_loop_turn = _run_silent_tool_loop_turn

    result = await engine._run_web_search_agent({"query": "x"}, "tc_1")

    assert result == {"themes": [], "note": "Search timed out before a report could be produced."}
    # No notes were produced, so nothing is written to the sidecar file.
    assert engine._transient.web_search_notes == []


async def test_run_web_search_agent_coerces_non_list_non_str_result_fields() -> None:
    engine = _make_engine()

    async def _run_silent_tool_loop_turn(*args, **kwargs):
        return {"themes": "not-a-list", "note": 42}

    engine._run_silent_tool_loop_turn = _run_silent_tool_loop_turn

    result = await engine._run_web_search_agent({"query": "x"}, "tc_1")

    assert result == {"themes": [], "note": ""}


async def test_run_web_search_agent_clamps_timeout_to_max() -> None:
    engine = _make_engine()
    captured: dict[str, object] = {}

    async def _run_silent_tool_loop_turn(
        routing, plugin, model_id, agent, messages, dispatcher, deadline, **kwargs
    ):
        captured["deadline"] = deadline
        return {"themes": [], "note": ""}

    import time

    before = time.time()
    engine._run_silent_tool_loop_turn = _run_silent_tool_loop_turn

    await engine._run_web_search_agent({"query": "x", "timeout": 99999}, "tc_1")

    # Clamped to _MAX_WEB_SEARCH_TIMEOUT_S (600s), not the requested 99999s.
    assert captured["deadline"] < before + 601


# ---------------------------------------------------------------------------
# _render_task_input
# ---------------------------------------------------------------------------


def test_render_task_input_empty_dict() -> None:
    assert WorkflowEngine._render_task_input({}) == "(no task)"


def test_render_task_input_instructions_only() -> None:
    text = WorkflowEngine._render_task_input({"instructions": "  Do the thing.  "})
    assert text == "# Task\n\nDo the thing."


def test_render_task_input_no_schema_fallback() -> None:
    """No ``input_schema`` (a spec-less spawn target — should not happen for a
    real spawn, but the fallback is defensive): still pretty-prints the other
    fields under Input Parameters, with no descriptions and no `return_result`
    reminder, since neither can be sourced without the schema."""
    text = WorkflowEngine._render_task_input(
        {"instructions": "Do it", "paths": ["a.md", "b.md"], "count": 3, "empty_list": []}
    )
    assert "# Task\n\nDo it" in text
    assert "## Input Parameters" in text
    assert "- **paths**: a.md, b.md" in text
    assert "- **count**: 3" in text
    assert "- **empty_list**: (none)" in text
    assert "return_result" not in text


def test_render_task_input_no_instructions_only_other_fields() -> None:
    text = WorkflowEngine._render_task_input({"target": "file.md"})
    assert text == "## Input Parameters\n- **target**: file.md"


def test_render_task_input_blank_instructions_treated_as_absent() -> None:
    text = WorkflowEngine._render_task_input({"instructions": "   "})
    assert text == "(no task)"


def test_render_task_input_with_schema_adds_descriptions_reminder_and_order() -> None:
    schema = {
        "type": "object",
        "properties": {
            "instructions": {"type": "string"},
            "count": {"type": "integer", "description": "How many to do."},
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Files to touch.",
            },
        },
    }
    text = WorkflowEngine._render_task_input(
        {"instructions": "Do it", "paths": ["a.md", "b.md"], "count": 3}, schema
    )
    assert "## Input Parameters" in text
    # Schema property order (count before paths) wins over the caller's dict order.
    assert text.index("**count**") < text.index("**paths**")
    assert "- **count** (How many to do.): 3" in text
    assert "- **paths** (Files to touch.): a.md, b.md" in text
    assert "call `return_result` exactly once" in text


def test_render_task_input_schema_bearing_with_no_extra_params_still_shows_reminder() -> None:
    schema = {"type": "object", "properties": {"instructions": {"type": "string"}}}
    text = WorkflowEngine._render_task_input({"instructions": "Do it"}, schema)
    assert "## Input Parameters" in text
    assert "(no parameters beyond the task above)" in text
    assert "call `return_result` exactly once" in text


def test_render_task_input_nested_dict_value_renders_as_bullets() -> None:
    schema = {
        "type": "object",
        "properties": {"input_paths": {"type": "object", "description": "Named paths."}},
    }
    text = WorkflowEngine._render_task_input(
        {"instructions": "Do it", "input_paths": {"target": "file.md"}}, schema
    )
    assert "- **target**: file.md" in text


def test_render_task_input_null_value_renders_as_none_not_python_literal() -> None:
    schema = {
        "type": "object",
        "properties": {"for_revision_paths": {"type": ["array", "null"]}},
    }
    text = WorkflowEngine._render_task_input(
        {"instructions": "Do it", "for_revision_paths": None}, schema
    )
    assert "- **for_revision_paths**: (none)" in text


# ---------------------------------------------------------------------------
# _display_name
# ---------------------------------------------------------------------------


def test_display_name_uses_frontmatter_when_set() -> None:
    engine = _make_engine()
    assert engine._display_name("kodo_architect") == "The Architect"


def test_display_name_falls_back_to_name_when_blank() -> None:
    engine = _make_engine()
    assert engine._display_name("kodo_investigator") == "kodo_investigator"


def test_display_name_falls_back_on_load_error() -> None:
    engine = _make_engine()
    assert engine._display_name("unknown_agent") == "unknown_agent"


# ---------------------------------------------------------------------------
# _open_subsession / _close_subsession
# ---------------------------------------------------------------------------


async def test_open_subsession_records_marker_active_pointer_and_event() -> None:
    engine = _make_engine()
    engine._session.agent = "kodo_guide"

    await engine._open_subsession("kodo_investigator", "sub1", "look into it")

    assert engine._transient.markers[-1]["type"] == "subsession_start"
    assert engine._transient.markers[-1]["subsession_id"] == "sub1"
    # An agent holds the floor, so it is the parent — see the next test for
    # what happens when none does.
    assert engine._transient.markers[-1]["parent_display_name"] == "kodo_guide"
    assert engine._transient.updates[-1]["active_subsession"]["subsession_id"] == "sub1"
    assert engine._sink.sent[-1].payload["type"] == "subsession.started"
    assert engine._sink.sent[-1].payload["task"] == "look into it"


async def test_open_subsession_defaults_parent_to_the_top_agent() -> None:
    engine = _make_engine()
    engine._session.agent = None

    await engine._open_subsession("kodo_investigator", "sub1")

    # Nobody holds the floor, so the parent shown is the session's top-level
    # agent — a registry lookup, not a hardcoded name.
    assert engine._transient.markers[-1]["parent_display_name"] == "kodo_problem_solver"


async def test_close_subsession_marks_failed_when_schema_noncompliant() -> None:
    engine = _make_engine()
    output = {SCHEMA_COMPLIANCE_KEY: False}

    await engine._close_subsession("kodo_investigator", "sub1", output)

    assert engine._transient.markers[-1]["failed"] is True
    assert engine._transient.markers[-1]["result"] == output
    assert engine._transient.updates[-1] == {"active_subsession": None}
    assert engine._sink.sent[-1].payload["failed"] is True


async def test_close_subsession_clears_and_reemits_subsession_context_gauge() -> None:
    engine = _make_engine()

    await engine._close_subsession("kodo_investigator", "sub1", {SCHEMA_COMPLIANCE_KEY: True})

    assert engine._compactor.cleared_count == 1
    assert ("context_stats",) in engine._emitters.events


async def test_close_subsession_not_failed_when_schema_compliant() -> None:
    engine = _make_engine()
    await engine._close_subsession("kodo_investigator", "sub1", {SCHEMA_COMPLIANCE_KEY: True})
    assert engine._transient.markers[-1]["failed"] is False


# ---------------------------------------------------------------------------
# _abort_active_subsession
# ---------------------------------------------------------------------------


async def test_abort_active_subsession_noop_when_none_active() -> None:
    """No subsession open (a plain Stop) -- must not touch the compactor,
    append a marker, or send anything."""
    engine = _make_engine()

    await engine._abort_active_subsession()

    assert engine._compactor.cleared_count == 0
    assert engine._transient.markers == []
    assert engine._sink.sent == []


async def test_abort_active_subsession_closes_out_the_open_subsession() -> None:
    """Mirrors what `_close_subsession` would have done had the cancellation
    not skipped it -- clears the compactor gauge, re-emits context.stats,
    appends a subsession_end marker, clears the active pointer, and sends
    EVT_SUBSESSION_ENDED -- but always marked failed (a Stop is neither the
    clean finish nor the schema-compliance failure that flag otherwise
    distinguishes)."""
    engine = _make_engine()
    engine._transient.active_subsession = {
        "subsession_id": "sub1",
        "agent": "kodo_investigator",
        "display_name": "Investigator",
        "parent_display_name": "Guide",
    }

    await engine._abort_active_subsession()

    assert engine._compactor.cleared_count == 1
    assert ("context_stats",) in engine._emitters.events

    marker = engine._transient.markers[-1]
    assert marker["type"] == "subsession_end"
    assert marker["subsession_id"] == "sub1"
    assert marker["agent"] == "kodo_investigator"
    assert marker["display_name"] == "Investigator"
    assert marker["parent_display_name"] == "Guide"
    assert marker["failed"] is True
    assert marker["result"] == {}

    assert engine._transient.updates[-1] == {"active_subsession": None}

    event = engine._sink.sent[-1]
    assert event.payload["type"] == "subsession.ended"
    assert event.payload["subsession_id"] == "sub1"
    assert event.payload["failed"] is True


async def test_abort_active_subsession_falls_back_to_display_name_lookup() -> None:
    """A stored `active_subsession` from before display_name was recorded (or
    any falsy value) falls back to `_display_name(agent)`, same as
    `_close_subsession`."""
    engine = _make_engine()
    engine._transient.active_subsession = {
        "subsession_id": "sub1",
        "agent": "kodo_architect",
        "display_name": "",
        "parent_display_name": "",
    }

    await engine._abort_active_subsession()

    marker = engine._transient.markers[-1]
    assert marker["display_name"] == "The Architect"
    assert marker["parent_display_name"] == "kodo_problem_solver"


# ---------------------------------------------------------------------------
# _drive_subsession
# ---------------------------------------------------------------------------


async def test_drive_subsession_returns_dispatcher_output() -> None:
    engine = _make_engine(dispatcher_output={"summary": "done"})
    seed = [Message(role="user", content="go")]

    output = await engine._drive_subsession("kodo_investigator", "sub1", seed)

    assert output == {"summary": "done"}
    assert engine._session.agent == "kodo_investigator"
    assert ("started", "kodo_investigator") in engine._emitters.events
    assert ("finished", "kodo_investigator") in engine._emitters.events
    assert engine._sink.sent[-1].kind == "stream_end"


async def test_drive_subsession_passes_resolved_model_as_subsession_model_key() -> None:
    engine = _make_engine(dispatcher_output={"ok": True})

    await engine._drive_subsession("kodo_investigator", "sub1", [])

    assert engine.run_agent_turn_calls[0]["subsession_model_key"] == "model-x"


async def test_drive_subsession_synthesizes_fallback_when_no_return_result() -> None:
    engine = _make_engine(dispatcher_output=None)
    output = await engine._drive_subsession("kodo_investigator", "sub1", [])
    assert output == {SCHEMA_COMPLIANCE_KEY: False}


async def test_drive_subsession_persist_callback_appends_subsession_messages() -> None:
    engine = _make_engine(dispatcher_output={"ok": True})

    async def _run_agent_turn(**kwargs):
        kwargs["persist"]([Message(role="assistant", content="partial")])
        return ([], [])

    engine._run_agent_turn = _run_agent_turn

    await engine._drive_subsession("kodo_investigator", "sub1", [])

    assert engine._transient.subsession_messages["sub1"] == [("assistant", "partial", None)]


async def test_drive_subsession_wires_on_cyclic_thinking_for_subagent_scope() -> None:
    """_drive_subsession must pass on_cyclic_thinking through to
    _run_agent_turn with is_top_agent_turn=False and the right subsession_id
    (doc/STUCK_DETECTION.md §2.7), so a repeated thinking loop inside a
    sub-agent gets the sub-agent (capped, silent) escalation path -- not the
    entry-agent nudge-then-critical one."""
    engine = _make_engine(dispatcher_output={"ok": True})
    engine._get_settings = lambda: {
        "stuck_detection": {
            "active": "local_only",
            "scope": "top_level_and_subagents",
            "auto_unstuck_interactive": False,
        }
    }
    engine._session.effective_autonomous = True

    await engine._drive_subsession("kodo_investigator", "sub-1", [])

    kwargs = engine.run_agent_turn_calls[0]
    handler = kwargs["on_cyclic_thinking"]
    assert handler is not None

    decisions = [await handler(f"loop {i}") for i in range(_MAX_CONSECUTIVE_NUDGES + 1)]

    assert [d.retry for d in decisions] == [True] * _MAX_CONSECUTIVE_NUDGES + [False]
    persisted = engine._transient.subsession_messages["sub-1"]
    assert len(persisted) == _MAX_CONSECUTIVE_NUDGES
    assert all(kind == "nudge" for _, _, kind in persisted)
    # Sub-agent scope never goes critical -- it just stops retrying silently.
    assert engine._emitters.cyclic_critical_messages == []


async def test_drive_subsession_folds_a_turn_crash_into_an_escalation() -> None:
    """A crashed sub-agent hands its caller a result, not an exception.

    The exception used to unwind past ``_close_subsession`` to the worker,
    which reported it and went idle — leaving ``active_subsession`` set, the
    client''s subsession block never closed, and the calling agent told
    nothing. It is now the ordinary escalation shape (non-empty ``reason``),
    which the review loop already stops on and which records no work product.
    """
    engine = _make_engine(dispatcher_output={"ok": True})

    async def _boom(**kwargs):
        raise FileNotFoundError(2, "No such file or directory", "/gone")

    engine._run_agent_turn = _boom

    output = await engine._drive_subsession("kodo_investigator", "sub1", [])

    assert output["reason"] == "subsession_crashed"
    assert output[SCHEMA_COMPLIANCE_KEY] is False
    assert "/gone" in str(output["summary"])
    # The stream is still torn down, so no client spinner is left hanging.
    assert ("finished", "kodo_investigator") in engine._emitters.events
    assert engine._sink.sent[-1].kind == "stream_end"
    # ...and the human sees the exception itself.
    assert any("crashed" in msg for msg, _rec in engine._emitters.errors)


@pytest.mark.parametrize(
    "exc",
    [asyncio.CancelledError(), UnrecoverableError("bad key", status_code=401)],
    ids=["cancelled", "unrecoverable"],
)
async def test_drive_subsession_reraises_session_level_failures(exc: BaseException) -> None:
    """A Stop and an unrecoverable LLM error belong to the session, not the agent."""
    engine = _make_engine(dispatcher_output={"ok": True})

    async def _boom(**kwargs):
        raise exc

    engine._run_agent_turn = _boom

    with pytest.raises(type(exc)):
        await engine._drive_subsession("kodo_investigator", "sub1", [])


async def test_drive_subsession_crash_records_no_findings_from_a_critic() -> None:
    """A crashed critic has no verdict — recording a partial one would close
    real objections that were never actually judged."""
    engine = _make_engine(dispatcher_output={"findings": [], "summary": "fine"})

    async def _boom(**kwargs):
        raise RuntimeError("died mid-review")

    engine._run_agent_turn = _boom
    engine.recorded_findings: list[tuple[str, dict[str, object], str]] = []

    async def _record_findings(name, output, key) -> None:
        engine.recorded_findings.append((name, output, key))

    engine._record_findings = _record_findings

    output = await engine._drive_subsession("kodo_code_critic", "sub1", [], "wp-1")

    assert output["reason"] == "subsession_crashed"
    assert engine.recorded_findings == []


# ---------------------------------------------------------------------------
# _spawn_subagent
# ---------------------------------------------------------------------------


async def test_spawn_subagent_rejects_direct_only_agent() -> None:
    engine = _make_engine()
    result = await engine._spawn_subagent("kodo_compactor", {})
    assert result == {}
    assert engine._transient.markers == []  # never opened a subsession


async def test_spawn_subagent_fresh_run_opens_and_closes_subsession() -> None:
    engine = _make_engine(dispatcher_output={"primary_path": "a.md"})

    result = await engine._spawn_subagent("kodo_investigator", {"instructions": "look"})

    assert result == {"primary_path": "a.md"}
    kinds = [m["type"] for m in engine._transient.markers]
    assert kinds == ["subsession_start", "subsession_end"]
    # The seed message was persisted as a subagent_task, not a plain message.
    sub_id = engine._transient.markers[0]["subsession_id"]
    assert engine._transient.subsession_messages[sub_id][0][2] == "subagent_task"


async def test_spawn_subagent_replay_mode_consumes_ledger_instead_of_running() -> None:
    engine = _make_engine()
    engine._replay_subsessions = [
        {
            "subsession_id": "sub1",
            "agent": "kodo_investigator",
            "completed": True,
            "result": {"x": 1},
        }
    ]

    result = await engine._spawn_subagent("kodo_investigator", {"instructions": "look"})

    assert result == {"x": 1}
    # A completed replay never opens a new subsession.
    assert engine._transient.markers == []


async def test_spawn_subagent_clears_replay_flag_when_ledger_empty() -> None:
    engine = _make_engine(dispatcher_output={"ok": True})
    engine._replay_subsessions = []  # falsy but not None

    await engine._spawn_subagent("kodo_investigator", {})

    assert engine._replay_subsessions is None


async def test_spawn_subagent_closes_the_subsession_when_startup_crashes() -> None:
    """A failure *before* the turn loop still has to close what it opened.

    ``_drive_subsession`` converts its own crashes, so this outer guard covers
    what is left — registry/plugin resolution — reached with a subsession
    already open.
    """
    engine = _make_engine(dispatcher_output={"ok": True})

    async def _boom(*args, **kwargs):
        raise RuntimeError("no plugin for that capability")

    engine._drive_subsession = _boom

    result = await engine._spawn_subagent("kodo_investigator", {"instructions": "look"})

    assert result["reason"] == "subsession_crashed"
    kinds = [m["type"] for m in engine._transient.markers]
    assert kinds == ["subsession_start", "subsession_end"]
    assert engine._transient.markers[-1]["failed"] is True


@pytest.mark.parametrize(
    "exc",
    [asyncio.CancelledError(), UnrecoverableError("bad key", status_code=401)],
    ids=["cancelled", "unrecoverable"],
)
async def test_spawn_subagent_reraises_session_level_failures(exc: BaseException) -> None:
    engine = _make_engine(dispatcher_output={"ok": True})

    async def _boom(*args, **kwargs):
        raise exc

    engine._drive_subsession = _boom

    with pytest.raises(type(exc)):
        await engine._spawn_subagent("kodo_investigator", {"instructions": "look"})


# ---------------------------------------------------------------------------
# _replay_next_subsession
# ---------------------------------------------------------------------------


async def test_replay_next_subsession_completed_returns_stored_dict_result() -> None:
    engine = _make_engine()
    engine._replay_subsessions = [
        {
            "subsession_id": "sub1",
            "agent": "kodo_investigator",
            "completed": True,
            "result": {"x": 1},
        }
    ]

    result = await engine._replay_next_subsession("kodo_investigator")

    assert result == {"x": 1}
    assert engine._replay_subsessions is None


async def test_replay_next_subsession_completed_non_dict_result_returns_empty() -> None:
    engine = _make_engine()
    engine._replay_subsessions = [
        {
            "subsession_id": "sub1",
            "agent": "kodo_investigator",
            "completed": True,
            "result": ["not", "a", "dict"],
        }
    ]

    result = await engine._replay_next_subsession("kodo_investigator")

    assert result == {}


async def test_replay_next_subsession_active_rehydrates_and_drives(monkeypatch) -> None:
    engine = _make_engine(dispatcher_output={"resumed": True})
    engine._replay_subsessions = [
        {"subsession_id": "sub1", "agent": "kodo_investigator", "completed": False, "result": {}},
        {"subsession_id": "sub2", "agent": "kodo_planner", "completed": False, "result": {}},
    ]
    engine._transient._rehydrate["sub1"] = [{"role": "user", "content": "seed"}]

    result = await engine._replay_next_subsession("kodo_investigator")

    assert result == {"resumed": True}
    # Only the consumed entry was popped; the ledger is not yet exhausted.
    assert engine._replay_subsessions == [
        {"subsession_id": "sub2", "agent": "kodo_planner", "completed": False, "result": {}}
    ]
    # Driving to completion also closes the subsession.
    assert engine._transient.markers[-1]["type"] == "subsession_end"


async def test_replay_next_subsession_pops_last_entry_clears_ledger() -> None:
    engine = _make_engine(dispatcher_output={"ok": True})
    engine._replay_subsessions = [
        {"subsession_id": "sub1", "agent": "kodo_investigator", "completed": False, "result": {}}
    ]
    engine._transient._rehydrate["sub1"] = []

    await engine._replay_next_subsession("kodo_investigator")

    assert engine._replay_subsessions is None
