"""LlamaPlugin: llama.cpp (llama-server) implementation of LLMPlugin.

Uses the OpenAI-compatible REST API exposed by llama-server.
Local inference has no prompt cache and zero dollar cost.

On first use, if llama-server is not running, the plugin starts it
automatically via :func:`._manager.ensure_llama_running` and emits
:data:`kodo.transport.EVT_LLAMA_STATE` events so the VSIX sidebar reflects
the updated state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import openai

from kodo.common import Envelope, MessageSink
from kodo.llms import (
    QWEN4_THINKING_OFF_TIER,
    QWEN_TIER_TOKEN_BUDGETS,
    UNLIMITED_THINKING_TIER,
    LaunchChoice,
    LLMPlugin,
    Message,
    SamplingParams,
    StreamEvent,
    ThinkingDelta,
    TokenDelta,
    ToolCallArgDelta,
    ToolCallEvent,
    ToolSpec,
    TurnEnd,
    Usage,
    ds4_thinking_family,
    get_local_registry,
    local_thinking_default_tier,
    local_thinking_family,
    local_thinking_tiers,
    strip_kodo_callouts,
)
from kodo.toolspecs import tool_description
from kodo.transport import EVT_LLAMA_STATE

from ._llama_server import LlamaServer
from ._manager import ensure_llama_running, plan_llama_command
from ._remote import RemoteLlamaEndpoint

__all__ = ["LlamaPlugin", "MalformedToolCallError"]

_log = logging.getLogger(__name__)
_DEFAULT_MAX_TOKENS = 8192

#: Extra per-request `max_tokens` room reserved *beyond* a Qwen-family tier's
#: full thinking budget — for the forced end-of-thinking tag,
#: ``REASONING_BUDGET_MESSAGE``, and real answer content. Without this, a
#: tier whose budget equals (or exceeds) `_DEFAULT_MAX_TOKENS` — e.g.
#: Qwen36-27B's "high" tier is 8192, the same as the old flat cap — could
#: exhaust the *entire* request on reasoning alone, so llama-server never has
#: room left to print the exhaustion message or resume with content, and the
#: stream just truncates (`finish_reason: "length"`) mid-thought. See doc/
#: LOCAL_INFERENCE.md §2a.
_QWEN_MAX_TOKENS_HEADROOM = 8192
_API_KEY = "key_is_not_required_for_local_inference"

# Force an uncompressed response body. llama-server talks to us over loopback,
# so compression buys nothing — but if httpx negotiates gzip/zstd, the SSE
# stream is delivered in whole compression blocks instead of per token, which
# shows up as the stream stalling for a beat and then dumping many tokens at
# once. Asking for ``identity`` keeps each chunk flushing as it is produced.
_NO_COMPRESSION_HEADERS = {"Accept-Encoding": "identity"}

# The ``chat_template_kwargs`` field each template-argument thinking family
# sends its tier slug under — the field name the model's own Jinja template
# reads. Muse Glimmer's template reads ``reasoning_strength``; llama.cpp does
# not translate ``reasoning_effort`` onto it, so the wrong name is silently
# ignored and the model stays at its template default. Inkling 2 Mini's reads
# ``reasoning_effort`` and maps each tier slug onto its own 0.0..0.99 scale.
_TIER_TEMPLATE_KWARG: dict[str, str] = {
    "gpt_oss_reasoning_effort": "reasoning_effort",
    "qwen4exp_reasoning_effort": "reasoning_effort",
    "qwen4_reasoning_effort": "reasoning_effort",
    "inkling_reasoning_effort": "reasoning_effort",
    "muse_glimmer_reasoning_strength": "reasoning_strength",
}


def _build_thinking_extra_body(
    base_llm: str, *, override_tier: str | None = None
) -> tuple[dict[str, object], int | None]:
    """Build the llama-server request fields for *base_llm*'s thinking tier.

    Args:
        base_llm (str): The active model's ``LocalLLMEntry.base_llm`` (``""``
            for non-hardcoded entries, which have no thinking family).
        override_tier (str | None): A per-request tier — the engine's
            session-scoped ``thinking_level`` (doc/SESSIONS.md). Falls back to
            *base_llm*'s family default when absent/invalid for it (e.g. no
            override given at all, or a stale value left over from a model
            switch).

    Returns:
        tuple[dict[str, object], int | None]: ``(extra_body, max_tokens)`` —
        *extra_body* is merged into the OpenAI-compatible request body via
        ``extra_body`` (``{}`` if *base_llm* has no thinking family); *
        max_tokens* is the per-request token cap to send alongside it. For
        the Qwen reasoning-budget family this is the resolved tier's budget
        plus ``_QWEN_MAX_TOKENS_HEADROOM``, so the model always has room left
        over for the forced end-of-thinking tag, ``REASONING_BUDGET_MESSAGE``,
        and real answer content even at the tier's full budget (see doc/
        LOCAL_INFERENCE.md §2a) — except ``UNLIMITED_THINKING_TIER``, which
        sends ``thinking_budget_tokens: -1`` and ``None`` here (no
        ``max_tokens`` at all). Every DwarfStar family
        (:data:`~kodo.llms.DS4_THINKING_FAMILIES`) sends the tier's top-level
        ``reasoning_effort`` and ``None``. Families with no numeric budget (GPT-OSS,
        Qwen3.8-Flash-Next, Qwen4-35B-A3B, Inkling 2 Mini, Muse Glimmer) or no
        thinking family at all get the flat ``_DEFAULT_MAX_TOKENS``.
    """
    family = local_thinking_family(base_llm)
    if family is None:
        return {}, _DEFAULT_MAX_TOKENS

    tiers = local_thinking_tiers(base_llm)
    tier = (
        override_tier
        if override_tier is not None and override_tier in tiers
        else local_thinking_default_tier(base_llm)
    )

    if family == "qwen_reasoning_budget":
        unlimited = tier == UNLIMITED_THINKING_TIER
        budget = -1 if unlimited else QWEN_TIER_TOKEN_BUDGETS.get(base_llm, {}).get(tier, -1)
        extra_body: dict[str, object] = {"thinking_budget_tokens": budget}
        if base_llm == "Qwen35-9B":
            # Qwen3.5-9B's chat template has thinking off by default, unlike
            # the rest of the Qwen-tiering family — force it on so the
            # configured budget actually has something to apply to.
            extra_body["chat_template_kwargs"] = {"enable_thinking": True}
        if unlimited:
            # No max_tokens either: any number would be a cap on thinking by
            # another name, and a flat one cut "unlimited" thinking off
            # mid-thought before. llama-server then stops only at the model's
            # own end of turn or a full slot context (finish_reason "length",
            # which the stuck-watchdog's truncated-generation check catches).
            return extra_body, None
        max_tokens = budget + _QWEN_MAX_TOKENS_HEADROOM if budget >= 0 else _DEFAULT_MAX_TOKENS
        return extra_body, max_tokens

    ds4_family = ds4_thinking_family(family)
    if ds4_family is not None:
        # DwarfStar renders its own prompts (no Jinja), so the level is the
        # request's top-level reasoning_effort, which ds4-server parses itself;
        # each family's row says which value each tier sends ("none" is its
        # thinking-off value). No max_tokens: ds4-server bounds a request by
        # its context, and the models want long outputs (DeepSeek asks for
        # >= 256K of output room, Qwen3.8's card for 256K of reasoning).
        return {"reasoning_effort": ds4_family.wire_value(tier)}, None

    # The template-argument families (gpt_oss_reasoning_effort,
    # qwen4exp_reasoning_effort, qwen4_reasoning_effort,
    # inkling_reasoning_effort, muse_glimmer_reasoning_strength) — the tier
    # slug IS the wire value in all of them, and none has a numeric budget to
    # size max_tokens against. They stay separate families because their tier
    # vocabularies differ (GPT-OSS tops out at "high", Qwen3.8-Flash-Next at
    # "xhigh", and each chat template rejects the other's top tier), which
    # `local_thinking_tiers` has already resolved by the time we get here —
    # and Muse Glimmer's also because its field name differs.
    kwarg = _TIER_TEMPLATE_KWARG[family]
    kwargs: dict[str, object] = {kwarg: tier}
    if family == "qwen4_reasoning_effort" and tier == QWEN4_THINKING_OFF_TIER:
        # llama-server always hands the template enable_thinking=true, and
        # Qwen4's template rejects that next to reasoning_effort="off" (HTTP
        # 500, ggml-org/llama.cpp#33743). Saying enable_thinking=false as well
        # is accepted both before and after the upstream fix (#33760).
        kwargs["enable_thinking"] = False
    return {"chat_template_kwargs": kwargs}, _DEFAULT_MAX_TOKENS


# ---------------------------------------------------------------------------
# Message-format conversion: kodo Message → OpenAI chat messages
# ---------------------------------------------------------------------------


def _flatten_content(content: object) -> str:
    """Reduce nested Anthropic-style content blocks to a plain string."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return " ".join(parts)
    return str(content)


