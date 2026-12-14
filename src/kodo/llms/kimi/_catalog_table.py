"""Kōdo tables for Kimi models — the facts its API does not provide.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering all of
its rows (a row from another source carries its own). Where no vendor page
exists — Kōdo's own blurbs and tier preferences, or a fact whose page was
never recorded — the comment names that origin instead of a URL.
Until the kimi catalog branch lands a live fetch, :data:`MODELS` also
stands in for the API's model list (the
table-backed :meth:`~._catalog.KimiCatalogSource.fetch` returns it unchanged).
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

VENDOR = "kimi"
DISPLAY_NAME = "Kimi"

#: The prefix every model id of this vendor starts with — picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
MODEL_PREFIX = "kimi-"

# Stand-in for the API's model list: id, display name, description, context
# window. Two SKUs: kimi-k3 covers high/max, kimi-k2.7-code low/medium. kimi-k2.5
# (sunset 2026-08-31) and the kimi-k2 series (discontinued 2026-05-25) are
# deliberately absent; kimi-k2.6 is left out as a judgment call (identically
# priced to K2.7 Code, whose docs claim better coding results). Listed
# flagship-first.
# source: https://platform.kimi.ai/docs/models, 2026-08-16
MODELS: tuple[CloudModelInfo, ...] = (
    CloudModelInfo(
        vendor=VENDOR,
        model_id="kimi-k3",
        name="Kimi K3",
        description="Moonshot AI Kimi K3",
        context_window=1_048_576,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="kimi-k2.7-code",
        name="Kimi K2.7 Code",
        description="Moonshot AI Kimi K2.7 Code",
        context_window=262_144,
    ),
)

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording (formerly kodo.llms._cloud_registry), 2026-08-16
RECOMMENDATIONS: dict[str, str] = {
    "kimi-k3": (
        "For the most demanding work -- deep reasoning, gnarly debugging, big architectural calls."
    ),
    "kimi-k2.7-code": (
        "The fast, cheap daily driver -- Kimi's coding-tuned model covers everyday work at a "
        "fraction of K3's cost."
    ),
}

# Moonshot's top-level `reasoning_effort` -- same three-value scale as
# DeepSeek's, and the same missing `medium`. Default `max` is the
# OpenPlatform API's own default for K3.
# source: https://platform.kimi.ai/docs/guide/kimi-k3-quickstart, 2026-08-16
THINKING_FAMILY = CloudThinkingFamily(
    family="kimi_reasoning_effort",
    tiers=("low", "high", "max"),
    default="max",
)

# (input, output, cache_write, cache_read) USD per million tokens, keyed by
# model-id prefix; first match wins. Moonshot's pricing page cross-checked
# against morphllm.com, benchlm.ai, requesty.ai, costgoat.com and
# openrouter.ai. cache_write is always 0.0 (prefix-based context caching has
# no write charge).
# source: https://platform.kimi.ai/docs/pricing/chat, cross-checked as above, 2026-08-16
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    ("kimi-k3", table_price(3.0, 15.0, 0.0, 0.3)),
    ("kimi-k2.7-code", table_price(0.95, 4.0, 0.0, 0.19)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md D2).
# source: kodo.server._config's former models.cloud.kimi defaults (Kōdo table), 2026-08-19
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("kimi-k2.7-code",),
    "medium": ("kimi-k2.7-code",),
    "high": ("kimi-k3",),
    "max": ("kimi-k3",),
}

#: Models that take no `reasoning_effort` at all: thinking is permanently on
#: at a fixed level, switched by a boolean `thinking.type` in `extra_body`
#: (kodo.llms.kimi._kimi). Every other model takes the whole vocabulary.
# source: https://platform.kimi.ai/docs/guide/use-kimi-k2-thinking-model, 2026-08-16
NO_EFFORT_MODELS: frozenset[str] = frozenset({"kimi-k2.7-code"})


def hints_for(model_id: str) -> dict[str, HintValue]:
    """The ``hints`` the Kimi plugin reads for *model_id* (none today).

    Args:
        model_id (str): The model id.

    Returns:
        dict[str, HintValue]: Always ``{}``.
    """
    del model_id
    return {}


def thinking_tiers_for(model_id: str) -> tuple[str, ...]:
    """The thinking tiers *model_id* accepts.

    Args:
        model_id (str): The model id.

    Returns:
        tuple[str, ...]: ``()`` for a :data:`NO_EFFORT_MODELS` model, else the
        whole vocabulary.
    """
    return () if model_id in NO_EFFORT_MODELS else THINKING_FAMILY.tiers
