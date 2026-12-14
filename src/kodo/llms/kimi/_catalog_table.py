"""Kōdo tables for Kimi models — only the facts Kimi's API does not provide.

``GET /v1/models`` reports each model's id, context window, modalities and
(for the K3 series) its reasoning-effort set and default. It reports no
display name, description, price, output ceiling, display rank, or
deprecation. Those facts — and Kōdo's own blurbs and tier preferences —
live here, each table (or row) with a ``# source: <URL>, <YYYY-MM-DD>``
comment naming the vendor page the figure came from.
"""

from __future__ import annotations

from kodo.llms.cloud_catalog import CloudPricing, CloudThinkingFamily, table_price

__all__ = [
    "BASE_URL",
    "DEFAULT_OUTPUT_TOKENS",
    "DEPRECATED_MODELS",
    "DESCRIPTIONS",
    "DISPLAY_NAME",
    "DISPLAY_ORDER",
    "MAX_OUTPUT_TOKENS",
    "MODEL_PREFIX",
    "NAMES",
    "PRICES",
    "RECOMMENDATIONS",
    "THINKING_FAMILY",
    "TIER_PREFERENCES",
    "VENDOR",
]

VENDOR = "kimi"
DISPLAY_NAME = "Kimi"

#: Moonshot's OpenAI-compatible API root — the chat endpoint and the model
#: list both live under it. Not discoverable from the API itself.
# source: https://platform.kimi.ai/docs/api/models-overview, 2026-12-13
#   ("curl https://api.moonshot.ai/v1/chat/completions")
BASE_URL = "https://api.moonshot.ai/v1"

#: The prefix every model id of this vendor starts with — routes an id that is
#: in no catalog (e.g. a retired model in an old session log) to
#: :data:`PRICES`.
MODEL_PREFIX = "kimi-"

#: Display names — the API's model object carries only ``id``. An id with no
#: row keeps its id as its name (kimi-k2.7-code-highspeed: no vendor page
#: names it).
# source: https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart, 2026-12-13
#   ("Kimi K3.1 Pro", "Kimi K3.1 Pro Highspeed")
# source: https://platform.kimi.ai/docs/guide/kimi-k3-quickstart, 2026-12-13 ("Kimi K3")
# source: https://platform.kimi.ai/docs/api/models-overview, 2026-12-13
#   ("Kimi K2.7 Code, and Kimi K2.6")
NAMES: dict[str, str] = {
    "kimi-k3.1-pro": "Kimi K3.1 Pro",
    "kimi-k3.1-pro-highspeed": "Kimi K3.1 Pro Highspeed",
    "kimi-k3": "Kimi K3",
    "kimi-k2.7-code": "Kimi K2.7 Code",
    "kimi-k2.6": "Kimi K2.6",
}

#: One-line descriptions, shortened from the vendor's model list (the API has
#: none). The deprecated K2 models get none: that page describes them only by
#: their retirement.
# source: https://platform.kimi.ai/docs/models, 2026-12-13
DESCRIPTIONS: dict[str, str] = {
    "kimi-k3.1-pro": (
        "Kimi's most capable flagship: a 3T-class model with native visual understanding "
        "and a 1M-token context window."
    ),
    "kimi-k3.1-pro-highspeed": (
        "The high-speed variant of Kimi K3.1 Pro: same intelligence, about 2-3x the speed."
    ),
    "kimi-k3": (
        "Kimi's previous-generation flagship (2.8 trillion parameters) with native visual "
        "understanding and a 1M-token context window."
    ),
}

#: "When to pick this" blurb per current model — Kōdo's own wording, drawn
#: from the vendor facts cited (capability from the model list, cost from the
#: price list).
# source: https://platform.kimi.ai/docs/models, 2026-12-13
# source: https://platform.kimi.ai/docs/pricing/chat, 2026-12-13
RECOMMENDATIONS: dict[str, str] = {
    "kimi-k3.1-pro": (
        "The default for every tier -- Kimi's most capable model, and cheaper than K3."
    ),
    "kimi-k3.1-pro-highspeed": (
        "K3.1 Pro's intelligence at 2-3x the speed for twice the price -- pick it when "
        "latency matters more than cost."
    ),
    "kimi-k3": (
        "The previous flagship -- K3.1 Pro is more capable and cheaper, so pick K3 only "
        "to keep an older setup unchanged."
    ),
}

#: ``max_completion_tokens`` ceiling — the API reports none. Only the two
#: models whose quickstart states it have a row; every other model is ``0``
#: (unknown). The plugin sends no ``max_completion_tokens`` (the documented
#: default, 131072, applies), so this figure is shown, never sent.
# source: https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart, 2026-12-13
#   ("max_completion_tokens defaults to 131072 and can be set up to 1048576.")
# source: https://platform.kimi.ai/docs/guide/kimi-k3-quickstart, 2026-12-13 (same sentence)
MAX_OUTPUT_TOKENS: dict[str, int] = {
    "kimi-k3.1-pro": 1_048_576,
    "kimi-k3": 1_048_576,
}

