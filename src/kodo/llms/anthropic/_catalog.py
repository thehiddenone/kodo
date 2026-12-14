"""The Anthropic model catalog source (doc/CLOUD_CATALOG.md §3).

:meth:`AnthropicCatalogSource.fetch` reads Anthropic's Models API
(``GET https://api.anthropic.com/v1/models``), following ``has_more`` /
``last_id`` through every page, and returns API facts only.

Filter (mechanical, API fields only — no id patterns). An entry is kept when

* its ``type`` is ``"model"`` (or absent) and its ``id`` is a non-empty string, and
* its ``lifecycle`` is not ``"retired"`` (requests to a retired model fail).

The Models API lists only Messages-API Claude models, every one of which the
Claude plugin can drive: it picks the request shape per model from the same
response (below). Decisions:

* **Deprecated / shutdown-dated** — kept with ``deprecated=True`` (hidden from
  pickers, still resolvable by id, doc D1) when ``lifecycle`` is
  ``"deprecated"`` or ``deprecated_at`` or ``retires_at`` is set. Any other
  lifecycle (``"active"``, or a value the API adds later, such as the docs'
  "legacy") counts as visible.
* **Dated snapshots vs aliases** — kept exactly as listed. The API lists one
  id per model: the dateless id from the 4.6 generation on (itself a pinned
  snapshot), the dated id before it (``claude-haiku-4-5-20251001``); it does
  not list convenience aliases, so there is nothing to de-duplicate.
* **Previews / limited-availability models** — kept when the key's list holds
  them (e.g. Mythos for a verified organization): a listed model is one the
  key may call. The API has no preview flag.

Per-model facts taken from the API: ``display_name`` → name, ``created_at``
→ created, ``max_input_tokens`` → context window, ``max_tokens`` → output
ceiling, and the request shape as hint ``thinking_mode``: ``"enabled"``
(``budget_tokens``) when ``capabilities.thinking.types.enabled`` is supported,
else ``"adaptive"`` when ``types.adaptive`` is, else ``"none"``.

Budget thinking wins on a model that accepts both (Opus 4.6 and Sonnet 4.6),
although Anthropic deprecates it there: on those two models adaptive thinking
turns on interleaved thinking and returns summarized (non-empty) thinking
text, so one response can carry several signed thinking blocks, while the
engine stores one thinking block per assistant turn (the joined text plus the
last signature) — a replay Anthropic rejects. Budget thinking without the
interleaved-thinking beta returns a single thinking block, the shape Kōdo sent
those models before the live catalog. When Anthropic stops accepting
``types.enabled`` there, the same rule moves them to adaptive.

An adaptive model's ``thinking_tiers`` are the ``capabilities.effort`` levels
it supports, in :data:`~._catalog_table.THINKING_FAMILY` order and only those
the family knows (none when ``effort`` is unsupported); an ``"enabled"``
model's are filled by :meth:`AnthropicCatalogSource.enrich` from the plugin's
budget tiers.

Display order, flagship first: by line (:data:`~._catalog_table.LINE_ORDER`,
unknown lines and ``null`` last), then newest ``created_at`` first.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from datetime import datetime
from typing import cast

import aiohttp

from kodo.llms.cloud_catalog import (
    CloudCatalogSource,
    CloudModelInfo,
    CloudPricing,
    CloudThinkingFamily,
    fill_from_table,
)

from ._catalog_table import (
    BUDGET_THINKING_TIERS,
    DISPLAY_NAME,
    LINE_ORDER,
    MODEL_PREFIX,
    RECOMMENDATIONS,
    THINKING_FAMILY,
    TIER_PREFERENCES,
    VENDOR,
    price_for,
    thinking_default_for,
)

__all__ = ["CATALOG_SOURCE", "AnthropicCatalogSource"]

_MODELS_URL = "https://api.anthropic.com/v1/models"
_API_VERSION = "2023-06-01"
_PAGE_LIMIT = 1000
#: Guard against a server that keeps answering ``has_more`` forever.
_MAX_PAGES = 50

_ADAPTIVE = "adaptive"
_ENABLED = "enabled"
_NO_THINKING = "none"


def _obj(raw: object) -> dict[str, object]:
    """*raw* as a JSON object, or ``{}`` when it is not one."""
    return cast(dict[str, object], raw) if isinstance(raw, dict) else {}


def _supported(raw: object) -> bool:
    """Whether a ``{"supported": bool}`` capability object says ``true``."""
    return _obj(raw).get("supported") is True


def _positive_int(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def _unix_seconds(raw: object) -> int:
    """An RFC 3339 timestamp as unix seconds; ``0`` when absent or malformed."""
    if not isinstance(raw, str) or not raw:
        return 0
    try:
        return max(0, int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()))
    except ValueError:
        return 0


def _request_shape(capabilities: Mapping[str, object]) -> tuple[str, tuple[str, ...]]:
    """The ``thinking_mode`` hint and the effort tiers a model's capabilities allow."""
    types = _obj(_obj(capabilities.get("thinking")).get("types"))
    if _supported(types.get(_ENABLED)):
        return _ENABLED, ()
    if _supported(types.get(_ADAPTIVE)):
        effort = _obj(capabilities.get("effort"))
        if effort.get("supported") is not True:
            return _ADAPTIVE, ()
        tiers = tuple(level for level in THINKING_FAMILY.tiers if _supported(effort.get(level)))
        return _ADAPTIVE, tiers
    return _NO_THINKING, ()


def _is_deprecated(entry: Mapping[str, object]) -> bool:
    return (
        entry.get("lifecycle") == "deprecated"
        or entry.get("deprecated_at") is not None
        or entry.get("retires_at") is not None
    )


