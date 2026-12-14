"""Google's fetched model catalog, its Kōdo tables, its plugin request shape and D5.

The model list is Google's own recorded response
(``test/fixtures/google/models-v1beta.json``, ``GET /v1beta/models`` on
2026-12-13, which carries no key or account data), served by a fake
``aiohttp`` session — no network. Model sets are derived from that fixture and
from the package's tables, never from one hardcoded example.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator, Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import cast

import aiohttp
import openai
import pytest
from openai.resources.chat.completions import AsyncCompletions
from openai.types import CompletionUsage

from kodo.llms import Message, TurnEnd, Usage, get_cloud_tier_default
from kodo.llms.cloud_catalog import (
    CloudCatalogStore,
    CloudCatalogView,
    CloudModelInfo,
    CloudPricing,
)
from kodo.llms.google import (
    CATALOG_SOURCE,
    DEPRECATED_MODELS,
    DISPLAY_ORDER,
    REROUTED_MODELS,
    GeminiPlugin,
    GoogleCatalogSource,
    prices_on,
)

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "google"
_KEY = "test-google-key-never-sent-anywhere"
_TIERS = ("low", "medium", "high", "max")


def _recorded_list() -> dict[str, object]:
    raw = json.loads((_FIXTURES / "models-v1beta.json").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, object], raw)


def _recorded_entries() -> list[dict[str, object]]:
    models = _recorded_list()["models"]
    assert isinstance(models, list)
    return [cast(dict[str, object], m) for m in models]


def _recorded_usage() -> dict[str, dict[str, object]]:
    raw = json.loads((_FIXTURES / "chat-usage.json").read_text(encoding="utf-8"))
    return cast(dict[str, dict[str, object]], raw)


class _FakeResponse:
    """One HTTP response with a JSON *body* and *status*."""

    __body: object
    __status: int

    def __init__(self, body: object, status: int) -> None:
        self.__body = body
        self.__status = status

    def raise_for_status(self) -> None:
        if self.__status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=cast(aiohttp.RequestInfo, None), history=(), status=self.__status
            )

    async def json(self) -> object:
        return self.__body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeSession:
    """Serves *pages* in turn, keyed by the ``pageToken`` each request carries."""

    __pages: Mapping[str, object]
    __status: int
    __requests: list[tuple[str, dict[str, str], dict[str, str]]]

    def __init__(self, pages: Mapping[str, object], status: int = 200) -> None:
        self.__pages = pages
        self.__status = status
        self.__requests = []

    @property
    def requests(self) -> tuple[tuple[str, dict[str, str], dict[str, str]], ...]:
        """Every ``(url, params, headers)`` received, in order."""
        return tuple(self.__requests)

    def get(self, url: str, *, params: dict[str, str], headers: dict[str, str]) -> _FakeResponse:
        self.__requests.append((url, dict(params), dict(headers)))
        return _FakeResponse(self.__pages[params.get("pageToken", "")], self.__status)


def _paged(entries: list[dict[str, object]], pages: int) -> dict[str, object]:
    """*entries* split into *pages* pages chained by ``nextPageToken``."""
    size = -(-len(entries) // pages)
    chunks = [entries[i : i + size] for i in range(0, len(entries), size)]
    served: dict[str, object] = {}
    for index, chunk in enumerate(chunks):
        page: dict[str, object] = {"models": chunk}
        if index + 1 < len(chunks):
            page["nextPageToken"] = f"token-{index + 1}"
        served["" if index == 0 else f"token-{index}"] = page
    return served


async def _fetch(pages: Mapping[str, object], status: int = 200) -> list[CloudModelInfo]:
    # A fresh source: the suite-wide conftest replays the shared CATALOG_SOURCE's fetch.
    session = _FakeSession(pages, status)
    return await GoogleCatalogSource().fetch(_KEY, cast(aiohttp.ClientSession, session))


async def _fetched() -> list[CloudModelInfo]:
    return await _fetch({"": _recorded_list()})


async def _store_fetched(kodo_dir: Path) -> list[CloudModelInfo]:
    models = await _fetched()
    CloudCatalogStore(kodo_dir).write("google", models, 1.0)
    return models


def _passes_api_fields(entry: Mapping[str, object]) -> bool:
    methods = entry.get("supportedGenerationMethods")
    limit = entry.get("inputTokenLimit")
    return (
        isinstance(methods, list)
        and "generateContent" in methods
        and "batchGenerateContent" in methods
        and entry.get("thinking") is True
        and isinstance(limit, int)
        and limit >= 1_048_576
    )


def _entry_id(entry: Mapping[str, object]) -> str:
    return str(entry["name"]).removeprefix("models/")


# ---------------------------------------------------------------------------
# fetch: parsing, filter, deprecation, order, pagination, failures
# ---------------------------------------------------------------------------


async def test_fetch_keeps_exactly_the_models_the_filter_rule_admits() -> None:
    kept = {m.model_id for m in await _fetched()}
    expected = {
        _entry_id(e)
        for e in _recorded_entries()
        if _passes_api_fields(e) and not _entry_id(e).endswith("-latest")
    }
    assert kept == expected
    assert kept, "premise: the recorded list holds drivable models"


async def test_fetch_drops_the_moving_latest_aliases() -> None:
    aliases = {
        _entry_id(e)
        for e in _recorded_entries()
        if _passes_api_fields(e) and _entry_id(e).endswith("-latest")
    }
    assert aliases, "premise: the recorded list has -latest aliases that pass the API fields"
    assert aliases.isdisjoint(m.model_id for m in await _fetched())


async def test_fetch_reports_api_facts_only() -> None:
    by_id = {_entry_id(e): e for e in _recorded_entries()}
    for model in await _fetched():
        entry = by_id[model.model_id]
        assert model.vendor == "google"
        assert model.name == entry["displayName"]
        assert model.description == entry["description"]
        assert model.context_window == entry["inputTokenLimit"]
        assert model.max_output_tokens == entry["outputTokenLimit"]
        assert model.pricing is None and model.thinking_tiers == () and model.recommendation == ""


async def test_fetch_flags_the_tables_deprecated_models() -> None:
    models = await _fetched()
    flagged = {m.model_id for m in models if m.deprecated}
    assert flagged == DEPRECATED_MODELS & {m.model_id for m in models}
    assert flagged, "premise: the recorded list still lists deprecated models"


async def test_fetch_puts_the_flagship_order_first_then_the_api_order() -> None:
    models = [m.model_id for m in await _fetched()]
    ranked = [m for m in DISPLAY_ORDER if m in models]
    assert models[: len(ranked)] == ranked
    api_order = [_entry_id(e) for e in _recorded_entries()]
    rest = models[len(ranked) :]
    assert rest == sorted(rest, key=api_order.index)


async def test_fetch_reads_every_page_with_the_key_in_a_header() -> None:
    single = await _fetched()
    session = _FakeSession(_paged(_recorded_entries(), 3))
    paged = await GoogleCatalogSource().fetch(_KEY, cast(aiohttp.ClientSession, session))
    assert paged == single
    assert [params.get("pageToken", "") for _, params, _ in session.requests] == [
        "",
        "token-1",
        "token-2",
    ]
    for url, params, headers in session.requests:
        assert headers == {"x-goog-api-key": _KEY}
        assert _KEY not in url and _KEY not in params.values()


async def test_fetch_raises_on_an_http_error() -> None:
    with pytest.raises(aiohttp.ClientResponseError):
        await _fetch({"": _recorded_list()}, status=403)


@pytest.mark.parametrize(
    "body",
    [[1, 2], {"models": "nope"}, {"models": []}, {}],
    ids=["not-an-object", "models-not-a-list", "empty", "no-models-field"],
)
async def test_fetch_raises_on_a_body_without_drivable_models(body: object) -> None:
    with pytest.raises(ValueError):
        await _fetch({"": body})


async def test_fetch_raises_on_a_repeated_page_token() -> None:
    looping = {"": {"models": [], "nextPageToken": "again"}, "again": {"nextPageToken": "again"}}
    with pytest.raises(ValueError):
        await _fetch(looping)


# ---------------------------------------------------------------------------
# enrich: the API wins, the tables fill the gaps
# ---------------------------------------------------------------------------


async def test_enrich_fills_price_tiers_and_recommendation_from_the_tables() -> None:
    today = prices_on(date.today())
    for fetched in await _fetched():
        model = CATALOG_SOURCE.enrich(fetched)
        assert model.pricing == today.get(REROUTED_MODELS.get(model.model_id, model.model_id))
        assert set(model.thinking_tiers) <= set(_family_tiers())
        assert (model.name, model.context_window, model.max_output_tokens) == (
            fetched.name,
            fetched.context_window,
            fetched.max_output_tokens,
        )
        if model.thinking_default:
            assert model.thinking_default in model.thinking_tiers


async def test_enrich_never_overrides_an_api_value() -> None:
    api_price = CloudPricing.from_json({"tiers": [{"input": 9.0, "output": 9.0}], "source": "api"})
    for fetched in await _fetched():
        reported = dataclasses.replace(
            fetched,
            pricing=api_price,
            thinking_tiers=("high",),
            thinking_default="high",
            recommendation="from the API",
        )
        model = CATALOG_SOURCE.enrich(reported)
        assert model.pricing == api_price
        assert model.thinking_tiers == ("high",) and model.thinking_default == "high"
        assert model.recommendation == "from the API"


async def test_enrich_marks_a_table_deprecated_model_fetched_before_the_table_listed_it() -> None:
    for fetched in await _fetched():
        unflagged = dataclasses.replace(fetched, deprecated=False)
        model = CATALOG_SOURCE.enrich(unflagged)
        assert model.deprecated == (fetched.model_id in DEPRECATED_MODELS)


async def test_every_visible_model_has_a_recommendation_or_is_unpriced() -> None:
    """A model Google documents (it has a price row) carries Kōdo's blurb too."""
    for fetched in await _fetched():
        model = CATALOG_SOURCE.enrich(fetched)
        if not model.deprecated and model.pricing is not None:
            assert model.recommendation, model.model_id


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


