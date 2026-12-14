"""The DeepSeek model catalog source (doc/CLOUD_CATALOG.md §3).

:meth:`DeepSeekCatalogSource.fetch` reads ``GET https://api.deepseek.com/models``
(https://api-docs.deepseek.com/api/list-models). The response is one page:
its documented envelope is ``{"object": "list", "data": [...]}`` with no
paging fields, and a live ``?limit=1`` request still returned the whole list
(2026-12-13). A response that announces more pages (``has_more: true``) is
rejected rather than silently truncated.

**Filter rule** — a listed entry is kept when all of these hold:

1. it is a JSON object whose ``id`` is a non-empty string;
2. its ``output_modalities`` contains ``"text"`` (absent counts as text);
3. its ``input_modalities`` contains ``"text"`` (absent counts as text).

Absent modality lists count as text because DeepSeek's schema lets "a
metadata field ... be omitted when the information is not available", and
``/models`` lists only chat models (DeepSeek's speech, OCR and search APIs are
separate endpoints that never appear in it). Nothing is filtered by id:

* previews and experimental ids are kept — DeepSeek lists only what it serves;
* DeepSeek lists aliases (``deepseek-flash`` is served by
  DeepSeek-V4.1-Flash-1017) and no dated snapshots; a dated id, should one be
  listed, is kept like any other;
* the API has no deprecation or shutdown field — DeepSeek retires a model by
  dropping it from the list. A listed id that the docs announce as retired
  (:data:`~._catalog_table.RETIRED_MODELS`) is returned with
  ``deprecated=True``.

A model without an ``effort`` object is still drivable: its catalog
``thinking_tiers`` stay empty and the plugin then sends no thinking switch and
no ``reasoning_effort`` (the server's own default applies).

**API facts kept**: ``id``, ``name``, ``context_window`` (as an input budget,
below), ``max_output_tokens``, ``effort.supported_levels`` (→
``thinking_tiers``) and ``effort.default_level`` (→ ``thinking_default``).
The API has no description and no creation date, so those stay empty. Display order: the models of
:data:`~._catalog_table.DISPLAY_ORDER` first (flagship first), then any other
listed model in the API's order.

**Input budget**: DeepSeek's ``context_window`` is "the total token capacity
of the context window, counting both input and output tokens", while
:attr:`CloudModelInfo.context_window` is the max *input* (the compactor's
budget). Kōdo never sends ``max_tokens``, so DeepSeek's default output
applies (:data:`~._catalog_table.DEFAULT_OUTPUT_TOKENS`). The stored
``context_window`` is therefore the API's figure minus the largest default
output the plugin can ask that model for: the ``"max"`` default when the
model's tiers include ``max``, the ``"thinking"`` default for any other model
with tiers (thinking is switched on), and the ``"off"`` default for a model
without tiers. A window no larger than that reserve is kept as reported.

:meth:`DeepSeekCatalogSource.enrich` adds only table facts the API lacks
(price, blurb, retired flag); an API value is never overridden. The one
table-over-API rule is additive: an id in ``RETIRED_MODELS`` is deprecated
even when an older fetch stored it as current.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import cast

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
    DEFAULT_OUTPUT_TOKENS,
    DISPLAY_NAME,
    DISPLAY_ORDER,
    MODEL_PREFIX,
    PRICES,
    RECOMMENDATIONS,
    RETIRED_MODELS,
    THINKING_FAMILY,
    TIER_PREFERENCES,
    VENDOR,
)

__all__ = ["CATALOG_SOURCE", "DeepSeekCatalogSource"]

# DeepSeek's API root; `/models` hangs off it.
# source: https://api-docs.deepseek.com/quick_start/pricing ("BASE URL (OpenAI Format)"), 2026-12-13
_API_BASE_URL = "https://api.deepseek.com"

_TEXT = "text"


class DeepSeekCatalogSource(CloudCatalogSource):
    """DeepSeek's catalog: the live model list plus Kōdo's tables."""

    __base_url: str

    def __init__(self, base_url: str = _API_BASE_URL) -> None:
        """Bind the source to an API root.

        Args:
            base_url (str): The API root ``/models`` is appended to; tests
                point it at a local server.
        """
        self.__base_url = base_url.rstrip("/")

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
        """List DeepSeek's drivable models (filter rule in the module docstring).

        Args:
            api_key (str): The DeepSeek API key.
            session (aiohttp.ClientSession): The HTTP session to use.

        Returns:
            list[CloudModelInfo]: API facts only, flagship first; retired ids
            carry ``deprecated=True``.

        Raises:
            aiohttp.ClientResponseError: On a non-2xx answer.
            ValueError: On a body that is not a single-page model list.
        """
        async with session.get(
            f"{self.__base_url}/models",
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        ) as response:
            response.raise_for_status()
            body: object = await response.json(content_type=None)
        if not isinstance(body, dict):
            raise ValueError("DeepSeek /models: the body is not a JSON object")
        envelope = cast(dict[str, object], body)
        data = envelope.get("data")
        if not isinstance(data, list):
            raise ValueError("DeepSeek /models: no 'data' list in the body")
        if envelope.get("has_more") is True:
            raise ValueError("DeepSeek /models: the list is paginated, which Kōdo cannot follow")
        models = [m for m in (self.__parse(raw) for raw in data) if m is not None]
        return self.__ordered(models)

    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill recommendation and price from the tables; flag retired ids.

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model.
        """
        filled = fill_from_table(
            model,
            recommendation=RECOMMENDATIONS.get(model.model_id, ""),
            pricing=self.table_pricing(model.model_id),
        )
        if model.model_id in RETIRED_MODELS and not filled.deprecated:
            return dataclasses.replace(filled, deprecated=True)
        return filled

    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price *model_id* by :data:`~._catalog_table.PRICES`' prefix rules.

        Args:
            model_id (str): Any model id of this vendor.

        Returns:
            CloudPricing | None: The first matching rule's price, else ``None``.
        """
        return price_by_prefix(model_id, PRICES)

    @staticmethod
    def __parse(raw: object) -> CloudModelInfo | None:
        if not isinstance(raw, dict):
            return None
        entry = cast(dict[str, object], raw)
        raw_id = entry.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return None
        if not DeepSeekCatalogSource.__speaks_text(entry.get("input_modalities")):
            return None
        if not DeepSeekCatalogSource.__speaks_text(entry.get("output_modalities")):
            return None
        model_id = raw_id.strip()
        name = entry.get("name")
        tiers, default = DeepSeekCatalogSource.__effort(entry.get("effort"))
        return CloudModelInfo(
            vendor=VENDOR,
            model_id=model_id,
            name=name.strip() if isinstance(name, str) and name.strip() else model_id,
            context_window=DeepSeekCatalogSource.__input_budget(
                DeepSeekCatalogSource.__count(entry.get("context_window")), tiers
            ),
            max_output_tokens=DeepSeekCatalogSource.__count(entry.get("max_output_tokens")),
            thinking_tiers=tiers,
            thinking_default=default,
            deprecated=model_id in RETIRED_MODELS,
        )

    @staticmethod
    def __speaks_text(raw: object) -> bool:
        if raw is None:
            return True
        return isinstance(raw, list) and _TEXT in raw

    @staticmethod
    def __effort(raw: object) -> tuple[tuple[str, ...], str]:
        if not isinstance(raw, dict):
            return (), ""
        effort = cast(dict[str, object], raw)
        levels = effort.get("supported_levels")
        tiers = (
            tuple(dict.fromkeys(t for t in levels if isinstance(t, str) and t))
            if isinstance(levels, list)
            else ()
        )
        default = effort.get("default_level")
        return tiers, default if isinstance(default, str) and default in tiers else ""

    @staticmethod
    def __count(raw: object) -> int:
        if isinstance(raw, bool) or not isinstance(raw, int):
            return 0
        return max(0, raw)

    @staticmethod
    def __input_budget(context_window: int, tiers: tuple[str, ...]) -> int:
        if not tiers:
            reserve = DEFAULT_OUTPUT_TOKENS["off"]
        elif "max" in tiers:
            reserve = DEFAULT_OUTPUT_TOKENS["max"]
        else:
            reserve = DEFAULT_OUTPUT_TOKENS["thinking"]
        return context_window - reserve if context_window > reserve else context_window

    @staticmethod
    def __ordered(models: list[CloudModelInfo]) -> list[CloudModelInfo]:
        rank = {model_id: i for i, model_id in enumerate(DISPLAY_ORDER)}
        indexed = list(enumerate(models))
        indexed.sort(key=lambda pair: (rank.get(pair[1].model_id, len(rank)), pair[0]))
        return [model for _, model in indexed]


#: The instance ``kodo.llms.cloud_catalog.catalog_source("deepseek")`` returns.
CATALOG_SOURCE = DeepSeekCatalogSource()
