"""Tests for ``kodo.llms.openai._gpt`` -- the OpenAI GPT LLM plugin.

Mirrors test_claude.py's shape (the Anthropic plugin's equivalent). Covers:
* :func:`_reasoning_effort_for` thinking-tier mapping.
* :func:`_map_stop_reason`.
* :class:`GPTPlugin` properties (``name``, ``supported_models``).
* :meth:`GPTPlugin.cancel` sets the cancel event.
* :meth:`GPTPlugin.stream_query` delegates to the internal stream.
* :meth:`GPTPlugin.__raw_stream` parses Responses API stream events.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import aiohttp
import pytest
from openai.resources.responses import AsyncResponses
from openai.types.responses import Response, ResponseIncompleteEvent, ResponseUsage
from openai.types.responses.response import IncompleteDetails

from kodo.llms import CloudCatalogView, StreamEvent
from kodo.llms._interface import (
    ThinkingDelta,
    TokenDelta,
    ToolCallArgDelta,
    ToolCallEvent,
    TurnEnd,
)
from kodo.llms.cloud_catalog import CloudCatalogStore, CloudModelInfo, clamp_thinking_tier
from kodo.llms.openai import OpenAICatalogSource
from kodo.llms.openai._gpt import (
    GPTPlugin,
    _map_stop_reason,
)

_CATALOG = CloudCatalogView("openai", Path("/nonexistent-kodo-dir"))


# ---------------------------------------------------------------------------


def _make_response(status: str = "completed", incomplete_reason: str | None = None) -> MagicMock:
    response = MagicMock()
    response.status = status
    if incomplete_reason is not None:
        response.incomplete_details = MagicMock(reason=incomplete_reason)
    else:
        response.incomplete_details = None
    return response


def test_map_stop_reason_completed_no_tool_call_is_end_turn() -> None:
    assert _map_stop_reason(_make_response("completed"), made_tool_call=False) == "end_turn"


def test_map_stop_reason_completed_with_tool_call_is_tool_use() -> None:
    assert _map_stop_reason(_make_response("completed"), made_tool_call=True) == "tool_use"


def test_map_stop_reason_incomplete_max_output_tokens_is_max_tokens() -> None:
    response = _make_response("incomplete", incomplete_reason="max_output_tokens")
    assert _map_stop_reason(response, made_tool_call=False) == "max_tokens"


def test_map_stop_reason_incomplete_content_filter_is_incomplete() -> None:
    response = _make_response("incomplete", incomplete_reason="content_filter")
    assert _map_stop_reason(response, made_tool_call=False) == "incomplete"


def test_map_stop_reason_incomplete_with_no_details_is_incomplete() -> None:
    response = _make_response("incomplete")
    assert _map_stop_reason(response, made_tool_call=False) == "incomplete"


# ---------------------------------------------------------------------------
# GPTPlugin -- properties
# ---------------------------------------------------------------------------


def test_gpt_plugin_name() -> None:
    plugin = GPTPlugin(api_key="test-key-123", catalog=_CATALOG)
    assert plugin.name == "openai"


def test_gpt_plugin_supported_models() -> None:
    plugin = GPTPlugin(api_key="test-key-123", catalog=_CATALOG)
    models = plugin.supported_models
    assert isinstance(models, list)
    assert len(models) >= 1
    assert all(isinstance(m, str) for m in models)
    assert "gpt-5.6-sol" in models


# ---------------------------------------------------------------------------
# GPTPlugin -- cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gpt_plugin_cancel_no_stream_id() -> None:
    plugin = GPTPlugin(api_key="test-key-123", catalog=_CATALOG)
    await plugin.cancel("nonexistent-stream")  # should not raise


@pytest.mark.asyncio
async def test_gpt_plugin_cancel_sets_event() -> None:
    plugin = GPTPlugin(api_key="test-key-123", catalog=_CATALOG)
    event = asyncio.Event()
    plugin._GPTPlugin__cancel_events["stream-1"] = event

    await plugin.cancel("stream-1")
    assert event.is_set()


@pytest.mark.asyncio
async def test_gpt_plugin_cancel_unknown_stream_is_noop() -> None:
    plugin = GPTPlugin(api_key="test-key-123", catalog=_CATALOG)
    event = asyncio.Event()
    plugin._GPTPlugin__cancel_events["stream-1"] = event

    await plugin.cancel("stream-999")
    assert not event.is_set()


# ---------------------------------------------------------------------------
# GPTPlugin -- stream_query (mocked internal)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gpt_stream_query_yields_from_inner() -> None:
    """stream_query delegates to __stream_with_retry which yields from __raw_stream."""
    plugin = GPTPlugin(api_key="test-key-123", catalog=_CATALOG)
    captured_args: dict[str, Any] = {}

    async def _fake_with_retry(**kwargs: Any) -> Any:
        captured_args.update(kwargs)

        class _FakeEvent:
            type = "response.output_text.delta"

        yield _FakeEvent()

    plugin._GPTPlugin__stream_with_retry = _fake_with_retry

    events = []
    async for event in plugin.stream_query(
        stream_id="s1",
        model="gpt-5.6-sol",
        system="You are helpful.",
        messages=[],
        tools=[],
        cache_breakpoints=[],
        thinking_level=None,
    ):
        events.append(event)

    assert len(events) >= 1
    assert captured_args["stream_id"] == "s1"
    assert captured_args["model"] == "gpt-5.6-sol"


# ---------------------------------------------------------------------------
# __raw_stream -- parsing the Responses API stream
# ---------------------------------------------------------------------------


def _make_text_delta(text: str, item_id: str = "item_1") -> Any:
    from openai.types.responses import ResponseTextDeltaEvent

    return ResponseTextDeltaEvent(
        type="response.output_text.delta",
        content_index=0,
        delta=text,
        item_id=item_id,
        logprobs=[],
        output_index=0,
        sequence_number=0,
    )


def _make_reasoning_delta(text: str, item_id: str = "item_1") -> Any:
    from openai.types.responses import ResponseReasoningSummaryTextDeltaEvent

    return ResponseReasoningSummaryTextDeltaEvent(
        type="response.reasoning_summary_text.delta",
        delta=text,
        item_id=item_id,
        output_index=0,
        sequence_number=0,
        summary_index=0,
    )


def _make_function_tool_call(
    call_id: str, name: str, arguments: str, item_id: str | None = None
) -> Any:
    from openai.types.responses import ResponseFunctionToolCall

    return ResponseFunctionToolCall(
        type="function_call",
        call_id=call_id,
        name=name,
        arguments=arguments,
        id=item_id,
    )


def _make_output_item_added(item: Any) -> Any:
    from openai.types.responses import ResponseOutputItemAddedEvent

    return ResponseOutputItemAddedEvent(
        type="response.output_item.added", item=item, output_index=0, sequence_number=0
    )


def _make_output_item_done(item: Any) -> Any:
    from openai.types.responses import ResponseOutputItemDoneEvent

    return ResponseOutputItemDoneEvent(
        type="response.output_item.done", item=item, output_index=0, sequence_number=0
    )


def _make_function_call_arg_delta(item_id: str, delta: str) -> Any:
    from openai.types.responses import ResponseFunctionCallArgumentsDeltaEvent

    return ResponseFunctionCallArgumentsDeltaEvent(
        type="response.function_call_arguments.delta",
        delta=delta,
        item_id=item_id,
        output_index=0,
        sequence_number=0,
    )


def _make_final_response(
    input_tokens: int = 10,
    output_tokens: int = 5,
    cached_tokens: int = 0,
    status: str = "completed",
    cache_write_tokens: int = 0,
) -> MagicMock:
    usage = MagicMock()
    usage.input_tokens = input_tokens
    usage.output_tokens = output_tokens
    usage.input_tokens_details = MagicMock(
        cached_tokens=cached_tokens, cache_write_tokens=cache_write_tokens
    )
    final = MagicMock()
    final.usage = usage
    final.status = status
    final.incomplete_details = None
    return final


class _FakeResponseStreamCtx:
    """A proper async context manager mirroring test_claude.py's _FakeStreamCtx."""

    def __init__(self, events: list, final: MagicMock | None = None) -> None:
        self._events = list(events)
        self._idx = 0
        self._final = final

    async def __aenter__(self) -> _FakeResponseStreamCtx:
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    def __aiter__(self) -> _FakeResponseStreamCtx:
        return self

    async def __anext__(self) -> Any:
        if self._idx < len(self._events):
            event = self._events[self._idx]
            self._idx += 1
            return event
        raise StopAsyncIteration

    async def get_final_response(self) -> MagicMock:
        if self._final is not None:
            return self._final
        return _make_final_response()


