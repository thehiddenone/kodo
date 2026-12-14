"""Kōdo tables for OpenAI models — only the facts OpenAI's API does not provide.

``GET /v1/models`` reports each model's ``id``, ``created`` and
``shutdown_date`` and nothing else: no name, context window, output ceiling,
reasoning-effort set or price, and there is no pricing endpoint (``GET
/v1/pricing`` answers 404). Everything here fills one of those gaps, keyed by
the model's alias id; a dated snapshot (``<alias>-YYYY-MM-DD``) shares its
alias's facts (:func:`facts_for`, :func:`price_for`).

Every table or row carries a ``# source: <URL>, <YYYY-MM-DD>`` comment naming
the vendor page the figures were read from. A fact no vendor page states is
left unknown (``0`` / ``""`` / ``None``) and the comment says so.
"""

from __future__ import annotations

import dataclasses
import re

from kodo.llms.cloud_catalog import (
    CloudModelInfo,
    CloudPriceTier,
    CloudPricing,
    CloudThinkingFamily,
)

__all__ = [
    "DISPLAY_NAME",
    "LONG_CONTEXT_ABOVE",
    "MODEL_FACTS",
    "MODEL_PREFIX",
    "PRICES",
    "RECOMMENDATIONS",
    "THINKING_FAMILY",
    "TIER_PREFERENCES",
    "VENDOR",
    "alias_of",
    "facts_for",
    "price_for",
]

VENDOR = "openai"
DISPLAY_NAME = "OpenAI"

#: The prefix every drivable model id of this vendor starts with — picks
#: :data:`PRICES` for an id that is in no catalog (e.g. an old session log).
MODEL_PREFIX = "gpt-"

#: A dated snapshot id: the alias followed by ``-YYYY-MM-DD``.
_DATED = re.compile(r"^(?P<alias>.+)-(?P<date>\d{4}-\d{2}-\d{2})$")

# OpenAI's Responses API ``reasoning.effort``: the ordered union of the tiers
# the drivable models accept (MODEL_FACTS). The API also accepts "none" and
# "minimal" on some models; Kōdo never sends either (it has no non-reasoning
# tier -- doc/LLM_REGISTRY.md §4.5a), and GPT-6.2 Sol/Astra reject "none".
# Default "medium": the flagship GPT-6.3 Astra documents no default, so this
# keeps today's value, which is also the documented default of GPT-5.6,
# GPT-5.5, GPT-6 Sol/Luna and GPT-6.1 Sol.
# source: https://developers.openai.com/api/docs/guides/reasoning, 2026-12-13
THINKING_FAMILY = CloudThinkingFamily(
    family="openai_reasoning_effort",
    tiers=("low", "medium", "high", "xhigh", "max"),
    default="medium",
)

_TO_MAX = ("low", "medium", "high", "xhigh", "max")
_TO_XHIGH = ("low", "medium", "high", "xhigh")
_PRO = ("medium", "high", "xhigh")

