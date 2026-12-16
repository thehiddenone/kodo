"""Tests for ``kodo.llms`` Bedrock catalog: fetch, Kōdo's table, prices, tier defaults.

Covers the two-call merge (ListFoundationModels + ListInferenceProfiles), the
filtering rules, the region-scoped caches, the facts and prices merged in from
Kōdo's Bedrock table on every read, and the failure tolerances that keep a bad
fetch from wiping out a good catalog — all against a faked botocore client and
a faked Price List download, no AWS access.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from kodo.llms import (
    BedrockModelInfo,
    Usage,
    get_bedrock_catalog,
    get_bedrock_listed_ids,
    get_bedrock_model,
    get_bedrock_tier_default,
    get_context_window,
    refresh_bedrock_catalog,
)
from kodo.llms.bedrock import (
    BEDROCK_TIER_PREFERENCES,
    BedrockModelPrices,
    bedrock_model_facts,
    bedrock_snapshot_prices,
)
from kodo.llms.cloud_catalog import CloudPriceTier, CloudPricing

_CREDENTIALS = "bedrock-api-key-test"
_CATALOG_MODULE = "kodo.llms._bedrock_catalog"

# A current model every test below may rely on; pinned loudly so a table
# change that breaks the premise fails here, not deep inside a test.
_OPUS = "anthropic.claude-opus-5-5"
_OPUS_FACTS = bedrock_model_facts(_OPUS)
assert _OPUS_FACTS is not None and _OPUS_FACTS.drivable and _OPUS_FACTS.global_profile, (
    "these tests assume Kōdo's Bedrock table has a drivable anthropic.claude-opus-5-5 "
    "with a global profile; update them if the table changes"
)

# A Converse model AWS documents as lacking tool use, read off the table.
_NO_TOOLS = next(
    base
    for base in (
        "meta.llama3-2-1b-instruct-v1:0",
        "meta.llama3-2-3b-instruct-v1:0",
        "mistral.mistral-7b-instruct-v0:2",
    )
    if (facts := bedrock_model_facts(base)) is not None and facts.converse and not facts.drivable
)


def _summary(model_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "modelId": model_id,
        "modelName": model_id.split(".")[-1],
        "providerName": model_id.split(".")[0].title(),
        "inputModalities": ["TEXT"],
        "outputModalities": ["TEXT"],
        "responseStreamingSupported": True,
        "inferenceTypesSupported": ["ON_DEMAND"],
        "modelLifecycle": {"status": "ACTIVE"},
    }
    base.update(overrides)
    return base


def _profile(profile_id: str, model_id: str) -> dict[str, Any]:
    return {
        "inferenceProfileId": profile_id,
        "inferenceProfileName": profile_id,
        "status": "ACTIVE",
        "type": "SYSTEM_DEFINED",
        "models": [{"modelArn": f"arn:aws:bedrock:us-east-1::foundation-model/{model_id}"}],
    }


class _FakeControlPlaneClient:
    """A botocore ``bedrock`` client answering from canned pages."""

    __models: list[dict[str, Any]]
    __profile_pages: list[dict[str, Any]]
    __profiles_error: Exception | None
    __profile_calls: int

    def __init__(
        self,
        models: list[dict[str, Any]],
        profiles: list[dict[str, Any]] | None = None,
        profiles_error: Exception | None = None,
    ) -> None:
        """Answer with *models* and the *profiles* pages, in order.

        Args:
            models (list[dict[str, Any]]): ``modelSummaries`` entries.
            profiles (list[dict[str, Any]] | None): ListInferenceProfiles pages.
            profiles_error (Exception | None): Raised by ListInferenceProfiles.
        """
        self.__models = models
        self.__profile_pages = profiles if profiles is not None else []
        self.__profiles_error = profiles_error
        self.__profile_calls = 0

    @property
    def profile_calls(self) -> int:
        """How many profile pages were requested."""
        return self.__profile_calls

    def list_foundation_models(self, **kwargs: Any) -> dict[str, Any]:
        """The canned model list."""
        return {"modelSummaries": self.__models}

    def list_inference_profiles(self, **kwargs: Any) -> dict[str, Any]:
        """The next canned profile page (an empty one past the last)."""
        if self.__profiles_error is not None:
            raise self.__profiles_error
        if self.__profile_calls >= len(self.__profile_pages):
            return {"inferenceProfileSummaries": []}
        page = self.__profile_pages[self.__profile_calls]
        self.__profile_calls += 1
        return page


def _install(monkeypatch: pytest.MonkeyPatch, client: _FakeControlPlaneClient) -> None:
    monkeypatch.setattr(f"{_CATALOG_MODULE}.bearer_client", lambda *a, **k: client)


def _price(input_usd: float, output_usd: float) -> CloudPricing:
    return CloudPricing(tiers=(CloudPriceTier(0, input_usd, output_usd, 0.0, 0.0),), source="api")


def _install_prices(monkeypatch: pytest.MonkeyPatch, prices: dict[str, BedrockModelPrices]) -> None:
    def fetch(
        region: str, names: Mapping[str, str], long_context_above: Mapping[str, int]
    ) -> dict[str, BedrockModelPrices]:
        del region, names, long_context_above
        return prices

    monkeypatch.setattr(f"{_CATALOG_MODULE}.fetch_region_prices", fetch)


# ---------------------------------------------------------------------------
# refresh_bedrock_catalog — fetch, filter, merge, cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_lists_text_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS), _summary("meta.llama-new")]))
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert [m.id for m in models] == [_OPUS, "meta.llama-new"]
    assert models[0].provider == "Anthropic"


@pytest.mark.asyncio
async def test_refresh_skips_non_streaming_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kodo only ever streams, so a non-streaming model is unusable."""
    _install(
        monkeypatch,
        _FakeControlPlaneClient(
            [_summary(_OPUS), _summary("some.batch-only", responseStreamingSupported=False)]
        ),
    )
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert [m.id for m in models] == [_OPUS]


