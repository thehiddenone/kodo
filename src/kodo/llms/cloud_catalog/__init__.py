"""Cloud model catalog: which models each direct cloud vendor offers (doc/CLOUD_CATALOG.md).

Vendor-independent machinery only — the value types, the per-vendor source
contract, the on-disk store (user cache over shipped snapshot), the view a
plugin is handed, and the refresh. Each vendor package (``kodo.llms.<vendor>``)
supplies its own ``CATALOG_SOURCE``; this package imports none of them
statically (:func:`catalog_source` loads them lazily).
"""

from ._cli import run_snapshot_cli
from ._refresh import (
    CATALOG_RETRY_COOLDOWN_SECONDS,
    CATALOG_TTL_SECONDS,
    CloudCatalogRefresh,
    CloudCatalogStatus,
    get_cloud_catalog_status,
    is_cloud_catalog_stale,
    refresh_cloud_catalog,
    refresh_cloud_catalog_in_background,
)
from ._source import CloudCatalogSource
from ._sources import CATALOG_VENDORS, catalog_source
from ._store import CATALOG_SCHEMA, CloudCatalog, CloudCatalogStore
from ._table import fill_from_table, price_by_prefix, table_price
from ._types import (
    CloudModelInfo,
    CloudPriceTier,
    CloudPricing,
    CloudThinkingFamily,
    HintValue,
    UsageLike,
)
from ._view import CloudCatalogView, clamp_thinking_tier

__all__ = [
    "CATALOG_RETRY_COOLDOWN_SECONDS",
    "CATALOG_SCHEMA",
    "CATALOG_TTL_SECONDS",
    "CATALOG_VENDORS",
    "CloudCatalog",
    "CloudCatalogRefresh",
    "CloudCatalogSource",
    "CloudCatalogStatus",
    "CloudCatalogStore",
    "CloudCatalogView",
    "CloudModelInfo",
    "CloudPriceTier",
    "CloudPricing",
    "CloudThinkingFamily",
    "HintValue",
    "UsageLike",
    "catalog_source",
    "clamp_thinking_tier",
    "fill_from_table",
    "get_cloud_catalog_status",
    "is_cloud_catalog_stale",
    "price_by_prefix",
    "refresh_cloud_catalog",
    "refresh_cloud_catalog_in_background",
    "run_snapshot_cli",
    "table_price",
]