def _usage(model: str, *, input_tokens: int, output: int = 0, cache_read: int = 0) -> Usage:
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output,
        cache_write_tokens=0,
        cache_read_tokens=cache_read,
        model=model,
    )


def test_a_long_prompt_tier_applies_above_its_threshold() -> None:
    tiered = {m: p for m, p in prices_on(date.today()).items() if len(p.tiers) > 1}
    assert tiered, "premise: some Google model has a long-prompt price tier"
    for model_id, pricing in tiered.items():
        for tier in pricing.tiers[1:]:
            at = _usage(model_id, input_tokens=tier.above_input_tokens, output=1000)
            above = _usage(model_id, input_tokens=tier.above_input_tokens + 1, output=1000)
            assert pricing.tier_for(tier.above_input_tokens) != tier
            assert pricing.tier_for(tier.above_input_tokens + 1) == tier
            assert pricing.cost(above) > pricing.cost(at)


def test_table_pricing_uses_todays_prices_by_exact_id() -> None:
    today = prices_on(date.today())
    for model_id, pricing in today.items():
        assert CATALOG_SOURCE.table_pricing(model_id) == pricing
        assert CATALOG_SOURCE.table_pricing(f"{model_id}-not-a-real-suffix") is None


def test_scheduled_price_changes_take_effect_on_their_day() -> None:
    """The flash price doubling and the Gemini 4 cache-write charge start on their dates."""
    days = [date(2026, 12, 13) + timedelta(days=n) for n in range(60)]
    changes = [
        (day, model_id)
        for before, day in zip(days, days[1:], strict=False)
        for model_id in prices_on(day)
        if prices_on(before)[model_id] != prices_on(day)[model_id]
    ]
    assert {day for day, _ in changes} == {date(2027, 1, 1), date(2027, 1, 12)}
    for day, model_id in changes:
        old = prices_on(day - timedelta(days=1))[model_id].base
        new = prices_on(day)[model_id].base
        if new.input != old.input:
            assert new.input == pytest.approx(old.input * 2)
            assert new.output == pytest.approx(old.output * 2)
        else:
            assert old.cache_write == 0.0
            assert new.cache_write == pytest.approx(new.input * 1.25)


