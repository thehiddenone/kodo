"""The Anthropic model catalog source (doc/CLOUD_CATALOG.md §3).

Table-backed for now: :meth:`AnthropicCatalogSource.fetch` makes no network call and returns
:data:`~._catalog_table.MODELS`; the anthropic catalog branch replaces it with the
vendor's own model-list API.
"""

from __future__ import annotations

from collections.abc import Mapping

import aiohttp

from kodo.llms.cloud_catalog import (
    CloudCatalogSource,
    CloudModelInfo,
    CloudPricing,
    CloudThinkingFamily,
    fill_from_table,
    price_by_prefix,
)

from ._catalog_table import (
    DISPLAY_NAME,
    MODEL_PREFIX,
    MODELS,
    PRICES,
    RECOMMENDATIONS,
    THINKING_FAMILY,
    TIER_PREFERENCES,
    VENDOR,
    hints_for,
    thinking_tiers_for,
)

__all__ = ["CATALOG_SOURCE", "AnthropicCatalogSource"]


class AnthropicCatalogSource(CloudCatalogSource):
    """Anthropic's catalog: the model list plus Kōdo's tables."""

    @property
    def vendor(self) -> str:
        return VENDOR

    @property
    def display_name(self) -> str:
        return DISPLAY_NAME

    @property
    def model_prefix(self) -> str:
        return MODEL_PREFIX

    @property
    def thinking_family(self) -> CloudThinkingFamily | None:
        return THINKING_FAMILY

    @property
    def tier_preferences(self) -> Mapping[str, tuple[str, ...]]:
        return TIER_PREFERENCES

    @property
    def live(self) -> bool:
        return False

    async def fetch(self, api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        """Return the compiled-in model list — no network call yet.

        Args:
            api_key (str): Unused until the live fetch lands.
            session (aiohttp.ClientSession): Unused until the live fetch lands.

        Returns:
            list[CloudModelInfo]: :data:`~._catalog_table.MODELS`.
        """
        del api_key, session
        return list(MODELS)

    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill recommendation, price, thinking tiers and hints from the tables.

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model.
        """
        tiers = thinking_tiers_for(model.model_id)
        return fill_from_table(
            model,
            recommendation=RECOMMENDATIONS.get(model.model_id, ""),
            pricing=self.table_pricing(model.model_id),
            thinking_tiers=tiers,
            thinking_default=THINKING_FAMILY.default if tiers else "",
            hints=hints_for(model.model_id),
        )

    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price *model_id* by :data:`~._catalog_table.PRICES`' prefix rules.

        Args:
            model_id (str): Any model id of this vendor.

        Returns:
            CloudPricing | None: The first matching rule's price, else ``None``.
        """
        return price_by_prefix(model_id, PRICES)


#: The instance ``kodo.llms.cloud_catalog.catalog_source("anthropic")`` returns.
CATALOG_SOURCE = AnthropicCatalogSource()
