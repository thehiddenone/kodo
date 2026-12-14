"""The Alibaba model catalog source (doc/CLOUD_CATALOG.md §3).

:meth:`AlibabaCatalogSource.fetch` asks Alibaba Cloud Model Studio which models
exist, with these requests on the international (Singapore) host:

* ``GET /compatible-mode/v1/models``, the OpenAI-compatible list the plugin's
  endpoint serves to this key (paged by the opaque ``last_id`` cursor, sent
  back as ``after``, while ``has_more``). It gives ``created``.
* ``GET /api/v1/models`` (Model Studio ListModels) once per Singapore
  deployment scope, ``service_site=international`` and
  ``service_site=global``, each paged by ``page_no`` until ``output.total``
  records are read or a page comes back empty. Each record carries the
  model's id, name, description, provider, ``capabilities``, ``features``,
  output modality, ``model_info`` limits, ``prices`` and
  ``inference_offline_info``.

**Deployment scope.** A Singapore workspace runs in one of two scopes,
International or Global, and a model offered in both has a different price in
each (qwen4-max: International 1.5/4.5, Global 1.413/4.24). ListModels without
``service_site`` mixes them: the Global row for a model the Global scope
offers, else the International one. So Kōdo asks for each scope and uses one
list whole: the Global list when every id the key's compatible-mode list
shares with the International list is also in the Global list (the key's
workspace offers nothing International-only), else the International list.
A key from an International workspace is served 93 International-only
models (2026-12-13), so it gets International prices throughout.

**Filter rule.** A ListModels record is kept when all of these hold:

1. ``provider == "qwen"``. Third-party models Model Studio hosts (DeepSeek,
   GLM, Kimi, ...) take other ``reasoning_effort`` scales, and Kōdo drives
   DeepSeek and Kimi through their own vendors.
2. ``"TG"`` (text generation) is in ``capabilities``.
3. ``"function-calling"`` is in ``features``: Kōdo's agents need tools.
4. ``inference_metadata.response_modality == ["Text"]``: no audio output.
5. Its id is in the compatible-mode list, so the plugin's endpoint serves it.

A kept record is returned with ``deprecated=True`` (doc D1: hidden from
pickers, still resolvable by id and priced) when either holds:

* its ``inference_offline_info`` is non-empty (the vendor's "estimated
  deprecation time");
* it is a variant of another kept id: an id of the form ``<kept id>-<MMDD>``,
  ``<kept id>-<YYYY-MM-DD>`` or ``<kept id>-preview``, which pins or previews
  an alias that is listed too, so a picker would show it twice. No API field
  marks a snapshot (``equivalent_snapshot`` points alias -> snapshot for some
  aliases only), so this one rule reads the id. A snapshot or preview whose
  alias is gone stays visible.

Kōdo does not filter on ``"Reasoning"`` in ``capabilities``: the thinking-only
qwen3.8-2.4t-a95b lacks it.

**Fields.** ``name`` and ``description`` are the API's. ``context_window`` is
``model_info.reasoning_max_input_tokens`` (falling back to
``max_input_tokens``, then ``context_window``) and ``max_output_tokens`` is
``reasoning_max_output_tokens`` (falling back to ``max_output_tokens``),
because the plugin always sends ``enable_thinking``. ``pricing`` comes from
``prices`` (see :func:`_pricing`). ``created`` is the compatible-mode list's.

**Order.** Visible models first, then deprecated ones; within each, the
order of :data:`~._catalog_table.DISPLAY_ORDER`, then unlisted ids newest
first.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import cast

import aiohttp

from kodo.llms.cloud_catalog import (
    CloudCatalogSource,
    CloudModelInfo,
    CloudPriceTier,
    CloudPricing,
    CloudThinkingFamily,
    fill_from_table,
    price_by_prefix,
)

from ._catalog_table import (
    DISPLAY_NAME,
    DISPLAY_ORDER,
    MODEL_PREFIX,
    PRICES,
    RECOMMENDATIONS,
    THINKING_FAMILY,
    TIER_PREFERENCES,
    VENDOR,
    thinking_default_for,
    thinking_tiers_for,
)

__all__ = ["CATALOG_SOURCE", "AlibabaCatalogSource"]

#: Model Studio's international (Singapore) host, the one the plugin calls.
_DEFAULT_HOST = "https://dashscope-intl.aliyuncs.com"

_NATIVE_LIST_PATH = "/api/v1/models"
_COMPATIBLE_LIST_PATH = "/compatible-mode/v1/models"
#: ListModels' ``service_site`` values of the two Singapore deployment scopes.
_INTERNATIONAL = "international"
_GLOBAL = "global"
#: ListModels' largest accepted ``page_size`` (500 is rejected with
#: "page_size exceeds the length limit").
_PAGE_SIZE = 100
#: Upper bound on pages per list, so a server that never ends paging fails
#: the fetch instead of looping.
_MAX_PAGES = 50

_PROVIDER = "qwen"
_TEXT_GENERATION = "TG"
_FUNCTION_CALLING = "function-calling"
_TEXT_ONLY = ["Text"]
_VARIANT_SUFFIX = re.compile(r"-(?:\d{4}|\d{4}-\d{2}-\d{2}|preview)$")

_TOKEN_UNIT = "Per 1M tokens"
#: ``time_band`` values of a flat (not time-of-day) price.
_FLAT_BANDS = (None, "standard")
#: ``range_name`` lower bound: ``"32k<Input<=256k"`` -> 32,000. The vendor's
#: pricing page: "In billing ranges, K indicates 1,000 and M indicates
#: 1,000,000."
# source: https://www.alibabacloud.com/help/en/model-studio/model-pricing, 2026-12-13
_RANGE_LOWER_BOUND = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*<")
_RANGE_UNITS = {"": 1, "k": 1_000, "m": 1_000_000}


class AlibabaCatalogSource(CloudCatalogSource):
    """Alibaba's catalog: Model Studio's model lists plus Kōdo's tables."""

    __host: str

    def __init__(self, host: str = _DEFAULT_HOST) -> None:
        """Bind the source to a Model Studio host.

        Args:
            host (str): Scheme and host the two list endpoints live under.
        """
        self.__host = host.rstrip("/")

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
        """List the Qwen models Kōdo can drive, by the module's filter rule.

        Args:
            api_key (str): A Model Studio (DashScope) API key.
            session (aiohttp.ClientSession): The HTTP session to use.

        Returns:
            list[CloudModelInfo]: API facts only, in display order; deprecated
            models included with ``deprecated=True``.

        Raises:
            aiohttp.ClientResponseError: A list endpoint answered with an HTTP error.
            ValueError: A list response is not the documented shape.
        """
        headers = {"Authorization": f"Bearer {api_key}"}
        created = await self.__compatible_models(session, headers)
        international = await self.__native_models(session, headers, _INTERNATIONAL)
        global_scope = await self.__native_models(session, headers, _GLOBAL)
        records = (
            global_scope
            if _global_workspace(created, international, global_scope)
            else international
        )
        kept = {
            cast(str, record["model"]): record for record in records if _drivable(record, created)
        }
        models = [
            _model_info(record, created[model_id], variant=_is_variant(model_id, kept))
            for model_id, record in kept.items()
        ]
        return sorted(models, key=_display_key)

    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill recommendation, thinking tiers and (when the API gave none) price.

        Every API value wins; no table value overrides one.

        Args:
            model (CloudModelInfo): One model as :meth:`fetch` returned it.

        Returns:
            CloudModelInfo: The completed model.
        """
        return fill_from_table(
            model,
            recommendation=RECOMMENDATIONS.get(model.model_id, ""),
            pricing=self.table_pricing(model.model_id),
            thinking_tiers=thinking_tiers_for(model.model_id),
            thinking_default=thinking_default_for(model.model_id),
        )

    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price *model_id* by :data:`~._catalog_table.PRICES`' prefix rules.

        Args:
            model_id (str): Any model id of this vendor.

        Returns:
            CloudPricing | None: The first matching rule's price, else ``None``.
        """
        return price_by_prefix(model_id, PRICES)

    async def __native_models(
        self, session: aiohttp.ClientSession, headers: Mapping[str, str], service_site: str
    ) -> list[dict[str, object]]:
        records: list[dict[str, object]] = []
        seen = 0
        for page_no in range(1, _MAX_PAGES + 1):
            body = await _get_json(
                session,
                self.__host + _NATIVE_LIST_PATH,
                headers,
                {
                    "page_no": str(page_no),
                    "page_size": str(_PAGE_SIZE),
                    "service_site": service_site,
                },
            )
            output = _object(body.get("output"), "output")
            total = output.get("total")
            page = output.get("models")
            if not isinstance(total, int) or not isinstance(page, list):
                raise ValueError("ListModels response lacks output.total or output.models")
            records.extend(
                cast(dict[str, object], r)
                for r in page
                if isinstance(r, dict) and isinstance(r.get("model"), str)
            )
            seen += len(page)
            if not page or seen >= total:
                return records
        raise ValueError(f"ListModels paging did not end within {_MAX_PAGES} pages")

    async def __compatible_models(
        self, session: aiohttp.ClientSession, headers: Mapping[str, str]
    ) -> dict[str, int]:
        created: dict[str, int] = {}
        params: dict[str, str] = {}
        for _ in range(_MAX_PAGES):
            body = await _get_json(session, self.__host + _COMPATIBLE_LIST_PATH, headers, params)
            data = body.get("data")
            if not isinstance(data, list):
                raise ValueError("compatible-mode model list lacks data")
            for raw in data:
                if isinstance(raw, dict):
                    entry = cast(dict[str, object], raw)
                    model_id = entry.get("id")
                    stamp = entry.get("created")
                    if isinstance(model_id, str):
                        created[model_id] = stamp if isinstance(stamp, int) else 0
            last_id = body.get("last_id")
            if body.get("has_more") is not True or not isinstance(last_id, str):
                return created
            params = {"after": last_id}
        raise ValueError(f"compatible-mode paging did not end within {_MAX_PAGES} pages")


