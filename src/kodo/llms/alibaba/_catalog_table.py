"""Kōdo tables for Alibaba models: the facts Model Studio's API does not provide.

The model list, names, descriptions, context windows, output ceilings,
deprecation and prices all come from the API (:mod:`._catalog`). What is left
for these tables, and why:

* :data:`DISPLAY_ORDER`: flagship rank. The API has no ordering field.
* :data:`RECOMMENDATIONS`: "when to pick this" blurbs. The API has none.
* :data:`THINKING_FAMILY` and :data:`MODEL_THINKING`: which
  ``reasoning_effort`` values each model takes and its default. The API's
  ``capabilities`` says only *whether* a model reasons (``"Reasoning"``).
* :data:`PRICES`: prices for ids the API no longer lists (retired models in old
  session logs). An id the API lists is priced from the API.
* :data:`TIER_PREFERENCES`: the default model per effort tier (doc D2), which is
  Kōdo policy.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment. A row from
another source carries its own comment.
"""

from __future__ import annotations

from kodo.llms.cloud_catalog import CloudPricing, CloudThinkingFamily, table_price

__all__ = [
    "DISPLAY_NAME",
    "DISPLAY_ORDER",
    "MODEL_PREFIX",
    "MODEL_THINKING",
    "PRICES",
    "RECOMMENDATIONS",
    "THINKING_FAMILY",
    "TIER_PREFERENCES",
    "VENDOR",
    "thinking_default_for",
    "thinking_tiers_for",
]

VENDOR = "alibaba"
DISPLAY_NAME = "Alibaba"

#: The prefix every model id of this vendor starts with. It picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
MODEL_PREFIX = "qwen"

#: Picker order, flagship first. The first three are Model Studio's own
#: text-generation lineup, in the order its models page lists them: qwen4-max
#: "Complex reasoning and coding", qwen3.7-plus "Balanced performance, speed,
#: and cost", qwen3.8-flash "Fast and cost-effective". The rest follow by
#: generation, larger before smaller. A fetched model missing here comes after
#: every listed one, newest first.
# source: https://www.alibabacloud.com/help/en/model-studio/models, 2026-12-13
DISPLAY_ORDER: tuple[str, ...] = (
    "qwen4-max",
    "qwen3.7-plus",
    "qwen3.8-flash",
    "qwen3.8-max",
    "qwen3.8-2.4t-a95b",
    "qwen4-35b-a3b",
    "qwen3.8-27b",
    "qwen3.7-max",
    "qwen3.7-flash",
    "qwen3.6-plus",
    "qwen3.6-flash",
    "qwen3.6-35b-a3b",
    "qwen3.6-27b",
)

#: "When to pick this" blurb per model. No vendor API provides one. The
#: wording is Kōdo's own, built on each model's role on the vendor's models
#: page (the three-card lineup), its ListModels ``description`` (the
#: open-weight models' sizes) and its API price relative to its siblings.
# source: https://www.alibabacloud.com/help/en/model-studio/models, 2026-12-13
RECOMMENDATIONS: dict[str, str] = {
    "qwen4-max": (
        "Qwen's flagship for the most demanding work: deep reasoning, gnarly debugging, "
        "big architectural calls."
    ),
    "qwen3.7-plus": (
        "The daily driver: balances capability and cost for most everyday coding tasks."
    ),
    "qwen3.8-flash": "Quick and cheap: ideal for simple, high-volume subagent tasks.",
    "qwen3.8-max": "The previous flagship. Pick it when Qwen4-Max is unavailable.",
    "qwen3.8-2.4t-a95b": (
        "The open-weight release of the Qwen3.8 flagship (2.4T total, ~95B active), "
        "priced like Qwen3.8-Max. It always thinks."
    ),
    "qwen4-35b-a3b": (
        "Small open-weight Qwen4 MoE (~3B active): very cheap, for light subagent work."
    ),
    "qwen3.8-27b": "Mid-size open-weight dense Qwen3.8 model for routine coding tasks.",
    "qwen3.7-max": "An older flagship. Pick it only when the newer Max models are unavailable.",
    "qwen3.7-flash": "An older Flash model, cheaper still on short prompts.",
    "qwen3.6-plus": "An older Plus model. Pick it when Qwen3.7-Plus is unavailable.",
    "qwen3.6-flash": "An older Flash model. Pick it when the newer Flash models are unavailable.",
    "qwen3.6-35b-a3b": "An older small open-weight MoE. Prefer Qwen4-35B-A3B.",
    "qwen3.6-27b": "An older open-weight dense model. Prefer Qwen3.8-27B.",
}

#: DashScope's ``reasoning_effort``, sent in ``extra_body`` next to the
#: ``enable_thinking`` switch. The vocabulary is the ordered union of the tiers
#: the drivable models take (:data:`MODEL_THINKING`). Each tier names a distinct
#: level on at least one model: Qwen3.8 runs low/medium/xhigh, Qwen4 runs
#: low/high/xhigh. ``minimal`` and ``max`` are also valid values on every
#: documented model, but they are aliases (``minimal`` -> ``low``, ``max`` ->
#: ``xhigh``), so Kōdo does not offer them. The session default is the
#: flagship's documented default: qwen4-max "Default value:
#: `reasoning_effort=high`". On Qwen3.8 models ``high`` runs as ``xhigh``, their
#: own default, so the default changes nothing for them. DashScope rejects
#: ``reasoning_effort`` and ``thinking_budget`` sent together; Kōdo only ever
#: sends the former.
# source: https://www.alibabacloud.com/help/en/model-studio/qwen-api-via-openai-chat-completions,
# 2026-12-13
THINKING_FAMILY = CloudThinkingFamily(
    family="alibaba_reasoning_effort",
    tiers=("low", "medium", "high", "xhigh"),
    default="high",
)