def _make_plugin() -> GPTPlugin:
    return GPTPlugin(api_key="test-key", catalog=_CATALOG)


def _patch_client(plugin: GPTPlugin, stream_events: list, final: MagicMock | None = None) -> None:
    fake_stream = _FakeResponseStreamCtx(stream_events, final)
    plugin._GPTPlugin__client.responses.stream = MagicMock(return_value=fake_stream)  # type: ignore[method-assign]


def _not_cancelled() -> MagicMock:
    event = MagicMock(spec=asyncio.Event)
    event.is_set.return_value = False
    return event


@pytest.mark.asyncio
async def test_gpt_raw_stream_yields_text_tokens() -> None:
    plugin = _make_plugin()
    events_in = [_make_text_delta("Hello"), _make_text_delta(" world")]
    final = _make_final_response()
    _patch_client(plugin, events_in, final)

    events = []
    async for event in plugin._GPTPlugin__raw_stream(
        cancel_event=_not_cancelled(),
        model="gpt-5.6-sol",
        system="You are helpful.",
        messages=[],
        tools=[],
        cache_breakpoints=[],
        thinking_level=None,
    ):
        events.append(event)

    token_events = [e for e in events if isinstance(e, TokenDelta)]
    assert len(token_events) == 2
    assert token_events[0].text == "Hello"
    assert token_events[1].text == " world"
    assert any(isinstance(e, TurnEnd) for e in events)