def _expand_assistant(blocks: list[dict[str, object]]) -> list[dict[str, object]]:
    text_parts: list[str] = []
    tool_calls: list[dict[str, object]] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type == "thinking":
            # Re-wrap in the model's own <think> convention so reasoning from
            # an earlier turn (this provider's or another's) is real context
            # again, not just a UI artifact. The signature (if any, e.g. from
            # a Claude-origin turn in a mixed local/cloud session) is provider
            # metadata llama.cpp has no use for and is dropped here.
            text_parts.append(f"<think>{block.get('thinking', '')}</think>")
        elif block_type == "text":
            # One-way notifications to the user; never replayed as context.
            text_parts.append(strip_kodo_callouts(str(block.get("text", ""))))
        elif block.get("type") == "tool_use":
            tool_calls.append(
                {
                    "id": str(block.get("id", "")),
                    "type": "function",
                    "function": {
                        "name": str(block.get("name", "")),
                        "arguments": json.dumps(block.get("input", {})),
                    },
                }
            )
    msg: dict[str, object] = {
        "role": "assistant",
        "content": " ".join(text_parts) if text_parts else None,
    }
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return [msg]


def _expand_user(blocks: list[dict[str, object]]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    text_parts: list[str] = []
    for block in blocks:
        if block.get("type") == "tool_result":
            result.append(
                {
                    "role": "tool",
                    "tool_call_id": str(block.get("tool_use_id", "")),
                    "content": _flatten_content(block.get("content", "")),
                }
            )
        elif block.get("type") == "text":
            text_parts.append(str(block.get("text", "")))
    if text_parts:
        result.append({"role": "user", "content": " ".join(text_parts)})
    return result


def _expand_message(msg: Message) -> list[dict[str, object]]:
    if isinstance(msg.content, str):
        content = strip_kodo_callouts(msg.content) if msg.role == "assistant" else msg.content
        return [{"role": msg.role, "content": content}]
    blocks = msg.content
    if msg.role == "assistant":
        return _expand_assistant(blocks)
    if msg.role == "user":
        return _expand_user(blocks)
    text = " ".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")
    return [{"role": msg.role, "content": text}]


def _build_oai_messages(system: str, messages: list[Message]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = [{"role": "system", "content": system}]
    for msg in messages:
        result.extend(_expand_message(msg))
    return result


def build_openai_tools(tools: list[ToolSpec]) -> list[dict[str, object]]:
    """Render *tools* into the OpenAI ``tools=[...]`` chat-completion shape.

    The single source of truth for this wire shape — :meth:`LlamaPlugin.__raw_stream`
    calls this to build what it actually sends to ``llama-server``'s
    OpenAI-compatible endpoint, and ``kodo.__main__``'s ``--tools`` diagnostic
    calls it to print exactly that, byte for byte.
    """
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                # Prose + dense output-schema sketch; see tool_description.
                "description": tool_description(t),
                "parameters": t.input_schema,
            },
        }
        for t in tools
    ]