def _model_from_entry(entry: Mapping[str, object]) -> CloudModelInfo | None:
    """One ``data[]`` entry as API facts, or ``None`` when the filter drops it."""
    model_id = entry.get("id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    if entry.get("type", "model") != "model" or entry.get("lifecycle") == "retired":
        return None
    mode, tiers = _request_shape(_obj(entry.get("capabilities")))
    name = entry.get("display_name")
    return CloudModelInfo(
        vendor=VENDOR,
        model_id=model_id.strip(),
        name=name if isinstance(name, str) and name else model_id.strip(),
        context_window=_positive_int(entry.get("max_input_tokens")),
        max_output_tokens=_positive_int(entry.get("max_tokens")),
        thinking_tiers=tiers,
        hints={"thinking_mode": mode},
        created=_unix_seconds(entry.get("created_at")),
        deprecated=_is_deprecated(entry),
    )


def _lines(entries: list[dict[str, object]]) -> dict[str, str]:
    """Model id → its ``line`` (``""`` for ``null``)."""
    out: dict[str, str] = {}
    for entry in entries:
        model_id, line = entry.get("id"), entry.get("line")
        if isinstance(model_id, str):
            out[model_id.strip()] = line if isinstance(line, str) else ""
    return out


def _display_order(models: list[CloudModelInfo], lines: Mapping[str, str]) -> list[CloudModelInfo]:
    """Flagship first: by :data:`LINE_ORDER` rank, then newest first, then id."""

    def key(model: CloudModelInfo) -> tuple[int, int, str]:
        line = lines.get(model.model_id, "")
        rank = LINE_ORDER.index(line) if line in LINE_ORDER else len(LINE_ORDER)
        return rank, -model.created, model.model_id

    return sorted(models, key=key)


class AnthropicCatalogSource(CloudCatalogSource):
    """Anthropic's catalog: its Models API plus Kōdo's tables."""

    __models_url: str

    def __init__(self, models_url: str = _MODELS_URL) -> None:
        """Bind the source to the Models API's list endpoint.

        Args:
            models_url (str): The ``GET /v1/models`` URL; only tests point it
                elsewhere.
        """
        self.__models_url = models_url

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

    async def fetch(self, api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        """List every model the key can see and keep the drivable ones.

        Args:
            api_key (str): The Anthropic API key.
            session (aiohttp.ClientSession): The HTTP session to use.

        Returns:
            list[CloudModelInfo]: API facts only, filtered by the module's rule,
            deprecated models included with ``deprecated=True``, flagship first.

        Raises:
            RuntimeError: On a non-200 answer or a response without the
                list's shape, or when pagination does not end.
        """
        entries: list[dict[str, object]] = []
        after: str | None = None
        for _ in range(_MAX_PAGES):
            page = await self.__page(api_key, session, after)
            raw_data = page.get("data")
            if not isinstance(raw_data, list):
                raise RuntimeError("Anthropic model list: response has no 'data' list")
            entries.extend(_obj(e) for e in cast(list[object], raw_data))
            if page.get("has_more") is not True:
                break
            last_id = page.get("last_id")
            if not isinstance(last_id, str) or not last_id or last_id == after:
                raise RuntimeError("Anthropic model list: has_more without a new last_id")
            after = last_id
        else:
            raise RuntimeError(f"Anthropic model list: more than {_MAX_PAGES} pages")
        models = [m for m in (_model_from_entry(e) for e in entries) if m is not None]
        return _display_order(models, _lines(entries))

    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill what the API left empty: price, blurb, budget tiers, default tier, description.

        API values always win; no table value overrides one. A budget-thinking
        model (hint ``thinking_mode: "enabled"``) gets
        :data:`~._catalog_table.BUDGET_THINKING_TIERS`, since its tiers are
        Kōdo's ``budget_tokens`` sizes, not an API fact. The description, which
        the API has no field for, is the vendor name plus the display name.

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model.
        """
        tiers = model.thinking_tiers
        if not tiers and model.hints.get("thinking_mode") == _ENABLED:
            tiers = BUDGET_THINKING_TIERS
        filled = fill_from_table(
            model,
            recommendation=RECOMMENDATIONS.get(model.model_id, ""),
            pricing=self.table_pricing(model.model_id),
            thinking_tiers=tiers,
            thinking_default=thinking_default_for(model.model_id, tiers),
        )
        return dataclasses.replace(
            filled, description=filled.description or f"{DISPLAY_NAME} {filled.name}"
        )

    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price *model_id* from :data:`~._catalog_table.PRICES`.

        Args:
            model_id (str): Any Anthropic model id, with or without a snapshot
                date suffix.

        Returns:
            CloudPricing | None: The price, else ``None`` (price unknown).
        """
        return price_for(model_id)

    async def __page(
        self, api_key: str, session: aiohttp.ClientSession, after: str | None
    ) -> dict[str, object]:
        params = {"limit": str(_PAGE_LIMIT)}
        if after is not None:
            params["after_id"] = after
        headers = {"x-api-key": api_key, "anthropic-version": _API_VERSION}
        async with session.get(self.__models_url, params=params, headers=headers) as resp:
            if resp.status != 200:
                body = (await resp.text())[:300]
                raise RuntimeError(f"Anthropic model list: HTTP {resp.status}: {body}")
            payload: object = await resp.json(content_type=None)
        if not isinstance(payload, dict):
            raise RuntimeError("Anthropic model list: response is not a JSON object")
        return cast(dict[str, object], payload)


#: The instance ``kodo.llms.cloud_catalog.catalog_source("anthropic")`` returns.
CATALOG_SOURCE = AnthropicCatalogSource()
