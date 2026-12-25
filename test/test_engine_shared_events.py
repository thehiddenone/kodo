"""Unit tests for the small, self-contained engine collaborators:

- ``kodo.runtime._engine._shared`` — pure helper functions (project slugging).
- ``kodo.runtime._engine._services`` — ``_EngineServices``, a plain adapter
  that forwards each call to an injected callable.
- ``kodo.runtime._engine._events`` — ``EngineEmitters``, which turns engine
  state changes into outbound envelopes on a ``MessageSink`` plus a running
  cost total.

Each collaborator owns its own state (see ``_engine/__init__.py``'s module
docstring), so these are constructed directly with fake/minimal dependencies
rather than via the ``object.__new__(WorkflowEngine)`` pattern used for the
mixins in ``test_engine_stop.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest

from kodo.llms import (
    ThinkingDelta,
    TokenDelta,
    ToolCallArgDelta,
    TurnEnd,
    Usage,
)
from kodo.runtime._engine._events import EngineEmitters
from kodo.runtime._engine._services import _EngineServices
from kodo.runtime._engine._shared import _slugify_project_name, _unique_child_dir
from kodo.runtime._session import SessionState
from kodo.tools import AgentReview, AgentWorkshopLike, LocalCatalogLike, RootPath, SessionInfo

# ---------------------------------------------------------------------------
# _shared._slugify_project_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("My Project", "my-project"),
        ("  Trim Me  ", "trim-me"),
        ("weird!!!chars??here", "weird-chars-here"),
        ("Already-Slugged", "already-slugged"),
        ("123 Numbers", "123-numbers"),
        ("---", "project"),
        ("", "project"),
    ],
)
def test_slugify_project_name(name: str, expected: str) -> None:
    assert _slugify_project_name(name) == expected


# ---------------------------------------------------------------------------
# _shared._unique_child_dir
# ---------------------------------------------------------------------------


def test_unique_child_dir_returns_slug_when_free(tmp_path: Path) -> None:
    assert _unique_child_dir(tmp_path, "widget") == tmp_path / "widget"


def test_unique_child_dir_increments_suffix_on_collision(tmp_path: Path) -> None:
    (tmp_path / "widget").mkdir()
    (tmp_path / "widget-2").mkdir()

    assert _unique_child_dir(tmp_path, "widget") == tmp_path / "widget-3"


# ---------------------------------------------------------------------------
# _services._EngineServices
# ---------------------------------------------------------------------------


class _Recorder:
    """Records every call made through it, returning a canned value."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def make(self, name: str, retval: object = None):
        async def _fn(*args: object) -> object:
            self.calls.append((name, args))
            return retval

        return _fn


def _make_services(rec: _Recorder) -> _EngineServices:
    return _EngineServices(
        run_subagent=rec.make("run_subagent", {"ok": True}),
        run_dependency_manager=rec.make("run_dependency_manager", {"ok": True}),
        run_web_search_agent=rec.make("run_web_search_agent", {"ok": True}),
        rollback=rec.make("rollback"),
        disable_autonomous=rec.make("disable_autonomous"),
        create_project=rec.make("create_project", {"root": "/tmp/proj"}),
        init_project=rec.make("init_project", {"root": "/tmp/existing"}),
        bootstrap_project=rec.make("bootstrap_project", {"root": "/tmp/bootstrapped"}),
        notify_tool_call_in_progress=rec.make("notify_tool_call_in_progress"),
        emit_plan_state=rec.make("emit_plan_state"),
        add_security_rule=rec.make("add_security_rule"),
        add_security_path_rule=rec.make("add_security_path_rule"),
        has_workspace=lambda: True,
        root_paths=lambda: (),
        session_info=lambda: _SESSION_INFO,
        command_screening=AsyncMock(return_value=None),
        local_catalog=lambda: _CATALOG,
        agent_workshop=lambda: _WORKSHOP,
        report_agent_review=rec.make("report_agent_review"),
    )