@pytest.mark.asyncio
async def test_refresh_skips_end_of_life_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(
        monkeypatch,
        _FakeControlPlaneClient(
            [_summary(_OPUS), _summary("old.model", modelLifecycle={"status": "LEGACY"})]
        ),
    )
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert [m.id for m in models] == [_OPUS]


@pytest.mark.asyncio
async def test_refresh_skips_non_text_input_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(
        monkeypatch, _FakeControlPlaneClient([_summary("image.only", inputModalities=["IMAGE"])])
    )
    assert await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1") == []


@pytest.mark.asyncio
async def test_inference_profiles_come_first_and_name_their_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many models are on-demand-invocable only through a profile."""
    _install(
        monkeypatch,
        _FakeControlPlaneClient(
            [_summary(_OPUS)],
            profiles=[{"inferenceProfileSummaries": [_profile(f"us.{_OPUS}", _OPUS)]}],
        ),
    )
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert models[0].id == f"us.{_OPUS}"
    assert models[0].inference_profile is True
    assert models[0].provider == "Anthropic"
    assert models[0].base_model_id == _OPUS
    assert models[1].inference_profile is False


@pytest.mark.asyncio
async def test_inference_profiles_are_paginated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _FakeControlPlaneClient(
        [],
        profiles=[
            {
                "inferenceProfileSummaries": [
                    {"inferenceProfileId": "us.a", "status": "ACTIVE", "models": []}
                ],
                "nextToken": "page-2",
            },
            {
                "inferenceProfileSummaries": [
                    {"inferenceProfileId": "us.b", "status": "ACTIVE", "models": []}
                ]
            },
        ],
    )
    _install(monkeypatch, client)
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert [m.id for m in models] == ["us.a", "us.b"]
    assert client.profile_calls == 2


@pytest.mark.asyncio
async def test_profile_listing_failure_degrades_to_models_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ListInferenceProfiles is a separate IAM action; a narrow policy may omit it."""
    denied = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "nope"}}, "ListInferenceProfiles"
    )
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS)], profiles_error=denied))
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert [m.id for m in models] == [_OPUS]


