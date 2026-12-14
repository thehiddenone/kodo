"""The Kimi model catalog source (doc/CLOUD_CATALOG.md §3).

:meth:`KimiCatalogSource.fetch` reads Moonshot's ``GET /v1/models``. That
endpoint returns every model in one page today (it has no ``has_more`` and
ignores ``limit``/``after``); the fetch still follows ``has_more`` with
``after=<last id>`` so it reads every page if paging ever starts.

**Filter rule** — a listed model is kept exactly when its
``modalities.output`` contains ``"text"`` and its ``supports_reasoning`` is
``true``. Kōdo always runs Kimi models with thinking on, so a model that
cannot reason is not drivable. Kimi publishes no preview ids, dated
snapshots or aliases in this list today, so the rule needs no id pattern; a
listed preview or alias that passes it is kept like any other model.
Deprecation is the one fact the rule cannot read off the API (a deprecated
model looks exactly like a current one until it disappears): a kept model
whose id is in :data:`~._catalog_table.DEPRECATED_MODELS` (the vendor's
"Deprecated Models" table) is returned with ``deprecated=True``.

API facts kept per model: ``id``; ``context_length`` (else
``limit.context``) as the context window, less the completion Moonshot
generates when no ``max_completion_tokens`` is sent
(:data:`~._catalog_table.DEFAULT_OUTPUT_TOKENS`) — that window is shared by
prompt and completion, and the stored figure is the input budget; and, when
``reasoning_efforts.support`` is ``true``, ``reasoning_efforts.valid_efforts``
as the thinking tiers and ``reasoning_efforts.default_effort`` as the
default tier. A model without that block takes no ``reasoning_effort`` (the
plugin switches thinking on with ``thinking.type`` instead). ``created`` is
not kept: the endpoint stamps every model with the time of the call, not a
release date. Display order is :data:`~._catalog_table.DISPLAY_ORDER`
(flagship first), then unranked ids (newest-looking id first), deprecated
models last.

:meth:`KimiCatalogSource.enrich` fills only what the API left empty (name,
description, output ceiling, price, blurb) from :mod:`._catalog_table`; no
table value overrides an API value. A table id in
:data:`~._catalog_table.DEPRECATED_MODELS` also marks a cached model
deprecated on read, so a retirement takes effect without a re-fetch.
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
)

from ._catalog_table import (
    BASE_URL,
    DEFAULT_OUTPUT_TOKENS,
    DEPRECATED_MODELS,
    DESCRIPTIONS,
    DISPLAY_NAME,
    DISPLAY_ORDER,
    MAX_OUTPUT_TOKENS,
    MODEL_PREFIX,
    NAMES,
    PRICES,
    RECOMMENDATIONS,
    THINKING_FAMILY,
    TIER_PREFERENCES,
    VENDOR,
)

__all__ = ["CATALOG_SOURCE", "KimiCatalogSource"]

#: Pages the fetch follows before it gives up; a list that never ends is an
#: error, not a truncated catalog.
_MAX_PAGES = 50


def _dict(raw: object) -> dict[str, object]:
    return cast(dict[str, object], raw) if isinstance(raw, dict) else {}


def _strings(raw: object) -> tuple[str, ...]:
    return tuple(s for s in raw if isinstance(s, str)) if isinstance(raw, list) else ()


def _count(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


class KimiCatalogSource(CloudCatalogSource):
    """Kimi's catalog: Moonshot's model list plus Kōdo's tables."""

    __base_url: str

    def __init__(self, base_url: str = BASE_URL) -> None:
        """Bind the source to Moonshot's API root.

        Args:
            base_url (str): The API root the model list is read from
                (``<base_url>/models``).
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
        """Read Moonshot's model list and keep the drivable models.

        Args:
            api_key (str): The Moonshot API key.
            session (aiohttp.ClientSession): The HTTP session to use.

        Returns:
            list[CloudModelInfo]: API facts only, filtered by the module's
            rule, deprecated ones flagged, flagship first.

        Raises:
            aiohttp.ClientResponseError: On an HTTP error status.
            ValueError: When a page is not a model list, or the list does
                not end within the page cap.
        """
        entries = await self.__list_models(api_key, session)
        models = [m for m in (self.__parse(e) for e in entries) if m is not None]
        return self.__ordered(models)

    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill the fields the API left empty from the Kōdo tables.

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model. API values are kept as they
            are; ``deprecated`` becomes ``True`` when the table lists the id.
        """
        model_id = model.model_id
        filled = fill_from_table(
            model,
            recommendation=RECOMMENDATIONS.get(model_id, ""),
            pricing=self.table_pricing(model_id),
        )
        return dataclasses.replace(
            filled,
            name=NAMES.get(model_id, model.name) if model.name == model_id else model.name,
            description=model.description or DESCRIPTIONS.get(model_id, ""),
            max_output_tokens=model.max_output_tokens or MAX_OUTPUT_TOKENS.get(model_id, 0),
            deprecated=model.deprecated or model_id in DEPRECATED_MODELS,
        )

    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price *model_id* from :data:`~._catalog_table.PRICES`.

        Matching is by exact id, not prefix: Kimi's ids extend one another
        (``kimi-k3`` → ``kimi-k3.1-pro`` → ``kimi-k3.1-pro-highspeed``), so a
        prefix rule would bill an unknown successor at an older model's rate.

        Args:
            model_id (str): Any model id of this vendor.

        Returns:
            CloudPricing | None: The table price, else ``None`` (unknown).
        """
        return PRICES.get(model_id)

    async def __list_models(
        self, api_key: str, session: aiohttp.ClientSession
    ) -> list[dict[str, object]]:
        entries: list[dict[str, object]] = []
        seen: set[str] = set()
        params: dict[str, str] = {}
        headers = {"Authorization": f"Bearer {api_key}"}
        for _ in range(_MAX_PAGES):
            async with session.get(
                f"{self.__base_url}/models", headers=headers, params=params
            ) as response:
                response.raise_for_status()
                payload: object = await response.json()
            page = _dict(payload).get("data")
            if not isinstance(page, list):
                raise ValueError("Kimi model list: response has no 'data' list")
            fresh = [
                entry
                for entry in (_dict(e) for e in page)
                if isinstance(entry.get("id"), str) and entry["id"] not in seen
            ]
            for entry in fresh:
                seen.add(cast(str, entry["id"]))
            entries.extend(fresh)
            if _dict(payload).get("has_more") is not True or not fresh:
                return entries
            params = {"after": cast(str, fresh[-1]["id"])}
        raise ValueError(f"Kimi model list: no end after {_MAX_PAGES} pages")

    @staticmethod
    def __parse(entry: dict[str, object]) -> CloudModelInfo | None:
        model_id = cast(str, entry["id"]).strip()
        outputs = _strings(_dict(entry.get("modalities")).get("output"))
        if not model_id or "text" not in outputs or entry.get("supports_reasoning") is not True:
            return None
        efforts = _dict(entry.get("reasoning_efforts"))
        tiers = _strings(efforts.get("valid_efforts")) if efforts.get("support") is True else ()
        default = efforts.get("default_effort")
        return CloudModelInfo(
            vendor=VENDOR,
            model_id=model_id,
            name=model_id,
            context_window=KimiCatalogSource.__input_budget(
                model_id,
                _count(entry.get("context_length"))
                or _count(_dict(entry.get("limit")).get("context")),
            ),
            thinking_tiers=tiers,
            thinking_default=default if isinstance(default, str) and default in tiers else "",
            deprecated=model_id in DEPRECATED_MODELS,
        )

    @staticmethod
    def __input_budget(model_id: str, context_window: int) -> int:
        reserve = DEFAULT_OUTPUT_TOKENS.get(model_id, 0)
        return context_window - reserve if context_window > reserve else context_window

    @staticmethod
    def __ordered(models: list[CloudModelInfo]) -> list[CloudModelInfo]:
        rank = {model_id: i for i, model_id in enumerate(DISPLAY_ORDER)}
        newest_first = sorted(models, key=lambda m: m.model_id, reverse=True)
        return sorted(newest_first, key=lambda m: (m.deprecated, rank.get(m.model_id, len(rank))))


#: The instance ``kodo.llms.cloud_catalog.catalog_source("kimi")`` returns.
CATALOG_SOURCE = KimiCatalogSource()