_SESSION_INFO = SessionInfo(
    session_id="s1", session_name="A session", working_dir="/w", notes_enabled=True
)


def test_engine_services_session_info_returns_what_the_engine_says() -> None:
    assert _make_services(_Recorder()).session_info() is _SESSION_INFO


#: Stands in for the engine's catalog service; the adapter only hands it back.
_CATALOG = cast(LocalCatalogLike, object())


def test_engine_services_local_catalog_returns_the_engine_service() -> None:
    assert _make_services(_Recorder()).local_catalog() is _CATALOG


#: Stands in for the engine's Agent Builder service; the adapter only hands it back.
_WORKSHOP = cast(AgentWorkshopLike, object())


def test_engine_services_agent_workshop_returns_the_engine_service() -> None:
    assert _make_services(_Recorder()).agent_workshop() is _WORKSHOP


@pytest.mark.asyncio
async def test_engine_services_report_agent_review_forwards_the_review() -> None:
    rec = _Recorder()
    review = AgentReview(name="acme_x", accept=True, concerns=(), summary="Accepted.")

    assert await _make_services(rec).report_agent_review(review) is None
    assert rec.calls == [("report_agent_review", (review,))]


@pytest.mark.asyncio
async def test_engine_services_run_subagent_forwards_args() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    result = await services.run_subagent("kodo_guide", "kodo_investigator", {"task": "look"}, 3)

    assert result == {"ok": True}
    assert rec.calls == [("run_subagent", ("kodo_guide", "kodo_investigator", {"task": "look"}, 3))]


@pytest.mark.asyncio
async def test_engine_services_run_subagent_defaults_max_rounds_to_none() -> None:
    """The engine, not the caller, owns the round budget's default: a caller
    that omits ``max_rounds`` forwards ``None`` rather than a number, so the
    default lives in one place (``_DEFAULT_MAX_REVIEW_ROUNDS``)."""
    rec = _Recorder()
    services = _make_services(rec)

    await services.run_subagent("kodo_guide", "kodo_coder", {"task": "build"})

    assert rec.calls == [("run_subagent", ("kodo_guide", "kodo_coder", {"task": "build"}, None))]


@pytest.mark.asyncio
async def test_engine_services_run_dependency_manager_forwards_args() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    result = await services.run_dependency_manager({"action": "add"})

    assert result == {"ok": True}
    assert rec.calls == [("run_dependency_manager", ({"action": "add"},))]


@pytest.mark.asyncio
async def test_engine_services_run_web_search_agent_forwards_args() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    result = await services.run_web_search_agent({"query": "x"}, "tc_1")

    assert result == {"ok": True}
    assert rec.calls == [("run_web_search_agent", ({"query": "x"}, "tc_1"))]


@pytest.mark.asyncio
async def test_engine_services_rollback_forwards_sha() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    await services.rollback("/tmp/proj", "deadbeef")

    assert rec.calls == [("rollback", ("/tmp/proj", "deadbeef"))]


@pytest.mark.asyncio
async def test_engine_services_disable_autonomous_mode() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    await services.disable_autonomous_mode()

    assert rec.calls == [("disable_autonomous", ())]


@pytest.mark.asyncio
async def test_engine_services_create_project_forwards_args_and_defaults() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    result = await services.create_project()

    assert result == {"root": "/tmp/proj"}
    assert rec.calls == [("create_project", ("", None, False))]


@pytest.mark.asyncio
async def test_engine_services_init_project_forwards_path() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    result = await services.init_project("/tmp/existing-project")

    assert result == {"root": "/tmp/existing"}
    assert rec.calls == [("init_project", ("/tmp/existing-project",))]


@pytest.mark.asyncio
async def test_engine_services_notify_tool_call_in_progress() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    await services.notify_tool_call_in_progress("tc_2")

    assert rec.calls == [("notify_tool_call_in_progress", ("tc_2",))]


@pytest.mark.asyncio
async def test_engine_services_add_security_rule_forwards_args() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    await services.add_security_rule("session", "git", "push")

    assert rec.calls == [("add_security_rule", ("session", "git", "push"))]


