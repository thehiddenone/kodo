"""OpenAI GPT LLM plugin — Responses API streaming, reasoning, and usage tracking."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator

import openai
from openai.types.responses import (
    Response,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionToolCall,
    ResponseIncompleteEvent,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseTextDeltaEvent,
)

from kodo.llms._interface import (
    LLMPlugin,
    Message,
    StreamEvent,
    ThinkingDelta,
    TokenDelta,
    ToolCallArgDelta,
    ToolCallEvent,
    ToolSpec,
    TurnEnd,
    Usage,
)
from kodo.llms.cloud_catalog import CloudCatalogView

from ._convert import build_input_items, build_tool_defs
from ._retry import with_retry_iter

__all__ = ["GPTPlugin"]

_log = logging.getLogger(__name__)

# Request shape (doc/CLOUD_CATALOG.md §7). Reasoning effort is
# session-controlled: the engine passes the session's thinking_level (the
# "openai_reasoning_effort" family in _catalog_table.py) and the catalog view
# clamps it to the model's own `thinking_tiers`
# (CloudCatalogView.request_tier) before it lands in the Responses API's
# `reasoning.effort` (https://developers.openai.com/api/docs/guides/reasoning).
# The tier slugs are that parameter's own vocabulary, so no translation table
# is needed; a model whose catalog entry lists no tiers gets no effort field
# at all, and a model absent from the catalog gets the session tier as is.
#
# OpenAI models need no vendor-private hints today: every drivable model
# takes the same Responses request. `max_output_tokens` is not sent: omitting
# it lets a model use its whole output ceiling, which is exactly what the
# catalog's `max_output_tokens` records, so sending it could only add a
# rejection when a table value goes stale.


def _reasoning_param(tier: str) -> dict[str, object]:
    """The Responses API ``reasoning`` field for a (clamped) tier; ``""`` sends no effort."""
    return {"effort": tier, "summary": "auto"} if tier else {"summary": "auto"}


def _usage_from(response: Response, model: str) -> Usage:
    """Kōdo's :class:`Usage` for a finished Response (doc/CLOUD_CATALOG.md D5).

    OpenAI's ``usage.input_tokens`` is the whole prompt: it already contains
    ``input_tokens_details.cached_tokens`` (cache reads) and
    ``input_tokens_details.cache_write_tokens`` (cache writes) -- the three do
    not overlap (https://developers.openai.com/api/docs/guides/prompt-caching:
    "1,000 input tokens are ordinary input: ``12000 - 4000 - 7000``").
    ``Usage.input_tokens`` is uncached input, so both are subtracted (never
    below zero); otherwise cached tokens would be billed at the full input
    rate *and* again at the cache rate.
    """
    raw = response.usage
    if raw is None:
        return Usage(
            input_tokens=0, output_tokens=0, cache_write_tokens=0, cache_read_tokens=0, model=model
        )
    details = raw.input_tokens_details
    cache_read = int(getattr(details, "cached_tokens", 0) or 0)
    cache_write = int(getattr(details, "cache_write_tokens", 0) or 0)
    return Usage(
        input_tokens=max(0, raw.input_tokens - cache_read - cache_write),
        output_tokens=raw.output_tokens,
        cache_write_tokens=cache_write,
        cache_read_tokens=cache_read,
        model=model,
    )


def _map_stop_reason(response: Response, made_tool_call: bool) -> str:
    """Map a finished Response to kodo's canonical stop-reason vocabulary.

    ``"max_tokens"`` is the one value with real downstream behavior --
    ``runtime/_engine/_watchdog.py``'s truncated-generation check reads it
    verbatim, matching what llama.cpp's plugin already reports for the same
    condition.
    """
    if response.status == "incomplete":
        reason = response.incomplete_details.reason if response.incomplete_details else None
        return "max_tokens" if reason == "max_output_tokens" else "incomplete"
    return "tool_use" if made_tool_call else "end_turn"


class GPTPlugin(LLMPlugin):
    """OpenAI implementation of :class:`~kodo.llms._interface.LLMPlugin`.

    Uses the official ``openai`` Python SDK's Responses API, with
    exponential-backoff retries (mirroring the Anthropic plugin's FR-LLM-05)
    and cancellation support (FR-LLM-07). Prompt caching is automatic on
    OpenAI's side -- there is no explicit cache-breakpoint mechanism to
    implement, unlike the Anthropic plugin.
    """

    __client: openai.AsyncOpenAI
    __catalog: CloudCatalogView
    __cancel_events: dict[str, asyncio.Event]

    def __init__(self, api_key: str, catalog: CloudCatalogView) -> None:
        """Initialise with an OpenAI API key and the OpenAI catalog.

        Args:
            api_key (str): OpenAI API key (not written to disk per NFR-06).
            catalog (CloudCatalogView): The OpenAI model catalog.
        """
        # max_retries=0: kodo.llms._provider_retry/_gateway own retry/backoff.
        self.__client = openai.AsyncOpenAI(api_key=api_key, max_retries=0)
        self.__catalog = catalog
        self.__cancel_events = {}

    @property
    def name(self) -> str:
        return "openai"

    @property
    def supported_models(self) -> list[str]:
        return [m.model_id for m in self.__catalog.models()]

    def stream_query(
        self,
        *,
        stream_id: str,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        cache_breakpoints: list[int],
        thinking_level: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a GPT response via the Responses API, with retry.

        Args:
            stream_id (str): Caller-supplied ID; pass to :meth:`cancel` to abort.
            model (str): GPT model identifier.
            system (str): System prompt text (sent as ``instructions=``).
            messages (list[Message]): Conversation history.
            tools (list[ToolSpec]): Tools the model may invoke.
            cache_breakpoints (list[int]): Accepted for interface parity;
                ignored -- Responses API caching is automatic.
            thinking_level (str | None): The session's reasoning tier for the
                ``"openai"`` thinking family (``"low"``/``"medium"``/
                ``"high"``/``"xhigh"``/``"max"``), or ``None`` for the family
                default. Sent as ``reasoning.effort``, clamped to the tiers
                the model's catalog entry lists.

        Yields:
            StreamEvent: Token/reasoning deltas, tool calls, then :class:`TurnEnd`.
        """
        return self.__stream_with_retry(
            stream_id=stream_id,
            model=model,
            system=system,
            messages=messages,
            tools=tools,
            cache_breakpoints=cache_breakpoints,
            thinking_level=thinking_level,
        )

    async def cancel(self, stream_id: str) -> None:
        """Signal an in-flight stream to stop within 1 second.

        Args:
            stream_id (str): ID from the matching :meth:`stream_query` call.
        """
        event = self.__cancel_events.get(stream_id)
        if event is not None:
            event.set()
            _log.debug("Cancel signal sent for stream %s", stream_id)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def __stream_with_retry(
        self,
        *,
        stream_id: str,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        cache_breakpoints: list[int],
        thinking_level: str | None,
    ) -> AsyncIterator[StreamEvent]:
        cancel_event = asyncio.Event()
        self.__cancel_events[stream_id] = cancel_event
        try:
            async for event in with_retry_iter(
                lambda: self.__raw_stream(
                    cancel_event=cancel_event,
                    model=model,
                    system=system,
                    messages=messages,
                    tools=tools,
                    cache_breakpoints=cache_breakpoints,
                    thinking_level=thinking_level,
                )
            ):
                yield event
        finally:
            self.__cancel_events.pop(stream_id, None)

    async def __raw_stream(
        self,
        *,
        cancel_event: asyncio.Event,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        cache_breakpoints: list[int],
        thinking_level: str | None,
    ) -> AsyncIterator[StreamEvent]:
        del cache_breakpoints  # Responses API caching is automatic -- see _convert.py

        input_items = build_input_items(messages)
        tool_defs = build_tool_defs(tools)

        item_names: dict[str, str] = {}  # streaming item id -> tool name
        made_tool_call = False
        # A response cut short (e.g. at max_output_tokens) ends with
        # `response.incomplete`, not `response.completed`, and the SDK's
        # get_final_response() raises on that -- keep the event's response.
        incomplete: Response | None = None

        # model/input/tools are plain dicts/strings built above (not the SDK's
        # own narrow param TypedDicts/Literals), so this can't statically match
        # either .stream() overload -- same imprecision _claude.py accepts for
        # its own SDK calls.
        async with self.__client.responses.stream(  # type: ignore[call-overload]
            model=model,
            instructions=system,
            input=input_items,
            reasoning=_reasoning_param(self.__catalog.request_tier(model, thinking_level)),
            # kodo resends full conversation history every turn (like the
            # Anthropic plugin) and never uses previous_response_id chaining,
            # so there is no reason to let OpenAI retain this response
            # server-side -- privacy parity with Anthropic's Messages API,
            # which has no persistent-storage concept at all.
            store=False,
            **({"tools": tool_defs} if tool_defs else {}),
        ) as stream:
            async for raw_event in stream:
                if cancel_event.is_set():
                    _log.debug("Stream cancelled by caller")
                    return

                if isinstance(raw_event, ResponseTextDeltaEvent):
                    yield TokenDelta(text=raw_event.delta)
                elif isinstance(raw_event, ResponseReasoningSummaryTextDeltaEvent):
                    yield ThinkingDelta(text=raw_event.delta)
                elif isinstance(raw_event, ResponseOutputItemAddedEvent):
                    item = raw_event.item
                    if isinstance(item, ResponseFunctionToolCall) and item.id:
                        item_names[item.id] = item.name
                elif isinstance(raw_event, ResponseFunctionCallArgumentsDeltaEvent):
                    yield ToolCallArgDelta(
                        tool_name=item_names.get(raw_event.item_id, ""),
                        text=raw_event.delta,
                    )
                elif isinstance(raw_event, ResponseIncompleteEvent):
                    incomplete = raw_event.response
                elif isinstance(raw_event, ResponseOutputItemDoneEvent):
                    item = raw_event.item
                    if isinstance(item, ResponseFunctionToolCall):
                        made_tool_call = True
                        try:
                            tool_input: dict[str, object] = (
                                json.loads(item.arguments) if item.arguments else {}
                            )
                        except json.JSONDecodeError:
                            tool_input = {"_raw": item.arguments}
                        yield ToolCallEvent(
                            tool_use_id=item.call_id,
                            tool_name=item.name,
                            tool_input=tool_input,
                        )

            if not cancel_event.is_set():
                final = incomplete if incomplete is not None else await stream.get_final_response()
                yield TurnEnd(
                    usage=_usage_from(final, model),
                    stop_reason=_map_stop_reason(final, made_tool_call),
                )