async def test_a_model_without_a_price_row_is_shown_as_price_unknown(tmp_path: Path) -> None:
    """D1: a drivable model the pricing table lacks is still listed, unpriced."""
    models = await _fetched()
    visible = next(m for m in models if not m.deprecated)
    unknown = dataclasses.replace(visible, model_id="gemini-unlisted-test-model")
    assert CATALOG_SOURCE.table_pricing(unknown.model_id) is None
    CloudCatalogStore(tmp_path).write("google", [*models, unknown], 1.0)
    shown = {m.model_id: m for m in CloudCatalogView("google", tmp_path).models()}
    assert unknown.model_id in shown
    assert shown[unknown.model_id].pricing is None


async def test_rerouted_models_are_hidden_but_priced_and_driven_as_their_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store_fetched(tmp_path)
    view = CloudCatalogView("google", tmp_path)
    visible = {m.model_id for m in view.models()}
    listed = {m.model_id for m in await _fetched()}
    assert REROUTED_MODELS, "premise: Google reroutes some deprecated ids"
    for old, new in REROUTED_MODELS.items():
        assert old in DEPRECATED_MODELS and old not in visible, old
        assert CATALOG_SOURCE.table_pricing(old) == CATALOG_SOURCE.table_pricing(new) is not None
        if old not in listed:
            continue
        served, replacement = view.get(old), view.get(new)
        assert served is not None and replacement is not None, old
        assert served.pricing == replacement.pricing
        assert served.thinking_tiers == replacement.thinking_tiers
        for level in _family_tiers():
            kwargs = await _request(tmp_path, old, level, monkeypatch)
            assert kwargs["reasoning_effort"] == view.request_tier(new, level), (old, level)


