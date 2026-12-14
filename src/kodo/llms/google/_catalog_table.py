"""Kōdo tables for Google models — the facts its API does not provide.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering all of
its rows (a row from another source carries its own). Where no vendor page
exists — Kōdo's own blurbs and tier preferences, or a fact whose page was
never recorded — the comment names that origin instead of a URL.
Until the google catalog branch lands a live fetch, :data:`MODELS` also
stands in for the API's model list (the
table-backed :meth:`~._catalog.GoogleCatalogSource.fetch` returns it unchanged).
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

VENDOR = "google"
DISPLAY_NAME = "Google"

#: The prefix every model id of this vendor starts with — picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
MODEL_PREFIX = "gemini-"

# Stand-in for the API's model list: id, display name, description, context
# window. Two SKUs against Kōdo's four effort tiers -- gemini-3.6-flash covers
# medium/high/max, gemini-3.5-flash-lite low. Listed flagship-first.
# source: https://ai.google.dev/gemini-api/docs/openai, 2026-08-12
MODELS: tuple[CloudModelInfo, ...] = (
    CloudModelInfo(
        vendor=VENDOR,
        model_id="gemini-3.6-flash",
        name="Gemini 3.6 Flash",
        description="Google Gemini 3.6 Flash",
        context_window=1_048_576,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="gemini-3.5-flash-lite",
        name="Gemini 3.5 Flash-Lite",
        description="Google Gemini 3.5 Flash-Lite",
        context_window=1_048_576,
    ),
)

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording (formerly kodo.llms._cloud_registry), 2026-08-12
RECOMMENDATIONS: dict[str, str] = {
    "gemini-3.6-flash": (
        "The workhorse -- covers everyday coding through the most demanding work in this lineup."
    ),
    "gemini-3.5-flash-lite": "Quick and cheap -- ideal for simple, high-volume subagent tasks.",
}

# Gemini's thinking levels, reached through the OpenAI-compatible endpoint's
# `reasoning_effort` field, which Google maps 1:1 onto them. Both models accept
# all four; there is no `max`, and reasoning cannot be turned off on a Gemini 3
# model. Default `medium` is gemini-3.6-flash's own.
# source: https://ai.google.dev/gemini-api/docs/thinking, 2026-08-12
THINKING_FAMILY = CloudThinkingFamily(
    family="google_thinking_level",
    tiers=("minimal", "low", "medium", "high"),
    default="medium",
)

# (input, output, cache_write, cache_read) USD per million tokens, keyed by
# model-id prefix; first match wins. Google published no single authoritative
# pricing page for this generation when researched; these figures are
# hand-picked from aipricecompare.org, apidog.com, eesel.ai and benchlm.ai.
# cache_write is always 0.0 (no separate cache-write charge).
# source: aipricecompare.org, apidog.com, eesel.ai, benchlm.ai (no Google page), 2026-08-12
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    ("gemini-3.6-flash", table_price(1.5, 7.5, 0.0, 0.15)),
    ("gemini-3.5-flash-lite", table_price(0.3, 2.5, 0.0, 0.03)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md D2).
# source: kodo.server._config's former models.cloud.google defaults (Kōdo table), 2026-08-19
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("gemini-3.5-flash-lite",),
    "medium": ("gemini-3.6-flash",),
    "high": ("gemini-3.6-flash",),
    "max": ("gemini-3.6-flash",),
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
