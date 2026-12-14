"""Meta's fetched model catalog and the request shape MusePlugin builds from it.

doc/CLOUD_CATALOG.md §3/§7, D1, D2, D5. ``fetch`` runs against a faked
``aiohttp`` session that replays a model list recorded from
``GET https://api.meta.ai/v1/models`` on 2026-12-13 (the response holds no
key or account data: model ids only). Expected model sets are derived from
that recording and from the catalog itself, not hardcoded per model.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path

import aiohttp
import pytest
from openai.resources.responses import AsyncResponses

from kodo.llms import (
    CloudCatalogView,
    CloudModelInfo,
    Message,
    TurnEnd,
    Usage,
    get_cloud_tier_default,
)
from kodo.llms.cloud_catalog import CloudCatalogStore, CloudPricing, table_price
from kodo.llms.meta import CATALOG_SOURCE, MetaCatalogSource, MusePlugin
from kodo.runtime import resolve_model_key

# Recorded 2026-12-13: GET https://api.meta.ai/v1/models (HTTP 200).
_RECORDED_MODEL_LIST: dict[str, object] = {
    "object": "list",
    "data": [
        {"id": "muse-ember-1.1", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-ember-1.0", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-wonder-1.0", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "sam-3.1", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-spark-1.3-contributor", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-voice-transcribe-1.0", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-spark-1.3", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-image-1.0", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-spark-1.2-contributor", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-spark-1.2", "object": "model", "created": 0, "owned_by": "meta"},
        {"id": "muse-spark-1.1", "object": "model", "created": 0, "owned_by": "meta"},
    ],
}

# The Responses API usage example on https://dev.meta.ai/docs/prompt-caching.md
# (2026-12-13), token counts only: cached_tokens is a subset of input_tokens.
_RECORDED_USAGE: dict[str, object] = {
    "input_tokens": 1847,
    "input_tokens_details": {"cached_tokens": 1792},
    "output_tokens": 12,
    "output_tokens_details": {"reasoning_tokens": 8},
    "total_tokens": 1859,
}

_TEXT_LINES = ("spark", "wonder", "ember")


def _listed_ids(payload: Mapping[str, object] = _RECORDED_MODEL_LIST) -> list[str]:
    data = payload["data"]
    assert isinstance(data, list)
    return [str(entry["id"]) for entry in data]


def _expected_drivable(ids: list[str]) -> set[str]:
    """Muse Wonder/Spark/Ember ids that are not contributor variants."""
    return {
        i
        for i in ids
        if i.startswith("muse-")
        and i.split("-")[1] in _TEXT_LINES
        and not i.endswith("-contributor")
    }


class _FakeResponse:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.__payload = payload
        self.__status = status

    def raise_for_status(self) -> None:
        if self.__status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=None,  # type: ignore[arg-type]
                history=(),
                status=self.__status,
            )

    async def json(self, content_type: str | None = None) -> object:
        return self.__payload

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    """Serves one payload per ``after`` cursor value and records each request."""

    def __init__(self, pages: Mapping[str, object], status: int = 200) -> None:
        self.__pages = pages
        self.__status = status
        self.requests: list[tuple[str, dict[str, str], dict[str, str]]] = []

    def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> _FakeResponse:
        self.requests.append((url, dict(headers or {}), dict(params or {})))
        after = (params or {}).get("after", "")
        return _FakeResponse(self.__pages[after], self.__status)


async def _fetch(pages: Mapping[str, object], status: int = 200) -> list[CloudModelInfo]:
    # A fresh source: the suite-wide conftest replays the shared CATALOG_SOURCE's fetch.
    session = _FakeSession(pages, status)
    return await MetaCatalogSource().fetch("test-key", session)  # type: ignore[arg-type]


async def _write_recorded_catalog(kodo_dir: Path) -> list[CloudModelInfo]:
    models = await _fetch({"": _RECORDED_MODEL_LIST})
    CloudCatalogStore(kodo_dir).write("meta", models, 1.0)
    return models


# ---------------------------------------------------------------------------
# fetch: parsing, filter, order, pagination, errors
# ---------------------------------------------------------------------------


async def test_fetch_keeps_exactly_the_drivable_models() -> None:
    models = await _fetch({"": _RECORDED_MODEL_LIST})
    ids = [m.model_id for m in models]
    assert set(ids) == _expected_drivable(_listed_ids())
    assert len(ids) == len(set(ids))


async def test_fetch_reports_listed_ids_it_does_not_recognise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    data = _RECORDED_MODEL_LIST["data"]
    assert isinstance(data, list)
    with caplog.at_level(logging.WARNING, logger="kodo.llms.meta"):
        await _fetch({"": _RECORDED_MODEL_LIST})
    assert not caplog.records  # every recorded id is drivable or dropped on purpose
    new_ids = ["muse-blaze-1.0", "muse-spark-1.4-preview"]
    extra = [{"id": i, "object": "model", "created": 0, "owned_by": "meta"} for i in new_ids]
    with caplog.at_level(logging.WARNING, logger="kodo.llms.meta"):
        models = await _fetch({"": {"object": "list", "data": [*data, *extra]}})
    assert not {m.model_id for m in models} & set(new_ids)
    assert all(i in caplog.text for i in new_ids)


async def test_fetch_returns_api_facts_only() -> None:
    for model in await _fetch({"": _RECORDED_MODEL_LIST}):
        assert model.vendor == "meta"
        assert model.name == model.model_id
        assert model.pricing is None
        assert model.context_window == 0
        assert model.thinking_tiers == ()
        assert model.recommendation == ""


async def test_fetch_sends_the_key_as_a_bearer_token() -> None:
    session = _FakeSession({"": _RECORDED_MODEL_LIST})
    await MetaCatalogSource().fetch("test-key", session)  # type: ignore[arg-type]
    assert session.requests
    url, headers, _ = session.requests[0]
    assert url.startswith("https://api.meta.ai/")
    assert headers["Authorization"] == "Bearer test-key"


async def test_fetch_marks_the_models_that_have_a_contributor_variant() -> None:
    listed = set(_listed_ids())
    for model in await _fetch({"": _RECORDED_MODEL_LIST}):
        variant = f"{model.model_id}-contributor"
        if variant in listed:
            assert model.hints.get("contributor_model_id") == variant
        else:
            assert "contributor_model_id" not in model.hints


async def test_fetch_puts_the_tier_defaults_first_and_unknown_ids_last() -> None:
    data = _RECORDED_MODEL_LIST["data"]
    assert isinstance(data, list)
    unknown = {"id": "muse-spark-9.9", "object": "model", "created": 0, "owned_by": "meta"}
    models = await _fetch({"": {"object": "list", "data": [unknown, *data]}})
    ids = [m.model_id for m in models]
    assert ids[-1] == "muse-spark-9.9"
    # The flagship (first model) is a current tier default.
    defaults = {prefs[0] for prefs in CATALOG_SOURCE.tier_preferences.values()}
    assert ids[0] in defaults


async def test_fetch_never_marks_a_model_deprecated() -> None:
    """Meta's API carries no deprecation signal."""
    assert not any(m.deprecated for m in await _fetch({"": _RECORDED_MODEL_LIST}))


