"""Kimi (Moonshot AI) LLM plugin — streaming via Kimi's OpenAI-compatible endpoint."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator

import openai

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

from ._catalog_table import BASE_URL
from ._convert import build_chat_messages, build_openai_tools
from ._retry import with_retry_iter

__all__ = ["KimiPlugin"]

_log = logging.getLogger(__name__)

# Every per-model request-shape fact comes from the Kimi catalog
# (kodo.llms.kimi._catalog, read through CloudCatalogView), never from a
# hardcoded model-id set:
#
# * Thinking is always on. A model whose catalog `thinking_tiers` are
#   non-empty (the API's `reasoning_efforts.valid_efforts` -- today the K3
#   series) gets the session tier, clamped to those tiers by
#   CloudCatalogView.request_tier, as the top-level `reasoning_effort`. A
#   model with no tiers (the API reports no `reasoning_efforts` -- today the
#   deprecated K2 models) takes no effort parameter; it gets the
#   `extra_body` `thinking.type` switch instead. A model absent from the
#   catalog gets `reasoning_effort` with the tier unclamped
#   (doc/CLOUD_CATALOG.md §7).
# * No `max_completion_tokens` is sent: the documented default (131072 for
#   the K3 series) applies. The catalog's `max_output_tokens` is the most
#   the API accepts, not a useful request value.
# * No temperature/top_p/n/penalties are sent: the K3 series fixes them and
#   rejects any other value.
#
# Usage (doc/CLOUD_CATALOG.md D5): Chat Completions `usage.prompt_tokens` is
# the whole prompt; `prompt_tokens_details.cached_tokens` (cache reads) and
# `prompt_tokens_details.cache_write_tokens` (cache writes, K3 series) are
# parts of it ("cache reads, cache writes, and the uncached remainder are
# mutually exclusive and sum to total input tokens" --
# https://platform.kimi.ai/docs/guide/context-caching). Usage.input_tokens
# is the uncached remainder, so neither part is billed twice.


def _reasoning_kwargs(tier: str) -> dict[str, object]:
    """Extra ``chat.completions.create()`` kwargs enabling reasoning at *tier*.

    A model with thinking tiers takes the graded ``reasoning_effort`` as a
    **top-level** keyword argument ("Configure its reasoning effort with the
    top-level reasoning_effort request field" --
    https://platform.kimi.ai/docs/api/models-overview). A model with none (the
    K2 models) takes no effort parameter; its thinking is switched on with
    ``thinking.type`` nested in ``extra_body``, fixed at ``"enabled"`` (the
    plugin always reasons), so the session tier has no effect on it.

    Args:
        tier (str): The catalog's clamped tier for the request's model
            (:meth:`~kodo.llms.cloud_catalog.CloudCatalogView.request_tier`);
            ``""`` when the model takes none.

    Returns:
        dict[str, object]: Kwargs to splice into the ``create()`` call.
    """
    if tier:
        return {"reasoning_effort": tier}
    return {"extra_body": {"thinking": {"type": "enabled"}}}


def _token_count(holder: object, name: str) -> int:
    """*holder*'s ``name`` attribute when it is a non-negative int, else ``0``.

    Kimi's usage fields are extras the ``openai`` SDK's typed models do not
    declare, so they are read defensively.
    """
    value = getattr(holder, name, None)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _prompt_split(usage: object) -> tuple[int, int, int]:
    """Split a Chat Completions usage's prompt into (uncached, cache read, cache write).

    ``prompt_tokens`` is the whole prompt; ``prompt_tokens_details.
    cached_tokens`` and ``prompt_tokens_details.cache_write_tokens`` are parts
    of it (doc/CLOUD_CATALOG.md D5). The K2 models also repeat the cache-read
    count as a top-level ``usage.cached_tokens``, read when the details lack
    it (verified live, 2026-12-13).

    Args:
        usage (object): The stream's final ``usage`` object.

    Returns:
        tuple[int, int, int]: Uncached input (never below ``0``), cache-read
        and cache-write tokens.
    """
    details = getattr(usage, "prompt_tokens_details", None)
    cache_read = _token_count(details, "cached_tokens") or _token_count(usage, "cached_tokens")
    cache_write = _token_count(details, "cache_write_tokens")
    uncached = max(0, _token_count(usage, "prompt_tokens") - cache_read - cache_write)
    return uncached, cache_read, cache_write


def _map_finish_reason(reason: str | None) -> str:
    """Map a Chat Completions ``finish_reason`` to kodo's canonical stop-reason vocabulary.

    Identical mapping to :func:`kodo.llms.deepseek._deepseek._map_finish_reason`/
    :func:`kodo.llms.alibaba._qwen._map_finish_reason`/
    :func:`kodo.llms.google._gemini._map_finish_reason`/
    :func:`kodo.llms.llamacpp._llama._map_finish_reason` -- all five
    providers speak the same OpenAI Chat Completions wire shape.
    ``"max_tokens"`` is the one value with real downstream behavior --
    ``runtime/_engine/_watchdog.py``'s truncated-generation check reads it
    verbatim.
    """
    if reason == "stop":
        return "end_turn"
    if reason == "tool_calls":
        return "tool_use"
    if reason == "length":
        return "max_tokens"
    return reason or "end_turn"


class KimiPlugin(LLMPlugin):
    """Moonshot AI Kimi implementation of :class:`~kodo.llms._interface.LLMPlugin`.

    Uses the official ``openai`` Python SDK pointed at Moonshot's own
    OpenAI-compatible Chat Completions endpoint (documented as a drop-in SDK
    target), with the same exponential-backoff retries and cancellation
    support as the OpenAI/Meta/Google/Alibaba/DeepSeek plugins. Prompt
    caching is automatic on Kimi's side (its prefix-based context cache) --
    there is no explicit cache-breakpoint mechanism to implement, matching the
    other cloud plugins.

    Like Google/Alibaba/DeepSeek (and unlike Anthropic/OpenAI/Meta), this
    plugin's message/tool conversion and streaming loop are
    Chat-Completions-shaped -- adapted from :mod:`kodo.llms.deepseek._deepseek`,
    itself adapted from :mod:`kodo.llms.alibaba._qwen`. Kimi reports reasoning
    text on its own ``delta.reasoning_content`` field, the same field
    name/shape Gemini/Qwen/DeepSeek use, so the streaming loop is nearly
    identical -- the one real difference is that Kimi's models use two
    different reasoning-config mechanisms on the *request* side, chosen by
    each model's catalog ``thinking_tiers`` (see ``_reasoning_kwargs``
    above), and, like DeepSeek, there is no
    Gemini-style mandatory per-tool-call ``thought_signature`` replay
    requirement (see kodo/llms/kimi/_convert.py's module docstring).
    """

    __client: openai.AsyncOpenAI
    __catalog: CloudCatalogView
    __cancel_events: dict[str, asyncio.Event]

    def __init__(self, api_key: str, catalog: CloudCatalogView) -> None:
        """Initialise with a Moonshot AI platform API key and the Kimi catalog.

        Args:
            api_key (str): Kimi/Moonshot API key (not written to disk per NFR-06).
            catalog (CloudCatalogView): The Kimi model catalog.
        """
        # max_retries=0: kodo.llms._provider_retry/_gateway own retry/backoff.
        self.__client = openai.AsyncOpenAI(api_key=api_key, base_url=BASE_URL, max_retries=0)
        self.__catalog = catalog
        self.__cancel_events = {}

    @property
    def name(self) -> str:
        return "kimi"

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
        """Stream a Kimi response via Chat Completions, with retry.

        Args:
            stream_id (str): Caller-supplied ID; pass to :meth:`cancel` to abort.
            model (str): Kimi model identifier.
            system (str): System prompt text (sent as the first ``system`` message).
            messages (list[Message]): Conversation history.
            tools (list[ToolSpec]): Tools the model may invoke.
            cache_breakpoints (list[int]): Accepted for interface parity;
                ignored -- Kimi's context caching is automatic.
            thinking_level (str | None): The session's reasoning tier for the
                ``"kimi"`` thinking family (``"low"``/``"high"``/``"max"``),
                or ``None`` for the family default. Sent as the top-level
                ``reasoning_effort``, clamped to the model's catalog
                ``thinking_tiers``; a model with no tiers ignores it.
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
        del cache_breakpoints  # Kimi's context caching is automatic -- see _convert.py

        oai_messages = build_chat_messages(system, messages)
        oai_tools = build_openai_tools(tools)

        tool_ids: dict[int, str] = {}
        tool_names: dict[int, str] = {}
        tool_arg_parts: dict[int, list[str]] = {}
        finish_reason: str | None = None
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        cache_write_tokens = 0

        # model/messages/tools are plain dicts/strings built above (not the
        # SDK's own narrow param TypedDicts/Literals), so this can't
        # statically match the .create() overload -- same imprecision
        # alibaba/_qwen.py's and deepseek/_deepseek.py's own SDK calls accept.
        response = await self.__client.chat.completions.create(  # type: ignore[call-overload]
            model=model,
            messages=oai_messages,
            tools=oai_tools if oai_tools else openai.NOT_GIVEN,
            stream=True,
            stream_options={"include_usage": True},
            **_reasoning_kwargs(self.__catalog.request_tier(model, thinking_level)),
        )
        async for chunk in response:
            if cancel_event.is_set():
                _log.debug("Stream cancelled by caller")
                return

            if chunk.usage is not None:
                input_tokens, cache_read_tokens, cache_write_tokens = _prompt_split(chunk.usage)
                output_tokens = chunk.usage.completion_tokens

            if not chunk.choices:
                continue

            choice = chunk.choices[0]
            if choice.finish_reason:
                finish_reason = choice.finish_reason

            delta = choice.delta
            reasoning_content = getattr(delta, "reasoning_content", None)
            if reasoning_content:
                yield ThinkingDelta(text=reasoning_content)

            if delta.content:
                yield TokenDelta(text=delta.content)

            if delta.tool_calls:
                for tc in delta.tool_calls:
                    idx = tc.index
                    if tc.id:
                        tool_ids[idx] = tc.id
                    if tc.function and tc.function.name:
                        tool_names[idx] = tc.function.name
                    if tc.function:
                        # Surface progress as the (possibly huge) arguments
                        # stream in, so the UI shows a live "generating"
                        # indicator instead of freezing. The name may not have
                        # arrived yet on the first fragment ("" until it does);
                        # the client keeps the first non-empty name it sees.
                        fragment = tc.function.arguments or ""
                        if tc.function.name or fragment:
                            yield ToolCallArgDelta(
                                tool_name=tool_names.get(idx, ""),
                                text=fragment,
                            )
                        if fragment:
                            tool_arg_parts.setdefault(idx, []).append(fragment)

        if cancel_event.is_set():
            return

        for idx in sorted(tool_ids):
            raw_json = "".join(tool_arg_parts.get(idx, []))
            try:
                tool_input: dict[str, object] = json.loads(raw_json) if raw_json else {}
            except json.JSONDecodeError:
                tool_input = {"_raw": raw_json}
            yield ToolCallEvent(
                tool_use_id=tool_ids[idx],
                tool_name=tool_names.get(idx, ""),
                tool_input=tool_input,
            )

        yield TurnEnd(
            usage=Usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_write_tokens=cache_write_tokens,
                cache_read_tokens=cache_read_tokens,
                model=model,
            ),
            stop_reason=_map_finish_reason(finish_reason),
        )
