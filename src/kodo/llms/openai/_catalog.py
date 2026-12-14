"""The OpenAI model catalog source (doc/CLOUD_CATALOG.md §3).

:meth:`OpenAICatalogSource.fetch` lists ``GET https://api.openai.com/v1/models``
(following ``has_more``/``last_id`` cursors, should OpenAI ever page the list;
today it answers all models in one page and ignores ``limit``). Each model
object carries only ``id``, ``object``, ``created``, ``owned_by`` and
``shutdown_date``: no capability, modality or endpoint field exists, and
``owned_by`` is ``"system"`` for nearly everything. So the drivable set needs
an id pattern; the one API field that decides anything is ``shutdown_date``.

The filter rule (mechanical, applied to every listed model):

1. Keep an id only when it matches
   ``gpt-<major>[.<minor>][-<variant>][-healthcare][-YYYY-MM-DD]`` with
   ``major >= 5`` and ``variant`` one of ``astra``, ``sol``, ``terra``,
   ``luna``, ``pro``, ``codex``, ``mini``, ``nano`` (or absent). GPT-5 is the
   first generation that takes the Responses API ``reasoning`` field the
   plugin always sends; GPT-4.x and GPT-4o do not. ``-pro`` models are
   Responses-only, which is the endpoint the plugin streams from (their docs
   warn a request "may take several minutes"; a live ``gpt-5.5-pro`` stream
   completed on 2026-12-13). ``-healthcare`` ids are the pricing page's
   "Healthcare model configurations" (a live ``gpt-6.2-sol-healthcare`` call
   completed on 2026-12-13). The pattern leaves out ``-search-api``, every
   audio/realtime/live/transcribe/tts/image model, embeddings, moderation and
   the rolling ``chat-latest`` alias. A future variant name stays out until it
   is added here.
2. Previews are excluded: a ``-preview`` suffix does not match the pattern.
3. Dated snapshots are kept next to their alias (both are drivable ids the
   API lists); a snapshot shares its alias's table facts.
4. A model with a non-null ``shutdown_date`` is kept with
   ``deprecated=True`` (doc D1: hidden from pickers, still resolvable).

Display order is flagship first: version descending, then variant (astra,
sol, terra, luna, base, pro, codex, mini, nano), a ``-healthcare`` id right
after its plain counterpart, then the alias before its dated snapshots,
newest snapshot first.

The fetch returns API facts only — ``model_id``, ``created``,
``deprecated``; ``name`` is the id, as the API has none. :meth:`enrich` fills
everything else from :mod:`._catalog_table`; no API value is overridden.
"""

from __future__ import annotations

import dataclasses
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
    DISPLAY_NAME,
    MODEL_PREFIX,
    RECOMMENDATIONS,
    THINKING_FAMILY,
    TIER_PREFERENCES,
    VENDOR,
    facts_for,
    price_for,
)

__all__ = ["CATALOG_SOURCE", "OpenAICatalogSource"]

#: OpenAI's model-list endpoint.
_MODELS_URL = "https://api.openai.com/v1/models"

_DRIVABLE = re.compile(
    r"^gpt-(?P<major>\d+)(?:\.(?P<minor>\d+))?"
    r"(?:-(?P<variant>astra|sol|terra|luna|pro|codex|mini|nano))?"
    r"(?P<healthcare>-healthcare)?"
    r"(?:-(?P<date>\d{4}-\d{2}-\d{2}))?$"
)
_MIN_MAJOR = 5
_VARIANT_ORDER = ("astra", "sol", "terra", "luna", "", "pro", "codex", "mini", "nano")
#: Upper bound on followed cursors — a guard against a server that never
#: stops answering ``has_more: true``.
_MAX_PAGES = 100


_DisplayKey = tuple[int, int, int, int, int, int]


def _display_key(match: re.Match[str]) -> _DisplayKey:
    """Sort key putting the flagship first (see the module docstring)."""
    date = match.group("date")
    return (
        -int(match.group("major")),
        -int(match.group("minor") or 0),
        _VARIANT_ORDER.index(match.group("variant") or ""),
        1 if match.group("healthcare") else 0,
        1 if date else 0,
        -int(date.replace("-", "")) if date else 0,
    )


