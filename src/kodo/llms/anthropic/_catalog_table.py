"""Kōdo tables for Anthropic models — the facts its API does not provide.

Every table carries a ``# source: <URL>, <YYYY-MM-DD>`` comment covering all of
its rows (a row from another source carries its own). Where no vendor page
exists — Kōdo's own blurbs and tier preferences, or a fact whose page was
never recorded — the comment names that origin instead of a URL.
Until the anthropic catalog branch lands a live fetch, :data:`MODELS` also
stands in for the API's model list (the
table-backed :meth:`~._catalog.AnthropicCatalogSource.fetch` returns it unchanged).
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

VENDOR = "anthropic"
DISPLAY_NAME = "Anthropic"

#: The prefix every model id of this vendor starts with — picks :data:`PRICES`
#: for an id that is in no catalog (e.g. a retired model in an old session log).
MODEL_PREFIX = "claude"

# Stand-in for the API's model list: id, display name, description, context
# window. Fable is listed first (ahead of the Opus/Sonnet/Haiku lines) so it is the
# first option every effort panel renders -- it is the flagship max-effort
# recommendation, not because of API vintage.
# source: no vendor page recorded (Kōdo table since commit 70b5df5), 2026-07-05
MODELS: tuple[CloudModelInfo, ...] = (
    CloudModelInfo(
        vendor=VENDOR,
        model_id="claude-fable-5",
        name="Claude Fable 5",
        description="Anthropic Claude Fable 5",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="claude-opus-5",
        name="Claude Opus 5",
        description="Anthropic Claude Opus 5",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="claude-opus-4-8",
        name="Claude Opus 4.8",
        description="Anthropic Claude Opus 4.8",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="claude-opus-4-7",
        name="Claude Opus 4.7",
        description="Anthropic Claude Opus 4.7",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="claude-opus-4-6",
        name="Claude Opus 4.6",
        description="Anthropic Claude Opus 4.6",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="claude-sonnet-5",
        name="Claude Sonnet 5",
        description="Anthropic Claude Sonnet 5",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="claude-sonnet-4-6",
        name="Claude Sonnet 4.6",
        description="Anthropic Claude Sonnet 4.6",
        context_window=1_000_000,
    ),
    CloudModelInfo(
        vendor=VENDOR,
        model_id="claude-haiku-4-5-20251001",
        name="Claude Haiku 4.5",
        description="Anthropic Claude Haiku 4.5",
        context_window=200_000,
    ),
)

#: "When to pick this" blurb per model — no vendor API provides one.
# source: Kōdo's own wording (formerly kodo.llms._cloud_registry), 2026-07-05
RECOMMENDATIONS: dict[str, str] = {
    "claude-fable-5": (
        "For the most demanding work — deep reasoning, gnarly debugging, big architectural calls."
    ),
    "claude-opus-5": "Your best all-around heavyweight — thorough and careful, rarely wrong.",
    "claude-opus-4-8": (
        "A proven heavyweight from the previous Opus generation — still excellent for complex work."
    ),
    "claude-opus-4-7": "An earlier Opus release — still solid for complex work.",
    "claude-opus-4-6": "An earlier Opus release — keep it around for reproducing older results.",
    "claude-sonnet-5": "The daily driver — fast and sharp for most everyday coding tasks.",
    "claude-sonnet-4-6": "A dependable middle-tier option from the previous Sonnet generation.",
    "claude-haiku-4-5-20251001": "Quick and cheap — ideal for simple, high-volume subagent tasks.",
}

# Anthropic's `output_config.effort` scale
# (https://platform.claude.com/docs/en/build-with-claude/effort), which the
# adaptive-thinking models take alongside `thinking: {"type": "adaptive"}`.
# Default `high` is the API's own documented default ("setting effort to high
# produces exactly the same behavior as omitting the parameter entirely"). The
# extended-thinking-only models take the same tiers as a `budget_tokens` size
# instead (kodo.llms.anthropic._claude).
# source: https://platform.claude.com/docs/en/build-with-claude/effort, 2026-08-19
THINKING_FAMILY = CloudThinkingFamily(
    family="anthropic_effort",
    tiers=("low", "medium", "high", "xhigh", "max"),
    default="high",
)

# (input, output, cache_write, cache_read) USD per million tokens, keyed by
# model-id prefix; first match wins. Prefixes are version-agnostic (family
# only) so a new version of an existing family is priced without a table
# update.
# source: no vendor page recorded (Kōdo table since commit 70b5df5), 2026-07-05
PRICES: tuple[tuple[str, CloudPricing], ...] = (
    ("claude-opus", table_price(15.0, 75.0, 18.75, 1.5)),
    ("claude-sonnet", table_price(3.0, 15.0, 3.75, 0.3)),
    ("claude-haiku", table_price(0.8, 4.0, 1.0, 0.08)),
    # Fable is the max-effort tier — priced at Opus-tier rates.
    ("claude-fable", table_price(15.0, 75.0, 18.75, 1.5)),
    # Fallback for any other claude-* variant — Sonnet-tier pricing.
    ("claude", table_price(3.0, 15.0, 3.75, 0.3)),
)

#: Default model per effort tier, most preferred first (doc/CLOUD_CATALOG.md D2).
# source: kodo.server._config's former models.cloud.anthropic defaults (Kōdo table), 2026-08-19
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": ("claude-haiku-4-5-20251001",),
    "medium": ("claude-sonnet-5",),
    "high": ("claude-opus-5",),
    "max": ("claude-fable-5",),
}

#: Models on the "adaptive thinking" mode: they take `thinking: {"type":
#: "adaptive"}` plus `output_config.effort`, and reject the classic
#: `{"type": "enabled", "budget_tokens"}` shape with a 400. Every other model
#: takes the classic shape (hint ``thinking_mode: "enabled"``), the tier sized
#: into `budget_tokens`.
# source: https://platform.claude.com/docs/en/build-with-claude/adaptive-thinking, 2026-08-19
ADAPTIVE_THINKING_MODELS: frozenset[str] = frozenset(
    {
        "claude-fable-5",
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-sonnet-5",
    }
)


def hints_for(model_id: str) -> dict[str, HintValue]:
    """The ``hints`` the Claude plugin reads for *model_id*.

    Args:
        model_id (str): The model id.

    Returns:
        dict[str, HintValue]: ``thinking_mode`` — ``"adaptive"`` or ``"enabled"``.
    """
    return {"thinking_mode": "adaptive" if model_id in ADAPTIVE_THINKING_MODELS else "enabled"}


def thinking_tiers_for(model_id: str) -> tuple[str, ...]:
    """The thinking tiers *model_id* accepts: the whole vocabulary on every model.

    Args:
        model_id (str): The model id.

    Returns:
        tuple[str, ...]: Tier slugs, lowest first.
    """
    del model_id
    return THINKING_FAMILY.tiers