#: Per alias id: name, description (the model page's tagline), context_window
#: (the page's "Maximum input tokens"; where the page gives only the total
#: context window, that total minus the max output -- every page that states
#: both figures has exactly that relation, e.g. GPT-6.3 Astra 922,000 =
#: 1,050,000 - 128,000 and GPT-5.4 mini 272,000 = 400,000 - 128,000),
#: max_output_tokens, thinking_tiers (the page's
#: ``reasoning.effort`` values minus "none"/"minimal") and thinking_default
#: (the page's documented default; "" where the page states none, or where
#: the default is "none", which Kōdo cannot select). The ``-healthcare``
#: configurations have no model page (``/models/<id>`` answers 404), so they
#: have no row: name, limits and tiers stay unknown and the plugin sends them
#: no effort; only their price is known (:data:`PRICES`).
MODEL_FACTS: dict[str, CloudModelInfo] = {
    # source: https://developers.openai.com/api/docs/models/gpt-6.3-astra, 2026-12-13
    "gpt-6.3-astra": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-6.3-astra",
        name="GPT-6.3 Astra",
        description="Our flagship model for your hardest projects",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
    ),
    # The page lists no effort values, only "The API rejects requests that
    # set reasoning effort to `none`"; low and max were accepted by live
    # Responses calls on 2026-12-13 (medium/high/xhigh lie between them).
    # source: https://developers.openai.com/api/docs/models/gpt-6.2-astra, 2026-12-13
    "gpt-6.2-astra": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-6.2-astra",
        name="GPT-6.2 Astra",
        description="A reasoning model for coding, computer use, and document editing.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
    ),
    # Same as GPT-6.2 Astra: no effort list on the page; low and max were
    # accepted by live Responses calls on 2026-12-13.
    # source: https://developers.openai.com/api/docs/models/gpt-6.2-sol, 2026-12-13
    "gpt-6.2-sol": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-6.2-sol",
        name="GPT-6.2 Sol",
        description="Our go-to model for everyday work, from coding to powering agents at scale.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-6.1-sol, 2026-12-13
    "gpt-6.1-sol": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-6.1-sol",
        name="GPT-6.1 Sol",
        description="Near-Astra performance for complex work at a lower cost.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
        thinking_default="medium",
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-6.1-terra, 2026-12-13
    "gpt-6.1-terra": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-6.1-terra",
        name="GPT-6.1 Terra",
        description=(
            "A fast, efficient model for visual reasoning, precise computer use, "
            "and clear, natural writing."
        ),
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
        thinking_default="medium",
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-6-astra, 2026-12-13
    "gpt-6-astra": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-6-astra",
        name="GPT-6 Astra",
        description="A reasoning model for complex coding and professional work.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-6-sol, 2026-12-13
    "gpt-6-sol": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-6-sol",
        name="GPT-6 Sol",
        description="Built to power complex coding and agentic workflows.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
        thinking_default="medium",
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-6-luna, 2026-12-13
    "gpt-6-luna": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-6-luna",
        name="GPT-6 Luna",
        description="Our most efficient model for focused, high-volume tasks.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
        thinking_default="medium",
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-5.6-sol, 2026-12-13
    "gpt-5.6-sol": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.6-sol",
        name="GPT-5.6 Sol",
        description="GPT-5.6 flagship model for complex professional work",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
        thinking_default="medium",
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-5.6-terra, 2026-12-13
    "gpt-5.6-terra": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.6-terra",
        name="GPT-5.6 Terra",
        description="GPT-5.6 model that balances intelligence and cost",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
        thinking_default="medium",
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-5.6-luna, 2026-12-13
    "gpt-5.6-luna": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.6-luna",
        name="GPT-5.6 Luna",
        description="GPT-5.6 model optimized for cost-sensitive workloads",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_MAX,
        thinking_default="medium",
    ),
    # The page gives a 1,050,000 context window and no maximum input.
    # source: https://developers.openai.com/api/docs/models/gpt-5.5, 2026-12-13
    "gpt-5.5": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.5",
        name="GPT-5.5",
        description="A new class of intelligence for coding and professional work.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_XHIGH,
        thinking_default="medium",
    ),
    # The page gives a 1,050,000 context window and no maximum input.
    # source: https://developers.openai.com/api/docs/models/gpt-5.5-pro, 2026-12-13
    "gpt-5.5-pro": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.5-pro",
        name="GPT-5.5 Pro",
        description="Version of GPT-5.5 that produces smarter and more precise responses.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_PRO,
        thinking_default="high",
    ),
    # The page gives a 1,050,000 context window and no maximum input.
    # source: https://developers.openai.com/api/docs/models/gpt-5.4, 2026-12-13
    "gpt-5.4": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.4",
        name="GPT-5.4",
        description="A more affordable model for coding and professional work.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_XHIGH,
    ),
    # The page gives a 1,050,000 context window and no maximum input.
    # source: https://developers.openai.com/api/docs/models/gpt-5.4-pro, 2026-12-13
    "gpt-5.4-pro": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.4-pro",
        name="GPT-5.4 Pro",
        description="Version of GPT-5.4 that produces smarter and more precise responses.",
        context_window=922_000,
        max_output_tokens=128_000,
        thinking_tiers=_PRO,
        thinking_default="medium",
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-5.4-mini, 2026-12-13
    "gpt-5.4-mini": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.4-mini",
        name="GPT-5.4 mini",
        description="Our strongest mini model yet for coding, computer use, and subagents",
        context_window=272_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_XHIGH,
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-5.4-nano, 2026-12-13
    "gpt-5.4-nano": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.4-nano",
        name="GPT-5.4 nano",
        description="Our cheapest GPT-5.4-class model for simple high-volume tasks",
        context_window=272_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_XHIGH,
    ),
    # source: https://developers.openai.com/api/docs/models/gpt-5.3-codex, 2026-12-13
    "gpt-5.3-codex": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.3-codex",
        name="GPT-5.3-Codex",
        description="The most capable agentic coding model to date.",
        context_window=272_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_XHIGH,
    ),
    # The page gives a 400,000 context window and no maximum input.
    # source: https://developers.openai.com/api/docs/models/gpt-5.2, 2026-12-13
    "gpt-5.2": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.2",
        name="GPT-5.2",
        description=(
            "Previous flagship model for professional work with configurable reasoning effort"
        ),
        context_window=272_000,
        max_output_tokens=128_000,
        thinking_tiers=_TO_XHIGH,
    ),
    # The page gives a 400,000 context window and no maximum input.
    # source: https://developers.openai.com/api/docs/models/gpt-5.2-pro, 2026-12-13
    "gpt-5.2-pro": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.2-pro",
        name="GPT-5.2 Pro",
        description=(
            "Previous pro model for professional work that produces smarter and more "
            "precise responses."
        ),
        context_window=272_000,
        max_output_tokens=128_000,
        thinking_tiers=_PRO,
    ),
    # The page gives a 400,000 context window and no maximum input.
    # source: https://developers.openai.com/api/docs/models/gpt-5.1, 2026-12-13
    "gpt-5.1": CloudModelInfo(
        vendor=VENDOR,
        model_id="gpt-5.1",
        name="GPT-5.1",
        description=(
            "The best model for coding and agentic tasks with configurable reasoning effort"
        ),
        context_window=272_000,
        max_output_tokens=128_000,
        thinking_tiers=("low", "medium", "high"),
    ),
}

