"""Behavior tests for Kimi's fetched model catalog and the plugin's catalog-driven requests.

The fetch runs against a local stand-in for Moonshot's ``GET /v1/models``
serving the response recorded on 2026-12-13 (test/fixtures/kimi/), never the
real API. Model sets are read off that recording and the source's own
registry properties; the only vendor facts stated here are the ones the
vendor's pages define (its deprecated-model table and its price list).
"""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from openai.resources.chat.completions import AsyncCompletions
from openai.types.chat import ChatCompletionChunk

from kodo.llms import Message, TurnEnd, Usage, get_cloud_tier_default
from kodo.llms.cloud_catalog import (
    CloudCatalogStore,
    CloudCatalogView,
    CloudModelInfo,
    CloudPriceTier,
    CloudPricing,
    clamp_thinking_tier,
)
from kodo.llms.kimi import CATALOG_SOURCE, DEFAULT_OUTPUT_TOKENS, KimiCatalogSource, KimiPlugin

_FIXTURES = Path(__file__).parent / "fixtures" / "kimi"
_KEY = "sk-kimi-test-key"
_VENDOR = CATALOG_SOURCE.vendor

#: The vendor's "Deprecated Models" table (https://platform.kimi.ai/docs/models)
#: entries that the 2026-12-13 recording still lists.
_RECORDED_DEPRECATED = frozenset({"kimi-k2.7-code", "kimi-k2.7-code-highspeed", "kimi-k2.6"})


def _fixture(name: str) -> dict[str, object]:
    return cast(dict[str, object], json.loads((_FIXTURES / name).read_text(encoding="utf-8")))


def _recorded_entries() -> list[dict[str, object]]:
    return cast(list[dict[str, object]], _fixture("models_list.json")["data"])


def _recorded_ids() -> set[str]:
    return {cast(str, e["id"]) for e in _recorded_entries()}


class _FakeMoonshot:
    """A local ``GET /v1/models`` serving fixed pages, chained by ``after``."""

    __pages: list[dict[str, object]]
    __key: str
    __queries: list[dict[str, str]]

    def __init__(self, pages: list[dict[str, object]], key: str = _KEY) -> None:
        """Serve *pages* in order to a caller holding *key*.

        Args:
            pages (list[dict[str, object]]): Response bodies; page ``n + 1`` is
                served for ``after=<last id of page n>``.
            key (str): The only key the server accepts.
        """
        self.__pages = pages
        self.__key = key
        self.__queries = []

    @property
    def queries(self) -> list[dict[str, str]]:
        """The query parameters of every request served, in order."""
        return self.__queries

    def app(self) -> web.Application:
        """The aiohttp application.

        Returns:
            web.Application: Routes ``GET /v1/models``.
        """
        app = web.Application()
        app.router.add_get("/v1/models", self.__handle)
        return app

    async def __handle(self, request: web.Request) -> web.Response:
        self.__queries.append(dict(request.query))
        if request.headers.get("Authorization") != f"Bearer {self.__key}":
            return web.json_response(
                {"error": {"type": "invalid_authentication_error"}}, status=401
            )
        after = request.query.get("after")
        index = 0
        if after is not None:
            lasts = [cast(list[dict[str, object]], p["data"])[-1]["id"] for p in self.__pages]
            index = lasts.index(after) + 1
        return web.json_response(self.__pages[index])


async def _fetch_pages(
    pages: list[dict[str, object]], key: str = _KEY
) -> tuple[list[CloudModelInfo], list[dict[str, str]]]:
    server = _FakeMoonshot(pages)
    async with TestServer(server.app()) as test_server, aiohttp.ClientSession() as session:
        source = KimiCatalogSource(base_url=str(test_server.make_url("/v1")))
        models = await source.fetch(key, session)
    return models, server.queries


async def _fetch_recorded() -> list[CloudModelInfo]:
    models, _ = await _fetch_pages([_fixture("models_list.json")])
    return models


def _with(entry: dict[str, object], **changes: object) -> dict[str, object]:
    changed = copy.deepcopy(entry)
    changed.update(changes)
    return changed


