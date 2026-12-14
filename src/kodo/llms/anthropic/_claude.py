"""Claude LLM plugin — streaming, prompt caching, retries, and usage tracking."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator

import anthropic
from anthropic.types import (
    InputJSONDelta,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    SignatureDelta,
    TextDelta,
    ToolUseBlock,
)
from anthropic.types import ThinkingDelta as RawThinkingDelta  # SDK's own, distinct from ours

from kodo.llms._interface import (
    LLMPlugin,
    Message,
    StreamEvent,
    ThinkingDelta,
    ThinkingSignature,
    TokenDelta,
    ToolCallEvent,
    ToolSpec,
    TurnEnd,
    Usage,
)
from kodo.llms.cloud_catalog import CloudCatalogView
from kodo.toolspecs import tool_description

from ._cache import build_message_params, build_system_blocks
from ._retry import UnrecoverableError, with_retry_iter

__all__ = ["ClaudePlugin", "UnrecoverableError"]

_log = logging.getLogger(__name__)

_DEFAULT_MAX_TOKENS = 8192

# ----------------------------------------------------------------------
# Thinking tiers (the "anthropic" family of kodo.llms._cloud_thinking)
# ----------------------------------------------------------------------
# The session's thinking_level (doc/SESSIONS.md) reaches this plugin as one of
# the family's tier slugs, clamped to the target model's own `thinking_tiers`
# by the catalog view (kodo.llms.cloud_catalog.CloudCatalogView.request_tier),
# and lands in *one of two* request shapes depending on the model's catalog
# hint `thinking_mode`, which kodo/llms/anthropic/_catalog.py reads off the
# Models API's `capabilities.thinking.types`:
#
# * "adaptive" models manage their own reasoning budget, take
#   `thinking: {"type": "adaptive"}` plus the tier as `output_config.effort`
#   (https://platform.claude.com/docs/en/build-with-claude/effort); their
#   `thinking_tiers` are the effort levels the API reports, and a model with
#   none gets no effort parameter.
# * "enabled" models (and any model absent from the catalog) get the tier as
#   a `budget_tokens` value and no effort parameter
#   (https://platform.claude.com/docs/en/build-with-claude/extended-thinking);
#   that includes Opus/Sonnet 4.6, which accept both shapes (_catalog.py says
#   why budget wins there).
# * "none" sends no thinking parameter at all.
#
# Both thinking shapes are driven by the same tier, so "Thinking: High" means
# the same intent on every Claude model even though the wire shape differs.
# `max_tokens` never exceeds the model's catalog `max_output_tokens` (the
# Models API's `max_tokens`).
_ADAPTIVE = "adaptive"
_ENABLED = "enabled"
_NO_THINKING = "none"

# `medium` deliberately reproduces the fixed 4096 budget this plugin used for
# every manual-mode request before the control existed. The API floor is 1024
# tokens; the budget is a target, not a hard cap (max_tokens is the real
# ceiling).
_THINKING_BUDGET_TOKENS: dict[str, int] = {
    "low": 2048,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
    "max": 24576,
}
_DEFAULT_THINKING_BUDGET_TOKENS = _THINKING_BUDGET_TOKENS["high"]
_MIN_THINKING_BUDGET_TOKENS = 1024

# budget_tokens must be < max_tokens, and the difference is all the room the
# visible answer has. 4096 is exactly the headroom _DEFAULT_MAX_TOKENS left
# over the old fixed 4096-token budget, so the low/medium tiers still send
# max_tokens=8192 unchanged; only the tiers that outgrow it raise the ceiling.
_RESPONSE_TOKEN_HEADROOM = 4096

# Adaptive models get no budget to size against, but the deeper tiers still
# need room to land: max_tokens is a hard limit on thinking *plus* response
# text and a truncated turn trips kodo's watchdog
# (runtime/_engine/_watchdog.py reads the "max_tokens" stop reason).
# Anthropic's guidance for xhigh/max: "Starting at 64k tokens and tuning from
# there is a reasonable default"
# (https://platform.claude.com/docs/en/build-with-claude/effort, 2026-12-13).
# The catalog's max_output_tokens still caps it. Tiers up to and including
# `high` keep _DEFAULT_MAX_TOKENS.
_ADAPTIVE_MAX_TOKENS: dict[str, int] = {
    "xhigh": 64000,
    "max": 64000,
}


def _budget_tokens(tier: str, max_tokens: int) -> int:
    """The ``budget_tokens`` of a manual-mode request at *tier*.

    Args:
        tier (str): The (clamped) tier.
        max_tokens (int): The request's ``max_tokens`` (:func:`_max_tokens_for`).

    Returns:
        int: The tier's budget, lowered when a small output ceiling would leave
        less than :data:`_RESPONSE_TOKEN_HEADROOM` for the answer, never below
        the API floor of 1024; ``0`` when even the floor would not stay below
        *max_tokens* (the API requires ``budget_tokens < max_tokens``).
    """
    budget = _THINKING_BUDGET_TOKENS.get(tier, _DEFAULT_THINKING_BUDGET_TOKENS)
    budget = max(_MIN_THINKING_BUDGET_TOKENS, min(budget, max_tokens - _RESPONSE_TOKEN_HEADROOM))
    return budget if budget < max_tokens else 0


def _thinking_param(mode: str, tier: str, max_tokens: int) -> dict[str, object] | None:
    """The ``thinking`` request field for a model in *mode* at *tier*.

    Args:
        mode (str): The model's ``thinking_mode`` hint.
        tier (str): The (clamped) tier; ``""`` when the model takes none.
        max_tokens (int): The request's ``max_tokens``.

    Returns:
        dict[str, object] | None: The field, or ``None`` to omit it (also for
        a budget model whose output ceiling leaves no room for the 1024-token
        minimum budget).
    """
    if mode == _NO_THINKING:
        return None
    if mode == _ADAPTIVE:
        return {"type": "adaptive"}
    budget = _budget_tokens(tier, max_tokens)
    return {"type": "enabled", "budget_tokens": budget} if budget else None


def _effort_param(mode: str, tier: str) -> dict[str, object]:
    """``{"output_config": {...}}`` for an adaptive model with a tier, ``{}`` otherwise.

    Manual-mode models express the tier through ``budget_tokens`` instead
    (:func:`_thinking_param`); sending an effort alongside it would be a second
    control over the same intent, and the oldest models don't accept the
    parameter at all.
    """
    if mode != _ADAPTIVE or not tier:
        return {}
    return {"output_config": {"effort": tier}}


def _max_tokens_for(mode: str, tier: str, ceiling: int = 0) -> int:
    """Output ceiling for this request — see :data:`_RESPONSE_TOKEN_HEADROOM`.

    Args:
        mode (str): The model's ``thinking_mode`` hint.
        tier (str): The (clamped) tier.
        ceiling (int): The model's catalog ``max_output_tokens``; ``0`` = unknown
            (no cap).

    Returns:
        int: ``max_tokens`` to send.
    """
    if mode == _ADAPTIVE:
        wanted = _ADAPTIVE_MAX_TOKENS.get(tier, _DEFAULT_MAX_TOKENS)
    elif mode == _NO_THINKING:
        wanted = _DEFAULT_MAX_TOKENS
    else:
        budget = _THINKING_BUDGET_TOKENS.get(tier, _DEFAULT_THINKING_BUDGET_TOKENS)
        wanted = max(_DEFAULT_MAX_TOKENS, budget + _RESPONSE_TOKEN_HEADROOM)
    return min(wanted, ceiling) if ceiling > 0 else wanted


class ClaudePlugin(LLMPlugin):
    """Anthropic Claude implementation of :class:`~kodo.llms._interface.LLMPlugin`.

    Uses the official ``anthropic`` Python SDK with prompt caching,
    exponential-backoff retries (FR-LLM-05), and cancellation support
    (FR-LLM-07).

    Reasoning depth is **session-controlled**, not fixed per model: the
    engine passes the session's ``thinking_level``
    (:data:`kodo.llms._cloud_thinking.CLOUD_THINKING_FAMILIES`'s
    ``"anthropic"`` family) on every call, and this plugin translates that one
    tier into whichever request shape the target model speaks — adaptive
    models take ``output_config.effort``, budget-thinking models take
    ``thinking.budget_tokens`` — sizing ``max_tokens`` to match. Which shape a
    model speaks, the tiers it accepts and its output ceiling all come from
    the Anthropic cloud catalog (:class:`~kodo.llms.cloud_catalog.CloudCatalogView`).
    """

    __client: anthropic.AsyncAnthropic
    __catalog: CloudCatalogView
    __cancel_events: dict[str, asyncio.Event]

    def __init__(self, api_key: str, catalog: CloudCatalogView) -> None:
        """Initialise with an Anthropic API key and the Anthropic catalog.

        Args:
            api_key (str): Anthropic API key (not written to disk per NFR-06).
            catalog (CloudCatalogView): The Anthropic model catalog.
        """
        # max_retries=0: kodo.llms._provider_retry/_gateway own retry/backoff.
        self.__client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=0)
        self.__catalog = catalog
        self.__cancel_events = {}

    @property
    def name(self) -> str:
        return "anthropic"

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
        """Stream a Claude response with prompt caching and retry.

        Args:
            stream_id (str): Caller-supplied ID; pass to :meth:`cancel` to abort.
            model (str): Claude model identifier.
            system (str): System prompt text.
            messages (list[Message]): Conversation history.
            tools (list[ToolSpec]): Tools the model may invoke.
            cache_breakpoints (list[int]): Message indices to cache.
            thinking_level (str | None): The session's reasoning tier for the
                ``"anthropic"`` thinking family (``"low"``/``"medium"``/
                ``"high"``/``"xhigh"``/``"max"``), or ``None`` for the family
                default. Clamped to the model's catalog ``thinking_tiers``,
                then applied as ``output_config.effort`` on an adaptive model
                and as ``thinking.budget_tokens`` on a manual one — see
                :func:`_thinking_param`/:func:`_effort_param`.

        Yields:
            StreamEvent: Token deltas, tool calls, then :class:`TurnEnd`.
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
        system_blocks = build_system_blocks(system)
        msg_params = build_message_params(messages, cache_breakpoints)

        tool_defs: list[dict[str, object]] = [
            {
                "name": t.name,
                # The spec's prose plus its dense output-schema sketch: the API
                # tool definition has no output-schema field, so the result shape
                # only reaches the model through the description.
                "description": tool_description(t),
                "input_schema": t.input_schema,
            }
            for t in tools
        ]

        current_tool_use_id: str | None = None
        current_tool_name: str | None = None
        current_tool_input_parts: list[str] = []

        info = self.__catalog.get(model)
        mode = str(info.hints.get("thinking_mode", _ENABLED)) if info is not None else _ENABLED
        tier = self.__catalog.request_tier(model, thinking_level)
        max_tokens = _max_tokens_for(mode, tier, info.max_output_tokens if info else 0)
        thinking = _thinking_param(mode, tier, max_tokens)
        async with self.__client.messages.stream(
            model=model,
            max_tokens=max_tokens,
            system=system_blocks,  # type: ignore[arg-type]
            messages=msg_params,  # type: ignore[arg-type]
            **({"thinking": thinking} if thinking is not None else {}),  # type: ignore[arg-type]
            **_effort_param(mode, tier),  # type: ignore[arg-type]
            **({"tools": tool_defs} if tool_defs else {}),  # type: ignore[arg-type]
        ) as stream:
            async for raw_event in stream:
                if cancel_event.is_set():
                    _log.debug("Stream cancelled by caller")
                    return

                if isinstance(raw_event, RawContentBlockStartEvent):
                    block = raw_event.content_block
                    if isinstance(block, ToolUseBlock):
                        current_tool_use_id = block.id
                        current_tool_name = block.name
                        current_tool_input_parts = []
                    # RedactedThinkingBlock (safety-flagged reasoning, no plain
                    # text) is intentionally not surfaced or persisted — it is
                    # rare and has no human-readable content to show or replay.

                elif isinstance(raw_event, RawContentBlockDeltaEvent):
                    delta = raw_event.delta
                    if isinstance(delta, TextDelta):
                        yield TokenDelta(text=delta.text)
                    elif isinstance(delta, InputJSONDelta):
                        current_tool_input_parts.append(delta.partial_json)
                    elif isinstance(delta, RawThinkingDelta):
                        yield ThinkingDelta(text=delta.thinking)
                    elif isinstance(delta, SignatureDelta):
                        yield ThinkingSignature(signature=delta.signature)

                elif (
                    raw_event.type == "content_block_stop"
                    and current_tool_use_id is not None
                    and current_tool_name is not None
                ):
                    raw_json = "".join(current_tool_input_parts)
                    try:
                        tool_input: dict[str, object] = json.loads(raw_json) if raw_json else {}
                    except json.JSONDecodeError:
                        tool_input = {"_raw": raw_json}
                    yield ToolCallEvent(
                        tool_use_id=current_tool_use_id,
                        tool_name=current_tool_name,
                        tool_input=tool_input,
                    )
                    current_tool_use_id = None
                    current_tool_name = None
                    current_tool_input_parts = []

            if not cancel_event.is_set():
                final = await stream.get_final_message()
                raw_usage = final.usage
                # doc/CLOUD_CATALOG.md D5: Usage.input_tokens is uncached input.
                # Anthropic's input_tokens already is ("Number of input tokens
                # that were not read from or used to create a cache";
                # https://platform.claude.com/docs/en/build-with-claude/prompt-caching),
                # so it is stored as-is -- subtracting the cache counts would
                # undercount.
                usage = Usage(
                    input_tokens=raw_usage.input_tokens,
                    output_tokens=raw_usage.output_tokens,
                    cache_write_tokens=(getattr(raw_usage, "cache_creation_input_tokens", 0) or 0),
                    cache_read_tokens=(getattr(raw_usage, "cache_read_input_tokens", 0) or 0),
                    model=model,
                )
                yield TurnEnd(usage=usage, stop_reason=str(final.stop_reason or "end_turn"))
