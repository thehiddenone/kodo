"""Kōdo tables for DeepSeek models — the facts its API does not provide.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering all of
its rows (a row from another source carries its own). Where no vendor page
exists — Kōdo's own blurbs and tier preferences, or a fact whose page was
never recorded — the comment names that origin instead of a URL.
Until the deepseek catalog branch lands a live fetch, :data:`MODELS` also
stands in for the API's model list (the
table-backed :meth:`~._catalog.DeepSeekCatalogSource.fetch` returns it unchanged).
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

VENDOR = "deepseek"
DISPLAY_NAME = "DeepSeek"

#: The prefix every model id of this vendor starts with — picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
MODEL_PREFIX = "deepseek-"

# Stand-in for the API's model list: id, display name, description, context
# window. The legacy deepseek-chat/deepseek-reasoner aliases (deprecated 2026-07-24)
# are deliberately absent. Two SKUs: V4 Pro covers high/max, V4 Flash
# low/medium. Listed flagship-first.
# source: https://api-docs.deepseek.com/, 2026-08-16
MODELS: tuple[CloudModelInfo, ...] = (
    CloudModelInfo(
        vendor=VENDOR,
        model_id="deepseek-v4-pro",
        name="DeepSeek V4 Pro",
        description="DeepSeek V4 Pro",
        context_window=1_048_576,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="deepseek-v4-flash",
        name="DeepSeek V4 Flash",
        description="DeepSeek V4 Flash",
        context_window=1_048_576,
    ),
)

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording (formerly kodo.llms._cloud_registry), 2026-08-16
RECOMMENDATIONS: dict[str, str] = {
    "deepseek-v4-pro": (
        "For the most demanding work -- deep reasoning, gnarly debugging, big architectural calls."
    ),
    "deepseek-v4-flash": (
        "The fast, cheap daily driver -- covers everyday coding at a fraction of Pro's cost."
    ),
}

# DeepSeek's top-level `reasoning_effort`. The API accepts `medium`/`xhigh`
# but folds both into `high` server-side, so only the three values that map to
# distinct behavior are listed. Default `high` is DeepSeek's own.
# source: https://api-docs.deepseek.com/guides/thinking_mode/, 2026-08-16
THINKING_FAMILY = CloudThinkingFamily(
    family="deepseek_reasoning_effort",
    tiers=("low", "high", "max"),
    default="high",
)

# (input, output, cache_write, cache_read) USD per million tokens, keyed by
# model-id prefix; first match wins. Cross-checked against morphllm.com,
# cloudzero.com, flowith.io, benchlm.ai and openrouter.ai, which disagreed on
# the exact cache-hit ratio. cache_write is always 0.0 (disk-backed context
# caching has no write charge).
# source: https://api-docs.deepseek.com/quick_start/pricing, cross-checked as above, 2026-08-16
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    ("deepseek-v4-pro", table_price(0.435, 0.87, 0.0, 0.003625)),
    ("deepseek-v4-flash", table_price(0.14, 0.28, 0.0, 0.0028)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md D2).
# source: kodo.server._config's former models.cloud.deepseek defaults (Kōdo table), 2026-08-19
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("deepseek-v4-flash",),
    "medium": ("deepseek-v4-flash",),
    "high": ("deepseek-v4-pro",),
    "max": ("deepseek-v4-pro",),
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