# ---------------------------------------------------------------------------
# fetch: parsing, filter, deprecation, order, pagination, failures
# ---------------------------------------------------------------------------


async def test_fetch_keeps_exactly_the_models_that_reason_and_write_text() -> None:
    template = _recorded_entries()[0]
    rejects = [
        _with(template, id="x-embedding", modalities={"input": ["text"], "output": ["embedding"]}),
        _with(template, id="x-no-reasoning", supports_reasoning=False),
        {k: v for k, v in _with(template, id="x-no-modalities").items() if k != "modalities"},
    ]
    page = {"object": "list", "data": [*_recorded_entries(), *rejects]}
    models, queries = await _fetch_pages([page])
    assert {m.model_id for m in models} == _recorded_ids()
    assert len(queries) == 1  # one page, no has_more: no second request


async def test_fetch_keeps_the_apis_context_window_and_effort_tiers() -> None:
    by_id = {m.model_id: m for m in await _fetch_recorded()}
    for entry in _recorded_entries():
        model = by_id[cast(str, entry["id"])]
        efforts = cast(Mapping[str, object], entry.get("reasoning_efforts", {}))
        reserve = DEFAULT_OUTPUT_TOKENS.get(model.model_id, 0)
        assert model.context_window == cast(int, entry["context_length"]) - reserve
        assert model.thinking_tiers == tuple(cast(list[str], efforts.get("valid_efforts", [])))
        assert model.thinking_default == efforts.get("default_effort", "")


async def test_the_input_budget_leaves_room_for_the_default_completion() -> None:
    """The window is shared by prompt and completion; the stored budget is the prompt's share."""
    by_id = {m.model_id: m for m in await _fetch_recorded()}
    reserved = [model_id for model_id in DEFAULT_OUTPUT_TOKENS if model_id in by_id]
    assert reserved, "the recorded list holds no model with a documented default completion"
    for entry in _recorded_entries():
        model_id = cast(str, entry["id"])
        if model_id in reserved:
            window = cast(int, entry["context_length"])
            assert by_id[model_id].context_window + DEFAULT_OUTPUT_TOKENS[model_id] == window
            assert by_id[model_id].context_window < window


async def test_fetch_returns_api_facts_only() -> None:
    for model in await _fetch_recorded():
        assert model.vendor == _VENDOR
        assert model.name == model.model_id
        assert (model.description, model.recommendation) == ("", "")
        assert model.pricing is None and model.max_output_tokens == 0
        assert model.created == 0  # the API stamps the call time, not a release date


async def test_fetch_flags_the_vendors_deprecated_models() -> None:
    models = await _fetch_recorded()
    assert {m.model_id for m in models if m.deprecated} == _RECORDED_DEPRECATED & _recorded_ids()


async def test_fetch_order_does_not_follow_the_apis_order() -> None:
    page = _fixture("models_list.json")
    reversed_page = {**page, "data": list(reversed(_recorded_entries()))}
    forward = [m.model_id for m in await _fetch_recorded()]
    backward = [m.model_id for m in (await _fetch_pages([reversed_page]))[0]]
    assert forward == backward


async def test_fetch_lists_current_models_first_then_unknown_ones_then_deprecated() -> None:
    unknown = _with(_recorded_entries()[0], id="kimi-zz-unknown")
    page = {"object": "list", "data": [unknown, *_recorded_entries()]}
    models, _ = await _fetch_pages([page])
    flags = [(m.deprecated, m.model_id == "kimi-zz-unknown") for m in models]
    visible_known = [f for f in flags if f == (False, False)]
    assert flags[: len(visible_known)] == visible_known
    assert flags[len(visible_known)] == (False, True)
    assert all(deprecated for deprecated, _ in flags[len(visible_known) + 1 :])


