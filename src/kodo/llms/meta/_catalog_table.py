"""Kōdo tables for Meta models — the facts Meta's Model API does not provide.

``GET https://api.meta.ai/v1/models`` reports only ``id``, ``object``,
``created`` (``0`` on every model as of 2026-12-13) and ``owned_by`` per model
(https://dev.meta.ai/docs/api-reference/models/schemas). Everything else Kōdo
needs — display names, descriptions, context windows, output ceilings, prices,
reasoning-effort tiers, display order, tier preferences — comes from these
tables (doc/CLOUD_CATALOG.md D3), each row or table citing the Meta docs page
its value came from. Kōdo's own wording (recommendations, tier preferences)
says so instead of citing a page.

A model the API lists that no table knows still appears, with its id as its
name, "price unknown" and no reasoning-effort control (the request then omits
``reasoning.effort`` and the model reasons at its own default).
"""

from __future__ import annotations

from kodo.llms.cloud_catalog import (
    CloudPriceTier,
    CloudPricing,
    CloudThinkingFamily,
    HintValue,
    table_price,
)

__all__ = [
    "CONTEXT_WINDOWS",
    "CONTRIBUTOR_MAX_TIER",
    "CONTRIBUTOR_SETTING",
    "CONTRIBUTOR_TIER_PREFERENCES",
    "DEPRECATED",
    "DESCRIPTIONS",
    "DISPLAY_NAME",
    "DISPLAY_ORDER",
    "MAX_OUTPUT_TOKENS",
    "MODEL_PREFIX",
    "NAMES",
    "PRICES",
    "RECOMMENDATIONS",
    "THINKING_DEFAULTS",
    "THINKING_FAMILY",
    "THINKING_TIERS",
    "TIER_PREFERENCES",
    "VENDOR",
    "hints_for",
    "thinking_tiers_for",
]

VENDOR = "meta"
DISPLAY_NAME = "Meta"

#: The prefix every Model API reasoning-model id starts with (Muse Wonder,
#: Muse Spark, Muse Ember) — picks :data:`PRICES` for an id that is in no
#: catalog (e.g. a retired model in an old session log).
# source: https://dev.meta.ai/docs/models, 2026-12-13
MODEL_PREFIX = "muse-"

#: Display order, flagship first: the current lineup (Muse Spark 1.3 — the
#: version Meta recommends for new work and uses in its code examples; Muse
#: Wonder, Meta's most capable model, still in preview; Muse Ember 1.1, the
#: efficient execution model), then the earlier versions, newest first. An id
#: the API lists that is not here follows these, in the API's own order.
# source: https://dev.meta.ai/docs/muse-spark.md, https://dev.meta.ai/docs/muse-wonder.md,
#   https://dev.meta.ai/docs/muse-ember.md, 2026-12-13
DISPLAY_ORDER: tuple[str, ...] = (
    "muse-spark-1.3",
    "muse-wonder-1.0",
    "muse-ember-1.1",
    "muse-spark-1.2",
    "muse-spark-1.1",
    "muse-ember-1.0",
)

#: Display names. Meta's docs name ``muse-ember-1.0`` only by its id, so it
#: has no row and is shown as its id; Muse Wonder's docs call it "Muse Wonder"
#: without a version number.
NAMES: dict[str, str] = {
    # source: https://dev.meta.ai/docs/muse-spark.md, 2026-12-13
    "muse-spark-1.3": "Muse Spark 1.3",
    "muse-spark-1.2": "Muse Spark 1.2",
    "muse-spark-1.1": "Muse Spark 1.1",
    # source: https://dev.meta.ai/docs/muse-wonder.md, 2026-12-13
    "muse-wonder-1.0": "Muse Wonder",
    # source: https://dev.meta.ai/docs/muse-ember.md, 2026-12-13
    "muse-ember-1.1": "Muse Ember 1.1",
}

#: One line per model, condensed from Meta's model pages.
DESCRIPTIONS: dict[str, str] = {
    # source: https://dev.meta.ai/docs/muse-spark.md, 2026-12-13
    "muse-spark-1.3": (
        "The latest Muse Spark, tuned for agentic workflows, with improved coding over 1.2."
    ),
    "muse-spark-1.2": "The previous Muse Spark version.",
    "muse-spark-1.1": "The original Muse Spark version.",
    # source: https://dev.meta.ai/docs/muse-wonder.md, 2026-12-13
    "muse-wonder-1.0": (
        "Meta's most capable model, built for complex software engineering and long-horizon "
        "agentic work. In preview."
    ),
    # source: https://dev.meta.ai/docs/muse-ember.md, 2026-12-13
    "muse-ember-1.1": (
        "The efficient execution model for high-volume work: sub-agent tasks, tool calls and "
        "routing."
    ),
    "muse-ember-1.0": "The original Muse Ember version.",
}