def _map_finish_reason(reason: str | None) -> str:
    if reason == "stop":
        return "end_turn"
    if reason == "tool_calls":
        return "tool_use"
    if reason == "length":
        return "max_tokens"
    return reason or "end_turn"


# ---------------------------------------------------------------------------
# Thinking stream parser
# ---------------------------------------------------------------------------

_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


def _partial_tag_suffix_len(buffer: str, tag: str) -> int:
    """Length of the buffer's tail that could be the start of ``tag``.

    Returns the largest ``k`` in ``1..len(tag)-1`` such that ``buffer`` ends
    with ``tag[:k]`` (i.e. an *incomplete* tag that the next chunk might
    finish), else ``0``. Only this tail needs to be withheld; the rest is safe
    to emit now. This is what lets a normal sentence ending (e.g. ``"both."``)
    flush immediately instead of being held until end-of-stream — the symptom
    where the last few characters of a sentence only appeared minutes later,
    alongside the tool call.
    """
    for k in range(min(len(tag) - 1, len(buffer)), 0, -1):
        if buffer.endswith(tag[:k]):
            return k
    return 0


class ThinkingStreamParser:
    """Splits a streamed text into ThinkingDelta and TokenDelta events.

    Qwen3 (and similar models) embed chain-of-thought reasoning inside
    ``<think>...</think>`` tags in the assistant text.  Because tag
    boundaries can fall in the middle of a streamed chunk, the parser
    buffers up to ``len(tag) - 1`` characters while deciding whether an
    upcoming ``<`` starts a tag or is plain text.
    """

    def __init__(self) -> None:
        self._in_thinking = False
        self._buffer = ""

    def feed(self, text: str) -> list[StreamEvent]:
        """Process an incoming chunk and return zero or more stream events."""
        self._buffer += text
        events: list[StreamEvent] = []
        while True:
            if self._in_thinking:
                idx = self._buffer.find(_THINK_CLOSE)
                if idx >= 0:
                    if idx > 0:
                        events.append(ThinkingDelta(text=self._buffer[:idx]))
                    self._buffer = self._buffer[idx + len(_THINK_CLOSE) :]
                    self._in_thinking = False
                else:
                    hold = _partial_tag_suffix_len(self._buffer, _THINK_CLOSE)
                    safe = len(self._buffer) - hold
                    if safe > 0:
                        events.append(ThinkingDelta(text=self._buffer[:safe]))
                        self._buffer = self._buffer[safe:]
                    break
            else:
                idx = self._buffer.find(_THINK_OPEN)
                if idx >= 0:
                    if idx > 0:
                        events.append(TokenDelta(text=self._buffer[:idx]))
                    self._buffer = self._buffer[idx + len(_THINK_OPEN) :]
                    self._in_thinking = True
                else:
                    hold = _partial_tag_suffix_len(self._buffer, _THINK_OPEN)
                    safe = len(self._buffer) - hold
                    if safe > 0:
                        events.append(TokenDelta(text=self._buffer[:safe]))
                        self._buffer = self._buffer[safe:]
                    break
        return events

    def flush(self) -> list[StreamEvent]:
        """Emit any buffered remainder at end of stream."""
        if not self._buffer:
            return []
        event: StreamEvent = (
            ThinkingDelta(text=self._buffer) if self._in_thinking else TokenDelta(text=self._buffer)
        )
        self._buffer = ""
        return [event]


