"""Behavior tests for OpenAI's catalog source (``kodo.llms.openai.OpenAICatalogSource``).

Driven by ``test/fixtures/openai/models_list.json``, a ``GET /v1/models``
response recorded on 2026-12-13 (it carries no account data — OpenAI's model
objects hold only id, object, created, owned_by and shutdown_date). A fake
``aiohttp`` session serves it; no test touches the network. Expectations are
read off the fixture and the source's own tables wherever the rule allows it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from kodo.llms import CloudCatalogView, Usage, get_cloud_tier_default
from kodo.llms.cloud_catalog import CloudCatalogStore, CloudModelInfo, clamp_thinking_tier
from kodo.llms.openai import OpenAICatalogSource

_FIXTURE = Path(__file__).parent / "fixtures" / "openai" / "models_list.json"
_VENDOR = "openai"
_KEY = "sk-test-openai-catalog"
#: The id marker of OpenAI's "Healthcare model configurations", which have no
#: model page, so the tables price them but cannot describe them.
_HEALTHCARE = "-healthcare"


def _recorded() -> dict[str, object]:
    return cast(dict[str, object], json.loads(_FIXTURE.read_text(encoding="utf-8")))


def _rows() -> list[dict[str, object]]:
    return cast(list[dict[str, object]], _recorded()["data"])


# The drivable lineup the module's filter rule yields on the recorded list,
# flagship first. Pinned on purpose: the fixture is frozen, so this is the
# rule's golden output.
_EXPECTED_IDS = [
    "gpt-6.3-astra",
    "gpt-6.3-astra-healthcare",
    "gpt-6.2-astra",
    "gpt-6.2-astra-healthcare",
    "gpt-6.2-sol",
    "gpt-6.2-sol-healthcare",
    "gpt-6.1-sol",
    "gpt-6.1-sol-healthcare",
    "gpt-6.1-terra",
    "gpt-6.1-terra-healthcare",
    "gpt-6-astra",
    "gpt-6-astra-healthcare",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-6-luna-healthcare",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.5-2026-04-23",
    "gpt-5.5-pro",
    "gpt-5.5-pro-2026-04-23",
    "gpt-5.4",
    "gpt-5.4-2026-03-05",
    "gpt-5.4-pro",
    "gpt-5.4-pro-2026-03-05",
    "gpt-5.4-mini",
    "gpt-5.4-mini-2026-03-17",
    "gpt-5.4-nano",
    "gpt-5.4-nano-2026-03-17",
    "gpt-5.3-codex",
    "gpt-5.2",
    "gpt-5.2-2025-12-11",
    "gpt-5.2-pro",
    "gpt-5.2-pro-2025-12-11",
    "gpt-5.1",
    "gpt-5.1-2025-11-13",
]


class _FakeResponse:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.__payload = payload
        self.__status = status

    def raise_for_status(self) -> None:
        if self.__status >= 400:
            raise aiohttp.ClientResponseError(
                aiohttp.RequestInfo(URL("https://api.openai.com/v1/models"), "GET", _HEADERS),
                (),
                status=self.__status,
            )

    async def json(self) -> object:
        return self.__payload

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


_HEADERS = CIMultiDictProxy(CIMultiDict[str]())


class _FakeSession:
    """Serves one page per ``get`` call and records each request."""

    def __init__(self, pages: list[object], status: int = 200) -> None:
        self.__pages = list(pages)
        self.__status = status
        self.__requests: list[tuple[str, Mapping[str, str], Mapping[str, str] | None]] = []

    @property
    def requests(self) -> list[tuple[str, Mapping[str, str], Mapping[str, str] | None]]:
        """Every ``get`` call so far, as ``(url, headers, params)``."""
        return list(self.__requests)

    def get(
        self, url: str, headers: Mapping[str, str], params: Mapping[str, str] | None = None
    ) -> _FakeResponse:
        self.__requests.append((url, headers, params))
        return _FakeResponse(self.__pages.pop(0), self.__status)


async def _fetch(
    pages: list[object], status: int = 200
) -> tuple[list[CloudModelInfo], _FakeSession]:
    session = _FakeSession(pages, status)
    models = await OpenAICatalogSource().fetch(_KEY, cast(aiohttp.ClientSession, session))
    return models, session


def _store(tmp_path: Path, models: list[CloudModelInfo]) -> CloudCatalogView:
    CloudCatalogStore(tmp_path).write(_VENDOR, models, 1.0)
    return CloudCatalogView(_VENDOR, tmp_path)


async def _fixture_view(tmp_path: Path) -> CloudCatalogView:
    models, _ = await _fetch([_recorded()])
    return _store(tmp_path, models)


# ---------------------------------------------------------------------------
# fetch: request, filter, order, deprecated flag
# ---------------------------------------------------------------------------


async def test_fetch_keeps_the_drivable_models_flagship_first() -> None:
    models, _ = await _fetch([_recorded()])
    assert [m.model_id for m in models] == _EXPECTED_IDS


def test_the_source_is_live(live_catalog_vendors: frozenset[str]) -> None:
    """A live source gets the server's and kodo-harbor's automatic refreshes (§12)."""
    assert _VENDOR in live_catalog_vendors


async def test_fetch_asks_openais_model_list_with_the_key() -> None:
    _, session = await _fetch([_recorded()])
    assert len(session.requests) == 1
    url, headers, params = session.requests[0]
    assert url == "https://api.openai.com/v1/models"
    assert headers["Authorization"] == f"Bearer {_KEY}"
    assert params is None


async def test_fetch_flags_shutdown_dated_models_deprecated() -> None:
    shutdown = {str(r["id"]): r["shutdown_date"] is not None for r in _rows()}
    models, _ = await _fetch([_recorded()])
    assert any(m.deprecated for m in models) and not all(m.deprecated for m in models)
    for model in models:
        assert model.deprecated is shutdown[model.model_id], model.model_id


async def test_fetch_returns_api_facts_only() -> None:
    created = {str(r["id"]): r["created"] for r in _rows()}
    models, _ = await _fetch([_recorded()])
    for model in models:
        assert model.vendor == _VENDOR
        assert model.name == model.model_id
        assert model.created == created[model.model_id]
        assert model.pricing is None and model.thinking_tiers == () and model.context_window == 0


async def test_fetch_drops_every_listed_non_drivable_model() -> None:
    models, _ = await _fetch([_recorded()])
    kept = {m.model_id for m in models}
    dropped = {str(r["id"]) for r in _rows()} - kept
    for marker in ("-search-api", "audio", "realtime", "image", "tts"):
        assert any(marker in model_id for model_id in dropped), marker
        assert not any(marker in model_id for model_id in kept), marker
    assert not any(model_id.startswith("gpt-4") for model_id in kept)
    assert "chat-latest" in dropped


async def test_fetch_follows_cursors_across_pages() -> None:
    rows = _rows()
    cut = [0, 30, 60, len(rows)]
    pages: list[object] = []
    for i in range(3):
        chunk = rows[cut[i] : cut[i + 1]]
        last = i == 2
        pages.append(
            {"object": "list", "data": chunk, "has_more": not last, "last_id": chunk[-1]["id"]}
        )
    single, _ = await _fetch([_recorded()])
    paged, session = await _fetch(pages)
    assert paged == single
    assert [params for _, _, params in session.requests] == [
        None,
        {"after": rows[29]["id"]},
        {"after": rows[59]["id"]},
    ]


async def test_fetch_keeps_a_future_model_without_table_facts() -> None:
    future = {"id": "gpt-7-astra", "object": "model", "created": 1, "shutdown_date": None}
    models, _ = await _fetch([{"object": "list", "data": [future, *_rows()]}])
    assert models[0].model_id == "gpt-7-astra"
    enriched = OpenAICatalogSource().enrich(models[0])
    assert enriched.pricing is None and enriched.thinking_tiers == ()
    assert enriched.name == "gpt-7-astra"


@pytest.mark.parametrize(
    "body",
    [
        [],
        {"object": "list"},
        {"object": "list", "data": [], "has_more": True},
    ],
)
async def test_fetch_rejects_a_malformed_page(body: object) -> None:
    with pytest.raises(ValueError):
        await _fetch([body])


async def test_fetch_raises_on_an_http_error() -> None:
    with pytest.raises(aiohttp.ClientResponseError):
        await _fetch([{"error": {"message": "Incorrect API key"}}], status=401)


# ---------------------------------------------------------------------------
# enrich: tables fill, API wins
# ---------------------------------------------------------------------------


async def test_enrich_fills_every_current_model_from_the_tables(tmp_path: Path) -> None:
    view = await _fixture_view(tmp_path)
    for model in view.models():
        if _HEALTHCARE in model.model_id:
            continue
        assert model.context_window > 0, model.model_id
        assert model.name != model.model_id, model.model_id
        assert model.description, model.model_id
        assert model.max_output_tokens > 0, model.model_id
        assert model.pricing is not None and model.pricing.source == "table", model.model_id
        assert model.thinking_tiers, model.model_id
        assert model.thinking_default in ("", *model.thinking_tiers), model.model_id


async def test_a_model_without_a_facts_row_is_still_listed_and_priced(tmp_path: Path) -> None:
    """D1: the healthcare configurations have no model page, yet they still show."""
    view = await _fixture_view(tmp_path)
    healthcare = [m for m in view.models() if _HEALTHCARE in m.model_id]
    assert healthcare
    for model in healthcare:
        assert model.name == model.model_id and model.thinking_tiers == (), model.model_id
        assert model.pricing is not None, model.model_id
        assert view.request_tier(model.model_id, "high") == "", model.model_id


async def test_every_tier_default_model_carries_a_recommendation(tmp_path: Path) -> None:
    view = await _fixture_view(tmp_path)
    for tier in OpenAICatalogSource().tier_preferences:
        model_id = get_cloud_tier_default(_VENDOR, tier, tmp_path)
        info = view.get(model_id)
        assert info is not None and info.recommendation, (tier, model_id)


def test_enrich_keeps_values_the_api_reported() -> None:
    source = OpenAICatalogSource()
    from_api = CloudModelInfo(
        vendor=_VENDOR,
        model_id=_EXPECTED_IDS[0],
        name="API name",
        description="API description",
        context_window=7,
        max_output_tokens=3,
        thinking_tiers=("high",),
        thinking_default="high",
    )
    enriched = source.enrich(from_api)
    assert enriched.name == "API name"
    assert enriched.description == "API description"
    assert (enriched.context_window, enriched.max_output_tokens) == (7, 3)
    assert enriched.thinking_tiers == ("high",) and enriched.thinking_default == "high"
    assert enriched.pricing == source.table_pricing(from_api.model_id)


async def test_a_dated_snapshot_shares_its_aliases_facts(tmp_path: Path) -> None:
    view = await _fixture_view(tmp_path)
    by_id = {m.model_id: m for m in CloudCatalogStore(tmp_path).read(_VENDOR).models}
    snapshots = [i for i in by_id if i[-10:-6].isdigit() and i[:-11] in by_id]
    assert snapshots
    for snapshot_id in snapshots:
        snapshot, alias = by_id[snapshot_id], by_id[snapshot_id[:-11]]
        assert snapshot.name == f"{alias.name} ({snapshot_id[-10:]})"
        assert snapshot.pricing == alias.pricing
        assert snapshot.thinking_tiers == alias.thinking_tiers
        assert snapshot.context_window == alias.context_window
    assert view.get(snapshots[0]) is not None


async def test_the_thinking_vocabulary_is_the_union_of_the_models_tiers(tmp_path: Path) -> None:
    view = await _fixture_view(tmp_path)
    family = OpenAICatalogSource().thinking_family
    assert family is not None
    accepted = {
        t for m in CloudCatalogStore(tmp_path).read(_VENDOR).models for t in m.thinking_tiers
    }
    assert set(family.tiers) == accepted
    assert family.default in family.tiers
    flagship = view.models()[0]
    assert flagship.thinking_default in ("", family.default)


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


def _usage(model: str, input_tokens: int, output: int = 0, read: int = 0, write: int = 0) -> Usage:
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output,
        cache_write_tokens=write,
        cache_read_tokens=read,
        model=model,
    )


async def test_long_context_prompts_switch_to_the_higher_rates(tmp_path: Path) -> None:
    view = await _fixture_view(tmp_path)
    tiered = [m for m in view.models() if m.pricing is not None and len(m.pricing.tiers) > 1]
    assert tiered
    for model in tiered:
        assert model.pricing is not None
        base, long_context = model.pricing.tiers
        limit = long_context.above_input_tokens
        at_limit = model.pricing.cost(_usage(model.model_id, limit, output=1000))
        above = model.pricing.cost(_usage(model.model_id, limit + 1, output=1000))
        assert at_limit == pytest.approx((limit * base.input + 1000 * base.output) / 1e6)
        assert above == pytest.approx(
            ((limit + 1) * long_context.input + 1000 * long_context.output) / 1e6
        )
        assert long_context.input > base.input and long_context.output > base.output


async def test_cache_reads_never_cost_more_than_uncached_input(tmp_path: Path) -> None:
    view = await _fixture_view(tmp_path)
    for model in view.models():
        assert model.pricing is not None
        assert 0.0 < model.pricing.base.cache_read <= model.pricing.base.input, model.model_id
        assert model.pricing.base.cache_write >= model.pricing.base.input, model.model_id


def test_table_pricing_prices_ids_old_session_logs_name() -> None:
    """Every id Kōdo ever drove before the live catalog (the GPT-5.6 lineup) stays priced."""
    source = OpenAICatalogSource()
    for model_id in ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"):
        assert source.table_pricing(model_id) is not None, model_id
    assert source.table_pricing("gpt-5.5-2026-04-23") == source.table_pricing("gpt-5.5")
    assert source.table_pricing("gpt-4o") is None


# ---------------------------------------------------------------------------
# Tier preferences (D2)
# ---------------------------------------------------------------------------


async def test_each_tier_resolves_to_its_first_preference_on_todays_list(tmp_path: Path) -> None:
    await _fixture_view(tmp_path)
    for tier, preferred in OpenAICatalogSource().tier_preferences.items():
        assert get_cloud_tier_default(_VENDOR, tier, tmp_path) == preferred[0], tier


async def test_every_preferred_model_is_listed_and_not_deprecated(tmp_path: Path) -> None:
    view = await _fixture_view(tmp_path)
    visible = {m.model_id for m in view.models()}
    for tier, preferred in OpenAICatalogSource().tier_preferences.items():
        assert set(preferred) <= visible, (tier, set(preferred) - visible)


async def test_a_tier_falls_back_to_its_next_preference(tmp_path: Path) -> None:
    models, _ = await _fetch([_recorded()])
    for tier, preferred in OpenAICatalogSource().tier_preferences.items():
        directory = tmp_path / tier
        _store(directory, [m for m in models if m.model_id != preferred[0]])
        assert get_cloud_tier_default(_VENDOR, tier, directory) == preferred[1], tier


# ---------------------------------------------------------------------------
# Request tier per model
# ---------------------------------------------------------------------------


async def test_request_tier_clamps_to_each_models_tiers(tmp_path: Path) -> None:
    view = await _fixture_view(tmp_path)
    family = view.thinking_family
    assert family is not None
    for model in view.models():
        for level in family.tiers:
            expected = clamp_thinking_tier(level, model.thinking_tiers, family.tiers)
            assert view.request_tier(model.model_id, level) == expected
            assert expected in (model.thinking_tiers or ("",))
