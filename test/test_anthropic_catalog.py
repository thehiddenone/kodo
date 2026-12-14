"""Behavior tests for the Anthropic catalog source and the request shape it drives.

The Models API responses under ``fixtures/cloud_catalog/anthropic/`` were
recorded from ``GET /v1/models?limit=5`` (three pages) on 2026-12-13, and
``message_usage.json`` is the ``usage`` object of a live Messages call. They
are served from a local aiohttp server — no test reaches Anthropic. Expected
values are derived from the recorded fields and the source's own tables, never
from one hardcoded model.
"""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any, cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from anthropic.resources.messages import AsyncMessages
from anthropic.types import Usage as SdkUsage

from kodo.llms import Message, TurnEnd, Usage, get_cloud_tier_default
from kodo.llms.anthropic import CATALOG_SOURCE, AnthropicCatalogSource, ClaudePlugin
from kodo.llms.cloud_catalog import (
    CloudCatalogStore,
    CloudCatalogView,
    CloudModelInfo,
    CloudPriceTier,
    CloudPricing,
    clamp_thinking_tier,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "cloud_catalog" / "anthropic"
_KEY = "sk-ant-test-not-a-real-key"
_VENDOR = CATALOG_SOURCE.vendor


def _load(name: str) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((_FIXTURES / name).read_text(encoding="utf-8")))


def _recorded_pages() -> list[dict[str, Any]]:
    return [_load(f"models_page{i}.json") for i in (1, 2, 3)]


def _recorded_entries() -> list[dict[str, Any]]:
    return [e for page in _recorded_pages() for e in page["data"]]


def _family_tiers() -> tuple[str, ...]:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    return family.tiers


def _is_deprecated(entry: Mapping[str, Any]) -> bool:
    return (
        entry.get("lifecycle") == "deprecated"
        or entry.get("deprecated_at") is not None
        or entry.get("retires_at") is not None
    )


def _supported_efforts(entry: Mapping[str, Any]) -> tuple[str, ...]:
    effort = entry["capabilities"].get("effort", {})
    if effort.get("supported") is not True:
        return ()
    return tuple(k for k, v in effort.items() if isinstance(v, dict) and v.get("supported"))


def _thinking_types(entry: Mapping[str, Any]) -> dict[str, bool]:
    types = entry["capabilities"]["thinking"]["types"]
    return {name: bool(value.get("supported")) for name, value in types.items()}


class _ModelsApi:
    """A local stand-in for ``GET /v1/models``: serves pages by ``after_id``."""

    __pages: dict[str | None, dict[str, Any]]
    __requests: list[tuple[str | None, str | None, str | None]]
    __status: int

    def __init__(self, pages: list[dict[str, Any]], status: int = 200) -> None:
        self.__pages = {}
        after: str | None = None
        for page in pages:
            self.__pages[after] = page
            after = page.get("last_id")
        self.__requests = []
        self.__status = status

    @property
    def requests(self) -> list[tuple[str | None, str | None, str | None]]:
        """``(after_id, x-api-key, anthropic-version)`` of every request, in order."""
        return list(self.__requests)

    async def handle(self, request: web.Request) -> web.Response:
        """Answer one list request.

        Args:
            request (web.Request): The incoming request.

        Returns:
            web.Response: The page for its ``after_id``, or the error status.
        """
        after = request.query.get("after_id")
        self.__requests.append(
            (after, request.headers.get("x-api-key"), request.headers.get("anthropic-version"))
        )
        if self.__status != 200:
            return web.json_response(
                {"type": "error", "error": {"type": "authentication_error"}}, status=self.__status
            )
        return web.json_response(self.__pages[after])


async def _fetch(api: _ModelsApi) -> list[CloudModelInfo]:
    app = web.Application()
    app.router.add_get("/v1/models", api.handle)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        source = AnthropicCatalogSource(str(server.make_url("/v1/models")))
        return await source.fetch(_KEY, session)


async def _fetch_recorded() -> list[CloudModelInfo]:
    return await _fetch(_ModelsApi(_recorded_pages()))


async def _fixture_catalog(kodo_dir: Path) -> list[CloudModelInfo]:
    """Write the recorded catalog to *kodo_dir*'s cache, as a refresh would."""
    models = await _fetch_recorded()
    CloudCatalogStore(kodo_dir).write(_VENDOR, models, 1.0)
    return models