# ---------------------------------------------------------------------------
# Stray <think> tag stripping inside thinking text
# ---------------------------------------------------------------------------


def _next_think_tag(text: str, start: int) -> tuple[int, str] | None:
    """Earliest ``<think>`` or ``</think>`` in ``text`` at/after ``start``.

    Returns ``(index, tag)`` for whichever comes first, or ``None`` if neither
    appears.
    """
    open_at = text.find(_THINK_OPEN, start)
    close_at = text.find(_THINK_CLOSE, start)
    if open_at == -1 and close_at == -1:
        return None
    if close_at == -1 or (open_at != -1 and open_at < close_at):
        return open_at, _THINK_OPEN
    return close_at, _THINK_CLOSE


class _ThinkTagStripper:
    """Removes the tag *tokens* of balanced ``<think>…</think>`` pairs.

    gpt-oss (harmony format) reasoning frequently carries literal
    ``<think>…</think>`` tags — sometimes many in a row, sometimes nested —
    which are noise once the text is already displayed as a thinking block.
    This strips the *tags* of a **balanced** region (keeping the inner text);
    an *unmatched* tag is emitted verbatim so nothing is ever silently
    swallowed. Streams safely: a tag split across two chunks is held until it
    can be resolved, and an unclosed region is released verbatim on
    :meth:`flush`.

    Applied to a model's thinking/reasoning text only (never to user-facing
    output), so a legitimate ``<think>`` an agent might quote in an answer is
    untouched.
    """

    def __init__(self) -> None:
        self._depth = 0
        self._region = ""  # raw text (tags included) withheld while depth > 0
        self._tail = ""  # trailing bytes that may be the start of a split tag

    def feed(self, text: str) -> str:
        """Process a chunk; return the cleaned text safe to emit now."""
        buf = self._tail + text
        self._tail = ""
        out: list[str] = []
        pos = 0
        while True:
            found = _next_think_tag(buf, pos)
            if found is None:
                remainder = buf[pos:]
                hold = max(
                    _partial_tag_suffix_len(remainder, _THINK_OPEN),
                    _partial_tag_suffix_len(remainder, _THINK_CLOSE),
                )
                safe = len(remainder) - hold
                if self._depth > 0:
                    self._region += remainder[:safe]
                else:
                    out.append(remainder[:safe])
                self._tail = remainder[safe:]
                break
            idx, tag = found
            if self._depth > 0:
                # Inside a (possibly nested) region: keep the raw text + tag,
                # adjusting depth; on balance, emit the region with tags removed.
                self._region += buf[pos:idx] + tag
                self._depth += 1 if tag == _THINK_OPEN else -1
                pos = idx + len(tag)
                if self._depth == 0:
                    out.append(self._region.replace(_THINK_OPEN, "").replace(_THINK_CLOSE, ""))
                    self._region = ""
            elif tag == _THINK_OPEN:
                out.append(buf[pos:idx])
                self._region = _THINK_OPEN
                self._depth = 1
                pos = idx + len(_THINK_OPEN)
            else:
                # Lone </think> at depth 0 — unmatched close; keep it verbatim.
                out.append(buf[pos : idx + len(_THINK_CLOSE)])
                pos = idx + len(_THINK_CLOSE)
        return "".join(out)

    def flush(self) -> str:
        """Release any withheld remainder at end of stream.

        An unclosed region is emitted *verbatim* (tags kept) — it was never
        balanced, so per the balanced-pairs-only rule its tags stay.
        """
        out = self._tail
        self._tail = ""
        if self._depth > 0:
            out += self._region
            self._region = ""
            self._depth = 0
        return out


