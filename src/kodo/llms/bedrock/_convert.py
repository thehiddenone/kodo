"""Message/tool conversion for Amazon Bedrock's Converse API.

Bedrock's Converse API (<https://docs.aws.amazon.com/bedrock/latest/userguide/
conversation-inference.html>) is its own normalised wire shape — neither
Anthropic Messages nor OpenAI Chat Completions — so this module is a genuine
third conversion, not an adaptation of :mod:`kodo.llms.openrouter._convert`
like the Chat-Completions-shaped vendors are of each other. It is still a
self-contained per-vendor copy by the rule in
:mod:`kodo.llms._cloud_registry`'s module docstring.

Three Converse-specific constraints drive the shape of the code here, each of
which is a hard ``ValidationException`` rather than a silently degraded
response:

* **No empty content arrays.** Every message must carry at least one content
  block, so messages that convert to nothing are dropped outright.
* **Roles must alternate.** Converse rejects two consecutive messages with the
  same role, which kodo's history can produce (e.g. an assistant text turn
  followed by a separate assistant tool-use turn), so
  :func:`_merge_consecutive` folds runs of one role into a single message.
* **``toolResult`` blocks belong to a user message**, which is already where
  kodo puts them.

A persisted ``thinking`` block is replayed as a ``reasoningContent`` block
only when the caller asks for it (``replay_reasoning``, the Claude models —
:func:`kodo.llms.bedrock._reasoning.replays_signed_reasoning`) and the block
carries the signature the model issued; AWS: "You must include the signature
and all previous messages in subsequent Converse requests". Otherwise it is
dropped: replaying a signature to a model that never issued one is a
failure, and AWS tells Kimi K3 callers to remove reasoning blocks outright.

Prompt-cache checkpoints (``{"cachePoint": {"type": "default"}}``, the
5-minute TTL) are placed only where the caller asks — the plugin asks only
for the fields the model's table row says accept them, since a ``cachePoint``
sent to a model that does not support it is a ``ValidationException``.
"""

from __future__ import annotations

from kodo.llms._interface import Message, ToolSpec
from kodo.llms._sanitize import strip_kodo_callouts
from kodo.toolspecs import tool_description

__all__ = [
    "build_converse_messages",
    "build_converse_tool_config",
    "build_system_blocks",
]


def _cache_point() -> dict[str, object]:
    """A fresh Converse prompt-cache checkpoint with the default (5-minute) TTL."""
    return {"cachePoint": {"type": "default"}}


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


def _expand_assistant(
    blocks: list[dict[str, object]], replay_reasoning: bool
) -> list[dict[str, object]]:
    content: list[dict[str, object]] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type == "thinking":
            # Replayed only signed and only when asked -- see module docstring.
            signature = block.get("signature")
            thinking = str(block.get("thinking", ""))
            if replay_reasoning and isinstance(signature, str) and signature and thinking:
                content.append(
                    {
                        "reasoningContent": {
                            "reasoningText": {"text": thinking, "signature": signature}
                        }
                    }
                )
            continue
        if block_type == "text":
            # One-way notifications to the user; never replayed as context.
            text = strip_kodo_callouts(str(block.get("text", ""))).strip()
            if text:
                content.append({"text": text})
        elif block_type == "tool_use":
            raw_input = block.get("input", {})
            content.append(
                {
                    "toolUse": {
                        "toolUseId": str(block.get("id", "")),
                        "name": str(block.get("name", "")),
                        # Converse takes the arguments as a real JSON value,
                        # not the serialized string Chat Completions uses.
                        "input": raw_input if isinstance(raw_input, dict) else {},
                    }
                }
            )
    return content


def _expand_user(blocks: list[dict[str, object]]) -> list[dict[str, object]]:
    content: list[dict[str, object]] = []
    for block in blocks:
        if block.get("type") == "tool_result":
            content.append(
                {
                    "toolResult": {
                        "toolUseId": str(block.get("tool_use_id", "")),
                        "content": [{"text": _flatten_content(block.get("content", ""))}],
                    }
                }
            )
        elif block.get("type") == "text":
            text = str(block.get("text", "")).strip()
            if text:
                content.append({"text": text})
    return content