# ---------------------------------------------------------------------------
# fetch — pagination, filter, deprecated flag, API facts, order
# ---------------------------------------------------------------------------


async def test_fetch_follows_every_page_and_keeps_every_listed_model() -> None:
    pages = _recorded_pages()
    api = _ModelsApi(pages)
    models = await _fetch(api)
    assert sorted(m.model_id for m in models) == sorted(e["id"] for e in _recorded_entries())
    assert [after for after, _, _ in api.requests] == [None] + [p["last_id"] for p in pages[:-1]]
    assert all(key == _KEY and version for _, key, version in api.requests)


async def test_fetch_marks_deprecated_and_shutdown_dated_models() -> None:
    entries = {e["id"]: e for e in _recorded_entries()}
    assert any(_is_deprecated(e) for e in entries.values()), "premise: one deprecated model"
    for model in await _fetch_recorded():
        assert model.deprecated == _is_deprecated(entries[model.model_id]), model.model_id


async def test_a_retirement_date_alone_marks_a_model_deprecated() -> None:
    pages = copy.deepcopy(_recorded_pages())
    entry = next(e for e in pages[0]["data"] if not _is_deprecated(e))
    entry["retires_at"] = "2027-06-01T00:00:00Z"
    models = {m.model_id: m for m in await _fetch(_ModelsApi(pages))}
    assert models[entry["id"]].deprecated


async def test_fetch_drops_retired_and_non_model_entries() -> None:
    pages = copy.deepcopy(_recorded_pages())
    retired, other = pages[0]["data"][0], pages[1]["data"][0]
    retired["lifecycle"] = "retired"
    other["type"] = "embedding"
    ids = {m.model_id for m in await _fetch(_ModelsApi(pages))}
    assert retired["id"] not in ids and other["id"] not in ids
    assert len(ids) == len(_recorded_entries()) - 2


async def test_fetch_reads_name_limits_and_request_shape_from_the_api() -> None:
    entries = {e["id"]: e for e in _recorded_entries()}
    for model in await _fetch_recorded():
        entry = entries[model.model_id]
        types = _thinking_types(entry)
        expected_mode = (
            "adaptive" if types["adaptive"] else "enabled" if types["enabled"] else "none"
        )
        assert model.name == entry["display_name"]
        assert model.context_window == entry["max_input_tokens"]
        assert model.max_output_tokens == entry["max_tokens"]
        assert model.created > 0
        assert model.hints == {"thinking_mode": expected_mode}, model.model_id
        expected_tiers = _supported_efforts(entry) if expected_mode == "adaptive" else ()
        assert model.thinking_tiers == expected_tiers, model.model_id


async def test_fetch_returns_api_facts_only() -> None:
    for model in await _fetch_recorded():
        assert model.pricing is None
        assert model.recommendation == "" and model.description == ""
        assert model.thinking_default == ""


async def test_fetch_lists_lines_together_newest_first_flagship_on_top() -> None:
    lines = {e["id"]: e["line"] for e in _recorded_entries()}
    models = await _fetch_recorded()
    seen: list[str] = []
    for model in models:
        line = lines[model.model_id]
        if not seen or seen[-1] != line:
            assert line not in seen, f"line {line} is split"
            seen.append(line)
    for earlier, later in zip(models, models[1:], strict=False):
        if lines[earlier.model_id] == lines[later.model_id]:
            assert earlier.created > later.created
    assert models[0].model_id == CATALOG_SOURCE.tier_preferences["max"][0]


async def test_fetch_raises_on_an_http_error_without_echoing_the_key() -> None:
    with pytest.raises(RuntimeError, match="401") as raised:
        await _fetch(_ModelsApi(_recorded_pages(), status=401))
    assert _KEY not in str(raised.value)


async def test_fetch_raises_on_a_body_without_a_model_list() -> None:
    with pytest.raises(RuntimeError):
        await _fetch(_ModelsApi([{"data": "nope", "has_more": False}]))


async def test_fetch_raises_when_pagination_never_advances() -> None:
    page = copy.deepcopy(_recorded_pages()[0])
    page["has_more"] = True
    page["last_id"] = None
    with pytest.raises(RuntimeError):
        await _fetch(_ModelsApi([page]))


# ---------------------------------------------------------------------------
# enrich — API wins, tables fill the gaps
# ---------------------------------------------------------------------------


