"""Behavior tests for DeepSeek's live catalog source and the plugin's catalog-driven request shape.

The vendor API is replaced by a local aiohttp server answering with
responses recorded from ``GET https://api.deepseek.com/models`` and a live
chat completion on 2026-12-13 (sanitized: no key, request id or account
data). Model ids, tiers and preferences are read off those recordings and
the source's own tables, never hardcoded, so the tests follow the lineup.
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
import openai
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
    get_cloud_tier_default,
)
from kodo.llms.cloud_catalog import CloudCatalogStore
from kodo.llms.deepseek import (
    CATALOG_SOURCE,
    DEFAULT_OUTPUT_TOKENS,
    DISPLAY_ORDER,
    RETIRED_MODELS,
    DeepSeekCatalogSource,
    DeepSeekPlugin,
)

_VENDOR = "deepseek"
_KEY = "sk-test-deepseek-key"

# GET https://api.deepseek.com/models, recorded 2026-12-13, verbatim.
_RECORDED_MODELS: dict[str, object] = json.loads(
    '{"object":"list","data":[{"id":"deepseek-flash","object":"model","owned_by":"deepseek",'
    '"name":"DeepSeek-V4.1-Flash","context_window":1048576,"max_output_tokens":393216,'
    '"input_modalities":["text","image"],"output_modalities":["text"],'
    '"effort":{"supported_levels":["low","high","max"],"default_level":"high"},'
    '"api_capabilities":{"anthropic_messages":{"system_prompt_update":"in-history",'
    '"tool_update":"addition-only"}}},{"id":"deepseek-v4-pro","object":"model",'
    '"owned_by":"deepseek","name":"DeepSeek-V4-Pro","context_window":1048576,'
    '"max_output_tokens":393216,"input_modalities":["text"],"output_modalities":["text"],'
    '"effort":{"supported_levels":["low","high","max"],"default_level":"high"},'
    '"api_capabilities":{"anthropic_messages":{"system_prompt_update":"leading-only",'
    '"tool_update":"leading-only"}}}]}'
)

# The final stream chunk's `usage` of a live deepseek-flash call repeated
# once, recorded 2026-12-13 (the repeat hit DeepSeek's context cache).
_RECORDED_CACHED_USAGE: dict[str, object] = {
    "completion_tokens": 32,
    "prompt_tokens": 1016,
    "total_tokens": 1048,
    "completion_tokens_details": {"reasoning_tokens": 18},
    "prompt_tokens_details": {"cached_tokens": 768},
    "prompt_cache_hit_tokens": 768,
    "prompt_cache_miss_tokens": 248,
}


def _recorded_entries() -> list[dict[str, object]]:
    data = _RECORDED_MODELS["data"]
    assert isinstance(data, list)
    return copy.deepcopy(data)


def _input_budget(entry: dict[str, object]) -> int:
    """The max input a recorded entry leaves once DeepSeek's default output at
    its highest tier (it lists ``max``) is set aside."""
    window = entry["context_window"]
    assert isinstance(window, int)
    effort = entry["effort"]
    assert isinstance(effort, dict) and "max" in effort["supported_levels"]
    return window - DEFAULT_OUTPUT_TOKENS["max"]


def _entry(model_id: str, **fields: object) -> dict[str, object]:
    """A /models entry shaped like the recorded ones."""
    return {"id": model_id, "object": "model", "owned_by": "deepseek", **fields}


# ---------------------------------------------------------------------------
# A local stand-in for DeepSeek's API
# ---------------------------------------------------------------------------


@dataclass
class _Api:
    """What the local server answers and what it was asked."""

    body: object = field(default_factory=lambda: copy.deepcopy(_RECORDED_MODELS))
    status: int = 200
    raw: str | None = None
    requests: list[tuple[str, str]] = field(default_factory=list)


@pytest.fixture
async def api() -> AsyncGenerator[tuple[_Api, DeepSeekCatalogSource], None]:
    state = _Api()

    async def models(request: web.Request) -> web.Response:
        state.requests.append((request.path_qs, request.headers.get("Authorization", "")))
        if state.raw is not None:
            return web.Response(status=state.status, text=state.raw)
        return web.json_response(state.body, status=state.status)

    app = web.Application()
    app.router.add_get("/models", models)
    server = TestServer(app)
    await server.start_server()
    yield state, DeepSeekCatalogSource(base_url=f"http://127.0.0.1:{server.port}/")
    await server.close()


async def _fetch(source: DeepSeekCatalogSource) -> list[CloudModelInfo]:
    async with aiohttp.ClientSession() as session:
        return await source.fetch(_KEY, session)


# ---------------------------------------------------------------------------
# fetch: parsing, pagination, filter, deprecated flag, order
# ---------------------------------------------------------------------------


async def test_fetch_returns_the_api_facts_of_every_recorded_model(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    _, source = api
    models = {m.model_id: m for m in await _fetch(source)}
    entries = _recorded_entries()
    assert set(models) == {e["id"] for e in entries}
    for entry in entries:
        model = models[str(entry["id"])]
        effort = entry["effort"]
        assert isinstance(effort, dict)
        assert model.vendor == _VENDOR
        assert model.name == entry["name"]
        assert model.context_window == _input_budget(entry)
        assert model.max_output_tokens == entry["max_output_tokens"]
        assert list(model.thinking_tiers) == effort["supported_levels"]
        assert model.thinking_default == effort["default_level"]
        assert not model.deprecated
        # API facts only: the table's price and blurb are added on read.
        assert model.pricing is None and model.recommendation == ""


async def test_fetch_lists_the_flagship_first_then_the_api_order(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    state, source = api
    newcomers = [_entry("deepseek-zeta"), _entry("deepseek-alpha")]
    entries = [*newcomers[:1], *_recorded_entries(), *newcomers[1:]]
    state.body = {"object": "list", "data": entries}
    ids = [m.model_id for m in await _fetch(source)]
    ranked = [i for i in DISPLAY_ORDER if i in ids]
    assert ids == ranked + ["deepseek-zeta", "deepseek-alpha"]


async def test_fetch_sends_the_key_as_a_bearer_token_in_one_request(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    state, source = api
    await _fetch(source)
    assert state.requests == [("/models", f"Bearer {_KEY}")]


async def test_a_paginated_answer_is_rejected_instead_of_truncated(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    state, source = api
    state.body = {"object": "list", "data": _recorded_entries(), "has_more": True}
    with pytest.raises(ValueError, match="paginated"):
        await _fetch(source)


async def test_an_explicit_last_page_is_accepted(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    state, source = api
    state.body = {"object": "list", "data": _recorded_entries(), "has_more": False}
    assert len(await _fetch(source)) == len(_recorded_entries())


async def test_the_filter_keeps_text_chat_models_only(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    state, source = api
    state.body = {
        "object": "list",
        "data": [
            *_recorded_entries(),
            _entry("deepseek-bare"),  # no metadata at all: counts as text in/out
            _entry(
                "deepseek-ocr", input_modalities=["image"], output_modalities=["text"]
            ),  # takes no text
            _entry(
                "deepseek-painter", input_modalities=["text"], output_modalities=["image"]
            ),  # writes no text
            _entry("deepseek-odd", input_modalities="text"),  # not a list
            {"object": "model", "name": "no id"},
            _entry("   "),
            "not an object",
        ],
    }
    ids = {m.model_id for m in await _fetch(source)}
    assert ids == {*(str(e["id"]) for e in _recorded_entries()), "deepseek-bare"}


async def test_a_model_without_effort_metadata_takes_no_tier(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    state, source = api
    state.body = {
        "object": "list",
        "data": [
            _entry("deepseek-plain", name="Plain"),
            _entry(
                "deepseek-odd-effort", effort={"supported_levels": ["low"], "default_level": "x"}
            ),
        ],
    }
    models = {m.model_id: m for m in await _fetch(source)}
    assert models["deepseek-plain"].thinking_tiers == ()
    assert models["deepseek-plain"].thinking_default == ""
    assert models["deepseek-odd-effort"].thinking_tiers == ("low",)
    assert models["deepseek-odd-effort"].thinking_default == ""  # not one of its levels


@pytest.mark.parametrize(
    ("effort", "mode"),
    [
        ({"supported_levels": ["low", "high", "max"], "default_level": "high"}, "max"),
        ({"supported_levels": ["low", "high"], "default_level": "high"}, "thinking"),
        (None, "off"),
    ],
)
async def test_the_input_budget_sets_aside_the_largest_default_output(
    api: tuple[_Api, DeepSeekCatalogSource], effort: dict[str, object] | None, mode: str
) -> None:
    state, source = api
    window = 1_048_576
    fields: dict[str, object] = {"context_window": window}
    if effort is not None:
        fields["effort"] = effort
    state.body = {"object": "list", "data": [_entry("deepseek-budget", **fields)]}
    (model,) = await _fetch(source)
    assert model.context_window == window - DEFAULT_OUTPUT_TOKENS[mode]


async def test_a_window_no_larger_than_the_reserve_is_kept_as_reported(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    state, source = api
    small = DEFAULT_OUTPUT_TOKENS["off"]
    state.body = {"object": "list", "data": [_entry("deepseek-tiny", context_window=small)]}
    (model,) = await _fetch(source)
    assert model.context_window == small


async def test_a_listed_retired_id_comes_back_deprecated(
    api: tuple[_Api, DeepSeekCatalogSource], tmp_path: Path
) -> None:
    state, source = api
    retired = sorted(RETIRED_MODELS)[0]
    state.body = {"object": "list", "data": [*_recorded_entries(), _entry(retired)]}
    models = await _fetch(source)
    assert [m.model_id for m in models if m.deprecated] == [retired]

    CloudCatalogStore(tmp_path).write(_VENDOR, models, 1.0)
    view = CloudCatalogView(_VENDOR, tmp_path)
    assert retired not in [m.model_id for m in view.models()]
    assert view.get(retired) is not None


@pytest.mark.parametrize(
    ("status", "raw", "body", "error"),
    [
        (401, None, {"error": {"message": "Authentication Fails"}}, aiohttp.ClientResponseError),
        (500, "upstream down", None, aiohttp.ClientResponseError),
        (200, "<html>not json</html>", None, ValueError),
        (200, None, ["not", "an", "object"], ValueError),
        (200, None, {"object": "list"}, ValueError),
    ],
)
async def test_fetch_raises_on_http_and_parse_failures(
    api: tuple[_Api, DeepSeekCatalogSource],
    status: int,
    raw: str | None,
    body: object,
    error: type[Exception],
) -> None:
    state, source = api
    state.status, state.raw, state.body = status, raw, body
    with pytest.raises(error):
        await _fetch(source)


# ---------------------------------------------------------------------------
# enrich: API wins, the tables fill the gaps
# ---------------------------------------------------------------------------


async def test_enrich_fills_price_and_blurb_and_keeps_every_api_fact(
    api: tuple[_Api, DeepSeekCatalogSource],
) -> None:
    _, source = api
    for fetched in await _fetch(source):
        enriched = source.enrich(fetched)
        assert enriched.pricing is not None and enriched.pricing.source == "table"
        assert enriched.recommendation
        for name in ("name", "context_window", "max_output_tokens", "thinking_tiers"):
            assert getattr(enriched, name) == getattr(fetched, name), name
        assert enriched.thinking_default == fetched.thinking_default


def test_enrich_never_overrides_an_api_value() -> None:
    flagship = DISPLAY_ORDER[0]
    priced = CATALOG_SOURCE.table_pricing(DISPLAY_ORDER[-1])
    assert priced is not None
    model = CloudModelInfo(
        vendor=_VENDOR,
        model_id=flagship,
        name="From the API",
        recommendation="API blurb",
        pricing=priced,
        thinking_tiers=("low",),
        thinking_default="low",
    )
    enriched = CATALOG_SOURCE.enrich(model)
    assert enriched.name == "From the API"
    assert enriched.recommendation == "API blurb"
    assert enriched.pricing == priced
    assert enriched.thinking_tiers == ("low",) and enriched.thinking_default == "low"


@pytest.mark.parametrize("retired", sorted(RETIRED_MODELS))
def test_enrich_flags_a_retired_id_stored_as_current(retired: str) -> None:
    model = CloudModelInfo(vendor=_VENDOR, model_id=retired, name=retired)
    assert CATALOG_SOURCE.enrich(model).deprecated


def test_an_unknown_model_gets_no_invented_facts() -> None:
    model = CloudModelInfo(vendor=_VENDOR, model_id="deepseek-v9-unknown", name="v9")
    enriched = CATALOG_SOURCE.enrich(model)
    assert enriched.recommendation == ""
    assert enriched.thinking_tiers == ()
    assert not enriched.deprecated


def test_every_shipped_model_is_priced_and_described(tmp_path: Path) -> None:
    models = CloudCatalogView(_VENDOR, tmp_path).models()
    assert models
    for model in models:
        assert model.pricing is not None, model.model_id
        assert model.recommendation, model.model_id


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


def test_every_current_price_is_one_tier_with_no_cache_write_charge() -> None:
    for entry in _recorded_entries():
        pricing = CATALOG_SOURCE.table_pricing(str(entry["id"]))
        assert pricing is not None, entry["id"]
        assert len(pricing.tiers) == 1 and pricing.base.above_input_tokens == 0
        assert pricing.base.cache_write == 0.0
        assert 0.0 < pricing.base.cache_read < pricing.base.input < pricing.base.output


def test_the_flagship_costs_more_than_the_rest() -> None:
    flagship = CATALOG_SOURCE.table_pricing(DISPLAY_ORDER[0])
    assert flagship is not None
    for model_id in DISPLAY_ORDER[1:]:
        other = CATALOG_SOURCE.table_pricing(model_id)
        assert other is not None
        assert other.base.input < flagship.base.input
        assert other.base.output < flagship.base.output


@pytest.mark.parametrize("legacy", ["deepseek-v4-flash", "deepseek-v4-flash-vision-exp"])
def test_retired_flash_names_in_old_logs_are_priced_like_flash(legacy: str) -> None:
    """DeepSeek bills the retired V4 Flash names "at the Flash price"."""
    assert legacy in RETIRED_MODELS
    flash = next(m for m in DISPLAY_ORDER if "flash" in m)
    assert CATALOG_SOURCE.table_pricing(legacy) == CATALOG_SOURCE.table_pricing(flash)


@pytest.mark.parametrize("shut_down", ["deepseek-chat", "deepseek-reasoner"])
def test_shut_down_names_stay_unpriced(shut_down: str) -> None:
    assert shut_down in RETIRED_MODELS
    assert CATALOG_SOURCE.table_pricing(shut_down) is None


# ---------------------------------------------------------------------------
# Tier preferences and the thinking vocabulary
# ---------------------------------------------------------------------------


async def _write_fetched(
    source: DeepSeekCatalogSource, kodo_dir: Path, drop: str | None = None
) -> list[CloudModelInfo]:
    models = [m for m in await _fetch(source) if m.model_id != drop]
    CloudCatalogStore(kodo_dir).write(_VENDOR, models, 1.0)
    return models


def test_every_tier_preference_names_a_listed_model() -> None:
    listed = {str(e["id"]) for e in _recorded_entries()}
    for tier, preferences in CATALOG_SOURCE.tier_preferences.items():
        assert preferences, tier
        assert preferences[0] in listed, tier  # no dead or retired default
        assert not set(preferences) & RETIRED_MODELS, tier


@pytest.mark.parametrize("tier", ["low", "medium", "high", "max"])
async def test_tier_default_is_the_first_preference_the_catalog_lists(
    tier: str, api: tuple[_Api, DeepSeekCatalogSource], tmp_path: Path
) -> None:
    _, source = api
    preferences = CATALOG_SOURCE.tier_preferences[tier]
    await _write_fetched(source, tmp_path)
    assert get_cloud_tier_default(_VENDOR, tier, tmp_path) == preferences[0]

    later = tmp_path / "without-first"
    models = await _write_fetched(source, later, drop=preferences[0])
    listed = [m.model_id for m in models]
    expected = next((p for p in preferences[1:] if p in listed), listed[0])
    assert get_cloud_tier_default(_VENDOR, tier, later) == expected


def test_thinking_vocabulary_is_the_ordered_union_of_the_listed_levels() -> None:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    union: list[str] = []
    for entry in _recorded_entries():
        effort = entry["effort"]
        assert isinstance(effort, dict)
        for level in effort["supported_levels"]:
            if level not in union:
                union.append(level)
    assert list(family.tiers) == union


def test_thinking_default_is_the_flagships_api_default() -> None:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    flagship = next(e for e in _recorded_entries() if e["id"] == DISPLAY_ORDER[0])
    effort = flagship["effort"]
    assert isinstance(effort, dict)
    assert family.default == effort["default_level"]


# ---------------------------------------------------------------------------
# Plugin: request shape per model, and D5 usage
# ---------------------------------------------------------------------------


def _chunk(usage: Mapping[str, object] | None, finish: str | None = "stop") -> ChatCompletionChunk:
    choices: list[dict[str, object]] = (
        [{"index": 0, "delta": {"content": "ok"}, "finish_reason": finish}] if finish else []
    )
    return ChatCompletionChunk.model_validate(
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": choices,
            "usage": dict(usage) if usage is not None else None,
        }
    )


class _Stream:
    """An async iterator over prepared chunks, standing in for the SDK's stream."""

    def __init__(self, chunks: list[ChatCompletionChunk]) -> None:
        self.__chunks = list(chunks)

    def __aiter__(self) -> _Stream:
        return self

    async def __anext__(self) -> ChatCompletionChunk:
        if not self.__chunks:
            raise StopAsyncIteration
        return self.__chunks.pop(0)