#: "When to pick this" blurb for the current lineup — Kōdo's wording of the
#: models page's own advice ("If you're not sure where to start, use GPT-6.3
#: Astra ..."; "Choose GPT-6.2 Sol to balance intelligence and cost, or GPT-6
#: Luna for cost-sensitive, high-volume workloads").
# source: https://developers.openai.com/api/docs/models, 2026-12-13
RECOMMENDATIONS: dict[str, str] = {
    "gpt-6.3-astra": (
        "The flagship — for the hardest work: deep reasoning, gnarly debugging, "
        "big architectural calls."
    ),
    "gpt-6.2-sol": "The everyday workhorse — balances capability and cost for most coding work.",
    "gpt-6.1-terra": "Fast and efficient — a cheaper daily driver for routine coding tasks.",
    "gpt-6-luna": "Quick and cheap — ideal for focused, high-volume subagent tasks.",
}

#: A prompt above this many input tokens is billed at the long-context rates
#: ("Short context: ≤272K input tokens. Long context: >272K input tokens.").
# source: https://developers.openai.com/api/docs/pricing, 2026-12-13
LONG_CONTEXT_ABOVE = 272_000

_Rates = tuple[float, float, float, float]


def _price(base: _Rates, long_context: _Rates | None = None) -> CloudPricing:
    """A table price: *base* tier, plus the long-context tier when OpenAI has one.

    Args:
        base (_Rates): ``(input, output, cache_write, cache_read)`` USD per
            million tokens for prompts up to :data:`LONG_CONTEXT_ABOVE`.
        long_context (_Rates | None): The same for longer prompts, or
            ``None`` when the model has no long-context price.

    Returns:
        CloudPricing: ``source="table"``.
    """
    tiers = [CloudPriceTier(0, *base)]
    if long_context is not None:
        tiers.append(CloudPriceTier(LONG_CONTEXT_ABOVE, *long_context))
    return CloudPricing(tiers=tuple(tiers), source="table")


