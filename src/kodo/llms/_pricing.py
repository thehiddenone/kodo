"""USD cost of one LLM call — see :attr:`~kodo.llms._interface.Usage.usd_cost`.

The single place that prices a :class:`~kodo.llms._interface.Usage` from the
cloud model catalog (doc/CLOUD_CATALOG.md §4): a catalogued model is priced by
its own :class:`~kodo.llms.cloud_catalog.CloudPricing` (a table price is
looked up again at call time, so a dated price change takes effect even while
the catalog is memoised); an id that is in no
catalog (a retired model in an old session log, Meta's ``-contributor``
rewrite) by the table of the vendor whose ``model_prefix`` it starts with; a
Bedrock model or inference-profile id by its AWS Price List price in the
Bedrock catalog's region (:func:`kodo.llms.get_bedrock_model`); any other id
(a local model) costs nothing. A provider-reported cost (OpenRouter) wins
before this module is consulted at all.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from kodo.project import kodo_user_dir

from ._bedrock_catalog import get_bedrock_model
from ._cloud_registry import find_cloud_vendor, get_cloud_entry
from .cloud_catalog import CATALOG_VENDORS, UsageLike, catalog_source

__all__ = ["compute_cost"]


class _PricedUsage(UsageLike, Protocol):
    """What :func:`compute_cost` reads: token counts plus the model id."""

    @property
    def model(self) -> str:
        """The model id the call ran on."""
        ...


def compute_cost(usage: _PricedUsage, kodo_dir: Path | None = None) -> float:
    """Estimated USD cost of one call, from the cloud model catalog.

    A catalogued model with a known price is priced by it; otherwise the
    vendor whose ``model_prefix`` the id starts with prices it by its table's
    prefix rules.

    Args:
        usage: Token usage record from any :class:`~kodo.llms._interface.LLMPlugin`.
        kodo_dir: The user-level ``~/.kodo`` directory; ``None`` uses
            :func:`kodo.project.kodo_user_dir` (``Usage.usd_cost`` is a
            property with no directory to pass).

    Returns:
        float: The cost, or ``0.0`` for a model no catalog vendor prices.
    """
    directory = kodo_dir if kodo_dir is not None else kodo_user_dir()
    vendor = find_cloud_vendor(usage.model, directory)
    if vendor is not None:
        entry = get_cloud_entry(vendor, usage.model, directory)
        if entry is not None and entry.pricing is not None:
            source = catalog_source(vendor)
            if entry.pricing.source == "table" and source is not None:
                # The catalog memoises the price enriched at its first read;
                # a table price can change by date (Google's), so it is
                # looked up again for the day of the call.
                current = source.table_pricing(entry.model_id)
                if current is not None:
                    return current.cost(usage)
            return entry.pricing.cost(usage)
    # Before the prefix rules: a Bedrock id such as "qwen.qwen3-…" starts with
    # Alibaba's "qwen" prefix and would otherwise be priced (as nothing) there.
    bedrock = get_bedrock_model(directory, usage.model)
    if bedrock is not None:
        return bedrock.pricing.cost(usage) if bedrock.pricing is not None else 0.0
    for candidate in CATALOG_VENDORS:
        source = catalog_source(candidate)
        if source is not None and usage.model.startswith(source.model_prefix):
            pricing = source.table_pricing(usage.model)
            return pricing.cost(usage) if pricing is not None else 0.0
    return 0.0
