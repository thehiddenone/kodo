"""Behavior tests for the cloud registry functions in kodo.llms (doc/CLOUD_CATALOG.md §4).

Vendors and models are read off the catalogs, never hardcoded.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from kodo.llms import (
    CATALOG_VENDORS,
    CloudModelInfo,
    Usage,
    find_cloud_vendor,
    get_cloud_deprecated_model_ids,
    get_cloud_entry,
    get_cloud_registry,
    get_cloud_tier_default,
    get_cloud_vendor_display_name,
    get_cloud_vendor_module,
    get_context_window,
)
from kodo.llms.cloud_catalog import CloudCatalogStore, CloudPricing, catalog_source

_TIERS = ("low", "medium", "high", "max")


def _all_models(kodo_dir: Path) -> list[tuple[str, CloudModelInfo]]:
    return [(v, m) for v, models in get_cloud_registry(kodo_dir).items() for m in models]


def _usage(model: str) -> Usage:
    return Usage(
        input_tokens=123_456,
        output_tokens=7_890,
        cache_write_tokens=1_000,
        cache_read_tokens=50_000,
        model=model,
    )


def test_registry_lists_every_catalog_vendor_in_picker_order(tmp_path: Path) -> None:
    assert tuple(get_cloud_registry(tmp_path)) == CATALOG_VENDORS


def test_find_cloud_vendor_searches_every_vendor(tmp_path: Path) -> None:
    for vendor, model in _all_models(tmp_path):
        assert find_cloud_vendor(model.model_id, tmp_path) == vendor
        assert get_cloud_entry(vendor, model.model_id, tmp_path) == model


def test_lookup_is_by_model_id_not_vendor_or_display_name(tmp_path: Path) -> None:
    assert find_cloud_vendor("definitely-not-a-model", tmp_path) is None
    for vendor, model in _all_models(tmp_path):
        assert find_cloud_vendor(vendor, tmp_path) is None
        if model.name != model.model_id:
            assert find_cloud_vendor(model.name, tmp_path) is None


@pytest.mark.parametrize("vendor", ["openrouter", "bedrock", "no-such-vendor"])
def test_non_catalog_vendors_have_no_entries(vendor: str, tmp_path: Path) -> None:
    assert vendor not in get_cloud_registry(tmp_path)
    assert get_cloud_entry(vendor, "anything", tmp_path) is None
    assert get_cloud_tier_default(vendor, "high", tmp_path) == ""


def test_deprecated_models_resolve_but_are_not_listed(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    retired = CloudModelInfo(vendor=vendor, model_id="retired-1", name="r", deprecated=True)
    current = CloudModelInfo(vendor=vendor, model_id="current-1", name="c")
    CloudCatalogStore(tmp_path).write(vendor, [retired, current], 1.0)
    assert [m.model_id for m in get_cloud_registry(tmp_path)[vendor]] == ["current-1"]
    assert find_cloud_vendor("retired-1", tmp_path) == vendor
    entry = get_cloud_entry(vendor, "retired-1", tmp_path)
    assert entry is not None and entry.deprecated
    assert get_cloud_deprecated_model_ids(vendor, tmp_path) == ("retired-1",)


def test_non_catalog_vendors_have_no_deprecated_ids(tmp_path: Path) -> None:
    assert get_cloud_deprecated_model_ids("openrouter", tmp_path) == ()


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_display_name_and_module_come_from_the_vendor(vendor: str) -> None:
    source = catalog_source(vendor)
    assert source is not None
    assert get_cloud_vendor_display_name(vendor) == source.display_name
    assert get_cloud_vendor_module(vendor) == f"kodo.llms.{vendor}"


def test_unknown_vendor_display_name_is_the_key() -> None:
    assert get_cloud_vendor_display_name("no-such-vendor") == "no-such-vendor"
    assert get_cloud_vendor_module("no-such-vendor") is None


# ---------------------------------------------------------------------------
# Tier defaults (D2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
@pytest.mark.parametrize("tier", _TIERS)
def test_tier_default_is_the_first_preference_present(
    vendor: str, tier: str, tmp_path: Path
) -> None:
    source = catalog_source(vendor)
    assert source is not None
    visible = [m.model_id for m in get_cloud_registry(tmp_path)[vendor]]
    expected = next((m for m in source.tier_preferences[tier] if m in visible), visible[0])
    assert get_cloud_tier_default(vendor, tier, tmp_path) == expected


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
@pytest.mark.parametrize("tier", _TIERS)
def test_tier_default_follows_the_preferences_the_settings_select(
    vendor: str, tier: str, tmp_path: Path
) -> None:
    source = catalog_source(vendor)
    assert source is not None
    visible = [m.model_id for m in get_cloud_registry(tmp_path)[vendor]]
    for settings in ({}, {"some_setting": True}):
        preferences = source.tier_preferences_for(settings)[tier]
        expected = next((m for m in preferences if m in visible), visible[0])
        assert get_cloud_tier_default(vendor, tier, tmp_path, settings) == expected
    assert get_cloud_tier_default(vendor, tier, tmp_path, {}) == get_cloud_tier_default(
        vendor, tier, tmp_path
    )


def test_tier_default_skips_absent_preferences(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    source = catalog_source(vendor)
    assert source is not None
    preferred = source.tier_preferences["high"][0]
    others = [CloudModelInfo(vendor=vendor, model_id=f"other-{i}", name=f"o{i}") for i in range(2)]
    CloudCatalogStore(tmp_path).write(vendor, others, 1.0)
    assert preferred not in {m.model_id for m in others}
    assert get_cloud_tier_default(vendor, "high", tmp_path) == "other-0"


def test_tier_default_ignores_a_deprecated_preference(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    source = catalog_source(vendor)
    assert source is not None
    preferred = source.tier_preferences["max"][0]
    models = [
        CloudModelInfo(vendor=vendor, model_id=preferred, name="p", deprecated=True),
        CloudModelInfo(vendor=vendor, model_id="fallback", name="f"),
    ]
    CloudCatalogStore(tmp_path).write(vendor, models, 1.0)
    assert get_cloud_tier_default(vendor, "max", tmp_path) == "fallback"


def test_tier_default_of_an_empty_catalog_is_empty(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    CloudCatalogStore(tmp_path).write(vendor, [], 1.0)
    assert get_cloud_tier_default(vendor, "low", tmp_path) == ""


# ---------------------------------------------------------------------------
# Pricing and context window
# ---------------------------------------------------------------------------


def test_catalogued_models_are_priced_by_their_catalog_price(tmp_path: Path) -> None:
    for _vendor, model in _all_models(tmp_path):
        usage = _usage(model.model_id)
        expected = model.pricing.cost(usage) if model.pricing is not None else 0.0
        assert usage.usd_cost == pytest.approx(expected), model.model_id


def test_a_table_price_is_looked_up_again_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dated table price change (Google's) applies although the catalog is memoised."""
    vendor, model = next(
        (v, m) for v, m in _all_models(tmp_path) if m.pricing and m.pricing.source == "table"
    )
    source = catalog_source(vendor)
    assert source is not None and model.pricing is not None
    old = model.pricing.base
    new = dataclasses.replace(old, input=old.input * 2 + 1, output=old.output * 2 + 1)
    changed = CloudPricing(tiers=(new,), source="table")
    monkeypatch.setattr(source, "table_pricing", lambda model_id: changed)
    usage = _usage(model.model_id)
    assert get_cloud_entry(vendor, model.model_id, tmp_path) is not None
    assert usage.usd_cost == pytest.approx(changed.cost(usage))
    assert usage.usd_cost != pytest.approx(model.pricing.cost(usage))


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_uncatalogued_ids_fall_back_to_the_vendor_table(vendor: str, tmp_path: Path) -> None:
    source = catalog_source(vendor)
    assert source is not None
    for model in get_cloud_registry(tmp_path)[vendor]:
        retired = f"{model.model_id}-retired-variant"
        assert find_cloud_vendor(retired, tmp_path) is None
        pricing = source.table_pricing(retired)
        usage = _usage(retired)
        assert usage.usd_cost == pytest.approx(pricing.cost(usage) if pricing else 0.0)


def test_ids_no_vendor_prices_cost_nothing() -> None:
    assert _usage("some-local-quant-q4").usd_cost == 0.0
    assert _usage("anthropic.claude-sonnet-4-6-v1:0").usd_cost == 0.0


def test_context_window_comes_from_the_catalog(tmp_path: Path) -> None:
    for _vendor, model in _all_models(tmp_path):
        if model.context_window > 0:
            assert get_context_window(model.model_id, tmp_path) == model.context_window