async def test_fetch_follows_the_list_cursor_across_pages() -> None:
    data = _RECORDED_MODEL_LIST["data"]
    assert isinstance(data, list)
    first, second = data[:5], data[5:]
    last_id = str(first[-1]["id"])
    session = _FakeSession(
        {
            "": {"object": "list", "data": first, "has_more": True},
            last_id: {"object": "list", "data": second, "has_more": False},
        }
    )
    models = await MetaCatalogSource().fetch("test-key", session)  # type: ignore[arg-type]
    assert {m.model_id for m in models} == _expected_drivable(_listed_ids())
    assert [params.get("after", "") for _, _, params in session.requests] == ["", last_id]


async def test_fetch_raises_when_the_cursor_does_not_advance() -> None:
    data = _RECORDED_MODEL_LIST["data"]
    assert isinstance(data, list)
    last_id = str(data[-1]["id"])
    page = {"object": "list", "data": data, "has_more": True}
    with pytest.raises(ValueError):
        await _fetch({"": page, last_id: page})


async def test_fetch_raises_on_an_http_error() -> None:
    with pytest.raises(aiohttp.ClientResponseError):
        await _fetch({"": {"error": "unavailable"}}, status=503)


@pytest.mark.parametrize("body", [[], {"object": "list"}, {"data": "nope"}, "html"])
async def test_fetch_raises_on_a_body_that_is_not_a_model_list(body: object) -> None:
    with pytest.raises(ValueError):
        await _fetch({"": body})


