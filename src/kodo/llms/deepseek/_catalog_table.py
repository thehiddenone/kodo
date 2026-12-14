"""Kōdo tables for DeepSeek models — only the facts DeepSeek's API does not provide.

``GET https://api.deepseek.com/models`` reports each model's id, display name,
context window, output ceiling, modalities and thinking-effort levels with
their default (doc/CLOUD_CATALOG.md §3), so none of those live here. What the
API lacks, and this module supplies:

* prices (no pricing endpoint, no price field on a model) — :data:`PRICES`;
* a "when to pick this" blurb — :data:`RECOMMENDATIONS`;
* a flagship rank (the API lists models alphabetically) — :data:`DISPLAY_ORDER`;
* which ids DeepSeek has retired (the API has no deprecation field) —
  :data:`RETIRED_MODELS`;
* the output DeepSeek generates when ``max_tokens`` is not sent, which the
  API's ``context_window`` (input plus output) must make room for —
  :data:`DEFAULT_OUTPUT_TOKENS`;
* the default model per effort tier — :data:`TIER_PREFERENCES`;
* the session-wide thinking vocabulary — :data:`THINKING_FAMILY`.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering all of
its rows (a row from another source carries its own). Kōdo's own choices
(blurbs, ranking, tier preferences) name that origin instead of a URL.
"""

from __future__ import annotations

from kodo.llms.cloud_catalog import CloudPricing, CloudThinkingFamily, table_price

__all__ = [
    "DEFAULT_OUTPUT_TOKENS",
    "DISPLAY_NAME",
    "DISPLAY_ORDER",
    "MODEL_PREFIX",
    "PRICES",
    "RECOMMENDATIONS",
    "RETIRED_MODELS",
    "THINKING_FAMILY",
    "TIER_PREFERENCES",
    "VENDOR",
]

VENDOR = "deepseek"
DISPLAY_NAME = "DeepSeek"

#: The prefix every model id of this vendor starts with — picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
# source: https://api-docs.deepseek.com/api/list-models, 2026-12-13
MODEL_PREFIX = "deepseek-"

#: Display rank, flagship first. Listed models in this order come first; a
#: listed model missing here follows them in the API's own order. V4 Pro is
#: DeepSeek's larger, dearer model; V4.1 Flash the small, cheap one.
# source: Kōdo's own ranking, by the prices on
# https://api-docs.deepseek.com/quick_start/pricing, 2026-12-13
DISPLAY_ORDER: tuple[str, ...] = ("deepseek-v4-pro", "deepseek-flash")

#: Ids DeepSeek has retired. Today none is listed by ``GET /models`` (a retired
#: id answers 404 there); should one reappear in the list it is marked
#: deprecated (hidden from pickers, still resolvable).
RETIRED_MODELS: frozenset[str] = frozenset(
    {
        # "The previous-generation models V4 Flash and V4 Flash Vision Exp have
        # been retired; for compatibility, the model names deepseek-v4-flash and
        # deepseek-v4-flash-vision-exp are temporarily routed to V4.1 Flash."
        # source: https://api-docs.deepseek.com/updates (2026-09-10 entry), 2026-12-13
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
        # "The two legacy API model names, deepseek-chat and deepseek-reasoner,
        # will be discontinued in three months (2026-07-24)."
        # source: https://api-docs.deepseek.com/updates (2026-04-24 entry), 2026-12-13
        "deepseek-chat",
        "deepseek-reasoner",
    }
)

#: Tokens DeepSeek generates at most when a request sends no ``max_tokens``
#: (Kōdo never sends it), keyed by request mode: ``"off"`` (thinking not
#: switched on), ``"thinking"`` and ``"max"`` (thinking at ``reasoning_effort``
#: ``max``). "When not set, the default is 8K in non-thinking mode, 64K in
#: thinking mode (128K with `reasoning_effort` set to `max`)", and "The total
#: length of input tokens and generated tokens is limited by the model's
#: context length", so the catalog's input budget is the API's
#: ``context_window`` minus the largest of these a model can be asked for.
#: K = 1024, as in the same page's "384K (393216)".
# source: https://api-docs.deepseek.com/api/create-chat-completion, 2026-12-13
DEFAULT_OUTPUT_TOKENS: dict[str, int] = {
    "off": 8 * 1024,
    "thinking": 64 * 1024,
    "max": 128 * 1024,
}

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording, 2026-12-13
RECOMMENDATIONS: dict[str, str] = {
    "deepseek-v4-pro": (
        "For the most demanding work -- deep reasoning, gnarly debugging, big architectural calls."
    ),
    "deepseek-flash": (
        "The fast, cheap daily driver -- covers everyday coding at a fraction of Pro's cost."
    ),
}

# DeepSeek's top-level `reasoning_effort`: the ordered union of every listed
# model's `effort.supported_levels` (both models list low/high/max today; the
# API folds `minimal` into `low` and `medium`/`xhigh` into `high`, so those
# are never offered). Default `high`: the flagship's `effort.default_level`
# and the documented default ("The default effort is `high`.").
# source: https://api-docs.deepseek.com/guides/thinking_mode, 2026-12-13
THINKING_FAMILY = CloudThinkingFamily(
    family="deepseek_reasoning_effort",
    tiers=("low", "high", "max"),
    default="high",
)

# (input = cache miss, output, cache_write, cache_read = cache hit) USD per
# million tokens, keyed by model-id prefix; first match wins. DeepSeek bills
# by time of day ("Off-peak rates are half of the peak rates. Peak hours are
# 01:00 - 04:00 and 06:00 - 10:00 UTC, Monday through Friday"), which a
# CloudPricing cannot express; Kōdo prices every call at the PEAK rate, so an
# estimate never undercounts (an off-peak call costs half of it). There is no
# cache-write line item, so cache_write is 0.0. The retired deepseek-v4-flash
# and deepseek-v4-flash-vision-exp names "are served by the
# DeepSeek-V4.1-Flash-1017 model and billed at the Flash price", so their
# prefix carries the Flash row (old session logs reference them). The
# deepseek-chat/deepseek-reasoner names were shut down 2026-07-24 and have no
# price today: they stay unpriced.
# source: https://api-docs.deepseek.com/quick_start/pricing, 2026-12-13
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    ("deepseek-v4-pro", table_price(1.32, 3.96, 0.0, 0.044)),
    ("deepseek-flash", table_price(0.3, 1.2, 0.0, 0.006)),
    ("deepseek-v4-flash", table_price(0.3, 1.2, 0.0, 0.006)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md
#: D2): V4.1 Flash for low/medium, V4 Pro for high/max, each with the other
#: model as its fallback.
# source: Kōdo's own tier policy, 2026-12-13
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("deepseek-flash", "deepseek-v4-pro"),
    "medium": ("deepseek-flash", "deepseek-v4-pro"),
    "high": ("deepseek-v4-pro", "deepseek-flash"),
    "max": ("deepseek-v4-pro", "deepseek-flash"),
}
