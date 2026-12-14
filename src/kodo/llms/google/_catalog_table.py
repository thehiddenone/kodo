"""Kōdo tables for Google models: only the facts Google's model-list API lacks.

``GET https://generativelanguage.googleapis.com/v1beta/models`` gives each
model's id, display name, description, input and output token limits, its
generation methods and a bare ``thinking: true`` flag
(:mod:`~kodo.llms.google._catalog`). It gives no prices, no deprecation or
shutdown status, no thinking levels or defaults, and no ranking, so those
facts live here:

* :data:`DEPRECATED_MODELS`: the API still lists deprecated, rerouted and
  shutdown-dated models and marks none of them.
* :data:`REROUTED_MODELS`: deprecated ids whose requests Google now serves
  with another model, which Kōdo prices and drives as that model.
* :data:`DISPLAY_ORDER`: flagship-first order for the picker. The API lists
  models in no meaningful order.
* :data:`RECOMMENDATIONS`: "when to pick this" blurbs.
* :data:`THINKING_FAMILY` and :data:`THINKING_TIERS`: the levels each model
  accepts and its own default. The API says only that a model thinks.
* :func:`prices_on`: USD prices per million tokens. Google has no pricing API.
* :data:`TIER_PREFERENCES`: the default model of each effort tier (doc D2).

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering each
of its rows. Kōdo's own wording or policy names that origin instead of a URL.
"""

from __future__ import annotations

from datetime import date

from kodo.llms.cloud_catalog import CloudPriceTier, CloudPricing, CloudThinkingFamily, table_price

__all__ = [
    "DEPRECATED_MODELS",
    "DISPLAY_NAME",
    "DISPLAY_ORDER",
    "MODEL_PREFIX",
    "RECOMMENDATIONS",
    "REROUTED_MODELS",
    "THINKING_FAMILY",
    "THINKING_TIERS",
    "TIER_PREFERENCES",
    "VENDOR",
    "prices_on",
]

VENDOR = "google"
DISPLAY_NAME = "Google"

#: The prefix every Gemini model id starts with. It picks this vendor's
#: :func:`prices_on` for an id that is in no catalog (e.g. a retired model in an
#: old session log).
MODEL_PREFIX = "gemini-"

#: Models Google has deprecated, rerouted to another model, shut down or given
#: a shutdown date (even a future one: doc D1 hides "shutdown-dated" models)
#: that its API may still list. They stay resolvable by id (a stored pick keeps
#: working while Google still serves or reroutes it) but pickers hide them.
# source: https://aistudio.google.com/docs/models, 2026-12-13
# gemini-4-argon: "Effective December 15, 2026, it will no longer be available
# to select in Google AI Studio" (requests route to gemini-4-carbon);
# gemini-2.5-flash / gemini-2.5-pro: "deprecated and no longer available to
# select in Google AI Studio"; gemini-3-pro-preview, gemini-2.0-flash and
# gemini-2.0-flash-lite are listed under "Previous models" as shut down.
# source: https://aistudio.google.com/docs/deprecations, 2026-12-13
# gemini-3.5-flash / gemini-3.7-flash: "is no longer available in Google AI
# Studio; the endpoint is not shutting down and automatically routes API
# requests to gemini-3.6-flash" / "... to gemini-3.8-flash";
# gemini-3.1-flash-lite: shutdown date "May 7, 2027", replacement
# gemini-3.5-flash-lite; gemini-3.1-flash-lite-preview: shutdown date
# "May 25, 2026".
DEPRECATED_MODELS: frozenset[str] = frozenset(
    {
        "gemini-4-argon",
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-3.5-flash",
        "gemini-3.7-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.1-flash-lite-preview",
        "gemini-3-pro-preview",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
    }
)

#: Picker order, flagship first. A fetched model not listed here follows the
#: listed ones, in the API's own order.
# source: Kōdo's ranking of the lineup on https://aistudio.google.com/docs/models
# (Gemini 4 first, then previous-generation and preview models), 2026-12-13
DISPLAY_ORDER: tuple[str, ...] = (
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-pro-preview",
    "gemini-3.1-pro-preview-customtools",
    "gemini-3-flash-preview",
    "gemini-2.5-flash-lite",
)

