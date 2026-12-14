"""The Meta model catalog source (doc/CLOUD_CATALOG.md §3).

:meth:`MetaCatalogSource.fetch` reads Meta's model list,
``GET https://api.meta.ai/v1/models`` (Bearer key). Each model object carries
only ``id``, ``object``, ``created`` and ``owned_by``
(https://dev.meta.ai/docs/api-reference/models/schemas); ``owned_by`` is
``"meta"`` on every model and ``created`` is ``0`` on every model (seen
2026-12-13), so no API field tells a chat model from an image, speech or
segmentation model, and none marks a model deprecated, preview or retiring.

**Filter rule** (mechanical, applied to every listed id): keep an id exactly
when it matches ``^muse-(spark|wonder|ember)-\\d+(\\.\\d+)*$`` — a versioned
Muse Wonder, Muse Spark or Muse Ember id, the three lines Meta documents as
its reasoning models on the Responses API, which is all ``MusePlugin``
speaks (https://dev.meta.ai/docs/models). That drops:

* ``<id>-contributor`` variants: Kōdo reaches contributor mode through the
  account-wide ``meta_contributor_tier`` setting, not as separate picker
  entries. Their presence is recorded as the base model's
  ``contributor_model_id`` hint (an API fact), so the plugin rewrites only
  models that really have a contributor variant.
* ``muse-image-*`` (image generation), ``muse-voice-transcribe-*``
  (speech-to-text on ``/v1/asr``), ``sam-*`` (segmentation) and any other line.
  Any dropped id that is neither a contributor variant nor one of these three
  lines (a new reasoning line, a suffixed variant) is logged as a warning on
  every fetch, since it stays out of the pickers until the rule learns it.

Decisions the rule makes definitively:

* **Previews are kept**: Muse Wonder ("in preview") is listed like any other
  model; Meta bills and rate-limits it like a released one.
* **Versions**: every Meta id is a fixed version (there are no moving
  aliases or dated snapshots); all listed versions are kept, older ones after
  the current lineup.
* **Deprecated / shutdown-dated**: the API has no such signal, so ``fetch``
  never sets ``deprecated``; :meth:`MetaCatalogSource.enrich` sets it for ids
  in :data:`~._catalog_table.DEPRECATED` (empty today: Meta's docs mark no
  model deprecated). A retired model simply drops out of the list.

The API facts kept are the id (also the stand-in name) and ``created`` when
non-zero; display order is :data:`~._catalog_table.DISPLAY_ORDER`, then any
unknown id in the API's order. The list is not paginated today (no
``has_more``; ``limit``/``after`` are ignored), but an OpenAI-style
``has_more`` + ``after=<last id>`` cursor is followed if Meta adds one.

:meth:`MetaCatalogSource.enrich` fills every other field from
:mod:`._catalog_table`; the API reports none of them, so no table value
overrides an API value.
"""

from __future__ import annotations

import dataclasses
import logging
import re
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
    CONTEXT_WINDOWS,
    CONTRIBUTOR_SETTING,
    CONTRIBUTOR_TIER_PREFERENCES,
    DEPRECATED,
    DESCRIPTIONS,
    DISPLAY_NAME,
    DISPLAY_ORDER,
    MAX_OUTPUT_TOKENS,
    MODEL_PREFIX,
    NAMES,
    PRICES,
    RECOMMENDATIONS,
    THINKING_DEFAULTS,
    THINKING_FAMILY,
    TIER_PREFERENCES,
    VENDOR,
    hints_for,
    thinking_tiers_for,
)

__all__ = ["CATALOG_SOURCE", "CONTRIBUTOR_SUFFIX", "MODELS_URL", "MetaCatalogSource"]

#: Meta's model-list endpoint.
MODELS_URL = "https://api.meta.ai/v1/models"

#: The suffix of a model's contributor-mode variant id
#: (https://dev.meta.ai/docs/pricing-rate-limits).
CONTRIBUTOR_SUFFIX = "-contributor"

_DRIVABLE_ID = re.compile(r"^muse-(spark|wonder|ember)-\d+(\.\d+)*$")
#: Ids the filter drops on purpose: contributor variants and the documented
#: non-reasoning lines. Any other dropped id is logged (a new line or variant
#: Kōdo does not show until the filter learns it).
_KNOWN_UNDRIVABLE_ID = re.compile(r"-contributor$|^(muse-image|muse-voice-transcribe|sam)-")

_log = logging.getLogger(__name__)
_MAX_PAGES = 50