async def test_fetch_raises_when_no_model_is_drivable() -> None:
    data = _RECORDED_MODEL_LIST["data"]
    assert isinstance(data, list)
    others = [e for e in data if str(e["id"]) not in _expected_drivable(_listed_ids())]
    with pytest.raises(ValueError):
        await _fetch({"": {"object": "list", "data": others}})


# ---------------------------------------------------------------------------
# enrich: the table fills, the API wins
# ---------------------------------------------------------------------------


async def test_enrich_fills_every_recorded_model_from_the_tables() -> None:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    for model in await _fetch({"": _RECORDED_MODEL_LIST}):
        info = CATALOG_SOURCE.enrich(model)
        assert info.context_window > 0, info.model_id
        assert info.pricing is not None, info.model_id
        assert info.pricing == CATALOG_SOURCE.table_pricing(info.model_id)
        assert info.description, info.model_id
        assert info.recommendation, info.model_id
        assert info.thinking_tiers, info.model_id
        assert set(info.thinking_tiers) <= set(family.tiers)
        assert info.thinking_default in info.thinking_tiers
        assert info.hints.get("contributor_model_id") == model.hints.get("contributor_model_id")


def test_enrich_keeps_values_the_api_reported() -> None:
    reported = CloudModelInfo(
        vendor="meta",
        model_id="muse-spark-1.3",
        name="From the API",
        description="api description",
        recommendation="api blurb",
        context_window=123,
        max_output_tokens=45,
        pricing=table_price(9.0, 9.0, 0.0, 9.0),
        thinking_tiers=("low",),
        thinking_default="low",
        hints={"contributor_model_id": "from-api"},
    )
    info = CATALOG_SOURCE.enrich(reported)
    assert info.name == "From the API"
    assert info.description == "api description"
    assert info.recommendation == "api blurb"
    assert info.context_window == 123
    assert info.max_output_tokens == 45
    assert info.pricing == reported.pricing
    assert info.thinking_tiers == ("low",)
    assert info.thinking_default == "low"
    assert info.hints["contributor_model_id"] == "from-api"


def test_enrich_leaves_an_unknown_model_without_table_facts() -> None:
    info = CATALOG_SOURCE.enrich(CloudModelInfo(vendor="meta", model_id="muse-spark-9.9", name="x"))
    assert info.pricing is None
    assert info.thinking_tiers == ()
    assert info.thinking_default == ""
    assert info.context_window == 0


async def test_a_deprecated_model_is_hidden_but_resolvable(tmp_path: Path) -> None:
    models = await _fetch({"": _RECORDED_MODEL_LIST})
    retired = models[-1]
    models[-1] = CloudModelInfo(
        vendor="meta", model_id=retired.model_id, name=retired.name, deprecated=True
    )
    CloudCatalogStore(tmp_path).write("meta", models, 1.0)
    view = CloudCatalogView("meta", tmp_path)
    assert retired.model_id not in {m.model_id for m in view.models()}
    found = view.get(retired.model_id)
    assert found is not None and found.deprecated


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


def _usage(model: str, input_tokens: int, output_tokens: int, cached: int) -> Usage:
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_write_tokens=0,
        cache_read_tokens=cached,
        model=model,
    )


def _multi_tier_models() -> list[tuple[str, CloudPricing]]:
    priced = [
        (model_id, CATALOG_SOURCE.table_pricing(model_id))
        for model_id in _expected_drivable(_listed_ids())
    ]
    return [(m, p) for m, p in priced if p is not None and len(p.tiers) > 1]


def test_some_recorded_model_has_a_long_context_price_tier() -> None:
    assert _multi_tier_models(), "muse-ember-1.0 bills prompts over 200K at long-context rates"