def _answer_with(
    monkeypatch: pytest.MonkeyPatch, usage: Mapping[str, object]
) -> list[dict[str, object]]:
    """Replace the SDK call: record its kwargs, answer one chunk carrying *usage*."""
    sent: list[dict[str, object]] = []

    async def create(self: object, *args: object, **kwargs: object) -> _Stream:
        sent.append(dict(kwargs))
        return _Stream([_chunk(None), _chunk(usage, finish=None)])

    monkeypatch.setattr(AsyncCompletions, "create", create)
    return sent


async def _turn(view: CloudCatalogView, model: str, level: str | None) -> TurnEnd:
    plugin = DeepSeekPlugin("test-key", view)
    events = [
        e
        async for e in plugin.stream_query(
            stream_id="s",
            model=model,
            system="sys",
            messages=[Message(role="user", content="hi")],
            tools=[],
            cache_breakpoints=[],
            thinking_level=level,
        )
    ]
    end = events[-1]
    assert isinstance(end, TurnEnd)
    return end


def _given(value: object) -> object:
    return None if value is openai.NOT_GIVEN else value


async def test_each_model_gets_thinking_and_its_clamped_tier(
    api: tuple[_Api, DeepSeekCatalogSource], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, source = api
    await _write_fetched(source, tmp_path)
    view = CloudCatalogView(_VENDOR, tmp_path)
    family = view.thinking_family
    assert family is not None
    sent = _answer_with(monkeypatch, _RECORDED_CACHED_USAGE)
    for model in view.models():
        for level in (*family.tiers, None):
            await _turn(view, model.model_id, level)
            kwargs = sent[-1]
            assert kwargs["model"] == model.model_id
            assert kwargs["reasoning_effort"] == view.request_tier(model.model_id, level)
            assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}
            assert "max_tokens" not in kwargs


