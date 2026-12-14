"""The per-vendor catalog source contract (doc/CLOUD_CATALOG.md §3).

Each catalog vendor package (``kodo.llms.<vendor>``) exports one
:class:`CloudCatalogSource` instance as ``CATALOG_SOURCE``. The source knows
how to ask the vendor's API which models exist (:meth:`~CloudCatalogSource.
fetch`) and how to fill in, from Kōdo's own tables, the facts the API does not
provide (:meth:`~CloudCatalogSource.enrich`, :meth:`~CloudCatalogSource.
table_pricing`).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping

import aiohttp

from ._types import CloudModelInfo, CloudPricing, CloudThinkingFamily

__all__ = ["CloudCatalogSource"]


class CloudCatalogSource(ABC):
    """How one cloud vendor's model catalog is fetched and completed."""

    @property
    @abstractmethod
    def vendor(self) -> str:
        """Vendor key (``"anthropic"``, ...)."""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Human-readable vendor name (``"Anthropic"``, ...)."""

    @property
    @abstractmethod
    def model_prefix(self) -> str:
        """The prefix every model id of this vendor starts with.

        Used only to pick :meth:`table_pricing` for an id that is in no
        catalog (e.g. a retired model in an old session log).
        """

    @property
    @abstractmethod
    def thinking_family(self) -> CloudThinkingFamily | None:
        """The vendor's session-wide thinking-tier vocabulary, if any."""

    @property
    @abstractmethod
    def tier_preferences(self) -> Mapping[str, tuple[str, ...]]:
        """Ordered model-id preferences per effort tier (doc D2).

        Keys are ``low``/``medium``/``high``/``max``. The first id present in
        the catalog is the tier's default model.
        """

    def tier_preferences_for(self, settings: Mapping[str, object]) -> Mapping[str, tuple[str, ...]]:
        """The :attr:`tier_preferences` that apply under *settings*.

        A vendor overrides this when a setting changes which model a tier
        should default to (Meta's ``meta_contributor_tier``: a discount only
        some models have). The default ignores *settings*.

        Args:
            settings (Mapping[str, object]): The effective ``settings.json``
                values (machine-wide, or a session's overlay).

        Returns:
            Mapping[str, tuple[str, ...]]: Ordered model-id preferences per
            effort tier, keyed like :attr:`tier_preferences`.
        """
        del settings
        return self.tier_preferences

    @property
    def live(self) -> bool:
        """Whether :meth:`fetch` calls the vendor's API.

        ``False`` for a table-backed stand-in whose :meth:`fetch` returns a
        compiled-in list: then a fetch needs no API key and the automatic
        refresh triggers (the server's opportunistic refresh, the headless and
        Harbor startup refresh) skip the vendor, since a refresh could only
        rewrite the same list. Explicit refreshes still run it.
        """
        return True

    @abstractmethod
    async def fetch(self, api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        """Ask the vendor's API which models exist.

        Args:
            api_key (str): The vendor API key.
            session (aiohttp.ClientSession): The HTTP session to use.

        Returns:
            list[CloudModelInfo]: API facts only, already filtered to drivable
            models (doc D1), deprecated ones included with
            ``deprecated=True``, in display order (flagship first).

        Raises:
            Exception: On any HTTP or parse failure.
        """

    @abstractmethod
    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill the fields the API left empty from the vendor's Kōdo tables.

        API values win unless the vendor package documents why a table value
        must override.

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model.
        """

    @abstractmethod
    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price for a model id by the table's own prefix rules.

        Args:
            model_id (str): Any model id of this vendor, catalogued or not.

        Returns:
            CloudPricing | None: The price, or ``None`` when no rule matches.
        """