async def _get_json(
    session: aiohttp.ClientSession,
    url: str,
    headers: Mapping[str, str],
    params: Mapping[str, str],
) -> dict[str, object]:
    """GET *url* and decode its JSON object body; raise on HTTP error or non-object."""
    async with session.get(url, headers=dict(headers), params=dict(params)) as response:
        response.raise_for_status()
        body: object = await response.json(content_type=None)
    return _object(body, url)


def _object(raw: object, what: str) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError(f"{what}: expected a JSON object")
    return cast(dict[str, object], raw)


def _strings(raw: object) -> list[str]:
    return [s for s in raw if isinstance(s, str)] if isinstance(raw, list) else []


def _drivable(record: Mapping[str, object], callable_ids: Mapping[str, int]) -> bool:
    """The module's filter rule."""
    metadata = record.get("inference_metadata")
    modality = (
        _strings(cast(dict[str, object], metadata).get("response_modality"))
        if isinstance(metadata, dict)
        else []
    )
    return (
        record.get("provider") == _PROVIDER
        and _TEXT_GENERATION in _strings(record.get("capabilities"))
        and _FUNCTION_CALLING in _strings(record.get("features"))
        and modality == _TEXT_ONLY
        and record.get("model") in callable_ids
    )


def _global_workspace(
    callable_ids: Mapping[str, int],
    international: list[dict[str, object]],
    global_scope: list[dict[str, object]],
) -> bool:
    """Whether the key's workspace runs in the Global scope (module docstring)."""
    global_ids = {record["model"] for record in global_scope}
    served = {record["model"] for record in international} & callable_ids.keys()
    return bool(served) and served <= global_ids