#: Tokens a model generates at most when a request sends no
#: ``max_completion_tokens`` (Kōdo never sends it). The API's
#: ``context_length`` is the window prompt and completion share, so the fetch
#: stores ``context_length`` minus this figure as the input budget (the
#: compactor's ceiling). Only the two models whose quickstart states the
#: default have a row; any other model keeps the API's window as reported.
# source: https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart, 2026-12-13
#   ("max_completion_tokens defaults to 131072 and can be set up to 1048576.")
# source: https://platform.kimi.ai/docs/guide/kimi-k3-quickstart, 2026-12-13 (same sentence)
DEFAULT_OUTPUT_TOKENS: dict[str, int] = {
    "kimi-k3.1-pro": 131_072,
    "kimi-k3": 131_072,
}

#: Models the vendor lists as deprecated. The API has no deprecation field: a
#: deprecated model looks exactly like a current one until it disappears. The
#: K2 models are still served to keys registered before 2026-11-01, so the
#: list may return them; the catalog marks them ``deprecated`` (hidden from
#: pickers, still resolvable by id — doc/CLOUD_CATALOG.md D1). The retired
#: ids are listed too, so one that reappears is hidden as well.
# source: https://platform.kimi.ai/docs/models, 2026-12-13 ("Deprecated Models" table:
#   kimi-k2.7-code, kimi-k2.7-code-highspeed, kimi-k2.6 "Deprecation expected in late
#   December 2026"; every other row "Deprecated")
DEPRECATED_MODELS: frozenset[str] = frozenset(
    {
        "kimi-k2.7-code",
        "kimi-k2.7-code-highspeed",
        "kimi-k2.6",
        "kimi-k2.5",
        "moonshot-v1-8k",
        "moonshot-v1-32k",
        "moonshot-v1-128k",
        "moonshot-v1-auto",
        "moonshot-v1-8k-vision-preview",
        "moonshot-v1-32k-vision-preview",
        "moonshot-v1-128k-vision-preview",
        "kimi-k2-0905-preview",
        "kimi-k2-0711-preview",
        "kimi-k2-turbo-preview",
        "kimi-k2-thinking",
        "kimi-k2-thinking-turbo",
        "kimi-latest",
        "kimi-thinking-preview",
    }
)

#: Display rank, flagship first — the API's list order is arbitrary (it
#: changes between calls). The vendor's price list orders the models this
#: way; an id with no row follows every ranked one.
# source: https://platform.kimi.ai/docs/pricing/chat, 2026-12-13 (K3 table, then K2 table)
DISPLAY_ORDER: tuple[str, ...] = (
    "kimi-k3.1-pro",
    "kimi-k3.1-pro-highspeed",
    "kimi-k3",
    "kimi-k2.7-code",
    "kimi-k2.7-code-highspeed",
    "kimi-k2.6",
)

# Moonshot's top-level `reasoning_effort`: the ordered union of the
# `reasoning_efforts.valid_efforts` every drivable model reports (today
# kimi-k3.1-pro and kimi-k3 both report low/high/max; the K2 models report
# none). Default `max` is the documented default of the flagship, K3.1 Pro
# (the API's `default_effort` agrees).
# source: https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart, 2026-12-13
#   ("supports low , high , and max (default max )")
THINKING_FAMILY = CloudThinkingFamily(
    family="kimi_reasoning_effort",
    tiers=("low", "high", "max"),
    default="max",
)

# (input, output, cache_write, cache_read) USD per million tokens, one row per
# exact model id (the vendor has no long-context or other price tiers).
# cache_write is the "5m writes" column: Kōdo sends no `prompt_cache_options`,
# so every write gets the default 5-minute TTL. The K2 table has no write
# column ("For K3 series models, cache writes are billed separately"), so K2
# writes are 0.0. Rows stay for retired ids, which old session logs reference.
# source: https://platform.kimi.ai/docs/pricing/chat, 2026-12-13
PRICES: dict[str, CloudPricing] = {
    "kimi-k3.1-pro": table_price(2.0, 10.0, 2.0, 0.2),
    "kimi-k3.1-pro-highspeed": table_price(4.0, 20.0, 4.0, 0.2),
    "kimi-k3": table_price(3.0, 15.0, 3.0, 0.3),
    "kimi-k2.7-code": table_price(0.95, 4.0, 0.0, 0.19),
    "kimi-k2.7-code-highspeed": table_price(1.9, 8.0, 0.0, 0.38),
    "kimi-k2.6": table_price(0.95, 4.0, 0.0, 0.16),
}

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md
#: D2) — Kōdo's own policy over the vendor facts cited. K3.1 Pro leads every
#: tier: it is the most capable model and the cheapest current one (the
#: session's thinking tier, not the model, sets how hard it works). The
#: cheaper fallback comes next on low/medium, the more capable one on
#: high/max. The K2 models are left out: they are deprecated (and closed to
#: keys registered after 2026-11-01), and a deprecated id is never a tier
#: default.
# source: https://platform.kimi.ai/docs/models, 2026-12-13 (capability ranking)
# source: https://platform.kimi.ai/docs/pricing/chat, 2026-12-13 (prices)
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("kimi-k3.1-pro", "kimi-k3", "kimi-k3.1-pro-highspeed"),
    "medium": ("kimi-k3.1-pro", "kimi-k3", "kimi-k3.1-pro-highspeed"),
    "high": ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3"),
    "max": ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3"),
}
