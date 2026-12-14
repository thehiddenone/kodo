"""Kōdo tables for Anthropic models — only the facts its Models API does not provide.

``GET /v1/models`` (:mod:`._catalog`) reports each model's id, display name,
line, release date, context window, output ceiling, lifecycle and the
thinking/effort shapes it accepts. Everything here is what that response
lacks: prices, the "when to pick this" blurbs, each model's default effort,
the per-tier default-model preferences, the picker order of model lines, and
the tiers Kōdo maps onto ``budget_tokens`` for extended-thinking-only models.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment naming the
vendor page all of its figures came from; a Kōdo policy (no vendor fact
exists) says so instead of naming a URL.
"""

from __future__ import annotations

import re

from kodo.llms.cloud_catalog import (
    CloudPriceTier,
    CloudPricing,
    CloudThinkingFamily,
    clamp_thinking_tier,
    table_price,
)

__all__ = [
    "BUDGET_THINKING_TIERS",
    "DISPLAY_NAME",
    "LINE_ORDER",
    "MODEL_PREFIX",
    "PRICES",
    "RECOMMENDATIONS",
    "THINKING_FAMILY",
    "TIER_PREFERENCES",
    "VENDOR",
    "price_for",
    "thinking_default_for",
]

VENDOR = "anthropic"
DISPLAY_NAME = "Anthropic"

#: The prefix every model id of this vendor starts with — routes an id that is
#: in no catalog (e.g. a retired model in an old session log) to :func:`price_for`.
MODEL_PREFIX = "claude"

#: Picker order of the Models API's ``line`` values, flagship first. The API
#: orders its list by release date only; Anthropic's docs put Fable above Opus
#: ("Use Claude Fable 5.2 for demanding reasoning and long-horizon agentic work,
#: or when your evals on Claude Opus 5.5 at higher effort still fall short"),
#: list the Mythos models (limited availability) at Fable's prices, and Opus,
#: Sonnet, Haiku in descending price and latency. A line not named here sorts
#: after these, as does a model whose ``line`` is ``null``.
# source: https://platform.claude.com/docs/en/models/overview, 2026-12-13
LINE_ORDER: tuple[str, ...] = ("fable", "mythos", "opus", "sonnet", "haiku")

# Anthropic's `output_config.effort` scale: exactly the ordered union of the
# `capabilities.effort.<level>` keys the drivable models report as supported
# (low/medium/high on Opus 4.5, low/medium/high/max on the 4.6 models, all five
# on everything newer). The session default is the flagship's API default:
# "Claude Fable 5.2 supports all five effort levels. The API default is `high`."
# Per-model defaults (Opus 5.5 and Haiku 5.5 default to `medium`) are in
# thinking_default_for().
# source: https://platform.claude.com/docs/en/build-with-claude/effort, 2026-12-13
THINKING_FAMILY = CloudThinkingFamily(
    family="anthropic_effort",
    tiers=("low", "medium", "high", "xhigh", "max"),
    default="high",
)

#: The tiers an extended-thinking-only model (hint ``thinking_mode:
#: "enabled"``) accepts: the whole vocabulary, since the Claude plugin maps every
#: tier to a ``budget_tokens`` size of its own (``kodo.llms.anthropic._claude``);
#: the API reports no effort levels for these models.
# source: Kōdo policy (the plugin's budget table), no vendor fact, 2026-12-13
BUDGET_THINKING_TIERS: tuple[str, ...] = THINKING_FAMILY.tiers

#: Models whose API default effort is not ``high``: "Most Claude models default
#: to high effort, spending as many tokens as needed for excellent results;
#: Claude Opus 5.5 and Claude Haiku 5.5 default to medium."
# source: https://platform.claude.com/docs/en/build-with-claude/effort, 2026-12-13
_DEFAULT_EFFORT_OVERRIDES: dict[str, str] = {
    "claude-opus-5-5": "medium",
    "claude-haiku-5-5": "medium",
}

#: "When to pick this" blurb per model. The four current models carry
#: Anthropic's own one-line descriptions; earlier models carry its advice to
#: prefer the latest model ("Older models might still be available, but where
#: possible, you should default to the latest models").
# source: https://platform.claude.com/docs/en/models/overview, 2026-12-13
RECOMMENDATIONS: dict[str, str] = {
    "claude-fable-5-2": "For demanding reasoning and long-horizon agentic work.",
    "claude-opus-5-5": (
        "For long-running agentic coding and knowledge work — Anthropic's suggested "
        "starting point for most workloads."
    ),
    "claude-sonnet-5-5": "The best combination of speed and intelligence.",
    "claude-haiku-5-5": (
        "For high-volume, latency-sensitive tasks such as classification, extraction, and routing."
    ),
    "claude-fable-5-1": "An earlier Fable release; Anthropic advises Claude Fable 5.2 instead.",
    "claude-fable-5": "An earlier Fable release; Anthropic advises Claude Fable 5.2 instead.",
    "claude-opus-5": "An earlier Opus release; Anthropic advises Claude Opus 5.5 instead.",
    "claude-opus-4-8": "An earlier Opus release; Anthropic advises Claude Opus 5.5 instead.",
    "claude-opus-4-7": "An earlier Opus release; Anthropic advises Claude Opus 5.5 instead.",
    "claude-opus-4-6": "An earlier Opus release; Anthropic advises Claude Opus 5.5 instead.",
    # source: https://platform.claude.com/docs/en/about-claude/model-deprecations, 2026-12-13
    "claude-opus-4-5-20251101": (
        "Deprecated; Anthropic retires it on January 22, 2027 in favour of Claude Opus 5.5."
    ),
    "claude-sonnet-5": "An earlier Sonnet release; Anthropic advises Claude Sonnet 5.5 instead.",
    "claude-sonnet-4-6": "An earlier Sonnet release; Anthropic advises Claude Sonnet 5.5 instead.",
    "claude-haiku-4-5-20251001": (
        "An earlier Haiku release; Anthropic advises Claude Haiku 5.5 instead."
    ),
}