async def test_fetch_follows_every_page() -> None:
    entries = _recorded_entries()
    chunks = [entries[i : i + 2] for i in range(0, len(entries), 2)]
    pages: list[dict[str, object]] = [
        {"object": "list", "data": chunk, "has_more": i < len(chunks) - 1}
        for i, chunk in enumerate(chunks)
    ]
    models, queries = await _fetch_pages(pages)
    assert {m.model_id for m in models} == _recorded_ids()
    assert [q.get("after") for q in queries] == [None, *(c[-1]["id"] for c in chunks[:-1])]


async def test_fetch_raises_when_the_key_is_rejected() -> None:
    with pytest.raises(aiohttp.ClientResponseError):
        await _fetch_pages([_fixture("models_list.json")], key="wrong-key")


async def test_fetch_raises_on_a_response_without_a_model_list() -> None:
    with pytest.raises(ValueError):
        await _fetch_pages([{"object": "list"}])


async def test_fetch_raises_when_the_list_never_ends() -> None:
    template = _recorded_entries()[0]
    pages: list[dict[str, object]] = [
        {"object": "list", "data": [_with(template, id=f"kimi-page-{i}")], "has_more": True}
        for i in range(200)
    ]
    with pytest.raises(ValueError):
        await _fetch_pages(pages)


# ---------------------------------------------------------------------------
# enrich: API wins, tables fill
# ---------------------------------------------------------------------------


async def test_enrich_completes_every_current_model() -> None:
    for model in await _fetch_recorded():
        if model.deprecated:
            continue
        enriched = CATALOG_SOURCE.enrich(model)
        assert enriched.name != model.model_id, model.model_id
        assert enriched.description and enriched.recommendation, model.model_id
        assert enriched.pricing is not None and enriched.pricing.source == "table"


async def test_enrich_keeps_every_value_the_api_reported() -> None:
    api_price = CloudPricing(tiers=(CloudPriceTier(0, 9.0, 9.0, 9.0, 9.0),), source="api")
    for model in await _fetch_recorded():
        reported = dataclasses.replace(
            model,
            name="API name",
            description="API description",
            recommendation="API blurb",
            max_output_tokens=7,
            pricing=api_price,
        )
        enriched = CATALOG_SOURCE.enrich(reported)
        assert (enriched.name, enriched.description, enriched.recommendation) == (
            "API name",
            "API description",
            "API blurb",
        )
        assert enriched.max_output_tokens == 7 and enriched.pricing == api_price
        assert enriched.thinking_tiers == model.thinking_tiers
        assert enriched.thinking_default == model.thinking_default
        assert enriched.context_window == model.context_window


@pytest.mark.parametrize("model_id", sorted(_RECORDED_DEPRECATED))
def test_enrich_marks_a_deprecated_id_in_an_older_cache(model_id: str) -> None:
    cached = CloudModelInfo(vendor=_VENDOR, model_id=model_id, name=model_id)
    assert CATALOG_SOURCE.enrich(cached).deprecated


async def test_enrich_is_idempotent() -> None:
    for model in await _fetch_recorded():
        once = CATALOG_SOURCE.enrich(model)
        assert CATALOG_SOURCE.enrich(once) == once


# ---------------------------------------------------------------------------
# pricing
# ---------------------------------------------------------------------------

# https://platform.kimi.ai/docs/pricing/chat, 2026-12-13: Input, Output,
# "5m writes" (K3 series; the K2 table has no write column), Cached Input.
_VENDOR_PRICE_LIST = [
    ("kimi-k3.1-pro", 2.00, 10.00, 2.00, 0.20),
    ("kimi-k3.1-pro-highspeed", 4.00, 20.00, 4.00, 0.20),
    ("kimi-k3", 3.00, 15.00, 3.00, 0.30),
    ("kimi-k2.7-code", 0.95, 4.00, 0.0, 0.19),
    ("kimi-k2.7-code-highspeed", 1.90, 8.00, 0.0, 0.38),
    ("kimi-k2.6", 0.95, 4.00, 0.0, 0.16),
]


@pytest.mark.parametrize(
    ("model_id", "inp", "out", "write", "read"), _VENDOR_PRICE_LIST, ids=lambda v: str(v)
)
def test_table_prices_follow_the_vendors_price_list(
    model_id: str, inp: float, out: float, write: float, read: float
) -> None:
    pricing = CATALOG_SOURCE.table_pricing(model_id)
    assert pricing is not None
    assert pricing.tiers == (CloudPriceTier(0, inp, out, write, read),)