async def test_a_model_that_takes_no_tier_gets_no_thinking_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = CloudModelInfo(vendor=_VENDOR, model_id="deepseek-plain", name="Plain")
    CloudCatalogStore(tmp_path).write(_VENDOR, [plain], 1.0)
    sent = _answer_with(monkeypatch, _RECORDED_CACHED_USAGE)
    await _turn(CloudCatalogView(_VENDOR, tmp_path), plain.model_id, "max")
    assert _given(sent[-1].get("reasoning_effort")) is None
    assert _given(sent[-1].get("extra_body")) is None


async def test_a_model_absent_from_the_catalog_gets_the_tier_unclamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = CloudCatalogView(_VENDOR, tmp_path)
    family = view.thinking_family
    assert family is not None
    sent = _answer_with(monkeypatch, _RECORDED_CACHED_USAGE)
    for level in family.tiers:
        await _turn(view, "deepseek-not-listed", level)
        assert sent[-1]["reasoning_effort"] == level
        assert sent[-1]["extra_body"] == {"thinking": {"type": "enabled"}}


def _int(raw: Mapping[str, object], key: str) -> int:
    value = raw[key]
    assert isinstance(value, int)
    return value


async def test_input_tokens_exclude_the_cached_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """doc/CLOUD_CATALOG.md D5: DeepSeek's prompt_tokens already include cache hits."""
    view = CloudCatalogView(_VENDOR, tmp_path)
    model = view.models()[0].model_id
    _answer_with(monkeypatch, _RECORDED_CACHED_USAGE)
    usage = (await _turn(view, model, None)).usage
    hits = _int(_RECORDED_CACHED_USAGE, "prompt_cache_hit_tokens")
    misses = _int(_RECORDED_CACHED_USAGE, "prompt_cache_miss_tokens")
    assert usage.cache_read_tokens == hits
    assert usage.input_tokens == misses == _int(_RECORDED_CACHED_USAGE, "prompt_tokens") - hits
    assert usage.output_tokens == _int(_RECORDED_CACHED_USAGE, "completion_tokens")