# ---------------------------------------------------------------------------
# Tier preferences (D2) and the thinking family
# ---------------------------------------------------------------------------


def _family_tiers() -> tuple[str, ...]:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    return family.tiers


async def test_each_tiers_first_preference_is_a_visible_fetched_model(tmp_path: Path) -> None:
    await _store_fetched(tmp_path)
    visible = {m.model_id for m in CloudCatalogView("google", tmp_path).models()}
    for tier in _TIERS:
        preferences = CATALOG_SOURCE.tier_preferences[tier]
        assert preferences[0] in visible, tier
        assert get_cloud_tier_default("google", tier, tmp_path) == preferences[0]


async def test_every_preference_is_a_drivable_model() -> None:
    fetched = {m.model_id for m in await _fetched() if not m.deprecated}
    for tier in _TIERS:
        assert set(CATALOG_SOURCE.tier_preferences[tier]) <= fetched, tier


async def test_a_missing_preference_falls_back_to_the_next(tmp_path: Path) -> None:
    models = await _fetched()
    for tier in _TIERS:
        preferences = CATALOG_SOURCE.tier_preferences[tier]
        assert len(preferences) > 1, tier
        kept = [m for m in models if m.model_id != preferences[0]]
        CloudCatalogStore(tmp_path).write("google", kept, 1.0)
        assert get_cloud_tier_default("google", tier, tmp_path) == preferences[1]


async def test_thinking_vocabulary_is_the_ordered_union_of_the_models_tiers() -> None:
    accepted = {t for m in await _fetched() for t in CATALOG_SOURCE.enrich(m).thinking_tiers}
    assert set(_family_tiers()) == accepted


async def test_thinking_default_is_the_flagships_own() -> None:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    flagship = CATALOG_SOURCE.enrich((await _fetched())[0])
    assert family.default == flagship.thinking_default


# ---------------------------------------------------------------------------
# Plugin request shape, read from the fetched catalog
# ---------------------------------------------------------------------------