def _haiku_55_pricing() -> CloudPricing:
    """Claude Haiku 5.5's two prompt-length tiers (USD per million tokens)."""
    return CloudPricing(
        tiers=(
            CloudPriceTier(0, 0.10, 0.50, 0.125, 0.01),
            CloudPriceTier(100_000, 0.50, 2.50, 0.625, 0.05),
        ),
        source="table",
    )


#: Price per model id without its snapshot date suffix (``claude-haiku-4-5``
#: prices ``claude-haiku-4-5-20251001``; see :func:`price_for`). Values are
#: (input, output, cache_write, cache_read) USD per million tokens; the cache
#: write is the 5-minute column, the TTL Kōdo's ``cache_control`` uses. Claude
#: Haiku 5.5 is "priced by prompt length: a request whose prompt is over 100,000
#: tokens pays higher prices. A request's prompt length counts all of its input
#: tokens, including cache reads and cache writes" — its second CloudPriceTier.
#: Every other 4.6+ model bills its full 1M context at the standard rate. Rows of
#: retired models stay so old session logs keep their cost. There is no
#: version-agnostic family fallback: an id missing here is "price unknown"
#: (doc D1), not a guess.
# source: https://platform.claude.com/docs/en/about-claude/pricing, 2026-12-13
PRICES: dict[str, CloudPricing] = {
    "claude-fable-5-2": table_price(8.0, 40.0, 10.0, 0.20),
    "claude-mythos-5-2": table_price(8.0, 40.0, 10.0, 0.20),
    "claude-fable-5-1": table_price(10.0, 50.0, 12.50, 0.25),
    "claude-mythos-5-1": table_price(10.0, 50.0, 12.50, 0.25),
    "claude-fable-5": table_price(10.0, 50.0, 12.50, 1.0),
    "claude-mythos-5": table_price(10.0, 50.0, 12.50, 1.0),
    "claude-opus-5-5": table_price(4.0, 20.0, 5.0, 0.20),
    "claude-opus-5": table_price(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-8": table_price(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-7": table_price(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-6": table_price(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-5": table_price(5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-1": table_price(15.0, 75.0, 18.75, 1.50),
    "claude-opus-4": table_price(15.0, 75.0, 18.75, 1.50),
    "claude-sonnet-5-5": table_price(2.0, 10.0, 2.50, 0.10),
    "claude-sonnet-5": table_price(2.0, 10.0, 2.50, 0.20),
    "claude-sonnet-4-6": table_price(3.0, 15.0, 3.75, 0.30),
    "claude-sonnet-4-5": table_price(3.0, 15.0, 3.75, 0.30),
    "claude-sonnet-4": table_price(3.0, 15.0, 3.75, 0.30),
    "claude-haiku-5-5": _haiku_55_pricing(),
    "claude-haiku-4-5": table_price(1.0, 5.0, 1.25, 0.10),
}

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md
#: D2); the first id the live catalog lists (and does not mark deprecated)
#: wins. Anthropic's guidance: "start with Claude Opus 5.5 for most workloads.
#: Use Claude Fable 5.2 for demanding reasoning and long-horizon agentic work";
#: Sonnet 5.5 is "the best combination of speed and intelligence" and Haiku 5.5
#: is "for high-volume, latency-sensitive tasks". Older models of the same line
#: follow, newest first, as fallbacks while a newer one is missing from the
#: catalog; ``max`` falls back to the Opus line after the Fable line. The
#: tier-to-line mapping itself is Kōdo policy.
# source: https://platform.claude.com/docs/en/models/overview, 2026-12-13
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("claude-haiku-5-5", "claude-haiku-4-5-20251001"),
    "medium": ("claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6"),
    "high": (
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
    ),
    "max": (
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-fable-5",
        "claude-opus-5-5",
        "claude-opus-5",
    ),
}

#: A Claude API snapshot date suffix (``-20251001``) or the ``-latest`` alias
#: suffix older models used.
_SNAPSHOT_SUFFIX = re.compile(r"-(?:\d{8}|latest)$")


def price_for(model_id: str) -> CloudPricing | None:
    """The table price of *model_id*, with or without its snapshot date suffix.

    Args:
        model_id (str): Any Anthropic model id (``claude-haiku-4-5-20251001``,
            ``claude-opus-5-5``, ...).

    Returns:
        CloudPricing | None: The price, or ``None`` when the pricing page lists
        no such model.
    """
    exact = PRICES.get(model_id)
    if exact is not None:
        return exact
    return PRICES.get(_SNAPSHOT_SUFFIX.sub("", model_id))


def thinking_default_for(model_id: str, tiers: tuple[str, ...]) -> str:
    """The default tier of *model_id*, given the tiers it accepts.

    The API default where Anthropic documents one (``medium`` on Opus 5.5 and
    Haiku 5.5, ``high`` on every other model with effort); for an
    extended-thinking-only model, which has no API default, the family default.
    Clamped into *tiers* by the catalog's own rule.

    Args:
        model_id (str): The model id.
        tiers (tuple[str, ...]): The tiers the model accepts.

    Returns:
        str: The default tier, or ``""`` when the model accepts none.
    """
    if not tiers:
        return ""
    wanted = _DEFAULT_EFFORT_OVERRIDES.get(model_id, THINKING_FAMILY.default)
    return clamp_thinking_tier(wanted, tiers, THINKING_FAMILY.tiers)