#: Context window (tokens): 1,048,576 on every Muse Wonder, Spark and Ember
#: version.
# source: https://dev.meta.ai/docs/models, https://dev.meta.ai/docs/muse-ember.md, 2026-12-13
CONTEXT_WINDOWS: dict[str, int] = {
    "muse-spark-1.3": 1_048_576,
    "muse-spark-1.2": 1_048_576,
    "muse-spark-1.1": 1_048_576,
    "muse-wonder-1.0": 1_048_576,
    "muse-ember-1.1": 1_048_576,
    "muse-ember-1.0": 1_048_576,
}

#: Maximum output tokens. Only Muse Ember's page states one ("Max output |
#: 524,288 tokens", shared by both versions); Muse Spark's and Muse Wonder's
#: pages give none, so those stay unknown (0).
# source: https://dev.meta.ai/docs/muse-ember.md, 2026-12-13
MAX_OUTPUT_TOKENS: dict[str, int] = {
    "muse-ember-1.1": 524_288,
    "muse-ember-1.0": 524_288,
}

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording, from the Meta model pages cited above, 2026-12-13
RECOMMENDATIONS: dict[str, str] = {
    "muse-spark-1.3": (
        "Meta's recommended model for new work — strong agentic coding at a moderate price. "
        "Kōdo's default for medium and high effort."
    ),
    "muse-wonder-1.0": (
        "Meta's most capable model, for multi-file changes and long agent runs where capability "
        "matters more than cost. In preview. Kōdo's default for max effort."
    ),
    "muse-ember-1.1": (
        "Cheapest and fastest — built for sub-agent tasks, tool calls and routing. Kōdo's "
        "default for low effort."
    ),
    "muse-spark-1.2": "The previous Muse Spark: same price as 1.3, but no max reasoning.",
    "muse-spark-1.1": (
        "The original Muse Spark: same price as 1.3, no max reasoning and no contributor mode."
    ),
    "muse-ember-1.0": (
        "The original Muse Ember: prompts over 200K tokens are billed at higher long-context rates."
    ),
}

#: Meta's ``reasoning.effort`` vocabulary across its drivable models, lowest
#: first: "minimal" to "max" ("none" is rejected with HTTP 400 by every Muse
#: reasoning model). The session default is the documented default of the
#: flagship (the first :data:`DISPLAY_ORDER` model, Muse Spark 1.3): "The
#: default is "high"".
# source: https://dev.meta.ai/docs/reasoning, https://dev.meta.ai/docs/muse-spark.md, 2026-12-13
THINKING_FAMILY = CloudThinkingFamily(
    family="meta_reasoning_effort",
    tiers=("minimal", "low", "medium", "high", "xhigh", "max"),
    default="high",
)

_UP_TO_XHIGH: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh")
_UP_TO_MAX: tuple[str, ...] = (*_UP_TO_XHIGH, "max")

#: The ``reasoning.effort`` values each model accepts: "max" is "Supported by
#: muse-wonder-1.0, muse-spark-1.3, muse-ember-1.1, and muse-ember-1.0"; the
#: other Muse Spark versions stop at "xhigh".
# source: https://dev.meta.ai/docs/reasoning, 2026-12-13
THINKING_TIERS: dict[str, tuple[str, ...]] = {
    "muse-spark-1.3": _UP_TO_MAX,
    "muse-spark-1.2": _UP_TO_XHIGH,
    "muse-spark-1.1": _UP_TO_XHIGH,
    "muse-wonder-1.0": _UP_TO_MAX,
    "muse-ember-1.1": _UP_TO_MAX,
    "muse-ember-1.0": _UP_TO_MAX,
}

#: Each model's own default effort: "When you omit the parameter, the model
#: reasons at its default level: "max" on Muse Wonder and Muse Ember, and
#: "high" on every Muse Spark version."
# source: https://dev.meta.ai/docs/reasoning, 2026-12-13
THINKING_DEFAULTS: dict[str, str] = {
    "muse-spark-1.3": "high",
    "muse-spark-1.2": "high",
    "muse-spark-1.1": "high",
    "muse-wonder-1.0": "max",
    "muse-ember-1.1": "max",
    "muse-ember-1.0": "max",
}

#: The highest effort a model's contributor-mode variant accepts, where it is
#: lower than the model's own: "max" is "not available with
#: muse-spark-1.3-contributor". Read by the plugin as the
#: ``contributor_max_tier`` hint. (Which models have a contributor variant at
#: all is an API fact: the ``<id>-contributor`` id in the model list.)
# source: https://dev.meta.ai/docs/reasoning, 2026-12-13
CONTRIBUTOR_MAX_TIER: dict[str, str] = {
    "muse-spark-1.3": "xhigh",
}

#: Models Meta has marked deprecated or given a shutdown date. Meta's API
#: carries no such signal and its docs mark none as of 2026-12-13 (earlier
#: versions are only "the previous version" / "the original version"), so
#: this is empty; a listed id is hidden from pickers but still resolvable.
# source: https://dev.meta.ai/docs/models, 2026-12-13
DEPRECATED: frozenset[str] = frozenset()