@pytest.mark.asyncio
async def test_engine_services_add_security_path_rule_forwards_args() -> None:
    rec = _Recorder()
    services = _make_services(rec)

    await services.add_security_path_rule("global", "cat", "/etc/hosts")

    assert rec.calls == [("add_security_path_rule", ("global", "cat", "/etc/hosts"))]


def test_engine_services_has_workspace_root_paths_are_live_reads() -> None:
    """These two are sync pass-throughs to the engine's own live queries
    (``EngineCore._has_workspace``/``_root_paths``) — unlike every other
    ``_EngineServices`` method, they must never be memoized: ``ToolContext``
    calls them fresh on every access so a root bound mid-turn is visible to
    the very next tool call."""
    rec = _Recorder()
    box: dict[str, object] = {"has_workspace": False}
    services = _EngineServices(
        run_subagent=rec.make("run_subagent"),
        run_dependency_manager=rec.make("run_dependency_manager"),
        run_web_search_agent=rec.make("run_web_search_agent"),
        rollback=rec.make("rollback"),
        disable_autonomous=rec.make("disable_autonomous"),
        create_project=rec.make("create_project"),
        init_project=rec.make("init_project"),
        bootstrap_project=rec.make("bootstrap_project"),
        notify_tool_call_in_progress=rec.make("notify_tool_call_in_progress"),
        emit_plan_state=rec.make("emit_plan_state"),
        add_security_rule=rec.make("add_security_rule"),
        add_security_path_rule=rec.make("add_security_path_rule"),
        has_workspace=lambda: bool(box["has_workspace"]),
        root_paths=lambda: (
            (RootPath(name="proj", path="/tmp/proj"),) if box["has_workspace"] else ()
        ),
        session_info=lambda: _SESSION_INFO,
        command_screening=AsyncMock(return_value=None),
        local_catalog=lambda: _CATALOG,
        agent_workshop=lambda: _WORKSHOP,
        report_agent_review=rec.make("report_agent_review"),
    )

    assert services.has_workspace() is False
    assert services.root_paths() == ()

    # Simulate scaffold_new_project mutating the engine's live workspace state
    # mid-turn — no new _EngineServices/ToolDispatcher is built, exactly as
    # production reuses one dispatcher for a whole turn's tool-call loop.
    box["has_workspace"] = True

    assert services.has_workspace() is True
    assert services.root_paths() == (RootPath(name="proj", path="/tmp/proj"),)


# ---------------------------------------------------------------------------
# _events.EngineEmitters
# ---------------------------------------------------------------------------


class _FakeSink:
    def __init__(self) -> None:
        self.sent: list[object] = []

    async def send(self, env: object) -> None:
        self.sent.append(env)


class _FakeTransient:
    def __init__(self) -> None:
        self.markers: list[dict[str, object]] = []
        self.subsession_markers: list[tuple[str, dict[str, object]]] = []
        self.active_subsession: dict[str, object] | None = None
        self.cumulative_input_tokens = 0
        self.cumulative_input_tokens_uncached = 0
        self.cumulative_output_tokens = 0

    def append_marker(self, marker: dict[str, object]) -> None:
        self.markers.append(marker)

    def append_subsession_marker(self, subsession_id: str, marker: dict[str, object]) -> None:
        self.subsession_markers.append((subsession_id, marker))

    def add_tokens(self, input_tokens: int, input_tokens_uncached: int, output_tokens: int) -> None:
        self.cumulative_input_tokens += input_tokens
        self.cumulative_input_tokens_uncached += input_tokens_uncached
        self.cumulative_output_tokens += output_tokens


def _make_emitters(
    *, stats: dict[str, object] | None = None
) -> tuple[EngineEmitters, _FakeSink, _FakeTransient]:
    sink = _FakeSink()
    transient = _FakeTransient()
    session = SessionState(session_id="s1")
    emitters = EngineEmitters(sink, session, lambda: stats or {"current_tokens": 0}, transient)
    return emitters, sink, transient