#: Deprecated id -> the model Google now serves its requests with. Such an id
#: gets the replacement's price and thinking levels (:mod:`._catalog`'s
#: ``enrich``), since that is the model the request reaches and is billed as.
#: gemini-4-argon is not listed: until its reroute on 2026-12-15 it is its own
#: model, priced like gemini-4-carbon in :func:`prices_on`.
# source: https://aistudio.google.com/docs/deprecations, 2026-12-13
# "API requests to gemini-2.5-pro automatically route to the replacement model,
# gemini-3.8-flash, at Gemini 3.8 Flash rates"; "API requests to
# gemini-2.5-flash automatically route to the replacement model,
# gemini-3.5-flash-lite, at Gemini 3.5 Flash-Lite rates" (both effective
# December 1, 2026); gemini-3.5-flash / gemini-3.7-flash "automatically routes
# API requests to gemini-3.6-flash" / "gemini-3.8-flash" (the page states no
# rate for these two; Kōdo assumes the replacement's, as for the others). Live
# calls on 2026-12-13 accepted reasoning_effort "minimal" on gemini-3.5-flash
# and "low" on gemini-3.7-flash; gemini-2.5-* answer 404 to new accounts.
REROUTED_MODELS: dict[str, str] = {
    "gemini-2.5-pro": "gemini-3.8-flash",
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "gemini-3.5-flash": "gemini-3.6-flash",
    "gemini-3.7-flash": "gemini-3.8-flash",
}

#: "When to pick this" blurb per model. No vendor API provides one.
# source: Kōdo's wording of each model's summary on
# https://aistudio.google.com/docs/models, 2026-12-13
RECOMMENDATIONS: dict[str, str] = {
    "gemini-4-carbon": "Google's strongest reasoning model -- for the hardest work in this lineup.",
    "gemini-4-neon": (
        "Frontier intelligence with fast task completion -- the pick for demanding coding work."
    ),
    "gemini-4-hydrogen": "Fast and efficient -- covers everyday coding and agent work.",
    "gemini-3.8-flash": "Previous-generation Flash for coding and agents.",
    "gemini-3.6-flash": "Previous-generation Flash for general agentic and everyday tasks.",
    "gemini-3.5-flash-lite": "Quick and cheap -- ideal for simple, high-volume subagent tasks.",
    "gemini-3.1-pro-preview": (
        "Preview of Gemini 3.1 Pro -- prompts over 200K tokens are billed at a higher rate."
    ),
    "gemini-3.1-pro-preview-customtools": "Gemini 3.1 Pro Preview tuned for custom tool use.",
    "gemini-3.1-flash-lite": "The lowest-cost current Gemini -- for simple, high-volume tasks.",
    "gemini-3-flash-preview": "Preview Flash model with strong performance at low cost.",
    "gemini-2.5-flash-lite": (
        "Budget 2.5 model -- served only to accounts that used Gemini 2.5 before."
    ),
}

# The session-wide thinking vocabulary: the ordered union of the levels the
# drivable models accept (THINKING_TIERS below), sent as the OpenAI-compatible
# endpoint's `reasoning_effort`, which Google maps onto each model's thinking
# level ("xhigh" exists only on gemini-4-neon and gemini-4-hydrogen; "minimal"
# is "Not supported on Gemini 4 models or `gemini-3.8-flash`"). There is no
# "off": "Reasoning cannot be turned off for Gemini 3 or Gemini 4 models."
# Default "medium" is the documented default of the flagship, gemini-4-carbon.
# source: https://aistudio.google.com/docs/thinking, 2026-12-13
# source: https://aistudio.google.com/docs/openai, 2026-12-13
THINKING_FAMILY = CloudThinkingFamily(
    family="google_thinking_level",
    tiers=("minimal", "low", "medium", "high", "xhigh"),
    default="medium",
)

_G4_TOP = ("low", "medium", "high", "xhigh")
_G4 = ("low", "medium", "high")
_G3 = ("minimal", "low", "medium", "high")

#: Per model: (levels it accepts, its own default level). A model absent here
#: takes no level from Kōdo: the request carries no ``reasoning_effort`` and
#: Google applies the model's own default. That covers
#: gemini-3.1-pro-preview-customtools, which the thinking page does not list
#: (a :data:`REROUTED_MODELS` id takes its replacement's row).
#: gemini-2.5-flash-lite's own default is "Off", which is
#: no level in this vocabulary, so its default is unknown ("").
# source: https://aistudio.google.com/docs/thinking ("Default Thinking" and
# "Levels Supported" columns), 2026-12-13
THINKING_TIERS: dict[str, tuple[tuple[str, ...], str]] = {
    "gemini-4-carbon": (_G4, "medium"),
    "gemini-4-argon": (_G4, "medium"),
    "gemini-4-neon": (_G4_TOP, "high"),
    "gemini-4-hydrogen": (_G4_TOP, "high"),
    "gemini-3.8-flash": (_G4, "medium"),
    "gemini-3.6-flash": (_G3, "medium"),
    "gemini-3.5-flash-lite": (_G3, "minimal"),
    "gemini-3.1-pro-preview": (_G4, "high"),
    "gemini-3.1-flash-lite": (_G3, "minimal"),
    "gemini-3-flash-preview": (_G3, "high"),
    "gemini-2.5-flash-lite": (("low", "medium", "high"), ""),
}