_ALL_TIERS = THINKING_FAMILY.tiers

#: The ``reasoning_effort`` tiers each model takes, and its own default. Only
#: models the vendor documents values for are listed. On each, every tier of
#: the vocabulary is a valid value, and the vendor maps it to the model's own
#: level: Qwen4 runs ``medium`` as ``high``, and Qwen3.8 runs ``high`` as
#: ``xhigh``. Kōdo sends the tier as is and lets the vendor map it. A model
#: missing here (Qwen3.7, qwen3.6-plus, the Qwen3.6/3.5 open-weight models:
#: the docs give no ``reasoning_effort`` values for them) gets no
#: ``reasoning_effort`` at all, so it thinks at its own default depth.
# source: https://www.alibabacloud.com/help/en/model-studio/qwen-api-via-openai-chat-completions,
# 2026-12-13 ("`qwen4-max` and `qwen4-35b-a3b` Default value: `reasoning_effort=high`";
# "`qwen3.8-max`, `qwen3.8-max-0902`, `qwen3.8-flash`, `qwen3.8-2.4t-a95b`, `qwen3.8-27b`,
# `qwen3.6-flash`: the default value is `xhigh`")
MODEL_THINKING: dict[str, tuple[tuple[str, ...], str]] = {
    "qwen4-max": (_ALL_TIERS, "high"),
    "qwen4-35b-a3b": (_ALL_TIERS, "high"),
    "qwen3.8-max": (_ALL_TIERS, "xhigh"),
    "qwen3.8-max-0902": (_ALL_TIERS, "xhigh"),
    "qwen3.8-flash": (_ALL_TIERS, "xhigh"),
    "qwen3.8-2.4t-a95b": (_ALL_TIERS, "xhigh"),
    "qwen3.8-27b": (_ALL_TIERS, "xhigh"),
    "qwen3.6-flash": (_ALL_TIERS, "xhigh"),
}

# (input, output, cache_write, cache_read) USD per million tokens, keyed by
# model-id prefix; first match wins. Used only for an id with no API price,
# which in practice means an id the API no longer lists: Kōdo shipped
# qwen3.8-max and qwen3.8-flash as Alibaba models, so old session logs name
# them. Each row is the Singapore International scope, the scope of the
# International workspaces Kōdo's default host serves. cache_write is 0.0
# because Kōdo uses only the implicit cache, which bills no creation;
# cache_read is the implicit-cache price ("Input(Implicit Cache)", or
# "Input (cache hit)" on some pages). Kōdo's
# former qwen3.8-plus has no row: no vendor page or API lists it, and its
# old row came from third-party aggregators (doc D3), so old session logs
# that name it cost 0.0.
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    # source: https://www.alibabacloud.com/help/en/model-studio/qwen3-8-max, 2026-12-13
    # (Singapore, "Deployment scope: International": "Input | 2", "Output | 6",
    # "Input (cache hit) | 0.25")
    ("qwen3.8-max", table_price(2.0, 6.0, 0.0, 0.25)),
    # source: https://www.alibabacloud.com/help/en/model-studio/qwen3-8-flash, 2026-12-13
    # (Singapore, "Scope International": "Input | 0.15", "Output | 0.47",
    # "Input(Implicit Cache) | 0.016")
    ("qwen3.8-flash", table_price(0.15, 0.47, 0.0, 0.016)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md
#: D2). The first choice of each tier is the vendor's lineup model for that
#: role (low: Flash, medium/high: Plus, max: the flagship). Older models of
#: the same role follow as fallbacks.
# source: https://www.alibabacloud.com/help/en/model-studio/models, 2026-12-13 (Kōdo policy
# over the vendor's lineup)
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("qwen3.8-flash", "qwen3.7-flash", "qwen3.6-flash"),
    "medium": ("qwen3.7-plus", "qwen3.6-plus"),
    "high": ("qwen3.7-plus", "qwen3.6-plus"),
    "max": ("qwen4-max", "qwen3.8-max", "qwen3.7-max"),
}


def thinking_tiers_for(model_id: str) -> tuple[str, ...]:
    """The ``reasoning_effort`` tiers *model_id* takes.

    Args:
        model_id (str): The model id.

    Returns:
        tuple[str, ...]: Tier slugs, lowest first; ``()`` when the vendor
        documents none for the model.
    """
    entry = MODEL_THINKING.get(model_id)
    return entry[0] if entry is not None else ()


def thinking_default_for(model_id: str) -> str:
    """*model_id*'s own default ``reasoning_effort`` tier.

    Args:
        model_id (str): The model id.

    Returns:
        str: The tier, or ``""`` when the vendor documents none for the model.
    """
    entry = MODEL_THINKING.get(model_id)
    return entry[1] if entry is not None else ""