def test_add_cost_accumulates() -> None:
    emitters, _sink, _transient = _make_emitters()
    assert emitters.cumulative_usd == 0.0

    emitters.add_cost(0.5)
    emitters.add_cost(0.25)

    assert emitters.cumulative_usd == 0.75


@pytest.mark.asyncio
async def test_handle_stream_event_thinking_delta() -> None:
    emitters, sink, _ = _make_emitters()

    await emitters.handle_stream_event(ThinkingDelta(text="hmm"), "stream_1")

    assert len(sink.sent) == 1
    assert sink.sent[0].kind == "thinking_chunk"
    assert sink.sent[0].correlation_id == "stream_1"


@pytest.mark.asyncio
async def test_handle_stream_event_token_delta() -> None:
    emitters, sink, _ = _make_emitters()

    await emitters.handle_stream_event(TokenDelta(text="hi"), "stream_1")

    assert sink.sent[0].kind == "stream_chunk"


@pytest.mark.asyncio
async def test_handle_stream_event_tool_call_arg_delta() -> None:
    emitters, sink, _ = _make_emitters()

    await emitters.handle_stream_event(
        ToolCallArgDelta(tool_name="run_command", text='{"comm'), "stream_1"
    )

    assert sink.sent[0].kind == "toolgen_chunk"
    assert sink.sent[0].payload["tool_name"] == "run_command"


@pytest.mark.asyncio
async def test_handle_stream_event_turn_end_is_ignored() -> None:
    emitters, sink, _ = _make_emitters()
    usage = Usage(
        input_tokens=1, output_tokens=1, cache_write_tokens=0, cache_read_tokens=0, model="m"
    )

    await emitters.handle_stream_event(TurnEnd(usage=usage, stop_reason="end_turn"), "stream_1")

    assert sink.sent == []


# ---------------------------------------------------------------------------
# _events.EngineEmitters.handle_stream_event — awaiting_first_chunk clearing
# ---------------------------------------------------------------------------
# The rehydration-snapshot fix for kodo-vsix's "Awaiting response" spinner
# (see doc/WS_PROTOCOL.md §5.1) depends on the first real chunk of a turn
# clearing SessionState.awaiting_first_chunk, so a reconnecting client's
# fresh `state` snapshot reflects reality instead of only the (reconnect-
# losable) live `llm.turn_start` event.


@pytest.mark.asyncio
async def test_handle_stream_event_thinking_delta_clears_awaiting_first_chunk() -> None:
    emitters, _sink, _ = _make_emitters()
    emitters._session.awaiting_first_chunk = True

    await emitters.handle_stream_event(ThinkingDelta(text="hmm"), "stream_1")

    assert emitters._session.awaiting_first_chunk is False


@pytest.mark.asyncio
async def test_handle_stream_event_token_delta_clears_awaiting_first_chunk() -> None:
    emitters, _sink, _ = _make_emitters()
    emitters._session.awaiting_first_chunk = True

    await emitters.handle_stream_event(TokenDelta(text="hi"), "stream_1")

    assert emitters._session.awaiting_first_chunk is False


@pytest.mark.asyncio
async def test_handle_stream_event_tool_call_arg_delta_clears_awaiting_first_chunk() -> None:
    emitters, _sink, _ = _make_emitters()
    emitters._session.awaiting_first_chunk = True

    await emitters.handle_stream_event(
        ToolCallArgDelta(tool_name="run_command", text='{"comm'), "stream_1"
    )

    assert emitters._session.awaiting_first_chunk is False


@pytest.mark.asyncio
async def test_handle_stream_event_turn_end_does_not_clear_awaiting_first_chunk() -> None:
    # TurnEnd isn't a "real content" delta, so it must not be mistaken for one.
    emitters, _sink, _ = _make_emitters()
    emitters._session.awaiting_first_chunk = True
    usage = Usage(
        input_tokens=1, output_tokens=1, cache_write_tokens=0, cache_read_tokens=0, model="m"
    )

    await emitters.handle_stream_event(TurnEnd(usage=usage, stop_reason="end_turn"), "stream_1")

    assert emitters._session.awaiting_first_chunk is True