#: The day gemini-3.6-flash and gemini-3.8-flash double in price.
_FLASH_PRICE_CHANGE = date(2027, 1, 1)
#: The day cache writes on every Gemini 4 model start costing 1.25x input.
_G4_CACHE_WRITE_CHANGE = date(2027, 1, 12)
_G4_CACHE_WRITE_FACTOR = 1.25
#: Gemini 3.1 Pro Preview's long-prompt band starts above this many prompt tokens.
_LONG_PROMPT_TOKENS = 200_000


def prices_on(day: date) -> dict[str, CloudPricing]:
    """Each priced model's Paid-tier Standard price in force on *day*.

    Keyed by exact model id; the API lists no dated variants that would need
    a prefix rule. Text prices only (Kōdo sends no audio). ``cache_write`` is
    ``0.0`` while Google bills no write. The per-hour cache storage price is
    not a per-token price and is left out. A :data:`REROUTED_MODELS` id has
    no row of its own: it is priced as its replacement. Any other model
    without a row has no price: Kōdo shows it as "price unknown".

    Args:
        day (date): The day to price.

    Returns:
        dict[str, CloudPricing]: ``model_id`` → price.
    """
    # source: https://aistudio.google.com/docs/pricing, 2026-12-13
    # Gemini 3.6/3.8 Flash: "$0.75 through December 31, 2026." / "$1.50
    # starting January 1, 2027." (output $3.75 / $7.50, caching $0.075 / $0.15).
    # Gemini 4: "cache writes on all Gemini 4 models cost 1.25x your service
    # tier's base input rate" from January 12, 2027.
    early = day < _FLASH_PRICE_CHANGE
    flash = table_price(0.75, 3.75, 0.0, 0.075) if early else table_price(1.5, 7.5, 0.0, 0.15)
    g4_write = _G4_CACHE_WRITE_FACTOR if day >= _G4_CACHE_WRITE_CHANGE else 0.0
    pro_preview = CloudPricing(
        tiers=(
            CloudPriceTier(0, 2.0, 12.0, 0.0, 0.2),
            CloudPriceTier(_LONG_PROMPT_TOKENS, 4.0, 18.0, 0.0, 0.4),
        ),
        source="table",
    )
    return {
        "gemini-4-carbon": table_price(4.0, 20.0, 4.0 * g4_write, 0.2),
        "gemini-4-argon": table_price(4.0, 20.0, 4.0 * g4_write, 0.2),
        "gemini-4-neon": table_price(3.0, 15.0, 3.0 * g4_write, 0.15),
        "gemini-4-hydrogen": table_price(1.5, 7.5, 1.5 * g4_write, 0.075),
        "gemini-3.8-flash": flash,
        "gemini-3.6-flash": flash,
        "gemini-3.5-flash-lite": table_price(0.3, 2.5, 0.0, 0.03),
        # The page lists gemini-3.1-pro-preview-customtools on the Gemini 3.1
        # Pro Preview row, with no separate price.
        "gemini-3.1-pro-preview": pro_preview,
        "gemini-3.1-pro-preview-customtools": pro_preview,
        "gemini-3.1-flash-lite": table_price(0.25, 1.5, 0.0, 0.025),
        "gemini-3-flash-preview": table_price(0.5, 3.0, 0.0, 0.05),
        "gemini-2.5-flash-lite": table_price(0.1, 0.4, 0.0, 0.01),
    }


#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md
#: D2): the Gemini 4 lineup first, previous-generation models as fallbacks.
#: gemini-2.5-flash-lite is left out because Google no longer serves it to new
#: accounts (a live call on 2026-12-13 answered 404 "no longer available to new
#: users"); gemini-3.1-flash-lite because it is shutdown-dated (hidden).
# source: Kōdo policy over the lineup on https://aistudio.google.com/docs/models, 2026-12-13
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("gemini-3.5-flash-lite", "gemini-3.6-flash"),
    "medium": ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"),
    "high": ("gemini-4-neon", "gemini-4-carbon", "gemini-3.8-flash", "gemini-3.6-flash"),
    "max": (
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-3.1-pro-preview",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
    ),
}
