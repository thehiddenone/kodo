"""Helpers every vendor's ``_catalog_table.py`` / ``enrich`` shares.

Kept here so the seven vendor packages state only their facts, not the
mechanics: a flat table price, a first-prefix-wins price list, and the "API
value wins, table fills the gap" merge (doc/CLOUD_CATALOG.md §3, D3).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence

from ._types import CloudModelInfo, CloudPriceTier, CloudPricing, HintValue

__all__ = ["fill_from_table", "price_by_prefix", "table_price"]

_TABLE = "table"


def table_price(input: float, output: float, cache_write: float, cache_read: float) -> CloudPricing:
    """A single-tier price from a Kōdo table (USD per million tokens).

    Args:
        input (float): Uncached input.
        output (float): Output.
        cache_write (float): Prompt-cache writes (``0.0`` when not billed).
        cache_read (float): Prompt-cache reads.

    Returns:
        CloudPricing: One base tier, ``source="table"``.
    """
    return CloudPricing(
        tiers=(CloudPriceTier(0, input, output, cache_write, cache_read),), source=_TABLE
    )


def price_by_prefix(
    model_id: str, rules: Sequence[tuple[str, CloudPricing]]
) -> CloudPricing | None:
    """The price of the first rule whose prefix *model_id* starts with.

    Args:
        model_id (str): Any model id.
        rules (Sequence[tuple[str, CloudPricing]]): ``(prefix, price)`` in
            match order — a more specific prefix must precede a shorter one
            it extends.

    Returns:
        CloudPricing | None: The price, or ``None`` when no prefix matches.
    """
    for prefix, pricing in rules:
        if model_id.startswith(prefix):
            return pricing
    return None


def fill_from_table(
    model: CloudModelInfo,
    *,
    recommendation: str = "",
    pricing: CloudPricing | None = None,
    thinking_tiers: tuple[str, ...] | None = None,
    thinking_default: str = "",
    hints: Mapping[str, HintValue] | None = None,
) -> CloudModelInfo:
    """*model* with every field the API left empty filled from a Kōdo table.

    Args:
        model (CloudModelInfo): The model as the API described it.
        recommendation (str): Table blurb, used when the model has none.
        pricing (CloudPricing | None): Table price, used when the model has none.
        thinking_tiers (tuple[str, ...] | None): Table tiers, used when the
            model has none; ``None`` = the table has no fact.
        thinking_default (str): Table default tier, used when the model has none.
        hints (Mapping[str, HintValue] | None): Table hints; a hint the
            model already carries wins.

    Returns:
        CloudModelInfo: The completed model.
    """
    return dataclasses.replace(
        model,
        recommendation=model.recommendation or recommendation,
        pricing=model.pricing if model.pricing is not None else pricing,
        thinking_tiers=model.thinking_tiers or (thinking_tiers or ()),
        thinking_default=model.thinking_default or thinking_default,
        hints={**(hints or {}), **model.hints},
    )
