"""Alibaba's live catalog source, its Kōdo tables and the plugin's request shape.

Every test runs against Model Studio responses recorded on 2026-12-13 and
stored, trimmed to 33 ListModels records and stripped of request ids, under
``test/fixtures/alibaba/``:

* ``list_models.json``: ``GET /api/v1/models?service_site=international``
  (one document; the local test server pages it by ``page_no``/``page_size``).
* ``list_models_global.json``: ``GET /api/v1/models?service_site=global``,
  whole (11 records).
* ``compatible_models.json``: ``GET /compatible-mode/v1/models`` for a key
  from an International workspace (one document; the local test server can
  page it by an opaque cursor, as Model Studio does).
* ``chat_usage_cache_hit.json``: the ``usage`` of a streamed chat completion
  whose prompt hit the implicit cache.

No test touches the network: a local aiohttp server plays Model Studio.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from openai.resources.chat.completions import AsyncCompletions
from openai.types.chat import ChatCompletionChunk

from kodo.llms import (
    CloudCatalogView,
    CloudModelInfo,
    Message,
    TurnEnd,
    Usage,
    get_cloud_tier_default,
)
from kodo.llms.alibaba import CATALOG_SOURCE, AlibabaCatalogSource, QwenPlugin
from kodo.llms.cloud_catalog import CloudCatalogStore

_FIXTURES = Path(__file__).parent / "fixtures" / "alibaba"
_KEY = "test-alibaba-key"
_VENDOR = "alibaba"
_TIERS = ("low", "medium", "high", "max")

#: What the filter keeps from the recorded lists: visible models in display
#: order, then the hidden ones: models with a scheduled retirement, and dated
#: snapshots and previews of a kept alias.
_EXPECTED_VISIBLE = (
    "qwen4-max",
    "qwen3.7-plus",
    "qwen3.8-flash",
    "qwen3.8-max",
    "qwen3.8-2.4t-a95b",
    "qwen4-35b-a3b",
    "qwen3.8-27b",
    "qwen3.7-max",
    "qwen3.7-flash",
    "qwen3.6-plus",
    "qwen3.6-flash",
    "qwen3.6-35b-a3b",
    "qwen3.6-27b",
)
_EXPECTED_DEPRECATED = frozenset(
    {
        "qwen3.5-plus",
        "qwen3.5-flash",
        "qwen3.5-397b-a17b",
        "qwen3.5-122b-a10b",
        "qwen3.5-35b-a3b",
        "qwen3.5-27b",
        "qwen3.5-plus-2026-02-15",
        "qwen3.8-max-0902",
        "qwen3.7-max-2026-05-20",
        "qwen3.7-max-preview",
        "qwen3.7-flash-2026-07-15",
    }
)


def _load(name: str) -> dict[str, object]:
    return cast(dict[str, object], json.loads((_FIXTURES / name).read_text(encoding="utf-8")))


def _records(document: Mapping[str, object]) -> list[dict[str, object]]:
    output = cast(dict[str, object], document["output"])
    return cast(list[dict[str, object]], output["models"])


def _record(document: Mapping[str, object], model_id: str) -> dict[str, object]:
    return next(r for r in _records(document) if r["model"] == model_id)


@dataclass
class _ModelStudio:
    """What the local Model Studio serves, and what it was asked."""

    native: dict[str, object] = field(default_factory=lambda: _load("list_models.json"))
    global_scope: dict[str, object] = field(
        default_factory=lambda: _load("list_models_global.json")
    )
    compatible: dict[str, object] = field(default_factory=lambda: _load("compatible_models.json"))
    max_page_size: int = 100
    compatible_page_size: int | None = None
    status: int = 200
    verbatim: dict[str, object] | None = None
    native_pages: list[tuple[str, int]] = field(default_factory=list)
    compatible_cursors: list[str] = field(default_factory=list)
    authorizations: list[str] = field(default_factory=list)


@pytest.fixture
async def studio() -> AsyncIterator[tuple[_ModelStudio, AlibabaCatalogSource]]:
    served = _ModelStudio()

    async def native(request: web.Request) -> web.Response:
        served.authorizations.append(request.headers.get("Authorization", ""))
        if served.status != 200:
            return web.json_response({"code": "InvalidApiKey"}, status=served.status)
        if served.verbatim is not None:
            return web.json_response(served.verbatim)
        site = request.query.get("service_site", "")
        scopes = {"international": served.native, "global": served.global_scope}
        if site not in scopes:
            # Without service_site Model Studio mixes the two scopes' prices.
            return web.json_response({"code": "test: service_site required"}, status=400)
        page_no = int(request.query["page_no"])
        size = min(int(request.query["page_size"]), served.max_page_size)
        served.native_pages.append((site, page_no))
        records = _records(scopes[site])
        output = cast(dict[str, object], scopes[site]["output"])
        page = records[(page_no - 1) * size : page_no * size]
        body = {
            **scopes[site],
            "output": {**output, "page_no": page_no, "page_size": size, "models": page},
        }
        return web.json_response(body)

    async def compatible(request: web.Request) -> web.Response:
        served.authorizations.append(request.headers.get("Authorization", ""))
        size = served.compatible_page_size
        if size is None:
            return web.json_response(served.compatible)
        # Model Studio's cursor is opaque ("model-id-19"), not a model id.
        cursor = request.query.get("after", "model-id--1")
        served.compatible_cursors.append(cursor)
        start = int(cursor.removeprefix("model-id-")) + 1
        data = cast(list[object], served.compatible["data"])
        more = start + size < len(data)
        body = {
            **served.compatible,
            "data": data[start : start + size],
            "has_more": more,
            "last_id": f"model-id-{start + size - 1}" if more else None,
        }
        return web.json_response(body)

    app = web.Application()
    app.router.add_get("/api/v1/models", native)
    app.router.add_get("/compatible-mode/v1/models", compatible)
    server = TestServer(app)
    await server.start_server()
    yield served, AlibabaCatalogSource(f"http://127.0.0.1:{server.port}")
    await server.close()


async def _fetch(source: AlibabaCatalogSource) -> list[CloudModelInfo]:
    async with aiohttp.ClientSession() as session:
        return await source.fetch(_KEY, session)


async def _fetched_view(source: AlibabaCatalogSource, kodo_dir: Path) -> CloudCatalogView:
    CloudCatalogStore(kodo_dir).write(_VENDOR, await _fetch(source), 1.0)
    return CloudCatalogView(_VENDOR, kodo_dir)


# ---------------------------------------------------------------------------
# fetch: filter, order, deprecation, paging
# ---------------------------------------------------------------------------


async def test_fetch_keeps_the_drivable_qwen_models_flagship_first(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    _, source = studio
    models = await _fetch(source)
    visible = tuple(m.model_id for m in models if not m.deprecated)
    deprecated = [m.model_id for m in models if m.deprecated]
    assert visible == _EXPECTED_VISIBLE
    assert set(deprecated) == _EXPECTED_DEPRECATED
    assert [m.model_id for m in models][: len(visible)] == list(visible)


def _variant_of(model_id: str, ids: set[str]) -> bool:
    match = re.search(r"-(?:\d{4}|\d{4}-\d{2}-\d{2}|preview)$", model_id)
    return match is not None and model_id[: match.start()] in ids


async def test_fetch_hides_retiring_models_and_variants_of_a_kept_alias(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    models = await _fetch(source)
    ids = {m.model_id for m in models}
    for model in models:
        record = _record(served.native, model.model_id)
        expected = bool(record["inference_offline_info"]) or _variant_of(model.model_id, ids)
        assert model.deprecated is expected, model.model_id


async def test_every_fetched_model_meets_the_filter_rule(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    compatible_ids = {
        cast(dict[str, object], e)["id"] for e in cast(list[object], served.compatible["data"])
    }
    for model in await _fetch(source):
        record = _record(served.native, model.model_id)
        metadata = cast(dict[str, object], record["inference_metadata"])
        assert record["provider"] == "qwen"
        assert "TG" in cast(list[str], record["capabilities"])
        assert "function-calling" in cast(list[str], record["features"])
        assert metadata["response_modality"] == ["Text"]
        assert model.model_id in compatible_ids


async def test_dated_snapshots_and_previews_of_a_listed_alias_stay_resolvable(
    studio: tuple[_ModelStudio, AlibabaCatalogSource], tmp_path: Path
) -> None:
    served, source = studio
    view = await _fetched_view(source, tmp_path)
    visible = {m.model_id for m in view.models()}
    variants = {
        cast(str, r["model"])
        for r in _records(served.native)
        if r["provider"] == "qwen"
        and _variant_of(cast(str, r["model"]), visible)
        and "function-calling" in cast(list[str], r["features"])
    }
    assert variants, "the fixture must hold at least one snapshot or preview"
    assert not variants & visible
    for model_id in variants:
        model = view.get(model_id)
        assert model is not None, model_id
        assert model.deprecated
        assert model.pricing is not None, model_id


async def test_a_snapshot_whose_alias_is_gone_is_kept(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    fetched = {m.model_id for m in await _fetch(source) if not m.deprecated}
    alias = next(
        a
        for a in sorted(fetched)
        if any(cast(str, r["model"]).startswith(f"{a}-20") for r in _records(served.native))
    )
    snapshots = {
        cast(str, r["model"])
        for r in _records(served.native)
        if cast(str, r["model"]).startswith(f"{alias}-20")
    }
    output = cast(dict[str, object], served.native["output"])
    output["models"] = [r for r in _records(served.native) if r["model"] != alias]
    output["total"] = len(_records(served.native))
    refetched = {m.model_id for m in await _fetch(source) if not m.deprecated}
    assert alias not in refetched
    assert snapshots & refetched


async def test_a_model_with_audio_output_is_dropped(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    target = _EXPECTED_VISIBLE[0]
    record = _record(served.native, target)
    record["inference_metadata"] = {
        "request_modality": ["Text"],
        "response_modality": ["Text", "Audio"],
    }
    assert target not in {m.model_id for m in await _fetch(source)}


async def test_a_model_the_compatible_endpoint_does_not_serve_is_dropped(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    target = _EXPECTED_VISIBLE[0]
    data = cast(list[dict[str, object]], served.compatible["data"])
    served.compatible["data"] = [e for e in data if e["id"] != target]
    assert target not in {m.model_id for m in await _fetch(source)}


async def test_fetch_reads_every_page(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    whole = [m.model_id for m in await _fetch(source)]
    served.max_page_size = 4
    served.native_pages.clear()
    paged = [m.model_id for m in await _fetch(source)]
    assert paged == whole
    for site, document in (("international", served.native), ("global", served.global_scope)):
        pages = [n for s, n in served.native_pages if s == site]
        assert pages == list(range(1, -(-len(_records(document)) // 4) + 1)), site


async def test_fetch_follows_the_compatible_lists_opaque_cursor(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    whole = [m.model_id for m in await _fetch(source)]
    served.compatible_page_size = 20
    paged = [m.model_id for m in await _fetch(source)]
    ids = {cast(dict[str, object], e)["id"] for e in cast(list[object], served.compatible["data"])}
    assert paged == whole
    assert len(served.compatible_cursors) == -(-len(ids) // 20)
    assert not set(served.compatible_cursors) & ids


async def test_fetch_sends_the_key_as_a_bearer_token(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    await _fetch(source)
    assert served.authorizations
    assert set(served.authorizations) == {f"Bearer {_KEY}"}


async def test_fetch_raises_on_an_http_error(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    served.status = 401
    with pytest.raises(aiohttp.ClientResponseError):
        await _fetch(source)


@pytest.mark.parametrize(
    "broken",
    [
        {"output": {"models": []}},
        {"output": {"total": 1, "models": "nope"}},
        {"output": []},
    ],
)
async def test_fetch_raises_on_an_undocumented_list_shape(
    broken: dict[str, object], studio: tuple[_ModelStudio, AlibabaCatalogSource]
) -> None:
    served, source = studio
    served.verbatim = broken
    with pytest.raises(ValueError):
        await _fetch(source)


# ---------------------------------------------------------------------------
# fetch: API facts
# ---------------------------------------------------------------------------


async def test_fetch_takes_name_description_and_limits_from_the_api(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    for model in await _fetch(source):
        record = _record(served.native, model.model_id)
        limits = cast(dict[str, int], record["model_info"])
        assert model.name == record["name"]
        assert model.description == record["description"]
        assert model.context_window == limits["reasoning_max_input_tokens"]
        assert model.max_output_tokens == limits["reasoning_max_output_tokens"]
        assert model.created > 0
        assert model.thinking_tiers == ()
        assert model.recommendation == ""


async def test_fetch_prices_every_input_length_range(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    for model in await _fetch(source):
        ranges = cast(list[dict[str, object]], _record(served.native, model.model_id)["prices"])
        assert model.pricing is not None, model.model_id
        assert model.pricing.source == "api"
        assert len(model.pricing.tiers) == len(ranges), model.model_id
        flat = {
            cast(str, p["type"]): float(cast(str, p["price"]))
            for p in cast(list[dict[str, object]], ranges[0]["prices"])
        }
        base = model.pricing.base
        assert (base.input, base.output, base.cache_write) == (
            flat["input_token"],
            flat["output_token"],
            0.0,
        )
        assert base.cache_read == flat.get("input_token_cache", flat["input_token"])


async def test_a_model_with_thinking_rates_is_billed_at_them(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    """The plugin always sends enable_thinking, so the thinking_* rates are what a call costs."""
    served, source = studio
    target = "qwen-plus"
    record = _record(served.native, target)
    record["features"] = [*_strings_of(record["features"]), "function-calling"]
    ranges = cast(list[dict[str, object]], record["prices"])
    model = next(m for m in await _fetch(source) if m.model_id == target)
    assert model.pricing is not None
    assert len(model.pricing.tiers) == len(ranges)
    for tier, price_range in zip(model.pricing.tiers, ranges, strict=True):
        flat = {
            cast(str, p["type"]): float(cast(str, p["price"]))
            for p in cast(list[dict[str, object]], price_range["prices"])
        }
        assert flat["thinking_output_token"] != flat["output_token"]
        assert (tier.input, tier.output, tier.cache_read) == (
            flat["thinking_input_token"],
            flat["thinking_output_token"],
            flat["thinking_input_token_cache"],
        )


def _strings_of(raw: object) -> list[str]:
    return [item for item in cast(list[object], raw) if isinstance(item, str)]


async def test_a_long_prompt_is_billed_at_its_range_price(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    _, source = studio
    tiered = [m for m in await _fetch(source) if m.pricing and len(m.pricing.tiers) > 1]
    assert tiered, "the fixture must hold a model priced by input length"
    for model in tiered:
        assert model.pricing is not None
        for low, high in zip(model.pricing.tiers, model.pricing.tiers[1:], strict=False):
            at = Usage(high.above_input_tokens, 1000, 0, 0, model.model_id)
            above = Usage(high.above_input_tokens + 1, 1000, 0, 0, model.model_id)
            assert model.pricing.cost(at) == pytest.approx(
                (at.input_tokens * low.input + 1000 * low.output) / 1e6
            )
            assert model.pricing.cost(above) == pytest.approx(
                (above.input_tokens * high.input + 1000 * high.output) / 1e6
            )


def _base_input_price(record: Mapping[str, object]) -> float:
    ranges = cast(list[dict[str, object]], record["prices"])
    prices = cast(list[dict[str, object]], ranges[0]["prices"])
    return float(cast(str, next(p["price"] for p in prices if p["type"] == "input_token")))


async def test_an_international_workspace_pays_international_prices(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    both = {cast(str, r["model"]) for r in _records(served.global_scope)}
    models = {m.model_id: m for m in await _fetch(source)}
    differ = [
        model_id
        for model_id in both & models.keys()
        if _base_input_price(_record(served.native, model_id))
        != _base_input_price(_record(served.global_scope, model_id))
    ]
    assert differ, "the fixture must hold a model the two scopes price differently"
    for model_id in differ:
        pricing = models[model_id].pricing
        assert pricing is not None
        assert pricing.base.input == _base_input_price(_record(served.native, model_id))


async def test_a_global_workspace_pays_global_prices(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    global_ids = {cast(str, r["model"]) for r in _records(served.global_scope)}
    data = cast(list[dict[str, object]], served.compatible["data"])
    served.compatible["data"] = [e for e in data if e["id"] in global_ids]
    models = await _fetch(source)
    assert models
    for model in models:
        assert model.model_id in global_ids
        assert model.pricing is not None
        expected = _base_input_price(_record(served.global_scope, model.model_id))
        assert model.pricing.base.input == expected, model.model_id


async def test_price_ranges_count_k_as_a_thousand_tokens(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    units = {"k": 1_000, "m": 1_000_000}
    checked = 0
    for model in await _fetch(source):
        ranges = cast(list[dict[str, object]], _record(served.native, model.model_id)["prices"])
        assert model.pricing is not None
        for tier, price_range in zip(model.pricing.tiers[1:], ranges[1:], strict=True):
            bound = re.match(r"(\d+)([km])<", cast(str, price_range["range_name"]))
            assert bound is not None, price_range["range_name"]
            assert tier.above_input_tokens == int(bound.group(1)) * units[bound.group(2)]
            checked += 1
    assert checked, "the fixture must hold a model priced by input length"


async def test_an_unreadable_price_list_leaves_the_model_unpriced(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    target = _EXPECTED_VISIBLE[0]
    record = _record(served.native, target)
    broken = copy.deepcopy(cast(list[dict[str, object]], record["prices"]))
    broken[0]["range_name"] = "per call"
    record["prices"] = broken
    model = next(m for m in await _fetch(source) if m.model_id == target)
    assert model.pricing is None


# ---------------------------------------------------------------------------
# enrich and table pricing
# ---------------------------------------------------------------------------


async def test_enrich_keeps_every_api_fact(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    _, source = studio
    for model in await _fetch(source):
        enriched = source.enrich(model)
        assert enriched.name == model.name
        assert enriched.description == model.description
        assert enriched.context_window == model.context_window
        assert enriched.max_output_tokens == model.max_output_tokens
        assert enriched.pricing == model.pricing
        assert enriched.deprecated is model.deprecated


async def test_enrich_fills_a_recommendation_for_every_visible_model(
    studio: tuple[_ModelStudio, AlibabaCatalogSource], tmp_path: Path
) -> None:
    _, source = studio
    view = await _fetched_view(source, tmp_path)
    assert view.models()
    for model in view.models():
        assert model.recommendation, model.model_id


async def test_enrich_fills_a_missing_api_price_from_the_table(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    served, source = studio
    table_priced = [
        m.model_id for m in await _fetch(source) if source.table_pricing(m.model_id) is not None
    ]
    assert table_priced, "the fixture must hold a model the table also prices"
    for model_id in table_priced:
        _record(served.native, model_id)["prices"] = []
    for model in await _fetch(source):
        if model.model_id in table_priced:
            assert model.pricing is None
            assert source.enrich(model).pricing == source.table_pricing(model.model_id)


async def test_ids_the_api_no_longer_lists_keep_a_table_price(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
) -> None:
    _, source = studio
    # Kōdo's former Alibaba models with a vendor-cited price, named by old
    # session logs.
    former = ("qwen3.8-max", "qwen3.8-flash")
    for model_id in former:
        pricing = source.table_pricing(model_id)
        assert pricing is not None, model_id
        assert pricing.source == "table"
    assert source.table_pricing("not-a-qwen-id") is None


# ---------------------------------------------------------------------------
# Tier preferences (D2) and the thinking family
# ---------------------------------------------------------------------------


async def test_each_tier_default_is_its_first_preference_in_the_recorded_catalog(
    studio: tuple[_ModelStudio, AlibabaCatalogSource], tmp_path: Path
) -> None:
    _, source = studio
    view = await _fetched_view(source, tmp_path)
    visible = {m.model_id for m in view.models()}
    for tier in _TIERS:
        preferences = source.tier_preferences[tier]
        assert preferences[0] in visible, tier
        assert get_cloud_tier_default(_VENDOR, tier, tmp_path) == preferences[0]


async def test_a_tier_falls_back_down_its_preference_list(
    studio: tuple[_ModelStudio, AlibabaCatalogSource], tmp_path: Path
) -> None:
    _, source = studio
    for tier in _TIERS:
        preferences = source.tier_preferences[tier]
        assert len(preferences) > 1, tier
        models = [m for m in await _fetch(source) if m.model_id != preferences[0]]
        CloudCatalogStore(tmp_path).write(_VENDOR, models, 1.0)
        present = {m.model_id for m in models if not m.deprecated}
        expected = next(p for p in preferences if p in present)
        assert get_cloud_tier_default(_VENDOR, tier, tmp_path) == expected


async def test_the_thinking_vocabulary_is_the_union_of_the_models_tiers(
    studio: tuple[_ModelStudio, AlibabaCatalogSource], tmp_path: Path
) -> None:
    _, source = studio
    family = source.thinking_family
    assert family is not None
    view = await _fetched_view(source, tmp_path)
    used = {t for m in view.models() for t in m.thinking_tiers}
    assert used == set(family.tiers)
    for model in view.models():
        assert list(model.thinking_tiers) == [t for t in family.tiers if t in model.thinking_tiers]
        if model.thinking_tiers:
            assert model.thinking_default in model.thinking_tiers, model.model_id
        else:
            assert model.thinking_default == "", model.model_id


async def test_the_session_default_tier_is_the_flagships_own_default(
    studio: tuple[_ModelStudio, AlibabaCatalogSource], tmp_path: Path
) -> None:
    _, source = studio
    family = source.thinking_family
    assert family is not None
    flagship = (await _fetched_view(source, tmp_path)).models()[0]
    assert flagship.thinking_default == family.default


# ---------------------------------------------------------------------------
# Plugin request shape and usage
# ---------------------------------------------------------------------------


class _Captured(Exception):
    """Raised in place of the SDK call, carrying its keyword arguments."""

    def __init__(self, kwargs: dict[str, object]) -> None:
        super().__init__("captured")
        self.kwargs = kwargs


async def _request(
    view: CloudCatalogView,
    model: str,
    level: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, object]:
    def recorder(*args: object, **kwargs: object) -> object:
        raise _Captured(dict(kwargs))

    monkeypatch.setattr(AsyncCompletions, "create", recorder)
    plugin = QwenPlugin("test-key", view)
    with pytest.raises(_Captured) as captured:
        async for _ in plugin.stream_query(
            stream_id="s",
            model=model,
            system="sys",
            messages=[Message(role="user", content="hi")],
            tools=[],
            cache_breakpoints=[],
            thinking_level=level,
        ):
            pass
    return captured.value.kwargs


async def test_request_shape_follows_each_models_catalog_tiers(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, source = studio
    view = await _fetched_view(source, tmp_path)
    family = source.thinking_family
    assert family is not None
    for model in view.models():
        for level in (*family.tiers, None):
            kwargs = await _request(view, model.model_id, level, monkeypatch)
            body = cast(dict[str, object], kwargs["extra_body"])
            assert body["enable_thinking"] is True
            assert "thinking_budget" not in body
            assert "max_tokens" not in kwargs
            if model.thinking_tiers:
                expected = level if level is not None else family.default
                assert body["reasoning_effort"] == expected, (model.model_id, level)
            else:
                assert "reasoning_effort" not in body, model.model_id


def _usage_chunk(usage: Mapping[str, object]) -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate(
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [],
            "usage": dict(usage),
        }
    )


async def _turn_usage(
    view: CloudCatalogView,
    model: str,
    usage: Mapping[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> Usage:
    async def stream() -> AsyncIterator[ChatCompletionChunk]:
        yield _usage_chunk(usage)

    async def create(*args: object, **kwargs: object) -> AsyncIterator[ChatCompletionChunk]:
        return stream()

    monkeypatch.setattr(AsyncCompletions, "create", create)
    plugin = QwenPlugin("test-key", view)
    events = [
        e
        async for e in plugin.stream_query(
            stream_id="s",
            model=model,
            system="sys",
            messages=[Message(role="user", content="hi")],
            tools=[],
            cache_breakpoints=[],
        )
    ]
    ends = [e for e in events if isinstance(e, TurnEnd)]
    assert len(ends) == 1
    return ends[0].usage


async def test_input_tokens_exclude_the_cached_prompt(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, source = studio
    view = await _fetched_view(source, tmp_path)
    recorded = _load("chat_usage_cache_hit.json")
    details = cast(dict[str, int], recorded["prompt_tokens_details"])
    prompt, cached = cast(int, recorded["prompt_tokens"]), details["cached_tokens"]
    assert 0 < cached < prompt, "the recording must be a partial cache hit"
    model = view.models()[0].model_id
    usage = await _turn_usage(view, model, recorded, monkeypatch)
    assert usage.input_tokens == prompt - cached
    assert usage.cache_read_tokens == cached
    assert usage.output_tokens == recorded["completion_tokens"]


async def test_cached_tokens_are_billed_once(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, source = studio
    view = await _fetched_view(source, tmp_path)
    recorded = _load("chat_usage_cache_hit.json")
    details = cast(dict[str, int], recorded["prompt_tokens_details"])
    prompt, cached = cast(int, recorded["prompt_tokens"]), details["cached_tokens"]
    output = cast(int, recorded["completion_tokens"])
    for info in view.models():
        assert info.pricing is not None
        tier = info.pricing.tier_for(prompt)
        usage = await _turn_usage(view, info.model_id, recorded, monkeypatch)
        once = (
            (prompt - cached) * tier.input + cached * tier.cache_read + output * tier.output
        ) / 1e6
        assert info.pricing.cost(usage) == pytest.approx(once), info.model_id


async def test_input_tokens_never_go_below_zero(
    studio: tuple[_ModelStudio, AlibabaCatalogSource],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, source = studio
    view = await _fetched_view(source, tmp_path)
    usage = await _turn_usage(
        view,
        view.models()[0].model_id,
        {
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "total_tokens": 11,
            "prompt_tokens_details": {"cached_tokens": 12},
        },
        monkeypatch,
    )
    assert usage.input_tokens == 0
    assert usage.cache_read_tokens == 12


def test_the_shipped_source_is_live() -> None:
    assert CATALOG_SOURCE.live is True
    assert CATALOG_SOURCE.vendor == _VENDOR
