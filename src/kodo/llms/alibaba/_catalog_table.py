"""Kōdo tables for Alibaba models — the facts its API does not provide.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering all of
its rows (a row from another source carries its own). Where no vendor page
exists — Kōdo's own blurbs and tier preferences, or a fact whose page was
never recorded — the comment names that origin instead of a URL.
Until the alibaba catalog branch lands a live fetch, :data:`MODELS` also
stands in for the API's model list (the
table-backed :meth:`~._catalog.AlibabaCatalogSource.fetch` returns it unchanged).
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

VENDOR = "alibaba"
DISPLAY_NAME = "Alibaba"

#: The prefix every model id of this vendor starts with — picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
MODEL_PREFIX = "qwen"

# Stand-in for the API's model list: id, display name, description, context
# window. Qwen3.8 generation: three SKUs against Kōdo's four effort tiers --
# qwen3.8-plus covers medium/high, qwen3.8-flash low, qwen3.8-max max.
# Listed flagship-first.
# source: https://www.alibabacloud.com/help/en/model-studio/compatibility-of-openai-with-dashscope,
# 2026-08-16
MODELS: tuple[CloudModelInfo, ...] = (
    CloudModelInfo(
        vendor=VENDOR,
        model_id="qwen3.8-max",
        name="Qwen3.8 Max",
        description="Alibaba Qwen3.8 Max",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="qwen3.8-plus",
        name="Qwen3.8 Plus",
        description="Alibaba Qwen3.8 Plus",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="qwen3.8-flash",
        name="Qwen3.8 Flash",
        description="Alibaba Qwen3.8 Flash",
        context_window=1_000_000,
    ),
)

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording (formerly kodo.llms._cloud_registry), 2026-08-16
RECOMMENDATIONS: dict[str, str] = {
    "qwen3.8-max": (
        "For the most demanding work -- deep reasoning, gnarly debugging, big architectural calls."
    ),
    "qwen3.8-plus": (
        "The daily driver -- balances capability and cost for most everyday coding tasks."
    ),
    "qwen3.8-flash": "Quick and cheap -- ideal for simple, high-volume subagent tasks.",
}

# DashScope's `reasoning_effort`, passed in `extra_body` alongside the
# `enable_thinking` switch. Only three levels, with a hole where `high` would
# be: Qwen3.8 documents `low`/`medium`/`xhigh`, default `xhigh`. DashScope
# rejects `reasoning_effort` and `thinking_budget` sent together -- Kōdo only
# ever sends the former.
# source: https://www.alibabacloud.com/help/en/model-studio/deep-thinking, 2026-08-16
THINKING_FAMILY = CloudThinkingFamily(
    family="alibaba_reasoning_effort",
    tiers=("low", "medium", "xhigh"),
    default="xhigh",
)

# (input, output, cache_write, cache_read) USD per million tokens, keyed by
# model-id prefix; first match wins. Hand-picked from eesel.ai, technode.global,
# datacamp.com, apidog.com and secondtalent.com (Model Studio's own pricing page
# was not reachable). cache_write is always 0.0 (context cache has no write
# charge); qwen3.8-max's cache_read is the one concrete figure found, the
# other two apply the same ~20% ratio.
# source: eesel.ai, technode.global, datacamp.com, apidog.com, secondtalent.com, 2026-08-16
# source (cache_write): https://www.alibabacloud.com/help/en/model-studio/context-cache, 2026-08-16
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    ("qwen3.8-max", table_price(2.0, 6.0, 0.0, 0.25)),
    ("qwen3.8-plus", table_price(0.4, 1.2, 0.0, 0.08)),
    ("qwen3.8-flash", table_price(0.05, 0.4, 0.0, 0.01)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md D2).
# source: kodo.server._config's former models.cloud.alibaba defaults (Kōdo table), 2026-08-19
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("qwen3.8-flash",),
    "medium": ("qwen3.8-plus",),
    "high": ("qwen3.8-plus",),
    "max": ("qwen3.8-max",),
}

#: DashScope's `enable_thinking` switch per model. Every model here is one of
#: Qwen's "hybrid" models (thinking-enabled by default from Qwen3.5 on); Kōdo
#: passes the flag explicitly rather than relying on the default.
# source: https://www.alibabacloud.com/help/en/model-studio/deep-thinking, 2026-08-16
ENABLE_THINKING: dict[str, bool] = {
    "qwen3.8-max": True,
    "qwen3.8-plus": True,
    "qwen3.8-flash": True,
}


def hints_for(model_id: str) -> dict[str, HintValue]:
    """The ``hints`` the Qwen plugin reads for *model_id*.

    Args:
        model_id (str): The model id.

    Returns:
        dict[str, HintValue]: ``enable_thinking`` for a model in the table, else ``{}``.
    """
    if model_id not in ENABLE_THINKING:
        return {}
    return {"enable_thinking": ENABLE_THINKING[model_id]}


def thinking_tiers_for(model_id: str) -> tuple[str, ...]:
    """The thinking tiers *model_id* accepts: the whole vocabulary on every model.

    Args:
        model_id (str): The model id.

    Returns:
        tuple[str, ...]: Tier slugs, lowest first.
    """
    del model_id
    return THINKING_FAMILY.tiers
