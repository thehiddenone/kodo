"""Thinking-tier translation for Bedrock's heterogeneous model catalog.

Bedrock's ``bedrock_effort`` family (:mod:`kodo.llms._cloud_thinking`) has
five tiers, ``low`` … ``max``. How a tier reaches a model depends on the
model, and comes from Kōdo's Bedrock table (:data:`._catalog_table.REASONING`,
every row cited to AWS's documentation):

* ``adaptive`` (Claude 4.6 and later) — ``thinking: {"type": "adaptive"}`` plus
  ``output_config.effort``, in ``additionalModelRequestFields``.
* ``budget`` (Claude 4.5 and earlier) — ``thinking: {"type": "enabled",
  "budget_tokens": N}``, the tier mapped to a budget the way the direct
  Anthropic plugin maps it, with ``maxTokens`` raised to leave the answer room.
* ``nova_reasoning_config`` (Nova 2) — ``reasoningConfig: {"type": "enabled",
  "maxReasoningEffort": tier}``.
* ``reasoning_effort`` (GLM 5.x) — ``reasoning_effort: tier``.

The session tier is clamped to the tiers the model accepts by the catalog's
one clamping rule (:func:`kodo.llms.cloud_catalog.clamp_thinking_tier`). A
model with no table row gets **no reasoning field at all**:
``additionalModelRequestFields`` is passthrough, and Bedrock rejects a field
the target model does not define with a ``ValidationException`` rather than
ignoring it. That includes the models AWS documents an effort control for only
on the Responses or Chat Completions APIs (OpenAI GPT, xAI Grok, NVIDIA
Nemotron, Kimi K3); the client's tier tooltips say the control does nothing
there. Converse's top-level ``outputConfig.effort`` is not used: AWS's API
reference defines it, but no model card or guide page says which models honour
it.

Matching is by base model: an inference-profile id (``global.``/``us.``/…)
resolves to the model behind it (:func:`kodo.llms.bedrock.bedrock_model_facts`).
"""

from __future__ import annotations

from kodo.llms.cloud_catalog import clamp_thinking_tier

from ._catalog_table import ADAPTIVE, BUDGET, EFFORT_FIELD, NOVA_REASONING_CONFIG, THINKING_TIERS
from ._model_table import bedrock_model_facts

__all__ = [
    "DEFAULT_TIER",
    "TIERS",
    "max_tokens_for",
    "reasoning_fields_for",
    "replays_signed_reasoning",
]

#: The ``bedrock_effort`` tier slugs, lowest first — kept in lockstep with
#: :data:`kodo.llms._cloud_thinking.CLOUD_THINKING_FAMILIES`'s ``bedrock``
#: entry (``test_cloud_thinking.py`` asserts the two agree).
TIERS: tuple[str, ...] = THINKING_TIERS

#: Claude's own documented default effort on Bedrock ("high (default)"), so a
#: session that never touches the control sends what most models would use
#: anyway.
DEFAULT_TIER = "high"

# Budget thinking: the direct Anthropic plugin's sizes (kodo/llms/anthropic/
# _claude.py), so "Thinking: High" means the same budget on either route. AWS:
# the minimum budget is 1,024 tokens and budget_tokens must be below max_tokens.
_BUDGET_TOKENS: dict[str, int] = {
    "low": 2048,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
    "max": 24576,
}
_MIN_BUDGET_TOKENS = 1024
_RESPONSE_HEADROOM_TOKENS = 4096
_BUDGET_MIN_MAX_TOKENS = 8192

# Adaptive models size their own thinking, but the deep tiers need room to
# land: maxTokens caps thinking *plus* answer, and a truncated turn trips the
# watchdog's "max_tokens" stop-reason check (runtime/_engine/_watchdog.py).
# Anthropic's guidance for xhigh/max: "Starting at 64k tokens and tuning from
# there is a reasonable default" — the direct plugin's figure. Tiers up to
# `high` send no maxTokens (the model's own default), which also keeps the
# quota Bedrock reserves per request at its default.
_ADAPTIVE_MAX_TOKENS: dict[str, int] = {"xhigh": 64000, "max": 64000}