async def test_enrich_never_overrides_an_api_value() -> None:
    api_price = CloudPricing(tiers=(CloudPriceTier(0, 1.0, 2.0, 0.0, 0.1),), source="api")
    for fetched in await _fetch_recorded():
        model = dataclasses.replace(
            fetched,
            description="api description",
            recommendation="api blurb",
            pricing=api_price,
            thinking_tiers=("low",),
            thinking_default="low",
        )
        assert CATALOG_SOURCE.enrich(model) == model, model.model_id


async def test_enrich_completes_every_visible_model() -> None:
    for fetched in await _fetch_recorded():
        if fetched.deprecated:
            continue
        model = CATALOG_SOURCE.enrich(fetched)
        assert model.pricing is not None, model.model_id
        assert model.recommendation, model.model_id
        assert model.description.endswith(model.name)
        assert model.thinking_tiers, model.model_id
        assert model.thinking_default in model.thinking_tiers, model.model_id


async def test_budget_models_take_the_whole_vocabulary_and_effortless_models_none() -> None:
    models = await _fetch_recorded()
    budget = [m for m in models if m.hints["thinking_mode"] == "enabled"]
    assert budget, "premise: the recording has an extended-thinking-only model"
    for model in budget:
        assert CATALOG_SOURCE.enrich(model).thinking_tiers == _family_tiers()
    adaptive = next(m for m in models if m.hints["thinking_mode"] == "adaptive")
    effortless = CATALOG_SOURCE.enrich(dataclasses.replace(adaptive, thinking_tiers=()))
    assert effortless.thinking_tiers == () and effortless.thinking_default == ""


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


def _usage(model: str, input_tokens: int, cache_read: int = 0, output: int = 0) -> Usage:
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output,
        cache_write_tokens=0,
        cache_read_tokens=cache_read,
        model=model,
    )


async def test_prompt_length_tiers_switch_above_their_threshold() -> None:
    tiered = [
        (m.model_id, p)
        for m in await _fetch_recorded()
        if (p := CATALOG_SOURCE.table_pricing(m.model_id)) is not None and len(p.tiers) > 1
    ]
    assert tiered, "premise: a recorded model has prompt-length price tiers"
    for model_id, pricing in tiered:
        for lower, upper in zip(pricing.tiers, pricing.tiers[1:], strict=False):
            at = upper.above_input_tokens
            # Cache reads count toward the prompt length that picks the tier.
            assert pricing.cost(_usage(model_id, at - 1, cache_read=1)) == pytest.approx(
                ((at - 1) * lower.input + lower.cache_read) / 1e6
            )
            assert pricing.cost(_usage(model_id, at, cache_read=1)) == pytest.approx(
                (at * upper.input + upper.cache_read) / 1e6
            )


async def test_a_dateless_id_prices_its_dated_snapshots() -> None:
    for model in await _fetch_recorded():
        if model.model_id[-8:].isdigit():
            continue
        assert CATALOG_SOURCE.table_pricing(f"{model.model_id}-20991231") == (
            CATALOG_SOURCE.table_pricing(model.model_id)
        )


def test_an_unlisted_id_is_price_unknown() -> None:
    assert CATALOG_SOURCE.table_pricing("claude-unreleased-9-9") is None


# ---------------------------------------------------------------------------
# Tier preferences (D2)
# ---------------------------------------------------------------------------


async def test_every_tier_default_is_its_first_preference(tmp_path: Path) -> None:
    visible = {m.model_id for m in await _fixture_catalog(tmp_path) if not m.deprecated}
    for tier, preferred in CATALOG_SOURCE.tier_preferences.items():
        assert preferred[0] in visible, f"{tier}: first preference {preferred[0]} is not listed"
        assert get_cloud_tier_default(_VENDOR, tier, tmp_path) == preferred[0]


async def test_a_missing_or_deprecated_preference_falls_through(tmp_path: Path) -> None:
    models = await _fetch_recorded()
    for tier, preferred in CATALOG_SOURCE.tier_preferences.items():
        first, second = preferred[0], preferred[1]
        changed = [
            dataclasses.replace(m, deprecated=True) if m.model_id == first else m for m in models
        ]
        CloudCatalogStore(tmp_path).write(_VENDOR, changed, 1.0)
        assert get_cloud_tier_default(_VENDOR, tier, tmp_path) == second, tier
        CloudCatalogStore(tmp_path).write(_VENDOR, [m for m in models if m.model_id != first], 2.0)
        assert get_cloud_tier_default(_VENDOR, tier, tmp_path) == second, tier


