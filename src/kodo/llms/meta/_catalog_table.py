"""Kōdo tables for Meta models — the facts its API does not provide.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering all of
its rows (a row from another source carries its own). Where no vendor page
exists — Kōdo's own blurbs and tier preferences, or a fact whose page was
never recorded — the comment names that origin instead of a URL.
Until the meta catalog branch lands a live fetch, :data:`MODELS` also
stands in for the API's model list (the
table-backed :meth:`~._catalog.MetaCatalogSource.fetch` returns it unchanged).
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

VENDOR = "meta"
DISPLAY_NAME = "Meta"

#: The prefix every model id of this vendor starts with — picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
MODEL_PREFIX = "muse-spark"

# Stand-in for the API's model list: id, display name, description, context
# window. Meta has no effort-tiered lineup: Muse Spark 1.2 is the one model on offer
# and covers all four effort tiers. The discounted "contributor" tier is NOT a
# second model -- it is an account-level toggle (settings.json's
# meta_contributor_tier) that rewrites the outbound id at request time
# (kodo.llms.meta._muse).
# source: https://dev.meta.ai/docs/, 2026-08-12
MODELS: tuple[CloudModelInfo, ...] = (
    CloudModelInfo(
        vendor=VENDOR,
        model_id="muse-spark-1.2",
        name="Muse Spark 1.2",
        description="Meta Muse Spark 1.2",
        context_window=1_000_000,
    ),
)

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording (formerly kodo.llms._cloud_registry), 2026-08-12
RECOMMENDATIONS: dict[str, str] = {
    "muse-spark-1.2": (
        "Meta's flagship agentic model — the same model handles every effort tier, from quick "
        "edits to deep multi-file work."
    ),
}

# Meta's Model API `reasoning.effort` -- Responses-API-shaped like OpenAI's,
# but a genuinely different set: Muse Spark supports "minimal" and has no
# "max", and rejects "none" with a 400. Meta documents no default; `medium` is
# what the plugin sent unconditionally before the control existed.
# source: https://dev.meta.ai/docs/reasoning, 2026-08-12
THINKING_FAMILY = CloudThinkingFamily(
    family="meta_reasoning_effort",
    tiers=("minimal", "low", "medium", "high", "xhigh"),
    default="medium",
)

# (input, output, cache_write, cache_read) USD per million tokens, keyed by
# model-id prefix; first match wins. The contributor variant's id
# ("muse-spark-1.2-contributor") also starts with the standard id, so it MUST
# be listed first or every contributor-tier call would be priced at standard
# rates. cache_write is always 0.0: caching is automatic.
# source: https://dev.meta.ai/docs/pricing-rate-limits/, 2026-08-12
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    ("muse-spark-1.2-contributor", table_price(0.1, 0.2, 0.0, 0.002)),
    ("muse-spark-1.2", table_price(1.25, 4.25, 0.0, 0.15)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md D2).
# source: kodo.server._config's former models.cloud.meta defaults (Kōdo table), 2026-08-19
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("muse-spark-1.2",),
    "medium": ("muse-spark-1.2",),
    "high": ("muse-spark-1.2",),
    "max": ("muse-spark-1.2",),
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
