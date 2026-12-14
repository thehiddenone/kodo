"""Cloud LLM registry: vendor → models, read from the cloud model catalog.

Tier one is the vendor (``"anthropic"``, ...); tier two is that vendor's
models. The seven direct vendors' models come from
:mod:`kodo.llms.cloud_catalog` — each vendor's fetched catalog in
``~/.kodo/etc/cloud-models/``, else its shipped snapshot, completed from the
vendor's own Kōdo tables (doc/CLOUD_CATALOG.md). OpenRouter and AWS Bedrock
keep catalogs of their own (:mod:`kodo.llms._openrouter_catalog`,
:mod:`kodo.llms._bedrock_catalog`) and appear here only for their display
name and plugin module.

The registry key for a cloud model is its own ``model_id`` (the string sent to
the provider's API) — there is no separate synthetic key like the local
registry's arbitrary names. Every function that reads a catalog takes the
``~/.kodo`` directory, as the local registry does.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from .cloud_catalog import CATALOG_VENDORS, CloudCatalogStore, CloudModelInfo, catalog_source

__all__ = [
    "find_cloud_vendor",
    "get_cloud_deprecated_model_ids",
    "get_cloud_entry",
    "get_cloud_registry",
    "get_cloud_tier_default",
    "get_cloud_vendor_display_name",
    "get_cloud_vendor_module",
]

# Display names of the vendors that have no catalog source; a catalog vendor's
# name comes from its source.
_RUNTIME_CATALOG_VENDOR_DISPLAY: dict[str, str] = {
    "openrouter": "OpenRouter",
    "bedrock": "AWS Bedrock",
}

# Vendor key -> dotted plugin module (per vendor, since every model from one
# vendor uses the same plugin implementation).
_CLOUD_VENDOR_MODULE: dict[str, str] = {
    **{vendor: f"kodo.llms.{vendor}" for vendor in CATALOG_VENDORS},
    "openrouter": "kodo.llms.openrouter",
    "bedrock": "kodo.llms.bedrock",
}


def get_cloud_registry(kodo_dir: Path) -> dict[str, tuple[CloudModelInfo, ...]]:
    """Every catalog vendor's visible (non-deprecated) models.

    Args:
        kodo_dir (Path): The user-level ``~/.kodo`` directory.

    Returns:
        dict[str, tuple[CloudModelInfo, ...]]: Vendor key → enriched models in
        display order, vendors in picker order.
    """
    store = CloudCatalogStore(kodo_dir)
    return {vendor: store.read(vendor).visible for vendor in CATALOG_VENDORS}


def get_cloud_entry(vendor: str, model_id: str, kodo_dir: Path) -> CloudModelInfo | None:
    """One model by vendor + id, deprecated included.

    Args:
        vendor (str): Vendor key.
        model_id (str): The model id.
        kodo_dir (Path): The user-level ``~/.kodo`` directory.

    Returns:
        CloudModelInfo | None: The enriched model, or ``None`` if either is unknown.
    """
    if vendor not in CATALOG_VENDORS:
        return None
    return CloudCatalogStore(kodo_dir).read(vendor).get(model_id)


def get_cloud_deprecated_model_ids(vendor: str, kodo_dir: Path) -> tuple[str, ...]:
    """The ids of *vendor*'s deprecated catalog models (hidden from pickers, still resolvable).

    Args:
        vendor (str): Vendor key.
        kodo_dir (Path): The user-level ``~/.kodo`` directory.

    Returns:
        tuple[str, ...]: Model ids in catalog order; ``()`` for a vendor that
        is not a catalog vendor or has no deprecated model.
    """
    if vendor not in CATALOG_VENDORS:
        return ()
    return tuple(
        m.model_id for m in CloudCatalogStore(kodo_dir).read(vendor).models if m.deprecated
    )


def find_cloud_vendor(model_id: str, kodo_dir: Path) -> str | None:
    """The catalog vendor whose catalog holds *model_id* (deprecated included).

    Args:
        model_id (str): The model id.
        kodo_dir (Path): The user-level ``~/.kodo`` directory.

    Returns:
        str | None: The vendor key, or ``None`` when no catalog has the id.
    """
    store = CloudCatalogStore(kodo_dir)
    for vendor in CATALOG_VENDORS:
        if store.read(vendor).get(model_id) is not None:
            return vendor
    return None


def get_cloud_tier_default(
    vendor: str, tier: str, kodo_dir: Path, settings: Mapping[str, object] | None = None
) -> str:
    """The default model of one effort tier (doc/CLOUD_CATALOG.md D2).

    The first id of the vendor's preference list for *tier* that is a visible
    catalog model wins; with none present, the first visible model.

    Args:
        vendor (str): Vendor key.
        tier (str): ``low``/``medium``/``high``/``max``.
        kodo_dir (Path): The user-level ``~/.kodo`` directory.
        settings (Mapping[str, object] | None): The effective settings, for a
            vendor whose preferences depend on one
            (:meth:`~kodo.llms.cloud_catalog.CloudCatalogSource.tier_preferences_for`);
            ``None`` means a fresh install's.

    Returns:
        str: The model id; ``""`` when the vendor has no visible models (or is
        not a catalog vendor).
    """
    source = catalog_source(vendor)
    if source is None:
        return ""
    visible = CloudCatalogStore(kodo_dir).read(vendor).visible
    ids = {m.model_id for m in visible}
    preferences = source.tier_preferences_for(settings or {})
    for model_id in preferences.get(tier, ()):
        if model_id in ids:
            return model_id
    return visible[0].model_id if visible else ""


def get_cloud_vendor_display_name(vendor: str) -> str:
    """Human-readable vendor name, falling back to the raw key if unknown."""
    source = catalog_source(vendor)
    if source is not None:
        return source.display_name
    return _RUNTIME_CATALOG_VENDOR_DISPLAY.get(vendor, vendor)


def get_cloud_vendor_module(vendor: str) -> str | None:
    """Dotted plugin module for *vendor*, or ``None`` if unknown."""
    return _CLOUD_VENDOR_MODULE.get(vendor)