@pytest.mark.asyncio
async def test_gpt_raw_stream_yields_reasoning_summary() -> None:
    plugin = _make_plugin()
    events_in = [_make_reasoning_delta("Let me think about this")]
    final = _make_final_response()
    _patch_client(plugin, events_in, final)

    events = []
    async for event in plugin._GPTPlugin__raw_stream(
        cancel_event=_not_cancelled(),
        model="gpt-5.6-sol",
        system="You are helpful.",
        messages=[],
        tools=[],
        cache_breakpoints=[],
        thinking_level=None,
    ):
        events.append(event)

    thinking_events = [e for e in events if isinstance(e, ThinkingDelta)]
    assert len(thinking_events) == 1
    assert thinking_events[0].text == "Let me think about this"


@pytest.mark.asyncio
async def test_gpt_raw_stream_yields_tool_call() -> None:
    plugin = _make_plugin()
    tool_call = _make_function_tool_call(
        "call_1", "read_file", '{"path": "/foo/bar.py"}', item_id="item_1"
    )
    events_in = [
        _make_output_item_added(tool_call),
        _make_function_call_arg_delta("item_1", '{"path"'),
        _make_function_call_arg_delta("item_1", ': "/foo/bar.py"}'),
        _make_output_item_done(tool_call),
    ]
    final = _make_final_response()
    _patch_client(plugin, events_in, final)

    events = []
    async for event in plugin._GPTPlugin__raw_stream(
        cancel_event=_not_cancelled(),
        model="gpt-5.6-sol",
        system="You are helpful.",
        messages=[],
        tools=[],
        cache_breakpoints=[],
        thinking_level=None,
    ):
        events.append(event)

    tool_events = [e for e in events if isinstance(e, ToolCallEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].tool_name == "read_file"
    assert tool_events[0].tool_use_id == "call_1"
    assert tool_events[0].tool_input == {"path": "/foo/bar.py"}

    arg_events = [e for e in events if isinstance(e, ToolCallArgDelta)]
    assert len(arg_events) == 2
    # The tool name is already known from output_item.added, before any
    # argument fragment has arrived -- unlike llama.cpp's Chat Completions
    # deltas, where the name may lag the first fragment.
    assert all(e.tool_name == "read_file" for e in arg_events)

    turn_ends = [e for e in events if isinstance(e, TurnEnd)]
    assert turn_ends[0].stop_reason == "tool_use"


@pytest.mark.asyncio
async def test_gpt_raw_stream_tool_call_malformed_json() -> None:
    plugin = _make_plugin()
    tool_call = _make_function_tool_call(
        "call_1", "write_file", "not valid json {", item_id="item_1"
    )
    events_in = [_make_output_item_added(tool_call), _make_output_item_done(tool_call)]
    final = _make_final_response()
    _patch_client(plugin, events_in, final)

    events = []
    async for event in plugin._GPTPlugin__raw_stream(
        cancel_event=_not_cancelled(),
        model="gpt-5.6-sol",
        system="You are helpful.",
        messages=[],
        tools=[],
        cache_breakpoints=[],
        thinking_level=None,
    ):
        events.append(event)

    tool_events = [e for e in events if isinstance(e, ToolCallEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].tool_input == {"_raw": "not valid json {"}


@pytest.mark.asyncio
async def test_gpt_raw_stream_cancel_stops_early() -> None:
    plugin = _make_plugin()
    cancel_event = asyncio.Event()
    cancel_event.set()
    final = _make_final_response()
    _patch_client(plugin, [_make_text_delta("partial")], final)

    events = []
    async for event in plugin._GPTPlugin__raw_stream(
        cancel_event=cancel_event,
        model="gpt-5.6-sol",
        system="You are helpful.",
        messages=[],
        tools=[],
        cache_breakpoints=[],
        thinking_level=None,
    ):
        events.append(event)

    token_events = [e for e in events if isinstance(e, TokenDelta)]
    assert len(token_events) == 0
    assert not any(isinstance(e, TurnEnd) for e in events)


@pytest.mark.asyncio
async def test_gpt_raw_stream_stop_reason_max_tokens() -> None:
    plugin = _make_plugin()
    final = _make_final_response(status="incomplete")
    final.incomplete_details = MagicMock(reason="max_output_tokens")
    _patch_client(plugin, [], final)

    events = []
    async for event in plugin._GPTPlugin__raw_stream(
        cancel_event=_not_cancelled(),
        model="gpt-5.6-sol",
        system="You are helpful.",
        messages=[],
        tools=[],
        cache_breakpoints=[],
        thinking_level=None,
    ):
        events.append(event)

    turn_ends = [e for e in events if isinstance(e, TurnEnd)]
    assert turn_ends[0].stop_reason == "max_tokens"


@pytest.mark.asyncio
async def test_gpt_raw_stream_no_tool_call_is_end_turn() -> None:
    plugin = _make_plugin()
    final = _make_final_response()
    _patch_client(plugin, [_make_text_delta("hi")], final)

    events = []
    async for event in plugin._GPTPlugin__raw_stream(
        cancel_event=_not_cancelled(),
        model="gpt-5.6-sol",
        system="You are helpful.",
        messages=[],
        tools=[],
        cache_breakpoints=[],
        thinking_level=None,
    ):
        events.append(event)

    turn_ends = [e for e in events if isinstance(e, TurnEnd)]
    assert turn_ends[0].stop_reason == "end_turn"


# ---------------------------------------------------------------------------
# Public stream_query against a recorded catalog and recorded usage
# ---------------------------------------------------------------------------

_FIXTURES = Path(__file__).parent / "fixtures" / "openai"


class _FakeModelsResponse:
    def __init__(self, payload: object) -> None:
        self.__payload = payload

    def raise_for_status(self) -> None:
        return None

    async def json(self) -> object:
        return self.__payload

    async def __aenter__(self) -> _FakeModelsResponse:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeModelsSession:
    def get(self, url: str, **kwargs: object) -> _FakeModelsResponse:
        return _FakeModelsResponse(json.loads((_FIXTURES / "models_list.json").read_text()))


async def _recorded_catalog(kodo_dir: Path) -> CloudCatalogView:
    """The catalog OpenAI's recorded model list yields, stored under *kodo_dir*."""
    session = cast(aiohttp.ClientSession, _FakeModelsSession())
    models = await OpenAICatalogSource().fetch("sk-test", session)
    CloudCatalogStore(kodo_dir).write("openai", models, 1.0)
    return CloudCatalogView("openai", kodo_dir)


async def _run(
    view: CloudCatalogView,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    thinking_level: str | None,
    events: list[object],
    final: object,
) -> tuple[dict[str, object], list[StreamEvent]]:
    """Stream one turn through the public API; return the request kwargs and events."""
    sent: dict[str, object] = {}

    def fake_stream(*args: object, **kwargs: object) -> _FakeResponseStreamCtx:
        sent.update(kwargs)
        return _FakeResponseStreamCtx(events, cast(MagicMock, final))

    monkeypatch.setattr(AsyncResponses, "stream", fake_stream)
    plugin = GPTPlugin("sk-test", view)
    out = [
        e
        async for e in plugin.stream_query(
            stream_id="s",
            model=model,
            system="sys",
            messages=[],
            tools=[],
            cache_breakpoints=[],
            thinking_level=thinking_level,
        )
    ]
    return sent, out


async def test_request_shape_follows_each_models_catalog_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = await _recorded_catalog(tmp_path)
    family = view.thinking_family
    assert family is not None
    for model in view.models():
        for level in (*family.tiers, None):
            sent, _ = await _run(
                view, monkeypatch, model.model_id, level, [], _make_final_response()
            )
            tier = clamp_thinking_tier(level or family.default, model.thinking_tiers, family.tiers)
            expected = {"effort": tier, "summary": "auto"} if tier else {"summary": "auto"}
            assert sent["reasoning"] == expected, (model, level)
            assert sent["model"] == model.model_id
            assert sent["store"] is False
            assert "max_output_tokens" not in sent  # the model's own ceiling applies


async def test_a_model_without_catalog_tiers_gets_no_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    CloudCatalogStore(tmp_path).write(
        "openai", [CloudModelInfo(vendor="openai", model_id="gpt-7-astra", name="x")], 1.0
    )
    view = CloudCatalogView("openai", tmp_path)
    sent, _ = await _run(view, monkeypatch, "gpt-7-astra", "max", [], _make_final_response())
    assert sent["reasoning"] == {"summary": "auto"}


def _turn_end(events: list[StreamEvent]) -> TurnEnd:
    ends = [e for e in events if isinstance(e, TurnEnd)]
    assert len(ends) == 1
    return ends[0]


@pytest.mark.parametrize(
    ("prompt", "cached", "written", "uncached"),
    [
        (100, 20, 0, 80),
        # The prompt-caching guide's own example: "1,000 input tokens are
        # ordinary input: 12000 - 4000 - 7000".
        (12000, 4000, 7000, 1000),
        (5, 10, 0, 0),  # never below zero
    ],
)
async def test_usage_input_tokens_exclude_cached_and_written_tokens(
    prompt: int,
    cached: int,
    written: int,
    uncached: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view = await _recorded_catalog(tmp_path)
    final = _make_final_response(
        input_tokens=prompt, output_tokens=7, cached_tokens=cached, cache_write_tokens=written
    )
    model = view.models()[0].model_id
    _, events = await _run(view, monkeypatch, model, None, [], final)
    usage = _turn_end(events).usage
    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (
        uncached,
        cached,
        written,
    )
    assert usage.output_tokens == 7


async def test_cached_tokens_are_billed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D5: a cached token costs the cache-read rate only, not input + cache-read."""
    view = await _recorded_catalog(tmp_path)
    for model in view.models():
        pricing = model.pricing
        assert pricing is not None
        final = _make_final_response(input_tokens=10_000, output_tokens=0, cached_tokens=9_000)
        _, events = await _run(view, monkeypatch, model.model_id, None, [], final)
        usage = _turn_end(events).usage
        expected = (1_000 * pricing.base.input + 9_000 * pricing.base.cache_read) / 1e6
        assert pricing.cost(usage) == pytest.approx(expected), model.model_id


@pytest.mark.parametrize(("cached", "written"), [(None, None), (200, 100)])
async def test_recorded_usage_object_parses_into_uncached_input(
    cached: int | None,
    written: int | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real Responses usage object (recorded 2026-12-13) carries cache reads and writes.

    The recorded call cached nothing, so the second case puts non-zero counts
    into the recorded object's own fields: a misnamed field would then show.
    """
    recorded = json.loads((_FIXTURES / "responses_usage_incomplete.json").read_text())
    raw = recorded["usage"]
    details = raw["input_tokens_details"]
    if cached is not None and written is not None:
        details["cached_tokens"], details["cache_write_tokens"] = cached, written
    final = Response.model_construct(
        status=recorded["status"],
        incomplete_details=IncompleteDetails(**recorded["incomplete_details"]),
        usage=ResponseUsage.model_validate(raw),
    )
    view = await _recorded_catalog(tmp_path)
    _, events = await _run(view, monkeypatch, recorded["model"], "max", [], final)
    end = _turn_end(events)
    assert end.usage.input_tokens == (
        raw["input_tokens"] - details["cached_tokens"] - details["cache_write_tokens"]
    )
    assert end.usage.cache_read_tokens == details["cached_tokens"]
    assert end.usage.cache_write_tokens == details["cache_write_tokens"]
    assert end.usage.output_tokens == raw["output_tokens"]


async def test_a_response_cut_short_ends_the_turn_with_max_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream ending in `response.incomplete` (no `response.completed`) still ends the turn."""
    recorded = json.loads((_FIXTURES / "responses_usage_incomplete.json").read_text())
    response = Response.model_construct(
        status="incomplete",
        incomplete_details=IncompleteDetails(reason="max_output_tokens"),
        usage=ResponseUsage.model_validate(recorded["usage"]),
    )
    incomplete = ResponseIncompleteEvent.model_construct(
        type="response.incomplete", response=response, sequence_number=1
    )

    class _NoCompletedEvent(_FakeResponseStreamCtx):
        async def get_final_response(self) -> MagicMock:
            raise RuntimeError("Didn't receive a `response.completed` event.")

    sent: dict[str, object] = {}

    def fake_stream(*args: object, **kwargs: object) -> _FakeResponseStreamCtx:
        sent.update(kwargs)
        return _NoCompletedEvent([_make_text_delta("Hi"), incomplete])

    monkeypatch.setattr(AsyncResponses, "stream", fake_stream)
    view = await _recorded_catalog(tmp_path)
    plugin = GPTPlugin("sk-test", view)
    events = [
        e
        async for e in plugin.stream_query(
            stream_id="s",
            model=recorded["model"],
            system="sys",
            messages=[],
            tools=[],
            cache_breakpoints=[],
        )
    ]
    end = _turn_end(events)
    assert end.stop_reason == "max_tokens"
    assert end.usage.output_tokens == recorded["usage"]["output_tokens"]