@pytest.mark.parametrize(("model_id", "pricing"), _multi_tier_models())
def test_long_context_tier_prices_the_whole_prompt_cached_tokens_included(
    model_id: str, pricing: CloudPricing
) -> None:
    base, upper = pricing.tiers[0], pricing.tiers[1]
    threshold = upper.above_input_tokens
    at_threshold = _usage(model_id, threshold // 2, 1000, threshold - threshold // 2)
    above = _usage(model_id, threshold // 2, 1000, threshold - threshold // 2 + 1)

    def expected(usage: Usage, tier: object) -> float:
        return (
            usage.input_tokens * tier.input  # type: ignore[attr-defined]
            + usage.output_tokens * tier.output  # type: ignore[attr-defined]
            + usage.cache_read_tokens * tier.cache_read  # type: ignore[attr-defined]
        ) / 1_000_000

    assert pricing.cost(at_threshold) == pytest.approx(expected(at_threshold, base))
    assert pricing.cost(above) == pytest.approx(expected(above, upper))


def test_contributor_variants_are_priced_below_their_standard_model() -> None:
    variants = [i for i in _listed_ids() if i.endswith("-contributor")]
    assert variants
    for variant in variants:
        standard = CATALOG_SOURCE.table_pricing(variant.removesuffix("-contributor"))
        discounted = CATALOG_SOURCE.table_pricing(variant)
        assert standard is not None and discounted is not None, variant
        assert discounted.base.input < standard.base.input
        assert discounted.base.output < standard.base.output


def test_table_pricing_knows_the_ids_old_session_logs_use() -> None:
    """muse-spark-1.2 (and its contributor id) were Kōdo's only Meta ids before the catalog."""
    for model_id in ("muse-spark-1.2", "muse-spark-1.2-contributor"):
        assert CATALOG_SOURCE.table_pricing(model_id) is not None
        assert model_id.startswith(CATALOG_SOURCE.model_prefix)


# ---------------------------------------------------------------------------
# Tier preferences (D2)
# ---------------------------------------------------------------------------


_CONTRIBUTOR_ON: dict[str, object] = {"meta_contributor_tier": True}


@pytest.mark.parametrize("settings", [{}, _CONTRIBUTOR_ON])
async def test_every_tier_preference_is_a_recorded_drivable_model(
    settings: dict[str, object],
) -> None:
    drivable = _expected_drivable(_listed_ids())
    for tier, preferences in CATALOG_SOURCE.tier_preferences_for(settings).items():
        assert preferences, tier
        assert set(preferences) <= drivable, tier


@pytest.mark.parametrize("tier", ["low", "medium", "high", "max"])
async def test_contributor_mode_defaults_every_tier_to_a_discounted_model(
    tier: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _write_recorded_catalog(tmp_path)
    default = get_cloud_tier_default("meta", tier, tmp_path, _CONTRIBUTOR_ON)
    info = CloudCatalogView("meta", tmp_path).get(default)
    assert info is not None
    variant = info.hints.get("contributor_model_id")
    assert isinstance(variant, str) and variant, default
    sent, usage = await _run(tmp_path, default, None, monkeypatch, contributor=True)
    assert sent["model"] == usage.model == variant


@pytest.mark.parametrize("tier", ["low", "medium", "high", "max"])
async def test_contributor_mode_keeps_an_explicit_pick(tier: str, tmp_path: Path) -> None:
    models = await _write_recorded_catalog(tmp_path)
    for model in models:
        settings: dict[str, object] = {
            **_CONTRIBUTOR_ON,
            "mode": "cloud",
            "active_cloud_vendor": "meta",
            "models": {"cloud": {"meta": {tier: model.model_id}}},
        }
        assert resolve_model_key(settings, tier, tmp_path) == model.model_id


@pytest.mark.parametrize("tier", ["low", "medium", "high", "max"])
async def test_an_unpicked_tier_runs_the_contributor_default_only_when_the_toggle_is_on(
    tier: str, tmp_path: Path
) -> None:
    await _write_recorded_catalog(tmp_path)
    base: dict[str, object] = {"mode": "cloud", "active_cloud_vendor": "meta"}
    on = resolve_model_key({**base, **_CONTRIBUTOR_ON}, tier, tmp_path)
    off = resolve_model_key({**base, "meta_contributor_tier": False}, tier, tmp_path)
    assert on == get_cloud_tier_default("meta", tier, tmp_path, _CONTRIBUTOR_ON)
    assert off == get_cloud_tier_default("meta", tier, tmp_path)


@pytest.mark.parametrize("tier", ["low", "medium", "high", "max"])
async def test_tier_default_is_the_first_preference_in_the_catalog(
    tier: str, tmp_path: Path
) -> None:
    await _write_recorded_catalog(tmp_path)
    assert (
        get_cloud_tier_default("meta", tier, tmp_path) == CATALOG_SOURCE.tier_preferences[tier][0]
    )


@pytest.mark.parametrize("tier", ["low", "medium", "high", "max"])
async def test_tier_default_falls_back_to_the_next_preference(tier: str, tmp_path: Path) -> None:
    preferences = CATALOG_SOURCE.tier_preferences[tier]
    models = [m for m in await _fetch({"": _RECORDED_MODEL_LIST}) if m.model_id != preferences[0]]
    CloudCatalogStore(tmp_path).write("meta", models, 1.0)
    assert get_cloud_tier_default("meta", tier, tmp_path) == preferences[1]


def test_thinking_default_is_in_the_vocabulary() -> None:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    assert family.default in family.tiers


async def test_thinking_vocabulary_is_the_union_of_the_models_tiers() -> None:
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    accepted = {
        tier
        for model in await _fetch({"": _RECORDED_MODEL_LIST})
        for tier in CATALOG_SOURCE.enrich(model).thinking_tiers
    }
    assert accepted == set(family.tiers)


# ---------------------------------------------------------------------------
# MusePlugin request shape (§7) and usage (D5)
# ---------------------------------------------------------------------------


class _RawUsage:
    def __init__(self, raw: Mapping[str, object]) -> None:
        details = raw["input_tokens_details"]
        assert isinstance(details, dict)
        self.input_tokens = int(str(raw["input_tokens"]))
        self.output_tokens = int(str(raw["output_tokens"]))
        self.input_tokens_details = _Cached(int(str(details["cached_tokens"])))


class _Cached:
    def __init__(self, cached_tokens: int) -> None:
        self.cached_tokens = cached_tokens


class _FinalResponse:
    def __init__(self, usage: Mapping[str, object]) -> None:
        self.usage = _RawUsage(usage)
        self.status = "completed"
        self.incomplete_details = None


class _FakeStream:
    def __init__(self, usage: Mapping[str, object]) -> None:
        self.__usage = usage

    async def __aenter__(self) -> _FakeStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def __aiter__(self) -> _FakeStream:
        return self

    async def __anext__(self) -> object:
        raise StopAsyncIteration

    async def get_final_response(self) -> _FinalResponse:
        return _FinalResponse(self.__usage)


async def _run(
    kodo_dir: Path,
    model: str,
    thinking_level: str | None,
    monkeypatch: pytest.MonkeyPatch,
    *,
    contributor: bool = False,
    usage: Mapping[str, object] = _RECORDED_USAGE,
) -> tuple[dict[str, object], Usage]:
    sent: dict[str, object] = {}

    def _stream(*args: object, **kwargs: object) -> _FakeStream:
        sent.update(kwargs)
        return _FakeStream(usage)

    monkeypatch.setattr(AsyncResponses, "stream", _stream)
    plugin = MusePlugin("test-key", CloudCatalogView("meta", kodo_dir), contributor=contributor)
    ends = [
        event
        async for event in plugin.stream_query(
            stream_id="s",
            model=model,
            system="sys",
            messages=[Message(role="user", content="hi")],
            tools=[],
            cache_breakpoints=[],
            thinking_level=thinking_level,
        )
        if isinstance(event, TurnEnd)
    ]
    assert len(ends) == 1
    return sent, ends[0].usage


def _effort(sent: Mapping[str, object]) -> str:
    reasoning = sent["reasoning"]
    assert isinstance(reasoning, dict)
    assert reasoning["summary"] == "auto"
    return str(reasoning.get("effort", ""))


async def _recorded_cases(kodo_dir: Path) -> list[tuple[str, str | None]]:
    models = await _write_recorded_catalog(kodo_dir)
    family = CATALOG_SOURCE.thinking_family
    assert family is not None
    return [(m.model_id, level) for m in models for level in (*family.tiers, None)]


async def test_each_model_gets_its_clamped_tier_and_no_output_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = CloudCatalogView("meta", tmp_path)
    for model, level in await _recorded_cases(tmp_path):
        sent, _ = await _run(tmp_path, model, level, monkeypatch)
        info = view.get(model)
        assert info is not None
        assert sent["model"] == model
        assert _effort(sent) == view.request_tier(model, level)
        assert _effort(sent) in info.thinking_tiers
        assert sent["store"] is False
        assert "max_output_tokens" not in sent


async def test_a_model_without_tiers_gets_no_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    CloudCatalogStore(tmp_path).write(
        "meta", [CloudModelInfo(vendor="meta", model_id="muse-spark-9.9", name="n")], 1.0
    )
    sent, _ = await _run(tmp_path, "muse-spark-9.9", "max", monkeypatch)
    assert _effort(sent) == ""


async def test_contributor_mode_calls_the_listed_variant_within_its_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _write_recorded_catalog(tmp_path)
    view = CloudCatalogView("meta", tmp_path)
    family = view.thinking_family
    assert family is not None
    with_variant = [m for m in view.models() if "contributor_model_id" in m.hints]
    assert with_variant
    for info in with_variant:
        ceiling = info.hints.get("contributor_max_tier", info.thinking_tiers[-1])
        assert isinstance(ceiling, str)
        allowed = family.tiers[: family.tiers.index(ceiling) + 1]
        for level in family.tiers:
            sent, usage = await _run(tmp_path, info.model_id, level, monkeypatch, contributor=True)
            assert sent["model"] == info.hints["contributor_model_id"]
            assert usage.model == sent["model"]
            assert _effort(sent) in allowed
            assert _effort(sent) == (level if level in allowed else allowed[-1])


async def test_a_ceilinged_contributor_variant_drops_max(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _write_recorded_catalog(tmp_path)
    view = CloudCatalogView("meta", tmp_path)
    ceilinged = [m for m in view.models() if "contributor_max_tier" in m.hints]
    assert ceilinged, "muse-spark-1.3-contributor accepts no 'max'"
    for info in ceilinged:
        standard, _ = await _run(tmp_path, info.model_id, "max", monkeypatch)
        contributor, _ = await _run(tmp_path, info.model_id, "max", monkeypatch, contributor=True)
        assert _effort(standard) == "max"
        assert _effort(contributor) == info.hints["contributor_max_tier"]


async def test_contributor_mode_keeps_the_own_id_of_a_model_without_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _write_recorded_catalog(tmp_path)
    view = CloudCatalogView("meta", tmp_path)
    without = [m for m in view.models() if "contributor_model_id" not in m.hints]
    assert without
    for info in without:
        sent, usage = await _run(tmp_path, info.model_id, None, monkeypatch, contributor=True)
        assert sent["model"] == info.model_id
        assert usage.model == info.model_id
        assert _effort(sent) == view.request_tier(info.model_id, None)


async def test_contributor_mode_suffixes_a_model_absent_from_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _write_recorded_catalog(tmp_path)
    sent, usage = await _run(tmp_path, "not-in-the-catalog", None, monkeypatch, contributor=True)
    assert sent["model"] == "not-in-the-catalog-contributor"
    assert usage.model == "not-in-the-catalog-contributor"


async def test_usage_input_tokens_exclude_the_cached_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = await _write_recorded_catalog(tmp_path)
    details = _RECORDED_USAGE["input_tokens_details"]
    assert isinstance(details, dict)
    total, cached = int(str(_RECORDED_USAGE["input_tokens"])), int(str(details["cached_tokens"]))
    _, usage = await _run(tmp_path, models[0].model_id, None, monkeypatch)
    assert usage.input_tokens == total - cached
    assert usage.cache_read_tokens == cached
    assert usage.cache_write_tokens == 0


async def test_usage_input_tokens_never_go_below_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = await _write_recorded_catalog(tmp_path)
    usage_in = {**_RECORDED_USAGE, "input_tokens": 5, "input_tokens_details": {"cached_tokens": 9}}
    _, usage = await _run(tmp_path, models[0].model_id, None, monkeypatch, usage=usage_in)
    assert usage.input_tokens == 0
    assert usage.cache_read_tokens == 9


async def test_cached_tokens_are_billed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = await _write_recorded_catalog(tmp_path)
    view = CloudCatalogView("meta", tmp_path)
    details = _RECORDED_USAGE["input_tokens_details"]
    assert isinstance(details, dict)
    total, cached = int(str(_RECORDED_USAGE["input_tokens"])), int(str(details["cached_tokens"]))
    output = int(str(_RECORDED_USAGE["output_tokens"]))
    for model in models:
        _, usage = await _run(tmp_path, model.model_id, None, monkeypatch)
        info = view.get(model.model_id)
        assert info is not None and info.pricing is not None
        tier = info.pricing.tier_for(total)
        billed_once = (
            (total - cached) * tier.input + cached * tier.cache_read + output * tier.output
        ) / 1e6
        assert info.pricing.cost(usage) == pytest.approx(billed_once), model.model_id
        double_billed = (total * tier.input + cached * tier.cache_read + output * tier.output) / 1e6
        assert info.pricing.cost(usage) < double_billed