# ---------------------------------------------------------------------------
# Facts from Kōdo's table
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_table_facts_complete_a_listed_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _OPUS_FACTS is not None
    _install(
        monkeypatch,
        _FakeControlPlaneClient(
            [_summary(_OPUS)],
            profiles=[{"inferenceProfileSummaries": [_profile(_OPUS_FACTS.global_profile, _OPUS)]}],
        ),
    )
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    profile = models[0]
    assert profile.context_length == _OPUS_FACTS.context_window > 0
    assert profile.max_output_tokens == _OPUS_FACTS.max_output_tokens > 0
    assert _OPUS_FACTS.reasoning is not None
    assert profile.thinking_tiers == _OPUS_FACTS.reasoning.tiers
    assert profile.prompt_caching is (_OPUS_FACTS.prompt_cache is not None)


@pytest.mark.asyncio
async def test_a_model_without_documented_tool_use_is_hidden_but_resolvable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS), _summary(_NO_TOOLS)]))
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert [m.id for m in models] == [_OPUS]
    hidden = get_bedrock_model(tmp_path, _NO_TOOLS)
    assert hidden is not None and hidden.drivable is False
    assert _NO_TOOLS in get_bedrock_listed_ids(tmp_path, "us-east-1")


@pytest.mark.asyncio
async def test_a_model_the_table_does_not_know_stays_visible_with_unknown_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, _FakeControlPlaneClient([_summary("brand.new-model-v1:0")]))
    (model,) = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert model.context_length == 0
    assert model.pricing is None
    assert model.thinking_tiers == ()


def test_a_table_known_id_resolves_before_any_fetch(tmp_path: Path) -> None:
    assert _OPUS_FACTS is not None
    found = get_bedrock_model(tmp_path, _OPUS_FACTS.global_profile)
    assert found is not None
    assert found.base_model_id == _OPUS
    assert get_context_window(_OPUS_FACTS.global_profile, tmp_path) == _OPUS_FACTS.context_window


def test_an_unknown_id_is_none(tmp_path: Path) -> None:
    assert get_bedrock_model(tmp_path, "nope") is None


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetched_prices_bill_global_and_regional_ids_at_their_own_rates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _OPUS_FACTS is not None
    # Usage.usd_cost reads ~/.kodo.
    monkeypatch.setenv("HOME", str(tmp_path))
    kodo_dir = tmp_path / ".kodo"
    _install_prices(
        monkeypatch,
        {
            _OPUS: BedrockModelPrices(
                global_pricing=_price(1.0, 2.0), regional_pricing=_price(3.0, 4.0)
            )
        },
    )
    _install(
        monkeypatch,
        _FakeControlPlaneClient(
            [_summary(_OPUS)],
            profiles=[{"inferenceProfileSummaries": [_profile(_OPUS_FACTS.global_profile, _OPUS)]}],
        ),
    )
    models = await refresh_bedrock_catalog(kodo_dir, _CREDENTIALS, "us-east-1")
    by_id = {m.id: m for m in models}
    assert by_id[_OPUS_FACTS.global_profile].pricing == _price(1.0, 2.0)
    assert by_id[_OPUS].pricing == _price(3.0, 4.0)

    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model=_OPUS_FACTS.global_profile,
    )
    assert usage.usd_cost == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_a_failed_price_fetch_falls_back_to_the_shipped_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The suite-wide fixture already makes every Price List download fail."""
    snapshot = bedrock_snapshot_prices("us-east-1").get(_OPUS)
    assert snapshot is not None, "this test assumes the snapshot prices Opus 5.5 in us-east-1"
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS)]))
    (model,) = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert model.pricing == snapshot.for_model_id(_OPUS)


@pytest.mark.asyncio
async def test_prices_are_region_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_prices(monkeypatch, {_OPUS: BedrockModelPrices(None, _price(9.0, 9.0))})
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS)]))
    await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS)]))
    monkeypatch.setattr(
        f"{_CATALOG_MODULE}.fetch_region_prices",
        lambda *a: (_ for _ in ()).throw(OSError("offline")),
    )
    (model,) = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "eu-west-1")
    snapshot = bedrock_snapshot_prices("eu-west-1").get(_OPUS)
    assert model.pricing == (snapshot.for_model_id(_OPUS) if snapshot else None)


# ---------------------------------------------------------------------------
# Cache round trip and region scoping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_catalog_round_trips_through_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS)]))
    await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    cached = get_bedrock_catalog(tmp_path, "us-east-1")
    assert [m.id for m in cached] == [_OPUS]
    assert isinstance(cached[0], BedrockModelInfo)


@pytest.mark.asyncio
async def test_cache_is_region_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A region change must read as "empty", which is what re-triggers a refresh."""
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS)]))
    await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert get_bedrock_catalog(tmp_path, "eu-central-1") == []
    assert get_bedrock_listed_ids(tmp_path, "eu-central-1") == frozenset()