def _expand_message(msg: Message, replay_reasoning: bool) -> tuple[str, list[dict[str, object]]]:
    """Return *msg* as a ``(role, content_blocks)`` pair for Converse."""
    role = "assistant" if msg.role == "assistant" else "user"
    if isinstance(msg.content, str):
        text = msg.content
        if msg.role == "assistant":
            text = strip_kodo_callouts(text)
        text = text.strip()
        return role, ([{"text": text}] if text else [])
    blocks = msg.content
    if msg.role == "assistant":
        return role, _expand_assistant(blocks, replay_reasoning)
    if msg.role == "user":
        return role, _expand_user(blocks)
    text = " ".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text").strip()
    return role, ([{"text": text}] if text else [])


def _merge_consecutive(turns: list[tuple[str, list[dict[str, object]]]]) -> list[dict[str, object]]:
    """Fold runs of same-role turns into one message each — see module docstring."""
    merged: list[dict[str, object]] = []
    for role, content in turns:
        if not content:
            continue
        if merged and merged[-1]["role"] == role:
            previous = merged[-1]["content"]
            if isinstance(previous, list):
                previous.extend(content)
            continue
        merged.append({"role": role, "content": list(content)})
    return merged


def build_system_blocks(system: str, *, cache: bool = False) -> list[dict[str, object]]:
    """Render the system prompt into Converse's separate ``system`` parameter.

    Args:
        system: System prompt text.
        cache: Whether to end it with a prompt-cache checkpoint.

    Returns:
        list[dict[str, object]]: The ``system=`` parameter, or ``[]`` when
        there is no prompt (Converse rejects a block with empty text).
    """
    text = system.strip()
    if not text:
        return []
    return [{"text": text}, _cache_point()] if cache else [{"text": text}]


def build_converse_messages(
    messages: list[Message],
    *,
    cache_breakpoints: list[int] | None = None,
    replay_reasoning: bool = False,
) -> list[dict[str, object]]:
    """Convert kodo's conversation history into Converse's ``messages`` list.

    Unlike the Chat-Completions vendors, the system prompt is **not** part of
    this list — Converse takes it in its own top-level ``system`` field (see
    :func:`build_system_blocks`).

    Args:
        messages: Conversation history in chronological order.
        cache_breakpoints: Indices into *messages* to end with a prompt-cache
            checkpoint; a message that converts to nothing gets none.
        replay_reasoning: Whether signed ``thinking`` blocks are sent back as
            ``reasoningContent`` (see the module docstring).

    Returns:
        list[dict[str, object]]: The ``messages=`` parameter for
        ``bedrock-runtime.converse_stream``, with empty messages dropped and
        same-role runs merged.
    """
    marks = set(cache_breakpoints or [])
    turns: list[tuple[str, list[dict[str, object]]]] = []
    for index, message in enumerate(messages):
        role, content = _expand_message(message, replay_reasoning)
        if content and index in marks:
            content.append(_cache_point())
        turns.append((role, content))
    return _merge_consecutive(turns)


def build_converse_tool_config(tools: list[ToolSpec], *, cache: bool = False) -> dict[str, object]:
    """Render *tools* into Converse's ``toolConfig`` shape.

    Args:
        tools: Tool specifications the model may invoke.
        cache: Whether to end the tool list with a prompt-cache checkpoint.

    Returns:
        dict[str, object]: The ``toolConfig=`` parameter, or ``{}`` when there
        are no tools (Converse rejects an empty ``tools`` array).
    """
    if not tools:
        return {}
    specs: list[dict[str, object]] = [
        {
            "toolSpec": {
                "name": t.name,
                "description": tool_description(t),
                "inputSchema": {"json": t.input_schema},
            }
        }
        for t in tools
    ]
    if cache:
        specs.append(_cache_point())
    return {"tools": specs}
