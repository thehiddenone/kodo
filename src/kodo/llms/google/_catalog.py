"""The Google model catalog source (doc/CLOUD_CATALOG.md §3).

:meth:`GoogleCatalogSource.fetch` reads Google's native model list,
``GET https://generativelanguage.googleapis.com/v1beta/models``, every page
(``pageSize=1000``, then ``pageToken`` = the previous page's
``nextPageToken`` until a page has none). The OpenAI-compatible list
(``/v1beta/openai/models``) has the same ids but no token limits, methods or
thinking flag, so it cannot drive the filter.

**Filter rule.** A listed model is kept exactly when all of these hold:

1. ``supportedGenerationMethods`` contains both ``generateContent`` and
   ``batchGenerateContent``;
2. ``thinking`` is ``true``;
3. ``inputTokenLimit`` is at least 1,048,576;
4. its id (``name`` without the ``models/`` prefix) does not end in
   ``-latest``.

Rules 1–3 are API fields. Together they drop every live/realtime, TTS,
transcription, music, embedding, image, video, robotics, agent (Deep Research,
Antigravity) and Gemma model in the 2026-12-13 list without an id pattern.
Rule 4 drops the moving ``gemini-*-latest`` aliases: Google repoints them at
a new release after two weeks' notice, so the price, limits and thinking
levels behind the id change while the id stays the same. Kōdo lists the
pinned model instead. The API has no alias field.

**Previews** (``-preview`` ids) are kept: Google sells them, and
``gemini-3.1-pro-preview`` is its only 3.1 Pro. **Dated snapshots**: none of
the kept ids is dated; any that appears is kept like any other id.
**Deprecated, rerouted and shutdown-dated** models are still listed by the
API, which marks none of them. :data:`~._catalog_table.DEPRECATED_MODELS`
(from Google's models and deprecations pages) flags them ``deprecated=True``,
both here and again in :meth:`enrich`, so a table update reaches a catalog
fetched before it. Pickers hide them (doc D1) but a stored pick still
resolves. A rerouted id (:data:`~._catalog_table.REROUTED_MODELS`) is priced
and given thinking levels as the model Google serves it with.

**Order.** :data:`~._catalog_table.DISPLAY_ORDER` (flagship first), then every
other kept model in the API's order.

**API facts.** ``model_id`` (``name``), ``name`` (``displayName``),
``description``, ``context_window`` (``inputTokenLimit``) and
``max_output_tokens`` (``outputTokenLimit``). :meth:`enrich` adds the table
facts (price, thinking levels and default, recommendation, deprecation) and
overrides no API value.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from datetime import date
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
    DEPRECATED_MODELS,
    DISPLAY_NAME,
    DISPLAY_ORDER,
    MODEL_PREFIX,
    RECOMMENDATIONS,
    REROUTED_MODELS,
    THINKING_FAMILY,
    THINKING_TIERS,
    TIER_PREFERENCES,
    VENDOR,
    prices_on,
)

__all__ = ["CATALOG_SOURCE", "GoogleCatalogSource"]

#: Google's native model-list endpoint.
_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
_PAGE_SIZE = 1000
_NAME_PREFIX = "models/"
_REQUIRED_METHODS = frozenset({"generateContent", "batchGenerateContent"})
_MIN_INPUT_TOKENS = 1_048_576
_ALIAS_SUFFIX = "-latest"


class GoogleCatalogSource(CloudCatalogSource):
    """Google's catalog: the native model list plus Kōdo's tables."""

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
        """Read every page of the native model list and keep the drivable models.

        Args:
            api_key (str): The Gemini API key, sent as ``x-goog-api-key``.
            session (aiohttp.ClientSession): The HTTP session to use.

        Returns:
            list[CloudModelInfo]: API facts of the models the module's filter
            rule keeps, deprecated ones flagged, flagship first.

        Raises:
            aiohttp.ClientResponseError: On an HTTP error status.
            ValueError: On a body that is not a model list, a repeated page
                token, or a list in which no model passes the filter.
        """
        raw_models: list[object] = []
        token = ""
        seen_tokens: set[str] = set()
        while True:
            params = {"pageSize": str(_PAGE_SIZE)}
            if token:
                params["pageToken"] = token
            async with session.get(
                _MODELS_URL, params=params, headers={"x-goog-api-key": api_key}
            ) as response:
                response.raise_for_status()
                body: object = await response.json()
            page, token = self.__parse_page(body)
            raw_models.extend(page)
            if not token:
                break
            if token in seen_tokens:
                raise ValueError("Google model list repeated a page token")
            seen_tokens.add(token)
        models = [m for m in (self.__drivable(raw) for raw in raw_models) if m is not None]
        if not models:
            raise ValueError("Google model list holds no drivable model")
        return self.__ordered(models)

    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill price, thinking levels, recommendation and deprecation from the tables.

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model. No API value is overridden;
            ``deprecated`` is only ever turned on.
        """
        tiers, default = THINKING_TIERS.get(
            REROUTED_MODELS.get(model.model_id, model.model_id), ((), "")
        )
        filled = fill_from_table(
            model,
            recommendation=RECOMMENDATIONS.get(model.model_id, ""),
            pricing=self.table_pricing(model.model_id),
            thinking_tiers=tiers,
            thinking_default=default,
        )
        if model.model_id in DEPRECATED_MODELS and not filled.deprecated:
            return dataclasses.replace(filled, deprecated=True)
        return filled

    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Today's table price of *model_id*, matched by exact id.

        A rerouted id is priced as the model Google serves it with.

        Args:
            model_id (str): Any Gemini model id.

        Returns:
            CloudPricing | None: The price, or ``None`` for a model the
            pricing page has no row for.
        """
        return prices_on(date.today()).get(REROUTED_MODELS.get(model_id, model_id))

    @staticmethod
    def __parse_page(body: object) -> tuple[list[object], str]:
        if not isinstance(body, dict):
            raise ValueError("Google model list page is not a JSON object")
        page = cast(dict[str, object], body)
        # Google omits an empty repeated field, so a page without "models" is empty.
        models = page.get("models", [])
        if not isinstance(models, list):
            raise ValueError("Google model list 'models' is not a list")
        token = page.get("nextPageToken")
        return cast(list[object], models), token if isinstance(token, str) else ""

    @staticmethod
    def __drivable(raw: object) -> CloudModelInfo | None:
        if not isinstance(raw, dict):
            return None
        entry = cast(dict[str, object], raw)
        name = entry.get("name")
        if not isinstance(name, str) or not name.startswith(_NAME_PREFIX):
            return None
        model_id = name.removeprefix(_NAME_PREFIX)
        methods = entry.get("supportedGenerationMethods")
        input_limit = entry.get("inputTokenLimit")
        output_limit = entry.get("outputTokenLimit")
        if (
            not model_id
            or model_id.endswith(_ALIAS_SUFFIX)
            or not isinstance(methods, list)
            or not _REQUIRED_METHODS.issubset(m for m in methods if isinstance(m, str))
            or entry.get("thinking") is not True
            or not isinstance(input_limit, int)
            or isinstance(input_limit, bool)
            or input_limit < _MIN_INPUT_TOKENS
        ):
            return None
        display = entry.get("displayName")
        description = entry.get("description")
        return CloudModelInfo(
            vendor=VENDOR,
            model_id=model_id,
            name=display.strip() if isinstance(display, str) and display.strip() else model_id,
            description=description.strip() if isinstance(description, str) else "",
            context_window=input_limit,
            max_output_tokens=(
                output_limit
                if isinstance(output_limit, int) and not isinstance(output_limit, bool)
                else 0
            ),
            deprecated=model_id in DEPRECATED_MODELS,
        )

    @staticmethod
    def __ordered(models: list[CloudModelInfo]) -> list[CloudModelInfo]:
        rank = {model_id: i for i, model_id in enumerate(DISPLAY_ORDER)}
        indexed = list(enumerate(models))
        indexed.sort(key=lambda pair: (rank.get(pair[1].model_id, len(rank)), pair[0]))
        return [m for _, m in indexed]


#: The instance ``kodo.llms.cloud_catalog.catalog_source("google")`` returns.
CATALOG_SOURCE = GoogleCatalogSource()