# ---------------------------------------------------------------------------
# Plugin request shape per recorded model
# ---------------------------------------------------------------------------


class _Captured(Exception):
    def __init__(self, kwargs: dict[str, Any]) -> None:
        super().__init__("captured")
        self.kwargs = kwargs


def _recorder(*args: object, **kwargs: Any) -> object:
    raise _Captured(dict(kwargs))


def _query(plugin: ClaudePlugin, model: str, level: str | None) -> AsyncIterator[object]:
    return plugin.stream_query(
        stream_id="s",
        model=model,
        system="sys",
        messages=[Message(role="user", content="hi")],
        tools=[],
        cache_breakpoints=[],
        thinking_level=level,
    )


async def _request(plugin: ClaudePlugin, model: str, level: str) -> dict[str, Any]:
    with pytest.raises(_Captured) as captured:
        async for _ in _query(plugin, model, level):
            pass
    return captured.value.kwargs


async def test_each_recorded_model_gets_the_shape_its_capabilities_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fixture_catalog(tmp_path)
    monkeypatch.setattr(AsyncMessages, "stream", _recorder)
    view = CloudCatalogView(_VENDOR, tmp_path)
    plugin = ClaudePlugin(_KEY, view)
    for info in view.models():
        for level in _family_tiers():
            kwargs = await _request(plugin, info.model_id, level)
            assert kwargs["max_tokens"] <= info.max_output_tokens
            if info.hints["thinking_mode"] == "adaptive":
                expected = clamp_thinking_tier(level, info.thinking_tiers, _family_tiers())
                assert kwargs["thinking"] == {"type": "adaptive"}
                assert kwargs["output_config"] == {"effort": expected}, (info.model_id, level)
            else:
                assert kwargs["thinking"]["type"] == "enabled"
                assert 1024 <= kwargs["thinking"]["budget_tokens"] < kwargs["max_tokens"]
                assert "output_config" not in kwargs


# ---------------------------------------------------------------------------
# D5 — Usage.input_tokens is uncached input; nothing is billed twice
# ---------------------------------------------------------------------------


class _FinishedStream:
    """``messages.stream(...)``'s context manager for a turn with no content events."""

    __final: object

    def __init__(self, final: object) -> None:
        self.__final = final

    async def __aenter__(self) -> _FinishedStream:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def __aiter__(self) -> _FinishedStream:
        return self

    async def __anext__(self) -> object:
        raise StopAsyncIteration

    async def get_final_message(self) -> object:
        """The finished message."""
        return self.__final


class _Final:
    """The two fields the plugin reads off the SDK's final message."""

    __usage: SdkUsage

    def __init__(self, usage: SdkUsage) -> None:
        self.__usage = usage

    @property
    def usage(self) -> SdkUsage:
        return self.__usage

    @property
    def stop_reason(self) -> str:
        return "end_turn"


async def test_cached_tokens_are_billed_once_at_the_cache_rates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _load("message_usage.json")
    sdk_usage = SdkUsage.model_validate(
        {
            **recorded["usage"],
            "cache_read_input_tokens": 40_000,
            "cache_creation_input_tokens": 3_000,
        }
    )
    model = recorded["model"]
    await _fixture_catalog(tmp_path)

    def finished(self: object, **kwargs: Any) -> _FinishedStream:
        return _FinishedStream(_Final(sdk_usage))

    monkeypatch.setattr(AsyncMessages, "stream", finished)
    plugin = ClaudePlugin(_KEY, CloudCatalogView(_VENDOR, tmp_path))
    ends = [e async for e in _query(plugin, model, None) if isinstance(e, TurnEnd)]
    usage = ends[0].usage
    # Anthropic's input_tokens already excludes cache reads and writes.
    assert usage.input_tokens == recorded["usage"]["input_tokens"]
    assert usage.cache_read_tokens == 40_000 and usage.cache_write_tokens == 3_000
    pricing = CATALOG_SOURCE.table_pricing(model)
    assert pricing is not None
    tier = pricing.tier_for(usage.input_tokens + 43_000)
    expected = (
        usage.input_tokens * tier.input
        + usage.output_tokens * tier.output
        + 3_000 * tier.cache_write
        + 40_000 * tier.cache_read
    ) / 1e6
    assert usage.usd_cost == pytest.approx(expected)