class MetaCatalogSource(CloudCatalogSource):
    """Meta's catalog: the Model API's model list plus Kōdo's tables."""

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

    def tier_preferences_for(self, settings: Mapping[str, object]) -> Mapping[str, tuple[str, ...]]:
        """:data:`~._catalog_table.CONTRIBUTOR_TIER_PREFERENCES` while contributor mode is on.

        Args:
            settings (Mapping[str, object]): The effective settings; only
                ``meta_contributor_tier`` is read.

        Returns:
            Mapping[str, tuple[str, ...]]: The contributor-first preferences
            when the toggle is on, else :attr:`tier_preferences`.
        """
        if settings.get(CONTRIBUTOR_SETTING) is True:
            return CONTRIBUTOR_TIER_PREFERENCES
        return TIER_PREFERENCES

    async def fetch(self, api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        """List Meta's drivable models (see the module docstring's filter rule).

        Args:
            api_key (str): Meta Model API key.
            session (aiohttp.ClientSession): The HTTP session to use.

        Returns:
            list[CloudModelInfo]: API facts only, in display order.

        Raises:
            aiohttp.ClientResponseError: On an HTTP error status.
            ValueError: When a response is not a model list, the cursor does
                not advance, or no drivable model is listed.
        """
        entries = await self.__list_all(api_key, session)
        listed = {self.__entry_id(e) for e in entries}
        models: list[CloudModelInfo] = []
        seen: set[str] = set()
        for entry in entries:
            model_id = self.__entry_id(entry)
            if not _DRIVABLE_ID.match(model_id) or model_id in seen:
                continue
            seen.add(model_id)
            contributor = f"{model_id}{CONTRIBUTOR_SUFFIX}"
            created = entry.get("created")
            models.append(
                CloudModelInfo(
                    vendor=VENDOR,
                    model_id=model_id,
                    name=model_id,
                    created=created if isinstance(created, int) and created > 0 else 0,
                    hints={"contributor_model_id": contributor} if contributor in listed else {},
                )
            )
        unknown = [
            i
            for i in listed
            if i and not _DRIVABLE_ID.match(i) and not _KNOWN_UNDRIVABLE_ID.search(i)
        ]
        if unknown:
            _log.warning(
                "Meta lists models the catalog filter does not recognise; not shown: %s",
                ", ".join(sorted(unknown)),
            )
        if not models:
            raise ValueError("Meta's model list holds no drivable model")
        return sorted(models, key=self.__display_rank)

    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill every field the API does not report from the tables.

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model.
        """
        model_id = model.model_id
        tiers = thinking_tiers_for(model_id)
        filled = fill_from_table(
            model,
            recommendation=RECOMMENDATIONS.get(model_id, ""),
            pricing=self.table_pricing(model_id),
            thinking_tiers=tiers,
            thinking_default=THINKING_DEFAULTS.get(model_id, "") if tiers else "",
            hints=hints_for(model_id),
        )
        return dataclasses.replace(
            filled,
            name=filled.name if filled.name != model_id else NAMES.get(model_id, model_id),
            description=filled.description or DESCRIPTIONS.get(model_id, ""),
            context_window=filled.context_window or CONTEXT_WINDOWS.get(model_id, 0),
            max_output_tokens=filled.max_output_tokens or MAX_OUTPUT_TOKENS.get(model_id, 0),
            deprecated=filled.deprecated or model_id in DEPRECATED,
        )

    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price *model_id* by its exact row in :data:`~._catalog_table.PRICES`.

        Args:
            model_id (str): Any Meta model id, contributor variants included.

        Returns:
            CloudPricing | None: The row's price, else ``None``.
        """
        return PRICES.get(model_id)

    @staticmethod
    async def __list_all(api_key: str, session: aiohttp.ClientSession) -> list[dict[str, object]]:
        """Every model object, following the list cursor while ``has_more``."""
        headers = {"Authorization": f"Bearer {api_key}"}
        entries: list[dict[str, object]] = []
        after = ""
        for _ in range(_MAX_PAGES):
            params = {"after": after} if after else None
            async with session.get(MODELS_URL, headers=headers, params=params) as resp:
                resp.raise_for_status()
                body: object = await resp.json(content_type=None)
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                raise ValueError("Meta's model list response has no 'data' list")
            page = [
                cast(dict[str, object], e)
                for e in cast(list[object], body["data"])
                if isinstance(e, dict)
            ]
            entries.extend(page)
            if body.get("has_more") is not True or not page:
                return entries
            last = MetaCatalogSource.__entry_id(page[-1])
            if not last or last == after:
                raise ValueError("Meta's model list cursor did not advance")
            after = last
        raise ValueError(f"Meta's model list did not end within {_MAX_PAGES} pages")

    @staticmethod
    def __entry_id(entry: dict[str, object]) -> str:
        raw = entry.get("id")
        return raw.strip() if isinstance(raw, str) else ""

    @staticmethod
    def __display_rank(model: CloudModelInfo) -> int:
        try:
            return DISPLAY_ORDER.index(model.model_id)
        except ValueError:
            return len(DISPLAY_ORDER)


#: The instance ``kodo.llms.cloud_catalog.catalog_source("meta")`` returns.
CATALOG_SOURCE = MetaCatalogSource()