# (input, output, cache_write, cache_read) USD per million tokens, Standard
# processing, per alias id. cache_write is the "30m write" column: Kōdo never
# sets prompt_cache_options.ttl, and 30 minutes is the default lifetime ("For
# GPT-5.6 and later, cache writes cost 1.25x the standard, uncached
# input-token rate for the default 30-minute lifetime"). Where the page shows
# "-" for writes (models before GPT-5.6, which that surcharge does not cover)
# a write is billed as ordinary input, so cache_write equals the input rate;
# where it shows "-" for cached input (the -pro models) a cached token is
# billed as ordinary input too, so cache_read equals the input rate. The
# -healthcare rows are the page's "Healthcare model configurations" table;
# its "-" write rates for GPT-6 Astra and GPT-6.1 Sol healthcare fall under
# the guide's "GPT-5.6 and later" rule, so they are 1.25x input, as on the
# plain GPT-6 Astra and GPT-6.1 Sol rows.
# Rows without long-context columns get a single tier. GPT-5.6 Sol/Terra/Luna
# also price the ids old session logs reference (no OpenAI id Kōdo ever drove
# has retired).
# source: https://developers.openai.com/api/docs/pricing, 2026-12-13
# source: https://developers.openai.com/api/docs/guides/prompt-caching, 2026-12-13
PRICES: dict[str, CloudPricing] = {
    "gpt-6.3-astra": _price((8.00, 40.00, 10.00, 0.40), (16.00, 60.00, 20.00, 0.80)),
    "gpt-6.2-astra": _price((8.00, 40.00, 10.00, 0.40), (16.00, 60.00, 20.00, 0.80)),
    "gpt-6.2-sol": _price((2.00, 10.00, 2.50, 0.10), (4.00, 15.00, 5.00, 0.20)),
    "gpt-6.1-sol": _price((2.00, 10.00, 2.50, 0.10), (4.00, 15.00, 5.00, 0.20)),
    "gpt-6.1-terra": _price((1.00, 5.00, 1.25, 0.05), (2.00, 7.50, 2.50, 0.10)),
    "gpt-6-astra": _price((10.00, 50.00, 12.50, 1.00), (20.00, 75.00, 25.00, 2.00)),
    "gpt-6-sol": _price((2.00, 10.00, 2.50, 0.20), (4.00, 15.00, 5.00, 0.40)),
    "gpt-6-luna": _price((0.10, 0.50, 0.125, 0.01), (0.20, 0.75, 0.25, 0.02)),
    "gpt-5.6-sol": _price((5.00, 30.00, 6.25, 0.50), (10.00, 45.00, 12.50, 1.00)),
    "gpt-5.6-terra": _price((2.00, 12.00, 2.50, 0.20), (4.00, 18.00, 5.00, 0.40)),
    "gpt-5.6-luna": _price((0.20, 1.20, 0.25, 0.02), (0.40, 1.80, 0.50, 0.04)),
    "gpt-5.5": _price((5.00, 30.00, 5.00, 0.50), (10.00, 45.00, 10.00, 1.00)),
    "gpt-5.5-pro": _price((30.00, 180.00, 30.00, 30.00), (60.00, 270.00, 60.00, 60.00)),
    "gpt-5.4": _price((2.50, 15.00, 2.50, 0.25), (5.00, 22.50, 5.00, 0.50)),
    "gpt-5.4-pro": _price((30.00, 180.00, 30.00, 30.00), (60.00, 270.00, 60.00, 60.00)),
    "gpt-5.4-mini": _price((0.75, 4.50, 0.75, 0.075)),
    "gpt-5.4-nano": _price((0.20, 1.25, 0.20, 0.02)),
    "gpt-5.3-codex": _price((1.75, 14.00, 1.75, 0.175)),
    "gpt-5.2": _price((1.75, 14.00, 1.75, 0.175)),
    "gpt-5.2-pro": _price((21.00, 168.00, 21.00, 21.00)),
    "gpt-5.1": _price((1.25, 10.00, 1.25, 0.125)),
    "gpt-6.3-astra-healthcare": _price((8.00, 40.00, 10.00, 0.40), (16.00, 60.00, 20.00, 0.80)),
    "gpt-6.2-astra-healthcare": _price((8.00, 40.00, 10.00, 0.40), (16.00, 60.00, 20.00, 0.80)),
    "gpt-6.2-sol-healthcare": _price((2.00, 10.00, 2.50, 0.10), (4.00, 15.00, 5.00, 0.20)),
    "gpt-6.1-sol-healthcare": _price((2.00, 10.00, 2.50, 0.10), (4.00, 15.00, 5.00, 0.20)),
    "gpt-6.1-terra-healthcare": _price((1.00, 5.00, 1.25, 0.05), (2.00, 7.50, 2.50, 0.10)),
    "gpt-6-astra-healthcare": _price((10.00, 50.00, 12.50, 1.00), (20.00, 75.00, 25.00, 2.00)),
    "gpt-6-luna-healthcare": _price((0.10, 0.50, 0.125, 0.01), (0.20, 0.75, 0.25, 0.02)),
}

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md
#: D2): the current lineup first — the models page's flagship (GPT-6.3 Astra)
#: for max, its "balance intelligence and cost" pick (GPT-6.2 Sol) for high,
#: GPT-6.1 Terra for medium and its cost-sensitive pick (GPT-6 Luna) for low —
#: then older models of the same standing as fallbacks.
# source: https://developers.openai.com/api/docs/models, 2026-12-13 (Kōdo's choice)
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("gpt-6-luna", "gpt-5.6-luna", "gpt-5.4-mini"),
    "medium": ("gpt-6.1-terra", "gpt-5.6-terra", "gpt-5.4"),
    "high": ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-sol", "gpt-5.6-terra"),
    "max": ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-5.6-sol", "gpt-5.5"),
}