class _Captured(Exception):
    """Raised by the fake ``create`` to hand the request kwargs to the test."""

    __kwargs: dict[str, object]

    def __init__(self, kwargs: dict[str, object]) -> None:
        super().__init__("captured")
        self.__kwargs = kwargs

    @property
    def kwargs(self) -> dict[str, object]:
        return dict(self.__kwargs)


def _recorder(*args: object, **kwargs: object) -> object:
    raise _Captured(dict(kwargs))


async def _request(
    kodo_dir: Path, model: str, level: str | None, monkeypatch: pytest.MonkeyPatch
) -> dict[str, object]:
    monkeypatch.setattr(AsyncCompletions, "create", _recorder)
    plugin = GeminiPlugin("test-key", CloudCatalogView("google", kodo_dir))
    stream = plugin.stream_query(
        stream_id="s",
        model=model,
        system="sys",
        messages=[Message(role="user", content="hi")],
        tools=[],
        cache_breakpoints=[],
        thinking_level=level,
    )
    with pytest.raises(_Captured) as captured:
        async for _ in stream:
            pass
    return captured.value.kwargs


async def test_each_model_gets_its_own_clamped_tier_and_no_output_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store_fetched(tmp_path)
    view = CloudCatalogView("google", tmp_path)
    for model in view.models():
        for level in (*_family_tiers(), None):
            kwargs = await _request(tmp_path, model.model_id, level, monkeypatch)
            sent = kwargs["reasoning_effort"]
            if model.thinking_tiers:
                assert sent in model.thinking_tiers, (model.model_id, level)
                assert sent == view.request_tier(model.model_id, level)
            else:
                assert sent is openai.NOT_GIVEN, (model.model_id, level)
            assert "max_tokens" not in kwargs and "extra_body" not in kwargs


async def test_a_tier_a_model_lacks_is_clamped_to_its_nearest_lower_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store_fetched(tmp_path)
    tiers = _family_tiers()
    top = tiers[-1]
    capped = [m for m in CloudCatalogView("google", tmp_path).models() if m.thinking_tiers]
    capped = [m for m in capped if top not in m.thinking_tiers]
    assert capped, "premise: some Google model lacks the vocabulary's top tier"
    for model in capped:
        kwargs = await _request(tmp_path, model.model_id, top, monkeypatch)
        below = [t for t in tiers[:-1] if t in model.thinking_tiers]
        assert kwargs["reasoning_effort"] == below[-1]


# ---------------------------------------------------------------------------
# D5: uncached input, thinking billed as output
# ---------------------------------------------------------------------------


class _Chunk:
    """A stream chunk that carries only usage, as Google's final chunk does."""

    __usage: object

    def __init__(self, usage: object) -> None:
        self.__usage = usage

    @property
    def usage(self) -> object:
        return self.__usage

    @property
    def choices(self) -> list[object]:
        return []


class _Stream:
    """An async iterator over *chunks*, standing in for the SDK's stream."""

    __chunks: Iterator[_Chunk]

    def __init__(self, chunks: list[_Chunk]) -> None:
        self.__chunks = iter(chunks)

    def __aiter__(self) -> _Stream:
        return self

    async def __anext__(self) -> _Chunk:
        try:
            return next(self.__chunks)
        except StopIteration:
            raise StopAsyncIteration from None


async def _turn_usage(
    raw_usage: dict[str, object] | CompletionUsage, model: str, monkeypatch: pytest.MonkeyPatch
) -> Usage:
    usage = (
        raw_usage
        if isinstance(raw_usage, CompletionUsage)
        else CompletionUsage.model_validate(raw_usage)
    )

    async def create(*args: object, **kwargs: object) -> _Stream:
        return _Stream([_Chunk(usage)])

    monkeypatch.setattr(AsyncCompletions, "create", create)
    plugin = GeminiPlugin("test-key", CloudCatalogView("google", Path("/nonexistent-kodo-dir")))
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


async def test_recorded_usage_bills_thinking_tokens_as_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for model, record in _recorded_usage().items():
        raw = cast(dict[str, int], record["usage"])
        usage = await _turn_usage(dict(raw), model, monkeypatch)
        assert usage.input_tokens == raw["prompt_tokens"]
        assert usage.output_tokens == raw["total_tokens"] - raw["prompt_tokens"]
        assert usage.output_tokens >= raw["completion_tokens"]
        assert usage.cache_read_tokens == 0