def _is_variant(model_id: str, kept: Mapping[str, object]) -> bool:
    """A dated snapshot or preview of another kept id."""
    match = _VARIANT_SUFFIX.search(model_id)
    return match is not None and model_id[: match.start()] in kept


def _positive_int(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def _model_info(record: Mapping[str, object], created: int, *, variant: bool) -> CloudModelInfo:
    model_id = cast(str, record["model"])
    raw_info = record.get("model_info")
    limits = cast(dict[str, object], raw_info) if isinstance(raw_info, dict) else {}
    name = record.get("name")
    description = record.get("description")
    return CloudModelInfo(
        vendor=VENDOR,
        model_id=model_id,
        name=name if isinstance(name, str) and name else model_id,
        description=description if isinstance(description, str) else "",
        context_window=(
            _positive_int(limits.get("reasoning_max_input_tokens"))
            or _positive_int(limits.get("max_input_tokens"))
            or _positive_int(limits.get("context_window"))
        ),
        max_output_tokens=(
            _positive_int(limits.get("reasoning_max_output_tokens"))
            or _positive_int(limits.get("max_output_tokens"))
        ),
        pricing=_pricing(record.get("prices")),
        created=created,
        deprecated=variant or bool(record.get("inference_offline_info")),
    )


def _range_lower_bound(range_name: str) -> int | None:
    """``range_name``'s lower token bound: ``0`` for ``"Default"``/``"Input<=..."``."""
    if range_name == "Default" or range_name.lstrip().lower().startswith("input"):
        return 0
    match = _RANGE_LOWER_BOUND.match(range_name)
    if match is None:
        return None
    return int(float(match.group(1)) * _RANGE_UNITS[match.group(2).lower()])


def _pricing(raw: object) -> CloudPricing | None:
    """A model's API price list as tiers, or ``None`` when it cannot be read whole.

    Each ``prices[]`` range becomes a :class:`CloudPriceTier` above its
    ``range_name``'s lower bound. Within a range, only flat ``"Per 1M tokens"``
    entries count: ``input_token`` -> input, ``output_token`` -> output,
    ``input_token_cache`` (the implicit cache hit) -> cache_read, falling back
    to the input price where the model lists no implicit-cache price. Where a
    range also lists the ``thinking_``-prefixed entry of a kind, that rate
    wins: the plugin always sends ``enable_thinking``, so a call is billed at
    the thinking rates.
    cache_write is ``0.0``: Kōdo never creates explicit caches, and the
    implicit cache bills no creation. A range with no input or output price,
    or a ``range_name`` Kōdo cannot read, leaves the whole model unpriced, so
    a half-read price list never prices a call wrongly.
    """
    if not isinstance(raw, list) or not raw:
        return None
    tiers: list[CloudPriceTier] = []
    for raw_range in raw:
        if not isinstance(raw_range, dict):
            return None
        price_range = cast(dict[str, object], raw_range)
        range_name = price_range.get("range_name")
        lower = _range_lower_bound(range_name) if isinstance(range_name, str) else None
        if lower is None:
            return None
        rates: dict[str, float] = {}
        raw_prices = price_range.get("prices")
        for raw_price in raw_prices if isinstance(raw_prices, list) else []:
            if not isinstance(raw_price, dict):
                continue
            price = cast(dict[str, object], raw_price)
            if price.get("price_unit") != _TOKEN_UNIT or price.get("time_band") not in _FLAT_BANDS:
                continue
            kind, value = price.get("type"), price.get("price")
            try:
                if isinstance(kind, str) and isinstance(value, str | int | float):
                    rates[kind] = float(value)
            except ValueError:
                return None
        # The plugin always sends enable_thinking=True, so a range that also
        # lists thinking_* rates bills those (qwen-plus: output 1.2 vs 4).
        rates.update(
            {
                kind.removeprefix("thinking_"): rate
                for kind, rate in rates.items()
                if kind.startswith("thinking_")
            }
        )
        if "input_token" not in rates or "output_token" not in rates:
            return None
        tiers.append(
            CloudPriceTier(
                above_input_tokens=lower,
                input=rates["input_token"],
                output=rates["output_token"],
                cache_write=0.0,
                cache_read=rates.get("input_token_cache", rates["input_token"]),
            )
        )
    tiers.sort(key=lambda t: t.above_input_tokens)
    if tiers[0].above_input_tokens != 0:
        return None
    return CloudPricing(tiers=tuple(tiers), source="api")


def _display_key(model: CloudModelInfo) -> tuple[bool, int, int, str]:
    rank = DISPLAY_ORDER.index(model.model_id) if model.model_id in DISPLAY_ORDER else None
    return (
        model.deprecated,
        rank if rank is not None else len(DISPLAY_ORDER),
        0 if rank is not None else -model.created,
        model.model_id,
    )


#: The instance ``kodo.llms.cloud_catalog.catalog_source("alibaba")`` returns.
CATALOG_SOURCE = AlibabaCatalogSource()
