"""Vendor key → that vendor's ``CATALOG_SOURCE``, imported lazily.

The vendor packages import this package (for the types and the source ABC),
so this package must never import them statically. :func:`catalog_source`
imports ``kodo.llms.<vendor>`` on first use instead — which also keeps
``kodo.llms`` itself from importing any vendor SDK at import time.
"""

from __future__ import annotations

import importlib

from ._source import CloudCatalogSource

__all__ = ["CATALOG_VENDORS", "catalog_source"]

#: The vendors whose models come from a :class:`CloudCatalogSource`, in the
#: order pickers list them. OpenRouter and Bedrock have catalogs of their own
#: (``kodo.llms._openrouter_catalog``, ``kodo.llms._bedrock_catalog``).
CATALOG_VENDORS: tuple[str, ...] = (
    "anthropic",
    "openai",
    "meta",
    "google",
    "alibaba",
    "deepseek",
    "kimi",
)

_PACKAGE = "kodo.llms"


def catalog_source(vendor: str) -> CloudCatalogSource | None:
    """The catalog source of *vendor*.

    Args:
        vendor (str): Vendor key.

    Returns:
        CloudCatalogSource | None: ``kodo.llms.<vendor>.CATALOG_SOURCE``, or
        ``None`` when *vendor* is not one of :data:`CATALOG_VENDORS`.
    """
    if vendor not in CATALOG_VENDORS:
        return None
    module = importlib.import_module(f"{_PACKAGE}.{vendor}")
    source = getattr(module, "CATALOG_SOURCE", None)
    return source if isinstance(source, CloudCatalogSource) else None
