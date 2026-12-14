"""Kōdo tables for OpenAI models — the facts its API does not provide.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering all of
its rows (a row from another source carries its own). Where no vendor page
exists — Kōdo's own blurbs and tier preferences, or a fact whose page was
never recorded — the comment names that origin instead of a URL.
Until the openai catalog branch lands a live fetch, :data:`MODELS` also
stands in for the API's model list (the
table-backed :meth:`~._catalog.OpenAICatalogSource.fetch` returns it unchanged).
"""

from __future__ import annotations

from kodo.llms.cloud_catalog import (
    CloudModelInfo,
    CloudPricing,
    CloudThinkingFamily,
    HintValue,
    table_price,
)

__all__ = [
    "DISPLAY_NAME",
    "MODELS",
    "MODEL_PREFIX",
    "PRICES",
    "RECOMMENDATIONS",
    "THINKING_FAMILY",
    "TIER_PREFERENCES",
    "VENDOR",
    "hints_for",
    "thinking_tiers_for",
]

VENDOR = "openai"
DISPLAY_NAME = "OpenAI"

#: The prefix every model id of this vendor starts with — picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
MODEL_PREFIX = "gpt-"

# Stand-in for the API's model list: id, display name, description, context
# window. GPT-5.6 lineup: only three SKUs this generation (Kōdo has four effort
# tiers) -- Terra is the default for both medium and high, Sol for max.
# Listed flagship-first.
# source: https://developers.openai.com/api/docs/models, 2026-08-12
MODELS: tuple[CloudModelInfo, ...] = (
    CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.6-sol",
        name="GPT-5.6 Sol",
        description="OpenAI GPT-5.6 Sol",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.6-terra",
        name="GPT-5.6 Terra",
        description="OpenAI GPT-5.6 Terra",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.6-luna",
        name="GPT-5.6 Luna",
        description="OpenAI GPT-5.6 Luna",
        context_window=1_000_000,
    ),
)

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording (formerly kodo.llms._cloud_registry), 2026-08-12
RECOMMENDATIONS: dict[str, str] = {
    "gpt-5.6-sol": (
        "For the most demanding work — deep reasoning, gnarly debugging, big architectural calls."
    ),
    "gpt-5.6-terra": (
        "The daily driver — balances capability and cost for most everyday coding tasks."
    ),
    "gpt-5.6-luna": "Quick and cheap — ideal for simple, high-volume subagent tasks.",
}

# OpenAI's Responses API `reasoning.effort`. The full documented set also
# includes "none"/"minimal"; Kōdo never sends either (no non-reasoning tier --
# doc/LLM_REGISTRY.md §4.5a), and the GPT-5.6 generation does not list
# "minimal" among its supported values anyway. Default `medium` is GPT-5.6's
# own documented default.
# source: https://developers.openai.com/api/docs/guides/reasoning, 2026-08-12
THINKING_FAMILY = CloudThinkingFamily(
    family="openai_reasoning_effort",
    tiers=("low", "medium", "high", "xhigh", "max"),
    default="medium",
)

# (input, output, cache_write, cache_read) USD per million tokens, keyed by
# model-id prefix; first match wins. That page does not publish cached-input
# pricing; cache_read is a placeholder ESTIMATE mirroring OpenAI's long-standing
# ~50%-off cached-input discount. cache_write is always 0.0: creating a
# Responses API cache entry is free (automatic).
# source: https://developers.openai.com/api/docs/models, 2026-08-12
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    ("gpt-5.6-sol", table_price(5.0, 30.0, 0.0, 2.5)),
    ("gpt-5.6-terra", table_price(2.0, 12.0, 0.0, 1.0)),
    ("gpt-5.6-luna", table_price(0.2, 1.2, 0.0, 0.1)),
    # Fallback for any other gpt-5.6-* variant -- Terra's mid-tier rate.
    ("gpt-5.6", table_price(2.0, 12.0, 0.0, 1.0)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md D2).
# source: kodo.server._config's former models.cloud.openai defaults (Kōdo table), 2026-08-19
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("gpt-5.6-luna",),
    "medium": ("gpt-5.6-terra",),
    "high": ("gpt-5.6-terra",),
    "max": ("gpt-5.6-sol",),
}


def hints_for(model_id: str) -> dict[str, HintValue]:
    """The ``hints`` the plugin reads for *model_id* (none for this vendor).

    Args:
        model_id (str): The model id.

    Returns:
        dict[str, HintValue]: Always ``{}``.
    """
    del model_id
    return {}


def thinking_tiers_for(model_id: str) -> tuple[str, ...]:
    """The thinking tiers *model_id* accepts: the whole vocabulary on every model.

    Args:
        model_id (str): The model id.

    Returns:
        tuple[str, ...]: Tier slugs, lowest first.
    """
    del model_id
    return THINKING_FAMILY.tiers