def test_every_recorded_model_has_a_price() -> None:
    for model_id in _recorded_ids():
        assert CATALOG_SOURCE.table_pricing(model_id) is not None, model_id


@pytest.mark.parametrize("model_id", ["kimi-k3.2-pro", "kimi-k3-mini", "kimi-k2.7-code-x"])
def test_an_unknown_successor_is_not_billed_at_an_older_models_rate(model_id: str) -> None:
    assert CATALOG_SOURCE.table_pricing(model_id) is None


def test_cost_bills_each_part_of_the_prompt_at_its_own_rate() -> None:
    model_id, inp, out, write, read = _VENDOR_PRICE_LIST[0]
    pricing = CATALOG_SOURCE.table_pricing(model_id)
    assert pricing is not None
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        model=model_id,
    )
    assert pricing.cost(usage) == pytest.approx(inp + out + write + read)


# ---------------------------------------------------------------------------
# tier preferences (D2) and the thinking vocabulary
# ---------------------------------------------------------------------------


async def _store_recorded(kodo_dir: Path, drop: frozenset[str] = frozenset()) -> None:
    models = [m for m in await _fetch_recorded() if m.model_id not in drop]
    CloudCatalogStore(kodo_dir).write(_VENDOR, models, 1.0)


async def test_every_tier_default_is_its_first_visible_preference(tmp_path: Path) -> None:
    await _store_recorded(tmp_path)
    visible = [m.model_id for m in CloudCatalogView(_VENDOR, tmp_path).models()]
    for tier, preferences in CATALOG_SOURCE.tier_preferences.items():
        expected = next(p for p in preferences if p in visible)
        assert get_cloud_tier_default(_VENDOR, tier, tmp_path) == expected, tier


async def test_a_tier_default_falls_back_down_its_preferences(tmp_path: Path) -> None:
    for tier, preferences in CATALOG_SOURCE.tier_preferences.items():
        kodo_dir = tmp_path / tier
        await _store_recorded(kodo_dir, drop=frozenset({preferences[0]}))
        visible = [m.model_id for m in CloudCatalogView(_VENDOR, kodo_dir).models()]
        expected = next(p for p in preferences[1:] if p in visible)
        assert get_cloud_tier_default(_VENDOR, tier, kodo_dir) == expected, tier


def test_no_tier_prefers_a_deprecated_model() -> None:
    for tier, preferences in CATALOG_SOURCE.tier_preferences.items():
        for model_id in preferences:
            probe = CloudModelInfo(vendor=_VENDOR, model_id=model_id, name=model_id)
            assert not CATALOG_SOURCE.enrich(probe).deprecated, (tier, model_id)


async def _recorded_catalog(kodo_dir: Path) -> tuple[CloudModelInfo, ...]:
    await _store_recorded(kodo_dir)
    return CloudCatalogStore(kodo_dir).read(_VENDOR).models


def _snapshot_catalog(kodo_dir: Path) -> tuple[CloudModelInfo, ...]:
    return CloudCatalogStore(kodo_dir).read(_VENDOR).models


@pytest.mark.parametrize("catalog_from", ["recording", "snapshot"])
async def test_the_vocabulary_is_the_union_of_the_models_tiers(
    catalog_from: str, tmp_path: Path
) -> None:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    models = (
        await _recorded_catalog(tmp_path)
        if catalog_from == "recording"
        else _snapshot_catalog(tmp_path)
    )
    accepted = {tier for m in models for tier in m.thinking_tiers}
    assert accepted == set(family.tiers)
    for model in models:
        assert list(model.thinking_tiers) == [t for t in family.tiers if t in model.thinking_tiers]
    flagship = next(m for m in models if not m.deprecated)
    assert family.default == flagship.thinking_default


# ---------------------------------------------------------------------------
# plugin: request shape and usage (D5)
# ---------------------------------------------------------------------------