def _session_tier(thinking_level: str | None) -> str:
    return thinking_level if thinking_level in TIERS else DEFAULT_TIER


def _request(model: str, thinking_level: str | None) -> tuple[str, str, int]:
    """(mechanism, clamped tier, output ceiling) for *model*; mechanism ``""`` = none."""
    facts = bedrock_model_facts(model)
    reasoning = facts.reasoning if facts is not None else None
    if facts is None or reasoning is None:
        return "", "", 0
    tier = clamp_thinking_tier(_session_tier(thinking_level), reasoning.tiers, TIERS)
    return (reasoning.mechanism if tier else ""), tier, facts.max_output_tokens


def _capped(wanted: int, ceiling: int) -> int:
    return min(wanted, ceiling) if ceiling > 0 else wanted


def max_tokens_for(model: str, thinking_level: str | None) -> int | None:
    """``inferenceConfig.maxTokens`` for this request, or ``None`` for the model's default.

    Never above the model's documented output ceiling.

    Args:
        model (str): The Bedrock model id or inference-profile id being called.
        thinking_level (str | None): The session's ``bedrock_effort`` tier.

    Returns:
        int | None: A raised ceiling for a budget-thinking request and for an
        adaptive model's ``xhigh``/``max``; ``None`` otherwise — including
        Nova 2, which rejects ``maxTokens`` at ``high`` effort.
    """
    mechanism, tier, ceiling = _request(model, thinking_level)
    if mechanism == BUDGET:
        return _capped(
            max(_BUDGET_MIN_MAX_TOKENS, _BUDGET_TOKENS[tier] + _RESPONSE_HEADROOM_TOKENS), ceiling
        )
    if mechanism == ADAPTIVE and tier in _ADAPTIVE_MAX_TOKENS:
        return _capped(_ADAPTIVE_MAX_TOKENS[tier], ceiling)
    return None


def reasoning_fields_for(model: str, thinking_level: str | None) -> dict[str, object]:
    """``additionalModelRequestFields`` for *model* at the session's tier.

    Args:
        model (str): The Bedrock model id or inference-profile id being called.
        thinking_level (str | None): The session's ``bedrock_effort`` tier.

    Returns:
        dict[str, object]: The model's reasoning fields, or ``{}`` — omitted
        from the request entirely — for a model Kōdo sends none.
    """
    mechanism, tier, _ = _request(model, thinking_level)
    if mechanism == ADAPTIVE:
        return {"thinking": {"type": "adaptive"}, "output_config": {"effort": tier}}
    if mechanism == BUDGET:
        max_tokens = max_tokens_for(model, thinking_level) or _BUDGET_MIN_MAX_TOKENS
        budget = max(
            _MIN_BUDGET_TOKENS, min(_BUDGET_TOKENS[tier], max_tokens - _RESPONSE_HEADROOM_TOKENS)
        )
        if budget >= max_tokens:
            return {}
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}
    if mechanism == NOVA_REASONING_CONFIG:
        return {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": tier}}
    if mechanism == EFFORT_FIELD:
        return {"reasoning_effort": tier}
    return {}


def replays_signed_reasoning(model: str) -> bool:
    """Whether earlier turns' signed reasoning blocks are sent back to *model*.

    Args:
        model (str): The Bedrock model id or inference-profile id being called.

    Returns:
        bool: ``True`` for the Claude rows, where AWS requires it ("You must
        include the signature and all previous messages in subsequent
        Converse requests"); ``False`` for every other model.
    """
    facts = bedrock_model_facts(model)
    return bool(
        facts is not None
        and facts.reasoning is not None
        and facts.reasoning.replays_signed_reasoning
    )