# ---------------------------------------------------------------------------
# Salvaging a tool call a model emitted as plain text
# ---------------------------------------------------------------------------


class MalformedToolCallError(RuntimeError):
    """A local model emitted a tool call as plain text that could not be
    unambiguously recovered — its arguments matched zero tools or several.

    Raised from the stream so the engine surfaces a recoverable notice and
    resets the turn (the model is expected to simply retry) instead of
    persisting the raw JSON blob as if it were a finished answer.
    """


def _match_salvage_tools(args: dict[str, object], tools: list[ToolSpec]) -> list[str]:
    """Tools whose input schema plausibly owns *args* (the name having been lost).

    A model that dumps a tool call into its text channel loses the function
    name (it lived in a header the model never emitted), so the tool is
    inferred from the argument *shape*: every provided key must be a declared
    property of the tool, and every required property must be present. Returns
    all matching tool names — the caller salvages only on an unambiguous single
    match.
    """
    keys = set(args.keys())
    matches: list[str] = []
    for tool in tools:
        schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
        properties = schema.get("properties")
        prop_names = set(properties.keys()) if isinstance(properties, dict) else set()
        required_raw = schema.get("required")
        required = set(required_raw) if isinstance(required_raw, list) else set()
        if keys and keys <= prop_names and required <= keys:
            matches.append(tool.name)
    return matches


# ---------------------------------------------------------------------------
# Plugin
# ---------------------------------------------------------------------------