@pytest.mark.asyncio
async def test_emit_state_also_emits_context_stats() -> None:
    emitters, sink, _ = _make_emitters(stats={"current_tokens": 42})

    await emitters.emit_state()

    kinds = [env.payload["type"] for env in sink.sent]
    assert kinds == ["state", "context.stats"]
    assert sink.sent[1].payload["current_tokens"] == 42


@pytest.mark.asyncio
async def test_emit_context_compacting() -> None:
    emitters, sink, _ = _make_emitters()

    await emitters.emit_context_compacting(True)

    assert sink.sent[0].payload == {"type": "context.compacting", "active": True}


@pytest.mark.asyncio
async def test_emit_usage_reports_tokens_and_running_cost() -> None:
    emitters, sink, transient = _make_emitters()
    emitters.add_cost(1.23)
    usage = Usage(
        input_tokens=10, output_tokens=20, cache_write_tokens=1, cache_read_tokens=2, model="m"
    )
    turn_end = TurnEnd(usage=usage, stop_reason="end_turn")
    emitters.add_tokens_from_usage(usage)

    await emitters.emit_usage(turn_end, "claude-x", 2.5, "kodo_guide")

    payload = sink.sent[0].payload
    assert payload["type"] == "usage.update"
    assert payload["cumulative_usd"] == 1.23
    assert payload["cumulative_input_tokens"] == transient.cumulative_input_tokens == 13
    assert payload["cumulative_input_tokens_uncached"] == 10
    assert transient.cumulative_input_tokens_uncached == 10
    assert payload["cumulative_output_tokens"] == transient.cumulative_output_tokens == 20
    assert payload["duration_seconds"] == 2.5
    assert payload["last_call_tokens"] == {
        "input": 10,
        "output": 20,
        "cache_write": 1,
        "cache_read": 2,
    }
    assert payload["model"] == "claude-x"
    assert payload["usd_cost"] == usage.usd_cost
    assert payload["stop_reason"] == "end_turn"
    assert payload["agent"] == "kodo_guide"


@pytest.mark.asyncio
async def test_emit_usage_persists_marker_to_main_log_when_no_active_subsession() -> None:
    emitters, _sink, transient = _make_emitters()
    usage = Usage(
        input_tokens=10, output_tokens=20, cache_write_tokens=1, cache_read_tokens=2, model="m"
    )
    turn_end = TurnEnd(usage=usage, stop_reason="end_turn")

    await emitters.emit_usage(turn_end, "claude-x", 2.5, "kodo_guide")

    assert len(transient.markers) == 1
    assert transient.markers[0]["type"] == "usage"
    assert transient.markers[0]["duration_seconds"] == 2.5
    assert transient.markers[0]["agent"] == "kodo_guide"
    assert transient.subsession_markers == []


@pytest.mark.asyncio
async def test_emit_usage_persists_marker_to_active_subsession() -> None:
    emitters, _sink, transient = _make_emitters()
    transient.active_subsession = {"subsession_id": "sub-1"}
    usage = Usage(
        input_tokens=10, output_tokens=20, cache_write_tokens=1, cache_read_tokens=2, model="m"
    )
    turn_end = TurnEnd(usage=usage, stop_reason="end_turn")

    await emitters.emit_usage(turn_end, "claude-x", 2.5, "kodo_narrative_author")

    assert transient.markers == []
    assert len(transient.subsession_markers) == 1
    sid, marker = transient.subsession_markers[0]
    assert sid == "sub-1"
    assert marker["type"] == "usage"
    assert marker["agent"] == "kodo_narrative_author"


