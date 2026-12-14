"""Meta Muse LLM plugin -- Meta Model API streaming via the Responses API shape."""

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
from kodo.llms.cloud_catalog import CloudCatalogView, clamp_thinking_tier

from ._catalog import CONTRIBUTOR_SUFFIX
from ._convert import build_input_items, build_tool_defs
from ._retry import with_retry_iter

__all__ = ["MusePlugin"]

_log = logging.getLogger(__name__)

# Meta's Model API (https://dev.meta.ai/docs/) -- OpenAI SDK compatible,
# reached by pointing openai.AsyncOpenAI at this base_url with a Meta-issued
# key instead of an OpenAI one.
_BASE_URL = "https://api.meta.ai/v1"

# Request shape, per model, read only from the catalog (doc/CLOUD_CATALOG.md
# §7): every Muse reasoning model takes the same Responses API body
# (https://dev.meta.ai/docs/muse-ember.md: "Muse Ember accepts the same request
# body as Muse Spark"), so the only per-model differences are
#
# * ``reasoning.effort``: the session tier (kodo.llms._cloud_thinking's
#   "meta_reasoning_effort" family, kodo/llms/meta/_catalog_table.py) clamped
#   to the model's catalog ``thinking_tiers`` by
#   CloudCatalogView.request_tier; a model with no tiers gets no effort field
#   and reasons at its own default. Meta rejects "none" with a 400, so there is
#   no way to switch reasoning off.
# * the contributor-mode id: when the account-level contributor tier is on,
#   a model whose catalog entry carries the ``contributor_model_id`` hint (the
#   API lists ``<id>-contributor``) is called by that id, with the tier
#   clamped again to the ``contributor_max_tier`` hint when the variant
#   accepts fewer tiers (muse-spark-1.3-contributor has no "max"). A
#   catalogued model without a variant (Muse Wonder, Muse Ember, Muse Spark
#   1.1) is called by its own id at standard rates. A model absent from the
#   catalog gets the suffix appended, as before the catalog existed.
#
# ``max_output_tokens`` is never sent: Kōdo leaves the output budget to the
# API, as it always has; the catalog's value is informational.


# Model ids already warned about having no contributor variant (once per
# process, since a plugin is built per turn).
_warned_no_contributor: set[str] = set()


def _reasoning_param(tier: str) -> dict[str, object]:
    """The Responses API ``reasoning`` field for a (clamped) tier; ``""`` sends no effort."""
    return {"effort": tier, "summary": "auto"} if tier else {"summary": "auto"}


def _map_stop_reason(response: Response, made_tool_call: bool) -> str:
    """Map a finished Response to kodo's canonical stop-reason vocabulary.

    Identical to :func:`kodo.llms.openai._gpt._map_stop_reason` -- Meta's
    Model API is Responses-API-shaped, so the same ``incomplete_details``
    convention applies. ``"max_tokens"`` is the one value with real
    downstream behavior (``runtime/_engine/_watchdog.py``'s truncated-
    generation check reads it verbatim).
    """
    if response.status == "incomplete":
        reason = response.incomplete_details.reason if response.incomplete_details else None
        return "max_tokens" if reason == "max_output_tokens" else "incomplete"
    return "tool_use" if made_tool_call else "end_turn"