@pytest.mark.parametrize(("prompt", "cached"), [(1000, 400), (1000, 1000), (10, 50)])
async def test_cached_tokens_are_not_billed_twice(
    prompt: int, cached: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = next(m for m, p in prices_on(date.today()).items() if p.base.cache_read > 0)
    raw: dict[str, object] = {
        "prompt_tokens": prompt,
        "completion_tokens": 10,
        "total_tokens": prompt + 10,
        "prompt_tokens_details": {"cached_tokens": cached},
    }
    usage = await _turn_usage(raw, model, monkeypatch)
    assert usage.input_tokens == max(0, prompt - cached)
    assert usage.cache_read_tokens == cached
    pricing = prices_on(date.today())[model]
    tier = pricing.base
    expected = max(0, prompt - cached) * tier.input + cached * tier.cache_read + 10 * tier.output
    assert pricing.cost(usage) == pytest.approx(expected / 1e6)


def _first_day_cache_writes_are_billed() -> tuple[date, str]:
    """The first day (from today) a priced model bills cache writes, and that model."""
    for offset in range(800):
        day = date.today() + timedelta(days=offset)
        billed = [m for m, p in prices_on(day).items() if p.base.cache_write > 0]
        if billed:
            return day, billed[0]
    raise AssertionError("premise: some Google model bills cache writes")


@pytest.mark.parametrize(
    ("prompt", "cached", "written"), [(1000, 0, 300), (1000, 400, 600), (100, 0, 500)]
)
async def test_cache_writes_are_reported_and_billed_at_the_write_rate(
    prompt: int, cached: int, written: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    day, model = _first_day_cache_writes_are_billed()
    raw: dict[str, object] = {
        "prompt_tokens": prompt,
        "completion_tokens": 10,
        "total_tokens": prompt + 10,
        "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
    }
    usage = await _turn_usage(raw, model, monkeypatch)
    uncached = max(0, prompt - cached - written)
    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (
        uncached,
        cached,
        written,
    )
    tier = prices_on(day)[model].base
    expected = (
        uncached * tier.input + cached * tier.cache_read + written * tier.cache_write
    ) + 10 * tier.output
    assert prices_on(day)[model].cost(usage) == pytest.approx(expected / 1e6)


async def test_a_null_cache_write_count_reports_no_cache_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw: dict[str, object] = {
        "prompt_tokens": 9701,
        "completion_tokens": 5,
        "total_tokens": 9706,
        "prompt_tokens_details": {
            "audio_tokens": None,
            "cache_write_tokens": None,
            "cached_tokens": 6123,
        },
    }
    model = next(iter(prices_on(date.today())))
    usage = await _turn_usage(raw, model, monkeypatch)
    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (
        9701 - 6123,
        6123,
        0,
    )


class _SdkWithoutCacheWrites:
    """``prompt_tokens_details`` as openai before 2.54 builds it: no ``cache_write_tokens``."""

    __cached_tokens: int

    def __init__(self, cached_tokens: int) -> None:
        """Hold the cache-hit count.

        Args:
            cached_tokens (int): ``cached_tokens`` as Google reported it.
        """
        self.__cached_tokens = cached_tokens

    @property
    def cached_tokens(self) -> int:
        """The cache-hit count."""
        return self.__cached_tokens


async def test_usage_without_a_cache_write_field_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The openai floor (2.41) declares no cache_write_tokens; a turn must still end."""
    usage = CompletionUsage.model_construct(
        prompt_tokens=9701,
        completion_tokens=5,
        total_tokens=9706,
        prompt_tokens_details=_SdkWithoutCacheWrites(6123),
    )
    model = next(iter(prices_on(date.today())))
    result = await _turn_usage(usage, model, monkeypatch)
    assert (result.input_tokens, result.cache_read_tokens, result.cache_write_tokens) == (
        9701 - 6123,
        6123,
        0,
    )