async def test_cached_tokens_are_billed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = CloudCatalogView(_VENDOR, tmp_path)
    info = view.models()[0]
    assert info.pricing is not None
    _answer_with(monkeypatch, _RECORDED_CACHED_USAGE)
    usage = (await _turn(view, info.model_id, None)).usage
    base = info.pricing.base
    hits = _int(_RECORDED_CACHED_USAGE, "prompt_cache_hit_tokens")
    misses = _int(_RECORDED_CACHED_USAGE, "prompt_cache_miss_tokens")
    output = _int(_RECORDED_CACHED_USAGE, "completion_tokens")
    billed_once = (misses * base.input + hits * base.cache_read + output * base.output) / 1e6
    billed_twice = billed_once + hits * base.input / 1e6
    assert info.pricing.cost(usage) == pytest.approx(billed_once)
    assert info.pricing.cost(usage) < billed_twice


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # Only DeepSeek's own hit counter, no prompt_tokens_details.
        ({"prompt_tokens": 100, "completion_tokens": 1, "total_tokens": 101,
          "prompt_cache_hit_tokens": 64, "prompt_cache_miss_tokens": 36}, (36, 64)),
        # No cache information at all.
        ({"prompt_tokens": 8, "completion_tokens": 1, "total_tokens": 9}, (8, 0)),
        # A cached count above the prompt never makes the input negative.
        ({"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11,
          "prompt_tokens_details": {"cached_tokens": 64}}, (0, 64)),
    ],
)  # fmt: skip
async def test_usage_variants_keep_input_uncached(
    usage: dict[str, object],
    expected: tuple[int, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view = CloudCatalogView(_VENDOR, tmp_path)
    _answer_with(monkeypatch, usage)
    result = (await _turn(view, view.models()[0].model_id, None)).usage
    assert (result.input_tokens, result.cache_read_tokens) == expected


def test_live_source_needs_a_key() -> None:
    assert CATALOG_SOURCE.live