class _Captured(Exception):
    """Raised in place of the SDK call, carrying its keyword arguments."""

    __kwargs: dict[str, object]

    def __init__(self, kwargs: dict[str, object]) -> None:
        """Carry *kwargs*, the keyword arguments the SDK call was made with.

        Args:
            kwargs (dict[str, object]): The captured keyword arguments.
        """
        super().__init__("captured")
        self.__kwargs = kwargs

    @property
    def kwargs(self) -> dict[str, object]:
        """The keyword arguments the SDK call was made with."""
        return self.__kwargs


def _recorder(*args: object, **kwargs: object) -> object:
    raise _Captured(dict(kwargs))


def _query(
    plugin: KimiPlugin, model: str, level: str | None, messages: list[Message] | None = None
) -> AsyncIterator[object]:
    return plugin.stream_query(
        stream_id="s",
        model=model,
        system="sys",
        messages=messages if messages is not None else [Message(role="user", content="Hi")],
        tools=[],
        cache_breakpoints=[],
        thinking_level=level,
    )


async def _request_kwargs(
    view: CloudCatalogView, model: str, level: str | None, messages: list[Message] | None = None
) -> dict[str, object]:
    plugin = KimiPlugin("test-key", view)
    with pytest.raises(_Captured) as captured:
        async for _ in _query(plugin, model, level, messages):
            pass
    return captured.value.kwargs


async def test_each_recorded_model_gets_the_request_shape_its_catalog_entry_describes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(AsyncCompletions, "create", _recorder)
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    await _store_recorded(tmp_path)
    view = CloudCatalogView(_VENDOR, tmp_path)
    for model_id in _recorded_ids():
        info = view.get(model_id)
        assert info is not None
        for level in (*family.tiers, None):
            kwargs = await _request_kwargs(view, model_id, level)
            assert kwargs["model"] == model_id
            assert not {"max_tokens", "max_completion_tokens", "temperature", "top_p"} & set(kwargs)
            if info.thinking_tiers:
                tier = level if level is not None else family.default
                expected = clamp_thinking_tier(tier, info.thinking_tiers, family.tiers)
                assert kwargs["reasoning_effort"] == expected, (model_id, level)
                assert "extra_body" not in kwargs
            else:
                assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}
                assert "reasoning_effort" not in kwargs


async def test_every_recorded_model_gets_the_prior_turns_reasoning_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Moonshot's Preserved Thinking contract: the assistant message goes back
    # complete, reasoning_content included (kodo/llms/kimi/_convert.py).
    monkeypatch.setattr(AsyncCompletions, "create", _recorder)
    await _store_recorded(tmp_path)
    view = CloudCatalogView(_VENDOR, tmp_path)
    history = [
        Message(role="user", content="Read a"),
        Message(
            role="assistant",
            content=[
                {"type": "thinking", "thinking": "I should read a."},
                {"type": "tool_use", "id": "call_1", "name": "read_file", "input": {"path": "a"}},
            ],
        ),
        Message(
            role="user", content=[{"type": "tool_result", "tool_use_id": "call_1", "content": "x"}]
        ),
    ]
    for model_id in _recorded_ids():
        kwargs = await _request_kwargs(view, model_id, None, history)
        sent = cast(list[dict[str, object]], kwargs["messages"])
        assistant = [m for m in sent if m["role"] == "assistant"]
        assert [m.get("reasoning_content") for m in assistant] == ["I should read a."], model_id


def _recorded_model(name: str) -> str:
    return cast(str, cast(dict[str, object], _fixture(name)["request"])["model"])


def _recorded_usage(name: str) -> dict[str, object]:
    chunks = cast(list[dict[str, object]], _fixture(name)["final_chunks"])
    return cast(dict[str, object], chunks[-1]["usage"])


def _final_chunk(model: str, usage: Mapping[str, object]) -> dict[str, object]:
    return {
        "id": "chatcmpl-fixture",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
        "choices": [],
        "usage": dict(usage),
    }


