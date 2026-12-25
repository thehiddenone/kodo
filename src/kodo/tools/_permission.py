"""Asking the user about one tool call, and keeping the rules they grant with it.

Used by the dispatcher's security gate for every tool, and by the screening flow
(:mod:`._screening`) for a ``run_command`` call that already ran in the sandbox.
"""

from __future__ import annotations

import json
import logging

from kodo.toolspecs import INTENT_KEY, ToolSpec

from ._context import PermissionLike, PermissionPartLike, ToolContext

__all__ = ["ask_permission", "denied_by_user", "feedback_sentence"]

_log = logging.getLogger(__name__)

# Cap for permission-prompt parameter previews; the full value is visible in
# the tool call's own detail box, the prompt only needs enough to decide.
_PERMISSION_VALUE_CHARS = 400


async def ask_permission(
    ctx: ToolContext,
    spec: ToolSpec,
    tool_input: dict[str, object],
    *,
    reason: str,
    parts: tuple[PermissionPartLike, ...],
    recovered: bool = False,
    screening: dict[str, object] | None = None,
) -> PermissionLike:
    """Show the permission prompt, wait, and store the rules granted with an Allow.

    Args:
        ctx (ToolContext): The run's context; names the call and the agent.
        spec (ToolSpec): The tool being called.
        tool_input (dict[str, object]): The call's parsed input.
        reason (str): Why Kōdo asks.
        parts (tuple[PermissionPartLike, ...]): The elementary commands that
            ask, each with the rule the user may store.
        recovered (bool): Whether the call was salvaged from plain text.
        screening (dict[str, object] | None): The ``screening`` field of
            ``prompt.permission``, for a screened command.

    Returns:
        PermissionLike: The user's answer.
    """
    intent = tool_input.get(INTENT_KEY)
    response = await ctx.gate.fire_permission(
        tool_call_id=ctx.current_tool_use_id,
        tool_name=spec.name,
        external_name=spec.external_name,
        risk=spec.security_impact.label,
        intent=intent if isinstance(intent, str) else "",
        reason=reason,
        params=_permission_params(spec, tool_input),
        recovered=recovered,
        parts=parts,
        screening=screening,
    )
    if response.action not in ("allow", "allow_unconfined"):
        _log.info("security: user DENIED %s (%s)", spec.name, ctx.agent_name)
        return response
    _log.info("security: user answered %s: %s (%s)", response.action, spec.name, ctx.agent_name)
    # `zip` truncates to the shorter side — a short/malformed
    # `remember` from the client just grants fewer rules, never more;
    # only a shape the server itself offered can ever be granted.
    for part, scope in zip(parts, response.remember, strict=False):
        if part.rule_offer is not None and scope in ("session", "global"):
            if part.kind == "path":
                await ctx.services.add_security_path_rule(scope, *part.rule_offer)
            else:
                await ctx.services.add_security_rule(scope, *part.rule_offer)
            _log.info(
                "security: %s granted %s %s rule for %r (%s)",
                scope,
                spec.name,
                part.kind,
                part.rule_offer,
                ctx.agent_name,
            )
    return response


def feedback_sentence(response: PermissionLike) -> str:
    """The user's own words, as a sentence for the agent, or ``""``."""
    feedback = response.feedback.strip()
    return f"The user's feedback: {feedback}" if feedback else ""


def denied_by_user(tool_name: str, response: PermissionLike) -> str:
    """The error result of a call that the user denied and that never ran.

    Args:
        tool_name (str): The tool that was called.
        response (PermissionLike): The user's answer, for its feedback.

    Returns:
        str: The JSON-encoded result.
    """
    detail = feedback_sentence(response) or (
        "No feedback was given — reconsider the approach or consult the user before retrying."
    )
    return json.dumps({"error": f"The user DENIED permission for this {tool_name} call. {detail}"})


def _permission_params(spec: ToolSpec, tool_input: dict[str, object]) -> list[dict[str, str]]:
    """Customer-visible ``{"name", "value"}`` rows for a permission prompt.

    Projects the input through the spec's ``input_visibility`` map (hidden
    properties never reach the prompt; ``intent`` is carried separately),
    truncating long values.
    """
    rows: list[dict[str, str]] = []
    properties = spec.input_schema.get("properties")
    names = properties.keys() if isinstance(properties, dict) else tool_input.keys()
    for name in names:
        if name == INTENT_KEY or name not in tool_input:
            continue
        if spec.input_visibility.get(name, "hidden") == "hidden":
            continue
        value = tool_input[name]
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if len(text) > _PERMISSION_VALUE_CHARS:
            text = text[:_PERMISSION_VALUE_CHARS] + f"… [{len(text)} chars total]"
        rows.append({"name": name, "value": text})
    return rows