def test_missing_cache_reads_as_empty(tmp_path: Path) -> None:
    assert get_bedrock_catalog(tmp_path, "us-east-1") == []


def test_corrupt_cache_reads_as_empty(tmp_path: Path) -> None:
    cache = tmp_path / "etc" / "bedrock-models.json"
    cache.parent.mkdir(parents=True)
    cache.write_text("{not json", encoding="utf-8")
    assert get_bedrock_catalog(tmp_path, "us-east-1") == []


# ---------------------------------------------------------------------------
# Tier defaults
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier", sorted(BEDROCK_TIER_PREFERENCES))
def test_before_a_fetch_the_default_is_the_preferred_model_the_region_can_call(
    tier: str, tmp_path: Path
) -> None:
    expected = next(
        (
            invocation
            for base in BEDROCK_TIER_PREFERENCES[tier]
            if (facts := bedrock_model_facts(base)) is not None
            and (invocation := facts.invocation_id("eu-west-1"))
        ),
        "",
    )
    assert expected, f"this test assumes some {tier} preference is callable from eu-west-1"
    assert get_bedrock_tier_default(tmp_path, "eu-west-1", tier) == expected


@pytest.mark.asyncio
async def test_after_a_fetch_the_default_is_the_best_listed_id_of_a_preferred_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    high = BEDROCK_TIER_PREFERENCES["high"]
    assert high[0] == _OPUS, "this test assumes Opus 5.5 leads the high tier's preferences"
    _install(
        monkeypatch,
        _FakeControlPlaneClient(
            [_summary(_OPUS)],
            profiles=[{"inferenceProfileSummaries": [_profile(f"eu.{_OPUS}", _OPUS)]}],
        ),
    )
    await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "eu-west-1")
    # The region lists no global profile, so the geographic one wins over the bare id.
    assert get_bedrock_tier_default(tmp_path, "eu-west-1", "high") == f"eu.{_OPUS}"


@pytest.mark.asyncio
async def test_with_no_preferred_model_listed_the_first_listed_model_is_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, _FakeControlPlaneClient([_summary("brand.new-model-v1:0")]))
    await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert get_bedrock_tier_default(tmp_path, "us-east-1", "low") == "brand.new-model-v1:0"


# ---------------------------------------------------------------------------
# Failure tolerance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_fetch_keeps_the_previous_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, _FakeControlPlaneClient([_summary(_OPUS)]))
    await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
            "ListFoundationModels",
        )

    monkeypatch.setattr(f"{_CATALOG_MODULE}.bearer_client", _boom)
    models = await refresh_bedrock_catalog(tmp_path, _CREDENTIALS, "us-east-1")
    assert [m.id for m in models] == [_OPUS]


@pytest.mark.asyncio
async def test_invalid_credentials_do_not_raise(tmp_path: Path) -> None:
    """A missing key is a normal state, not an error the client must handle."""
    assert await refresh_bedrock_catalog(tmp_path, "", "us-east-1") == []
