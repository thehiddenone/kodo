"""What a cloud plugin is handed: its vendor's catalog (doc/CLOUD_CATALOG.md §7).

A plugin reads every per-model request-shape fact — which thinking tiers a
model takes, its output ceiling, its vendor-private ``hints`` — from a
:class:`CloudCatalogView` instead of hardcoded model-id sets, and resolves the
session's thinking tier through :meth:`CloudCatalogView.request_tier`, the one
implementation of the clamping rule (:func:`clamp_thinking_tier`).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ._sources import catalog_source
from ._store import CloudCatalogStore
from ._types import CloudModelInfo, CloudThinkingFamily

__all__ = ["CloudCatalogView", "clamp_thinking_tier"]


def clamp_thinking_tier(tier: str, supported: Sequence[str], vocabulary: Sequence[str]) -> str:
    """The tier to send a model that may accept only part of its vendor's vocabulary.

    The rule (doc/CLOUD_CATALOG.md §7): *tier* itself when the model accepts
    it; else the highest supported tier below it; else the lowest supported
    tier above it; ``""`` (send no tier) when the model accepts none.

    Args:
        tier (str): The session's tier, already resolved to a member of
            *vocabulary*.
        supported (Sequence[str]): The tiers the model accepts.
        vocabulary (Sequence[str]): The vendor's ordered tiers, lowest first.

    Returns:
        str: The tier to send, or ``""`` for none. A *tier* outside
        *vocabulary* that the model does not accept yields the model's first
        supported tier.
    """
    if not supported:
        return ""
    if tier in supported:
        return tier
    if tier not in vocabulary:
        return supported[0]
    rank = vocabulary.index(tier)
    ranked = sorted((vocabulary.index(t), t) for t in supported if t in vocabulary)
    below = [t for r, t in ranked if r < rank]
    if below:
        return below[-1]
    above = [t for r, t in ranked if r > rank]
    return above[0] if above else supported[0]


class CloudCatalogView:
    """One vendor's catalog, read fresh (memoised by file stamp) on every call."""

    __vendor: str
    __store: CloudCatalogStore

    def __init__(self, vendor: str, kodo_dir: Path) -> None:
        """Bind the view to one vendor's catalog.

        Args:
            vendor (str): Vendor key.
            kodo_dir (Path): The user-level ``~/.kodo`` directory.
        """
        self.__vendor = vendor
        self.__store = CloudCatalogStore(kodo_dir)

    @property
    def vendor(self) -> str:
        """The vendor key."""
        return self.__vendor

    @property
    def thinking_family(self) -> CloudThinkingFamily | None:
        """The vendor's session-wide thinking vocabulary, if any."""
        source = catalog_source(self.__vendor)
        return source.thinking_family if source is not None else None

    def models(self) -> tuple[CloudModelInfo, ...]:
        """The vendor's visible (non-deprecated) enriched models.

        Returns:
            tuple[CloudModelInfo, ...]: In display order.
        """
        return self.__store.read(self.__vendor).visible

    def get(self, model_id: str) -> CloudModelInfo | None:
        """One enriched model by id, deprecated included.

        Args:
            model_id (str): The model id.

        Returns:
            CloudModelInfo | None: The model, or ``None`` if absent.
        """
        return self.__store.read(self.__vendor).get(model_id)

    def request_tier(self, model_id: str, thinking_level: str | None) -> str:
        """The thinking tier to send *model_id* for this session's *thinking_level*.

        *thinking_level* outside the vendor's vocabulary (or ``None``) becomes
        the vendor's default tier. A catalogued model then gets it clamped to
        its own ``thinking_tiers`` (:func:`clamp_thinking_tier`); a model
        absent from the catalog gets it unclamped.

        Args:
            model_id (str): The model the request goes to.
            thinking_level (str | None): The session's tier.

        Returns:
            str: The tier to send, or ``""`` to send none (the model takes no
            tier, or the vendor has no thinking vocabulary).
        """
        family = self.thinking_family
        if family is None:
            return ""
        tier = (
            thinking_level
            if thinking_level is not None and thinking_level in family.tiers
            else family.default
        )
        info = self.get(model_id)
        if info is None:
            return tier
        return clamp_thinking_tier(tier, info.thinking_tiers, family.tiers)