# USD per million tokens, (input, output, cache_write, cache_read), keyed by
# exact model id: each Model API id is priced by its own row, so a contributor
# id and its standard id never shadow each other. cache_write is 0.0: caching
# is automatic and Meta bills no cache writes.
_SPARK_STANDARD = table_price(1.25, 4.25, 0.0, 0.15)
_SPARK_CONTRIBUTOR = table_price(0.10, 0.20, 0.0, 0.002)
PRICES: dict[str, CloudPricing] = {
    # source: https://dev.meta.ai/docs/pricing-rate-limits, 2026-12-13
    "muse-wonder-1.0": table_price(4.00, 20.00, 0.0, 0.20),
    # source: https://dev.meta.ai/docs/pricing-rate-limits, 2026-12-13
    "muse-spark-1.3": _SPARK_STANDARD,
    "muse-spark-1.2": _SPARK_STANDARD,
    "muse-spark-1.1": _SPARK_STANDARD,
    "muse-spark-1.3-contributor": _SPARK_CONTRIBUTOR,
    "muse-spark-1.2-contributor": _SPARK_CONTRIBUTOR,
    # Free on Model API until 11:59pm PT on 2026-12-15; these are the rates
    # Meta lists for after that.
    # source: https://dev.meta.ai/docs/pricing-rate-limits, 2026-12-13
    "muse-ember-1.1": table_price(0.07, 0.35, 0.0, 0.002),
    # A request with more than 200K input tokens, cached tokens included, is
    # billed at the long-context rates in full.
    # source: https://dev.meta.ai/docs/pricing-rate-limits, 2026-12-13
    "muse-ember-1.0": CloudPricing(
        tiers=(
            CloudPriceTier(0, 0.10, 0.50, 0.0, 0.004),
            CloudPriceTier(200_000, 0.30, 1.50, 0.0, 0.012),
        ),
        source="table",
    ),
}

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md
#: D2): Muse Ember for low ("sub-agent tasks, tool calls, and routing"), Muse
#: Spark 1.3 for medium and high, Muse Wonder for max ("when capability
#: matters more than cost per token"); earlier versions are later fallbacks.
# source: Kōdo's own choice, from the Meta model pages cited above, 2026-12-13
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("muse-ember-1.1", "muse-ember-1.0", "muse-spark-1.3", "muse-spark-1.2"),
    "medium": ("muse-spark-1.3", "muse-spark-1.2", "muse-spark-1.1"),
    "high": ("muse-spark-1.3", "muse-spark-1.2", "muse-spark-1.1"),
    "max": ("muse-wonder-1.0", "muse-spark-1.3", "muse-spark-1.2", "muse-spark-1.1"),
}


#: The ``settings.json`` key of the account-wide contributor-mode toggle.
CONTRIBUTOR_SETTING = "meta_contributor_tier"

#: The models with a discounted contributor variant, preferred first: "use
#: Contributor mode with Muse Spark 1.3 or 1.2 by calling its
#: Contributor-mode variant ... Contributor mode isn't available for Muse
#: Wonder or Muse Ember on Model API."
# source: https://dev.meta.ai/docs/pricing-rate-limits, 2026-12-13
_CONTRIBUTOR_MODELS: tuple[str, ...] = ("muse-spark-1.3", "muse-spark-1.2")

#: :data:`TIER_PREFERENCES` while :data:`CONTRIBUTOR_SETTING` is on: the
#: discounted models first on every tier, so a user who opted into
#: contributor pricing never has an unpicked tier run at standard rates
#: (Muse Wonder costs 40x the contributor input rate); then the tier's own
#: order. A model picked explicitly still runs as picked.
# source: Kōdo's own choice, from the Meta pricing page cited above, 2026-12-13
CONTRIBUTOR_TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    tier: (*_CONTRIBUTOR_MODELS, *(m for m in prefs if m not in _CONTRIBUTOR_MODELS))
    for tier, prefs in TIER_PREFERENCES.items()
}


def hints_for(model_id: str) -> dict[str, HintValue]:
    """The table ``hints`` the plugin reads for *model_id*.

    Args:
        model_id (str): The model id.

    Returns:
        dict[str, HintValue]: ``{"contributor_max_tier": ...}`` when the
        model's contributor variant accepts fewer tiers than the model, else
        ``{}``.
    """
    ceiling = CONTRIBUTOR_MAX_TIER.get(model_id)
    return {"contributor_max_tier": ceiling} if ceiling else {}


def thinking_tiers_for(model_id: str) -> tuple[str, ...]:
    """The ``reasoning.effort`` values *model_id* accepts.

    Args:
        model_id (str): The model id.

    Returns:
        tuple[str, ...]: Tier slugs, lowest first; ``()`` for a model no
        table knows (the request then sends no effort).
    """
    return THINKING_TIERS.get(model_id, ())