@pytest.mark.asyncio
async def test_emit_usage_totals_has_no_call_tokens() -> None:
    emitters, sink, transient = _make_emitters()
    emitters.add_cost(0.01)
    transient.add_tokens(100, 60, 20)

    await emitters.emit_usage_totals()

    payload = sink.sent[0].payload
    assert payload["last_call_tokens"] is None
    assert payload["cumulative_usd"] == 0.01
    assert payload["cumulative_input_tokens"] == 100
    assert payload["cumulative_input_tokens_uncached"] == 60
    assert payload["cumulative_output_tokens"] == 20
    assert payload["model"] == ""


def test_add_tokens_from_usage_accumulates_in_transient() -> None:
    emitters, _sink, transient = _make_emitters()
    usage_a = Usage(
        input_tokens=10, output_tokens=5, cache_write_tokens=2, cache_read_tokens=3, model="m"
    )
    usage_b = Usage(
        input_tokens=4, output_tokens=1, cache_write_tokens=0, cache_read_tokens=0, model="m"
    )

    emitters.add_tokens_from_usage(usage_a)
    emitters.add_tokens_from_usage(usage_b)

    # input_tokens + cache_read + cache_write per call, summed across both.
    assert transient.cumulative_input_tokens == (10 + 3 + 2) + (4 + 0 + 0)
    assert transient.cumulative_input_tokens_uncached == 10 + 4
    assert transient.cumulative_output_tokens == 5 + 1


@pytest.mark.asyncio
async def test_emit_session_naming() -> None:
    emitters, sink, _ = _make_emitters()
    await emitters.emit_session_naming(True)
    assert sink.sent[0].payload == {"type": "session.naming", "active": True}


@pytest.mark.asyncio
async def test_emit_web_search_note() -> None:
    emitters, sink, _ = _make_emitters()
    await emitters.emit_web_search_note("tc_1", "found something")
    assert sink.sent[0].payload == {
        "type": "web_search.note",
        "tool_call_id": "tc_1",
        "text": "found something",
    }


@pytest.mark.asyncio
async def test_notify_tool_call_in_progress() -> None:
    emitters, sink, _ = _make_emitters()
    await emitters.notify_tool_call_in_progress("tc_9")
    assert sink.sent[0].payload == {"type": "agent.tool_call_in_progress", "tool_call_id": "tc_9"}


@pytest.mark.asyncio
async def test_emit_error_persists_marker_and_sends_event() -> None:
    emitters, sink, transient = _make_emitters()

    await emitters.emit_error("boom", recoverable=True)

    assert transient.markers[0]["type"] == "error"
    assert transient.markers[0]["message"] == "boom"
    assert transient.markers[0]["recoverable"] is True

    payload = sink.sent[0].payload
    assert payload["code"] == "runtime_error"
    assert payload["message"] == "boom"
    assert payload["recoverable"] is True


@pytest.mark.asyncio
async def test_emit_error_persists_to_active_subsession_not_main_log() -> None:
    """A subsession's own error must land in its own log, never the parent's
    (the checkpoint jail-escape investigation's original observation: an
    error mid-subsession was misattributed to the top-level session.jsonl)."""
    emitters, _sink, transient = _make_emitters()
    transient.active_subsession = {"subsession_id": "sub-1"}

    await emitters.emit_error("boom", recoverable=True)

    assert transient.markers == []
    assert len(transient.subsession_markers) == 1
    sid, marker = transient.subsession_markers[0]
    assert sid == "sub-1"
    assert marker["type"] == "error"


@pytest.mark.asyncio
async def test_emit_agent_started_includes_component() -> None:
    emitters, sink, _ = _make_emitters()
    emitters._session.component = "planning"

    await emitters.emit_agent_started("kodo_guide")

    assert sink.sent[0].payload == {
        "type": "agent.started",
        "agent": "kodo_guide",
        "component": "planning",
    }


@pytest.mark.asyncio
async def test_emit_agent_finished_includes_status_ok() -> None:
    emitters, sink, _ = _make_emitters()

    await emitters.emit_agent_finished("kodo_guide")

    assert sink.sent[0].payload == {
        "type": "agent.finished",
        "agent": "kodo_guide",
        "component": None,
        "status": "ok",
    }
