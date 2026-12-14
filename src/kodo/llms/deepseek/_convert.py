"""Message/tool conversion for DeepSeek's OpenAI-compatible endpoint.

DeepSeek's API speaks Chat Completions and is OpenAI-SDK-compatible
(https://api-docs.deepseek.com/) — same wire shape as
:mod:`kodo.llms.google._convert`/:mod:`kodo.llms.alibaba._convert`, and this
module is adapted from the latter (itself adapted from Google's, itself
adapted from the local :mod:`kodo.llms.llamacpp._llama` plugin). Deliberately
a separate copy, not an import of any of them — see
:mod:`kodo.llms._cloud_registry`'s module docstring on vendor packages being
self-contained.

Every assistant message carries ``reasoning_content``: the text of its
persisted ``thinking`` blocks, or ``""`` when it has none. DeepSeek requires
it: "for requests carrying the tools parameter, the reasoning_content must be
fully passed back to the API in all subsequent requests — even for turns
where the model did not perform a tool call. If your code does not correctly
pass back reasoning_content, the API will return a 400 error."
(https://api-docs.deepseek.com/guides/thinking_mode). Without tools it is
"ignored and will not be concatenated into the context", so it is sent
unconditionally. Verified live 2026-12-13: a tool-carrying request whose
replayed tool-call turn lacked the field was rejected with HTTP 400 ("The
`reasoning_content` in the thinking mode must be passed back to the API"),
and the same history carrying it — with ``""`` on an earlier text-only turn —
was accepted.

There is no cache-breakpoint logic here: DeepSeek's own context caching is
automatic and disk-backed (https://api-docs.deepseek.com/guides/kv_cache),
with no ``cache_control`` marker mechanism to opt into — so
``LLMPlugin.stream_query``'s ``cache_breakpoints`` argument is simply accepted
and ignored by the caller, per that method's documented contract for
providers without explicit caching.
"""

from __future__ import annotations

import json

from kodo.llms._interface import Message, ToolSpec
from kodo.llms._sanitize import strip_kodo_callouts
from kodo.toolspecs import tool_description

__all__ = ["build_chat_messages", "build_openai_tools"]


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
    thinking_parts: list[str] = []
    tool_calls: list[dict[str, object]] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type == "thinking":
            # Passed back as reasoning_content -- see the module docstring.
            thinking_parts.append(str(block.get("thinking", "")))
        elif block_type == "text":
            # One-way notifications to the user; never replayed as context.
            text_parts.append(strip_kodo_callouts(str(block.get("text", ""))))
        elif block_type == "tool_use":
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
        "reasoning_content": "".join(thinking_parts),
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
        if msg.role == "assistant":
            return [
                {
                    "role": "assistant",
                    "content": strip_kodo_callouts(msg.content),
                    "reasoning_content": "",
                }
            ]
        return [{"role": msg.role, "content": msg.content}]
    blocks = msg.content
    if msg.role == "assistant":
        return _expand_assistant(blocks)
    if msg.role == "user":
        return _expand_user(blocks)
    text = " ".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")
    return [{"role": msg.role, "content": text}]


def build_chat_messages(system: str, messages: list[Message]) -> list[dict[str, object]]:
    """Convert kodo's conversation history into a Chat Completions ``messages`` list.

    Args:
        system: System prompt text, sent as the first ``system`` message.
        messages: Conversation history in chronological order.

    Returns:
        list[dict[str, object]]: The ``messages=`` parameter for
        ``client.chat.completions.create``.
    """
    result: list[dict[str, object]] = [{"role": "system", "content": system}]
    for msg in messages:
        result.extend(_expand_message(msg))
    return result


def build_openai_tools(tools: list[ToolSpec]) -> list[dict[str, object]]:
    """Render *tools* into the Chat Completions ``tools=[...]`` shape.

    Args:
        tools: Tool specifications the model may invoke.

    Returns:
        list[dict[str, object]]: Tool definitions for the ``tools=`` parameter.
    """
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": tool_description(t),
                "parameters": t.input_schema,
            },
        }
        for t in tools
    ]