class OpenAICatalogSource(CloudCatalogSource):
    """OpenAI's catalog: its model-list API plus Kōdo's tables."""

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
        """List OpenAI's models and keep the drivable ones.

        Args:
            api_key (str): The OpenAI API key.
            session (aiohttp.ClientSession): The HTTP session to use.

        Returns:
            list[CloudModelInfo]: API facts only, in display order;
            shutdown-dated models carry ``deprecated=True``.

        Raises:
            aiohttp.ClientResponseError: On an HTTP error status.
            ValueError: When a page is not a model list.
        """
        headers = {"Authorization": f"Bearer {api_key}"}
        kept: list[tuple[_DisplayKey, CloudModelInfo]] = []
        seen: set[str] = set()
        after: str | None = None
        for _ in range(_MAX_PAGES):
            params = {"after": after} if after is not None else None
            async with session.get(_MODELS_URL, headers=headers, params=params) as resp:
                resp.raise_for_status()
                body: object = await resp.json()
            rows, after = self.__parse_page(body)
            for row in rows:
                model = self.__model_from_row(row)
                if model is None or model[1].model_id in seen:
                    continue
                seen.add(model[1].model_id)
                kept.append(model)
            if after is None:
                break
        kept.sort(key=lambda pair: pair[0])
        return [model for _, model in kept]

    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill name, description, limits, price, tiers and blurb from the tables.

        The API provides none of these for OpenAI, so nothing it reported is
        overridden: a field is filled only while it still holds the
        "unknown" value (``name`` equal to the id, ``""``, ``0``, ``None``).

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model.
        """
        facts = facts_for(model.model_id)
        if facts is not None:
            model = dataclasses.replace(
                model,
                name=facts.name if model.name == model.model_id else model.name,
                description=model.description or facts.description,
                context_window=model.context_window or facts.context_window,
                max_output_tokens=model.max_output_tokens or facts.max_output_tokens,
            )
        return fill_from_table(
            model,
            recommendation=RECOMMENDATIONS.get(model.model_id, ""),
            pricing=self.table_pricing(model.model_id),
            thinking_tiers=facts.thinking_tiers if facts is not None else None,
            thinking_default=facts.thinking_default if facts is not None else "",
        )

    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price *model_id* from :data:`~._catalog_table.PRICES`.

        Args:
            model_id (str): An alias id or one of its dated snapshots.

        Returns:
            CloudPricing | None: The table price, else ``None`` (unknown).
        """
        return price_for(model_id)

    @staticmethod
    def __parse_page(body: object) -> tuple[list[dict[str, object]], str | None]:
        """The model rows of one list page and the cursor of the next, if any."""
        if not isinstance(body, dict):
            raise ValueError("OpenAI model list: response is not a JSON object")
        page = cast(dict[str, object], body)
        data = page.get("data")
        if not isinstance(data, list):
            raise ValueError("OpenAI model list: response has no 'data' list")
        rows = [cast(dict[str, object], r) for r in data if isinstance(r, dict)]
        last_id = page.get("last_id")
        if page.get("has_more") is True:
            if not isinstance(last_id, str) or not last_id:
                raise ValueError("OpenAI model list: has_more without a last_id cursor")
            return rows, last_id
        return rows, None

    @staticmethod
    def __model_from_row(
        row: dict[str, object],
    ) -> tuple[_DisplayKey, CloudModelInfo] | None:
        """One list row as ``(display key, model)``, or ``None`` when not drivable."""
        model_id = row.get("id")
        if not isinstance(model_id, str):
            return None
        match = _DRIVABLE.match(model_id)
        if match is None or int(match.group("major")) < _MIN_MAJOR:
            return None
        created = row.get("created")
        model = CloudModelInfo(
            vendor=VENDOR,
            model_id=model_id,
            name=model_id,
            created=created if isinstance(created, int) and not isinstance(created, bool) else 0,
            deprecated=row.get("shutdown_date") is not None,
        )
        return _display_key(match), model


#: The instance ``kodo.llms.cloud_catalog.catalog_source("openai")`` returns.
CATALOG_SOURCE = OpenAICatalogSource()