class MusePlugin(LLMPlugin):
    """Meta implementation of :class:`~kodo.llms._interface.LLMPlugin`.

    Reuses the official ``openai`` Python SDK pointed at Meta's Model API
    base URL (documented as drop-in OpenAI-SDK compatible), with the same
    exponential-backoff retries and cancellation support as the OpenAI
    plugin. Prompt caching is automatic, same as OpenAI's Responses API.

    The account-level "contributor" tier (heavily discounted pricing in
    exchange for permission to train future Meta models on the traffic) is
    not a separate registry model -- it is a per-plugin-instance flag,
    resolved from ``settings.json``'s ``meta_contributor_tier`` by
    ``kodo/runtime/_engine/_llm.py``'s vendor factory and passed in here.
    When set, a call to a model that has a contributor-mode variant goes to
    that variant's id (``muse-spark-1.3`` -> ``muse-spark-1.3-contributor``),
    both in the API request and in the ``Usage.model`` reported back, so
    kodo.llms.meta._catalog_table's PRICES price it at the discounted rate;
    a model without one is called by its own id. ``supported_models``/the
    cloud registry only ever expose the bare ids, since the toggle is
    account-wide, not a model a user picks per effort tier.
    """

    __client: openai.AsyncOpenAI
    __catalog: CloudCatalogView
    __contributor: bool
    __cancel_events: dict[str, asyncio.Event]

    def __init__(
        self, api_key: str, catalog: CloudCatalogView, *, contributor: bool = False
    ) -> None:
        """Initialise with a Meta Model API key and the Meta catalog.

        Args:
            api_key (str): Meta Model API key (not written to disk per NFR-06).
            catalog (CloudCatalogView): The Meta model catalog.
            contributor (bool): Whether the account-level "contributor" tier
                is active -- see the class docstring.
        """
        # max_retries=0: kodo.llms._provider_retry/_gateway own retry/backoff.
        self.__client = openai.AsyncOpenAI(api_key=api_key, base_url=_BASE_URL, max_retries=0)
        self.__catalog = catalog
        self.__contributor = contributor
        self.__cancel_events = {}

    @property
    def name(self) -> str:
        return "meta"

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
        """Stream a Muse response via the Responses API, with retry.

        Args:
            stream_id (str): Caller-supplied ID; pass to :meth:`cancel` to abort.
            model (str): Muse model identifier, e.g. ``"muse-spark-1.3"`` --
                replaced by its contributor-mode variant before it reaches
                the API when this plugin instance was constructed with
                ``contributor=True`` and the model has one.
            system (str): System prompt text (sent as ``instructions=``).
            messages (list[Message]): Conversation history.
            tools (list[ToolSpec]): Tools the model may invoke.
            cache_breakpoints (list[int]): Accepted for interface parity;
                ignored -- Responses API caching is automatic.
            thinking_level (str | None): The session's reasoning tier for the
                ``"meta"`` thinking family (``"minimal"`` ... ``"max"``), or
                ``None`` for the family default. Sent as ``reasoning.effort``,
                clamped to the tiers the model accepts.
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

        api_model, tier = self.__request_model_and_tier(model, thinking_level)
        input_items = build_input_items(messages)
        tool_defs = build_tool_defs(tools)

        item_names: dict[str, str] = {}  # streaming item id -> tool name
        made_tool_call = False

        # model/input/tools are plain dicts/strings built above (not the SDK's
        # own narrow param TypedDicts/Literals), so this can't statically match
        # either .stream() overload -- same imprecision _gpt.py accepts for
        # its own SDK calls.
        async with self.__client.responses.stream(  # type: ignore[call-overload]
            model=api_model,
            instructions=system,
            input=input_items,
            reasoning=_reasoning_param(tier),
            # kodo resends full conversation history every turn (like the
            # Anthropic and OpenAI plugins) and never uses
            # previous_response_id chaining, so there is no reason to let
            # Meta retain this response server-side.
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
                final = await stream.get_final_response()
                raw_usage = final.usage
                # Meta's input_tokens counts the cached prefix too ("cached_tokens
                # is a subset of your input tokens",
                # https://dev.meta.ai/docs/prompt-caching.md), while
                # Usage.input_tokens is uncached input (doc/CLOUD_CATALOG.md D5).
                cached = raw_usage.input_tokens_details.cached_tokens if raw_usage else 0
                usage = Usage(
                    input_tokens=max(0, raw_usage.input_tokens - cached) if raw_usage else 0,
                    output_tokens=raw_usage.output_tokens if raw_usage else 0,
                    cache_write_tokens=0,
                    cache_read_tokens=cached,
                    # api_model (not the caller's nominal `model`) so a
                    # contributor-tier call prices at the discounted rate --
                    # see kodo.llms.meta._catalog_table.PRICES.
                    model=api_model,
                )
                yield TurnEnd(usage=usage, stop_reason=_map_stop_reason(final, made_tool_call))

    def __request_model_and_tier(self, model: str, thinking_level: str | None) -> tuple[str, str]:
        """The id to call and the ``reasoning.effort`` to send for *model*.

        See the request-shape comment at the top of this module.
        """
        tier = self.__catalog.request_tier(model, thinking_level)
        if not self.__contributor:
            return model, tier
        info = self.__catalog.get(model)
        if info is None:
            return f"{model}{CONTRIBUTOR_SUFFIX}", tier
        variant = info.hints.get("contributor_model_id")
        if not isinstance(variant, str) or not variant:
            if model not in _warned_no_contributor:
                _warned_no_contributor.add(model)
                _log.warning(
                    "Meta model %s has no contributor-mode variant; calling it at standard rates",
                    model,
                )
            return model, tier
        ceiling = info.hints.get("contributor_max_tier")
        family = self.__catalog.thinking_family
        if isinstance(ceiling, str) and ceiling in info.thinking_tiers and family is not None:
            allowed = info.thinking_tiers[: info.thinking_tiers.index(ceiling) + 1]
            tier = clamp_thinking_tier(tier, allowed, family.tiers) if tier else tier
        return variant, tier