def alias_of(model_id: str) -> str:
    """The alias a dated snapshot id belongs to; any other id unchanged.

    Args:
        model_id (str): A model id, e.g. ``"gpt-5.5-2026-04-23"``.

    Returns:
        str: ``"gpt-5.5"`` for that example; *model_id* when it has no date.
    """
    match = _DATED.match(model_id)
    return match.group("alias") if match else model_id


def facts_for(model_id: str) -> CloudModelInfo | None:
    """The table facts of *model_id*; a dated snapshot shares its alias's.

    A dated snapshot's name gets the date appended, e.g. ``"GPT-5.5
    (2026-04-23)"``, since OpenAI's pages name only the alias.

    Args:
        model_id (str): A model id.

    Returns:
        CloudModelInfo | None: The facts, or ``None`` when the table has none.
    """
    facts = MODEL_FACTS.get(model_id)
    if facts is not None:
        return facts
    match = _DATED.match(model_id)
    alias = MODEL_FACTS.get(match.group("alias")) if match else None
    if match is None or alias is None:
        return None
    return dataclasses.replace(
        alias, model_id=model_id, name=f"{alias.name} ({match.group('date')})"
    )


def price_for(model_id: str) -> CloudPricing | None:
    """The table price of *model_id* (an alias or one of its dated snapshots).

    Args:
        model_id (str): A model id.

    Returns:
        CloudPricing | None: The price, or ``None`` when the table has none.
    """
    return PRICES.get(model_id) or PRICES.get(alias_of(model_id))