class LlamaPlugin(LLMPlugin):
    """llama.cpp (llama-server) implementation of :class:`~kodo.llms._interface.LLMPlugin`.

    Connects to a running llama-server via its OpenAI-compatible REST API.
    If llama-server is not running when :meth:`stream_query` is called, it is
    started automatically.  Prompt caching is not available; token cost is
    always zero.
    """

    __sink: MessageSink
    __kodo_dir: Path
    __choice: LaunchChoice | None
    __client: openai.AsyncOpenAI | None
    __cancel_events: dict[str, asyncio.Event]

    def __init__(
        self, sink: MessageSink, kodo_dir: Path, choice: LaunchChoice | None = None
    ) -> None:
        """Initialise the plugin.

        Args:
            sink (MessageSink): Channel for emitting :data:`EVT_LLAMA_STATE`
                events to the VSIX client.
            kodo_dir (Path): User-level ``~/.kodo`` directory used to locate
                the llama.cpp install and downloaded models.
            choice (LaunchChoice | None): The profile and knobs the managed
                llama-server must run with — the calling session's own
                (doc/SESSION_LLM_BINDING.md D6); ``None`` uses the registry's
                stored choice.
        """
        self.__sink = sink
        self.__kodo_dir = kodo_dir
        self.__choice = choice
        self.__client = None
        self.__cancel_events = {}

    @property
    def name(self) -> str:
        return "llamacpp"

    @property
    def supported_models(self) -> list[str]:
        server = LlamaServer.get_active_llama_server()
        if server is not None and server.is_running and server.model_name:
            return [server.model_name]
        return ["local"]

    async def stream_query(
        self,
        *,
        stream_id: str,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        cache_breakpoints: list[int],
        thinking_level: str | None = None,
        sampling: SamplingParams | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a llama-server response, starting the server if needed.

        Args:
            stream_id (str): Caller-supplied ID; pass to :meth:`cancel` to abort.
            model (str): Model registry name (e.g. ``'llamacpp-qwen36-27b'``).
            system (str): System prompt text.
            messages (list[Message]): Conversation history.
            tools (list[ToolSpec]): Tools the model may invoke.
            cache_breakpoints (list[int]): Ignored — llama-server has no equivalent.
            thinking_level (str | None): A tier slug for *model*'s thinking
                family (see :func:`kodo.llms.local_thinking_tiers`), or
                ``None``/invalid to fall back to the family default.
                llama.cpp-only. The engine passes the session's
                ``thinking_level`` (doc/SESSIONS.md) on every turn.
            sampling (SamplingParams | None): Request-level sampling
                parameters, already resolved from the active profile's
                defaults and the session's own per-quant overrides
                (``LLMPlumbingMixin._sampling_kwargs``). llama.cpp-only.
                Only the parameters it actually carries go on the wire —
                ``None`` and an empty set both mean "send no sampling
                fields", leaving llama-server on the values its launch
                args set (doc/SAMPLING.md §1).

        Yields:
            StreamEvent: Token deltas, tool calls, then :class:`TurnEnd`.

        Raises:
            RuntimeError: If llama-server cannot be started (not installed,
                model not downloaded, or startup timeout).
        """
        await self.__ensure_running(model)
        async for event in self.__stream(
            stream_id=stream_id,
            model=model,
            system=system,
            messages=messages,
            tools=tools,
            thinking_level=thinking_level,
            sampling=sampling,
        ):
            yield event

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

    async def __ensure_running(self, model_name: str) -> None:
        registry = get_local_registry(self.__kodo_dir)
        entry = registry.get(model_name)

        remote_url = RemoteLlamaEndpoint.url()
        if remote_url is not None:
            # Headless server attached to a llama-server running elsewhere
            # (doc/HEADLESS.md): never launch or touch a managed one. The
            # entry keeps its full identity (thinking family, context window,
            # sampling); verify() checks the endpoint really serves it.
            if entry is None:
                raise RuntimeError(f"Unknown local model: {model_name!r}")
            await RemoteLlamaEndpoint.verify(entry, self.__kodo_dir)
            if self.__client is None:
                self.__client = openai.AsyncOpenAI(
                    api_key=_API_KEY,
                    base_url=f"{remote_url}/v1",
                    default_headers=_NO_COMPRESSION_HEADERS,
                )
            return

        if entry is not None and entry.kind == "custom_server_url":
            # Externally-managed server: never start kodo's own. Kodo's managed
            # process is left alone — another session may be bound to it
            # (doc/SESSION_LLM_BINDING.md §3); the sidebar's Stop frees it.
            self.__client = openai.AsyncOpenAI(
                api_key=_API_KEY,
                base_url=f"{entry.url}/v1",
                default_headers=_NO_COMPRESSION_HEADERS,
            )
            return

        server = LlamaServer.get_active_llama_server()
        if entry is not None and server is not None and server.is_running:
            try:
                planned: tuple[str, ...] | None = plan_llama_command(
                    entry, self.__kodo_dir, self.__choice
                )
            except RuntimeError:
                planned = None  # the slow path below reports why
        else:
            planned = None
        if server is not None and planned is not None and server.command == planned:
            if self.__client is None:
                self.__client = openai.AsyncOpenAI(
                    api_key=_API_KEY,
                    base_url=f"{server.base_url}/v1",
                    default_headers=_NO_COMPRESSION_HEADERS,
                )
            return

        await self.__sink.send(
            Envelope.make_event(EVT_LLAMA_STATE, {"running": False, "starting": True})
        )

        if entry is None:
            error = f"Unknown local model: {model_name!r}"
            await self.__sink.send(
                Envelope.make_event(
                    EVT_LLAMA_STATE, {"running": False, "model": None, "error": error}
                )
            )
            raise RuntimeError(error)

        try:
            server = await ensure_llama_running(entry, self.__kodo_dir, self.__choice)
        except Exception as exc:
            await self.__sink.send(
                Envelope.make_event(
                    EVT_LLAMA_STATE, {"running": False, "model": None, "error": str(exc)}
                )
            )
            raise

        self.__client = openai.AsyncOpenAI(
            api_key=_API_KEY,
            base_url=f"{server.base_url}/v1",
            default_headers=_NO_COMPRESSION_HEADERS,
        )
        await self.__sink.send(
            Envelope.make_event(
                EVT_LLAMA_STATE,
                {"running": True, "model": server.model_name, "port": server.port},
            )
        )

    async def __stream(
        self,
        *,
        stream_id: str,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        thinking_level: str | None = None,
        sampling: SamplingParams | None = None,
    ) -> AsyncIterator[StreamEvent]:
        cancel_event = asyncio.Event()
        self.__cancel_events[stream_id] = cancel_event
        try:
            async for event in self.__raw_stream(
                cancel_event=cancel_event,
                model=model,
                system=system,
                messages=messages,
                tools=tools,
                thinking_level=thinking_level,
                sampling=sampling,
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
        thinking_level: str | None = None,
        sampling: SamplingParams | None = None,
    ) -> AsyncIterator[StreamEvent]:
        assert self.__client is not None
        oai_messages = _build_oai_messages(system, messages)
        oai_tools = build_openai_tools(tools)

        tool_ids: dict[int, str] = {}
        tool_names: dict[int, str] = {}
        tool_arg_parts: dict[int, list[str]] = {}
        finish_reason: str | None = None
        input_tokens = 0
        output_tokens = 0
        parser = ThinkingStreamParser()
        # Separate strippers for the two thinking channels (a <think> opened in
        # one never closes in the other): the model's own reasoning channel and
        # any <think> the ThinkingStreamParser lifts out of the content channel.
        reasoning_stripper = _ThinkTagStripper()
        thinking_stripper = _ThinkTagStripper()

        # Salvage buffering: if the content channel *starts* with '{' we withhold
        # it instead of streaming live, because it may be a whole tool call the
        # model wrongly emitted as plain text (harmony wrong-channel slip). The
        # decision is made once, on the first non-whitespace character:
        #   None  → undecided (nothing but whitespace seen yet)
        #   True  → looks like a JSON object; buffer for the end-of-stream check
        #   False → ordinary prose; stream live through the parser as usual
        content_candidate: bool | None = None
        content_buf = ""

        def _through_parser(text: str) -> list[StreamEvent]:
            """Feed content text to the parser, stripping stray tags from the
            thinking it lifts out; return the resulting stream events."""
            events: list[StreamEvent] = []
            for event in parser.feed(text):
                if isinstance(event, ThinkingDelta):
                    cleaned = thinking_stripper.feed(event.text)
                    if cleaned:
                        events.append(ThinkingDelta(text=cleaned))
                else:
                    events.append(event)
            return events

        entry = get_local_registry(self.__kodo_dir).get(model)
        extra_body, max_tokens = (
            _build_thinking_extra_body(entry.base_llm, override_tier=thinking_level)
            if entry
            else ({}, _DEFAULT_MAX_TOKENS)
        )
        # Sampling rides `extra_body` wholesale rather than as named kwargs,
        # even for the handful of knobs (temperature, top_p, seed, the two
        # penalties) the OpenAI SDK has real parameters for: llama-server
        # reads every one of them off the same JSON body regardless, and one
        # uniform path means no second list to keep in step with
        # SAMPLING_PARAM_SPECS. Merged *under* nothing — the thinking fields
        # above and these are disjoint by construction, since max_tokens and
        # the reasoning-budget keys are in RESERVED_SAMPLING_FIELDS.
        if sampling is not None:
            extra_body = {**extra_body, **sampling.to_request_body()}
        response = await self.__client.chat.completions.create(  # type: ignore[call-overload]
            model=model,
            max_tokens=max_tokens if max_tokens is not None else openai.NOT_GIVEN,
            messages=oai_messages,
            tools=oai_tools if oai_tools else openai.NOT_GIVEN,
            extra_body=extra_body if extra_body else None,
            stream=True,
            stream_options={"include_usage": True},
        )
        async for chunk in response:
            if cancel_event.is_set():
                _log.debug("Stream cancelled by caller")
                return

            if chunk.usage is not None:
                input_tokens = chunk.usage.prompt_tokens
                output_tokens = chunk.usage.completion_tokens

            if not chunk.choices:
                continue

            choice = chunk.choices[0]
            if choice.finish_reason:
                finish_reason = choice.finish_reason

            delta = choice.delta
            reasoning_content = getattr(delta, "reasoning_content", None)
            if reasoning_content:
                cleaned = reasoning_stripper.feed(reasoning_content)
                if cleaned:
                    yield ThinkingDelta(text=cleaned)

            if delta.content:
                content_buf += delta.content
                if content_candidate is None:
                    lead = content_buf.lstrip()
                    if lead:
                        content_candidate = lead[0] == "{"
                if content_candidate is False:
                    # Ordinary prose — release everything buffered so far and
                    # keep streaming live from here on.
                    for event in _through_parser(content_buf):
                        yield event
                    content_buf = ""
                # content_candidate True/None → keep buffering (decided at end)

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

        # The reasoning channel is independent of the content-salvage path and
        # always flushes.
        reasoning_tail = reasoning_stripper.flush()
        if reasoning_tail:
            yield ThinkingDelta(text=reasoning_tail)

        # Salvage: the content channel looked like a JSON object and the model
        # made no structured tool call — it may have dumped a tool call into its
        # text channel (the name is lost; infer the tool from the argument shape).
        # Only meaningful when there are tools to match against — a tool-less
        # call (e.g. the security judge, which is instructed to answer with a
        # bare JSON object) can never salvage-match, so treat its `{`-leading
        # content as ordinary text instead of raising.
        salvaged_call: ToolCallEvent | None = None
        if content_candidate is True and not tool_ids and tools:
            stripped = content_buf.strip()
            parsed: object = None
            try:
                parsed = json.loads(stripped) if stripped else None
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                matches = _match_salvage_tools(parsed, tools)
                if len(matches) == 1:
                    salvaged_call = ToolCallEvent(
                        tool_use_id=f"recovered_{uuid.uuid4().hex}",
                        tool_name=matches[0],
                        tool_input=parsed,
                        recovered=True,
                    )
                    content_buf = ""  # consumed as a tool call, not shown as text
                    _log.info("Salvaged a malformed tool call as %s", matches[0])
                else:
                    _log.warning(
                        "Malformed tool call matched %d tools — cannot recover", len(matches)
                    )
                    raise MalformedToolCallError(
                        "The model emitted a tool call as plain text and its arguments matched "
                        f"{len(matches)} tools, so Kōdo could not tell which one to run. "
                        "Please try again."
                    )

        # Anything still buffered (prose that merely began with '{', or a
        # leading-'{' preamble that preceded a real structured call) is ordinary
        # text — release it, then flush the parser and both thinking strippers.
        if content_buf:
            for event in _through_parser(content_buf):
                yield event
            content_buf = ""
        for event in parser.flush():
            if isinstance(event, ThinkingDelta):
                cleaned = thinking_stripper.feed(event.text)
                if cleaned:
                    yield ThinkingDelta(text=cleaned)
            else:
                yield event
        thinking_tail = thinking_stripper.flush()
        if thinking_tail:
            yield ThinkingDelta(text=thinking_tail)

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

        if salvaged_call is not None:
            yield salvaged_call

        yield TurnEnd(
            usage=Usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_write_tokens=0,
                cache_read_tokens=0,
                model=model,
            ),
            stop_reason=_map_finish_reason(finish_reason),
        )