async def _turn_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, usage: Mapping[str, object]
) -> Usage:
    chunk = ChatCompletionChunk.model_validate(_final_chunk(model, usage))

    async def stream() -> AsyncIterator[ChatCompletionChunk]:
        yield chunk

    async def create(*args: object, **kwargs: object) -> AsyncIterator[ChatCompletionChunk]:
        return stream()

    monkeypatch.setattr(AsyncCompletions, "create", create)
    await _store_recorded(tmp_path)
    plugin = KimiPlugin("test-key", CloudCatalogView(_VENDOR, tmp_path))
    ends = [e async for e in _query(plugin, model, None) if isinstance(e, TurnEnd)]
    assert len(ends) == 1
    return ends[0].usage


def _details(usage: Mapping[str, object]) -> Mapping[str, object]:
    return cast(Mapping[str, object], usage.get("prompt_tokens_details") or {})


@pytest.mark.parametrize(
    "fixture", ["chat_stream_kimi-k3.1-pro.json", "chat_stream_kimi-k2.7-code.json"]
)
async def test_recorded_usage_splits_the_prompt_into_uncached_read_and_written(
    fixture: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _recorded_usage(fixture)
    model = _recorded_model(fixture)
    usage = await _turn_usage(tmp_path, monkeypatch, model, raw)
    read = cast(int, _details(raw).get("cached_tokens", 0))
    written = cast(int, _details(raw).get("cache_write_tokens", 0))
    assert usage.cache_read_tokens == read
    assert usage.cache_write_tokens == written
    assert usage.input_tokens == cast(int, raw["prompt_tokens"]) - read - written
    assert usage.output_tokens == raw["completion_tokens"]


async def test_cached_and_written_tokens_are_billed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A recorded K3-series usage, with the cache split the context-caching
    # guide documents for a warm prefix (reads + writes + uncached = prompt).
    fixture = "chat_stream_kimi-k3.1-pro.json"
    model = _recorded_model(fixture)
    raw = {
        **_recorded_usage(fixture),
        "prompt_tokens": 1_000_000,
        "prompt_tokens_details": {"cached_tokens": 600_000, "cache_write_tokens": 300_000},
    }
    usage = await _turn_usage(tmp_path, monkeypatch, model, raw)
    info = CloudCatalogView(_VENDOR, tmp_path).get(model)
    assert info is not None and info.pricing is not None
    rate = info.pricing.base
    expected = (
        100_000 * rate.input
        + usage.output_tokens * rate.output
        + 300_000 * rate.cache_write
        + 600_000 * rate.cache_read
    ) / 1_000_000
    assert info.pricing.cost(usage) == pytest.approx(expected)


async def test_a_top_level_cache_read_count_is_used_when_the_details_lack_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The K2 models repeat the cache-read count as a top-level
    # usage.cached_tokens; a usage carrying it only there must not bill those
    # tokens again as uncached input.
    fixture = "chat_stream_kimi-k2.7-code.json"
    recorded = _recorded_usage(fixture)
    read = cast(int, recorded["cached_tokens"])  # the recording's premise
    assert read > 0
    raw = {k: v for k, v in recorded.items() if k != "prompt_tokens_details"}
    usage = await _turn_usage(tmp_path, monkeypatch, _recorded_model(fixture), raw)
    assert usage.cache_read_tokens == read
    assert usage.input_tokens == cast(int, raw["prompt_tokens"]) - read


async def test_a_fully_cached_recorded_prompt_bills_no_uncached_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = "chat_stream_kimi-k2.7-code.json"
    raw = _recorded_usage(fixture)
    assert raw["prompt_tokens"] == _details(raw)["cached_tokens"]  # the recording's premise
    model = _recorded_model(fixture)
    usage = await _turn_usage(tmp_path, monkeypatch, model, raw)
    assert usage.input_tokens == 0


async def test_uncached_input_never_goes_below_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = "chat_stream_kimi-k3.1-pro.json"
    raw = {
        **_recorded_usage(fixture),
        "prompt_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 8},
    }
    usage = await _turn_usage(tmp_path, monkeypatch, _recorded_model(fixture), raw)
    assert usage.input_tokens == 0
