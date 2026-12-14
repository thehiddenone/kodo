"""Behavior tests for kodo.llms.cloud_catalog — types, store, view, refresh, CLI.

Vendors are taken from the registry (``CATALOG_VENDORS``) and each vendor's own
source, never hardcoded, so the tests keep exercising every vendor as the
catalogs change.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import time
from importlib import resources
from pathlib import Path

import aiohttp
import pytest

from kodo.llms import Usage
from kodo.llms.cloud_catalog import (
    CATALOG_RETRY_COOLDOWN_SECONDS,
    CATALOG_SCHEMA,
    CATALOG_TTL_SECONDS,
    CATALOG_VENDORS,
    CloudCatalogSource,
    CloudCatalogStore,
    CloudCatalogView,
    CloudModelInfo,
    CloudPriceTier,
    CloudPricing,
    catalog_source,
    clamp_thinking_tier,
    get_cloud_catalog_status,
    is_cloud_catalog_stale,
    refresh_cloud_catalog,
    refresh_cloud_catalog_in_background,
    run_snapshot_cli,
)

_SECRET = "sk-test-SECRET-never-shown-1234"


def _source(vendor: str) -> CloudCatalogSource:
    source = catalog_source(vendor)
    assert source is not None, vendor
    return source


async def _fetch(vendor: str) -> list[CloudModelInfo]:
    """What the vendor's source reports (a live source serves its snapshot: test/conftest.py)."""
    async with aiohttp.ClientSession() as session:
        return await _source(vendor).fetch("", session)


def _fetched(vendor: str) -> list[CloudModelInfo]:
    return asyncio.run(_fetch(vendor))


def _keys_for_every_vendor(tmp_path: Path) -> str:
    """A keys file with a placeholder key per vendor, so a live source is not skipped."""
    keys = tmp_path / "all-keys.json"
    keys.write_text(json.dumps({v: _SECRET for v in CATALOG_VENDORS}), encoding="utf-8")
    return str(keys)


def _write_cache(kodo_dir: Path, vendor: str, document: object) -> Path:
    path = CloudCatalogStore(kodo_dir).path(vendor)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _one_model_document(
    vendor: str, model_id: str, fetched_at: float = 1000.0
) -> dict[str, object]:
    model = CloudModelInfo(vendor=vendor, model_id=model_id, name=model_id)
    return CloudCatalogStore.document(vendor, [model], fetched_at)


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


def test_model_info_round_trips_through_json() -> None:
    model = CloudModelInfo(
        vendor="v",
        model_id="m-1",
        name="M 1",
        description="d",
        recommendation="r",
        context_window=1000,
        max_output_tokens=500,
        pricing=CloudPricing(
            tiers=(CloudPriceTier(0, 1.0, 2.0, 0.5, 0.1), CloudPriceTier(200, 2.0, 4.0, 1.0, 0.2)),
            source="api",
        ),
        thinking_tiers=("low", "high"),
        thinking_default="high",
        hints={"mode": "adaptive", "flag": True, "n": 3},
        created=17,
        deprecated=True,
    )
    assert CloudModelInfo.from_json(json.loads(json.dumps(model.to_json()))) == model


@pytest.mark.parametrize(
    "raw",
    [{}, {"vendor": "v"}, {"model_id": "m"}, {"vendor": "", "model_id": "m"}],
)
def test_model_info_without_vendor_or_id_is_rejected(raw: dict[str, object]) -> None:
    assert CloudModelInfo.from_json(raw) is None


def test_model_info_tolerates_wrong_typed_fields() -> None:
    model = CloudModelInfo.from_json(
        {
            "vendor": "v",
            "model_id": "m",
            "name": 5,
            "context_window": "big",
            "pricing": {"tiers": "nope"},
            "thinking_tiers": ["low", 3],
            "hints": {"ok": "x", "bad": [1]},
            "deprecated": "yes",
        }
    )
    assert model is not None
    assert model.name == "m"
    assert model.context_window == 0
    assert model.pricing is None
    assert model.thinking_tiers == ("low",)
    assert dict(model.hints) == {"ok": "x"}
    assert model.deprecated is False


# ---------------------------------------------------------------------------
# Pricing tiers
# ---------------------------------------------------------------------------

_TIERED = CloudPricing(
    tiers=(CloudPriceTier(0, 1.0, 10.0, 2.0, 0.5), CloudPriceTier(1000, 3.0, 30.0, 6.0, 1.5)),
    source="table",
)


def _usage(inp: int, out: int = 0, cw: int = 0, cr: int = 0) -> Usage:
    return Usage(
        input_tokens=inp, output_tokens=out, cache_write_tokens=cw, cache_read_tokens=cr, model="m"
    )


def test_base_tier_prices_a_prompt_at_the_threshold() -> None:
    # Exactly 1000 prompt tokens does not *exceed* the threshold.
    assert _TIERED.cost(_usage(1000, out=1000)) == pytest.approx((1000 * 1.0 + 1000 * 10.0) / 1e6)


def test_higher_tier_applies_once_the_prompt_exceeds_the_threshold() -> None:
    assert _TIERED.cost(_usage(1001)) == pytest.approx(1001 * 3.0 / 1e6)


def test_tier_threshold_counts_input_cache_reads_and_cache_writes() -> None:
    # 400 + 300 + 301 = 1001 > 1000, though no single count exceeds it.
    cost = _TIERED.cost(_usage(400, cw=300, cr=301))
    assert cost == pytest.approx((400 * 3.0 + 300 * 6.0 + 301 * 1.5) / 1e6)


def test_pricing_json_sorts_tiers_and_drops_invalid_ones() -> None:
    pricing = CloudPricing.from_json(
        {
            "tiers": [
                {"above_input_tokens": 1000, "input": 3, "output": 30},
                {"input": 1, "output": 10},
                {"input": "x"},
            ],
            "source": "api",
        }
    )
    assert pricing is not None
    assert [t.above_input_tokens for t in pricing.tiers] == [0, 1000]
    assert pricing.base.input == 1.0


# ---------------------------------------------------------------------------
# Clamping
# ---------------------------------------------------------------------------

_VOCAB = ("minimal", "low", "medium", "high", "max")


@pytest.mark.parametrize(
    ("tier", "supported", "expected"),
    [
        ("medium", ("low", "medium", "high"), "medium"),
        ("high", ("low", "medium"), "medium"),
        ("medium", ("minimal", "high"), "minimal"),
        ("minimal", ("high", "max"), "high"),
        ("max", ("medium", "low"), "medium"),
        ("high", (), ""),
        ("unknown", ("low", "high"), "low"),
    ],
)
def test_clamp_thinking_tier(tier: str, supported: tuple[str, ...], expected: str) -> None:
    assert clamp_thinking_tier(tier, supported, _VOCAB) == expected


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_every_vendor_ships_a_snapshot(vendor: str, tmp_path: Path) -> None:
    catalog = CloudCatalogStore(tmp_path).read(vendor)
    assert catalog.fetched_at is None
    assert catalog.visible, vendor
    assert all(m.vendor == vendor for m in catalog.models)


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_snapshot_models_are_enriched_on_read(vendor: str, tmp_path: Path) -> None:
    source = _source(vendor)
    for model in CloudCatalogStore(tmp_path).read(vendor).models:
        assert model == source.enrich(model), model.model_id


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_display_texts_carry_no_stray_whitespace(vendor: str, tmp_path: Path) -> None:
    for model in CloudCatalogStore(tmp_path).read(vendor).models:
        for text in (model.name, model.description, model.recommendation):
            assert text == text.strip(), (model.model_id, text)


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_user_cache_wins_over_the_snapshot(vendor: str, tmp_path: Path) -> None:
    _write_cache(tmp_path, vendor, _one_model_document(vendor, f"{vendor}-cached-only", 1234.5))
    catalog = CloudCatalogStore(tmp_path).read(vendor)
    assert [m.model_id for m in catalog.models] == [f"{vendor}-cached-only"]
    assert catalog.fetched_at == 1234.5


def _shipped_generated_at(vendor: str) -> float:
    raw = json.loads(
        resources.files("kodo.llms.cloud_catalog")
        .joinpath("snapshots", f"{vendor}.json")
        .read_text(encoding="utf-8")
    )
    generated_at = raw["generated_at"]
    assert isinstance(generated_at, float), vendor
    return generated_at


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_a_cache_written_against_an_older_snapshot_loses_to_the_shipped_one(
    vendor: str, tmp_path: Path
) -> None:
    shipped = _shipped_generated_at(vendor)
    document = _one_model_document(vendor, f"{vendor}-cached-only", 1234.5)
    _write_cache(tmp_path, vendor, {**document, "snapshot_generated_at": shipped - 1.0})
    snapshot = CloudCatalogStore(tmp_path / "empty").read(vendor)
    assert CloudCatalogStore(tmp_path).read(vendor) == snapshot

    _write_cache(tmp_path, vendor, {**document, "snapshot_generated_at": shipped})
    assert [m.model_id for m in CloudCatalogStore(tmp_path).read(vendor).models] == [
        f"{vendor}-cached-only"
    ]


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_a_written_cache_records_the_shipped_snapshot_it_supersedes(
    vendor: str, tmp_path: Path
) -> None:
    store = CloudCatalogStore(tmp_path)
    store.write(vendor, [CloudModelInfo(vendor=vendor, model_id="fresh", name="fresh")], 1.0)
    raw = json.loads(store.path(vendor).read_text(encoding="utf-8"))
    assert raw["snapshot_generated_at"] == _shipped_generated_at(vendor)
    assert [m.model_id for m in store.read(vendor).models] == ["fresh"]


@pytest.mark.parametrize(
    "document",
    [
        "{not json",
        json.dumps({"schema": CATALOG_SCHEMA + 1, "vendor": "{v}", "models": []}),
        json.dumps({"schema": CATALOG_SCHEMA, "vendor": "someone-else", "models": []}),
        json.dumps({"schema": CATALOG_SCHEMA, "vendor": "{v}", "models": "nope"}),
        json.dumps([1, 2]),
    ],
    ids=["corrupt", "schema-mismatch", "vendor-mismatch", "models-not-a-list", "not-an-object"],
)
@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_unusable_cache_falls_back_to_the_snapshot(
    vendor: str, document: str, tmp_path: Path
) -> None:
    path = CloudCatalogStore(tmp_path).path(vendor)
    path.parent.mkdir(parents=True)
    path.write_text(document.replace("{v}", vendor), encoding="utf-8")
    snapshot = CloudCatalogStore(tmp_path / "empty").read(vendor)
    assert CloudCatalogStore(tmp_path).read(vendor) == snapshot


def test_rewriting_the_cache_invalidates_the_memo(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    store = CloudCatalogStore(tmp_path)
    store.write(vendor, [CloudModelInfo(vendor=vendor, model_id="first", name="first")], 1.0)
    assert [m.model_id for m in store.read(vendor).models] == ["first"]
    store.write(vendor, [CloudModelInfo(vendor=vendor, model_id="second", name="second")], 2.0)
    catalog = store.read(vendor)
    assert [m.model_id for m in catalog.models] == ["second"]
    assert catalog.fetched_at == 2.0


def test_write_leaves_no_temp_files_behind(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    store = CloudCatalogStore(tmp_path)
    store.write(vendor, _fetched(vendor), 5.0)
    assert sorted(p.name for p in store.path(vendor).parent.iterdir()) == [f"{vendor}.json"]


def test_deprecated_models_are_hidden_but_resolvable(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    old = CloudModelInfo(vendor=vendor, model_id="old", name="old", deprecated=True)
    new = CloudModelInfo(vendor=vendor, model_id="new", name="new")
    CloudCatalogStore(tmp_path).write(vendor, [old, new], 1.0)
    view = CloudCatalogView(vendor, tmp_path)
    assert [m.model_id for m in view.models()] == ["new"]
    found = view.get("old")
    assert found is not None and found.deprecated


# ---------------------------------------------------------------------------
# View
# ---------------------------------------------------------------------------


def _view_cases() -> list[tuple[str, str]]:
    return [
        (vendor, m.model_id)
        for vendor in CATALOG_VENDORS
        for m in CloudCatalogStore(Path("/nonexistent-kodo-dir")).read(vendor).models
    ]


@pytest.mark.parametrize(("vendor", "model_id"), _view_cases())
def test_request_tier_clamps_every_vocabulary_tier_to_the_model(
    vendor: str, model_id: str, tmp_path: Path
) -> None:
    view = CloudCatalogView(vendor, tmp_path)
    family = view.thinking_family
    info = view.get(model_id)
    assert family is not None and info is not None
    for tier in family.tiers:
        assert view.request_tier(model_id, tier) == clamp_thinking_tier(
            tier, info.thinking_tiers, family.tiers
        )


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_request_tier_defaults_an_unknown_level_and_leaves_absent_models_unclamped(
    vendor: str, tmp_path: Path
) -> None:
    view = CloudCatalogView(vendor, tmp_path)
    family = view.thinking_family
    assert family is not None
    assert view.request_tier("not-in-any-catalog", None) == family.default
    assert view.request_tier("not-in-any-catalog", "bogus") == family.default
    assert view.request_tier("not-in-any-catalog", family.tiers[0]) == family.tiers[0]


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
async def test_successful_refresh_writes_the_cache(vendor: str, tmp_path: Path) -> None:
    result = await refresh_cloud_catalog(vendor, _SECRET, tmp_path)
    assert result.error is None
    status = get_cloud_catalog_status(vendor, tmp_path)
    assert status.fetched_at is not None and status.refresh_error is None
    assert CloudCatalogStore(tmp_path).path(vendor).is_file()
    assert [m.model_id for m in result.models] == [
        m.model_id for m in CloudCatalogView(vendor, tmp_path).models()
    ]
    assert not is_cloud_catalog_stale(vendor, tmp_path)


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
async def test_failed_refresh_keeps_the_last_known_good_catalog(
    vendor: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = _write_cache(tmp_path, vendor, _one_model_document(vendor, "kept", 50.0))
    before = path.read_bytes()
    source = _source(vendor)

    async def failing_fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        raise RuntimeError(f"401 for key {api_key}")

    monkeypatch.setattr(source, "fetch", failing_fetch)
    with caplog.at_level(logging.DEBUG):
        result = await refresh_cloud_catalog(vendor, _SECRET, tmp_path)
    assert result.error is not None and "401" in result.error
    assert _SECRET not in result.error
    assert _SECRET not in caplog.text
    assert [m.model_id for m in result.models] == ["kept"]
    assert path.read_bytes() == before
    assert get_cloud_catalog_status(vendor, tmp_path).refresh_error == result.error

    monkeypatch.undo()
    assert (await refresh_cloud_catalog(vendor, _SECRET, tmp_path)).error is None
    assert get_cloud_catalog_status(vendor, tmp_path).refresh_error is None


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
async def test_a_fetch_that_keeps_no_model_leaves_the_last_known_good_catalog(
    vendor: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_cache(tmp_path, vendor, _one_model_document(vendor, "kept", 50.0))
    before = path.read_bytes()

    async def empty_fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        return []

    monkeypatch.setattr(_source(vendor), "fetch", empty_fetch)
    result = await refresh_cloud_catalog(vendor, _SECRET, tmp_path)
    assert result.error is not None
    assert [m.model_id for m in result.models] == ["kept"]
    assert path.read_bytes() == before
    assert get_cloud_catalog_status(vendor, tmp_path).refresh_error == result.error


async def test_refresh_of_an_unknown_vendor_is_an_error(tmp_path: Path) -> None:
    result = await refresh_cloud_catalog("no-such-vendor", _SECRET, tmp_path)
    assert result.error is not None
    assert result.models == ()


async def test_live_source_without_a_key_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    monkeypatch.setattr(type(_source(vendor)), "live", property(lambda self: True))
    result = await refresh_cloud_catalog(vendor, "", tmp_path)
    assert result.error is not None
    assert not CloudCatalogStore(tmp_path).path(vendor).exists()


async def test_slow_fetch_times_out_without_touching_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]

    async def slow_fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        await asyncio.sleep(10)
        return []

    monkeypatch.setattr(_source(vendor), "fetch", slow_fetch)
    result = await refresh_cloud_catalog(vendor, _SECRET, tmp_path, timeout=0.05)
    assert result.error is not None
    assert not CloudCatalogStore(tmp_path).path(vendor).exists()


def test_staleness_follows_the_ttl(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    assert is_cloud_catalog_stale(vendor, tmp_path)
    CloudCatalogStore(tmp_path).write(vendor, _fetched(vendor), 10_000.0)
    assert not is_cloud_catalog_stale(vendor, tmp_path, now=10_000.0 + CATALOG_TTL_SECONDS)
    assert is_cloud_catalog_stale(vendor, tmp_path, now=10_000.0 + CATALOG_TTL_SECONDS + 1)


async def test_only_one_background_refresh_runs_per_vendor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    source = _source(vendor)
    release = asyncio.Event()
    models = await _fetch(vendor)

    async def gated_fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        await release.wait()
        return models

    monkeypatch.setattr(source, "fetch", gated_fetch)
    assert refresh_cloud_catalog_in_background(vendor, _SECRET, tmp_path)
    assert not refresh_cloud_catalog_in_background(vendor, _SECRET, tmp_path)
    release.set()
    for _ in range(100):
        if CloudCatalogStore(tmp_path).path(vendor).exists():
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0)
    assert get_cloud_catalog_status(vendor, tmp_path).fetched_at is not None
    assert refresh_cloud_catalog_in_background(vendor, _SECRET, tmp_path)


async def test_no_background_refresh_starts_soon_after_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    source = _source(vendor)
    calls = 0

    async def failing_fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        nonlocal calls
        calls += 1
        raise RuntimeError("401")

    monkeypatch.setattr(source, "fetch", failing_fetch)
    assert refresh_cloud_catalog_in_background(vendor, _SECRET, tmp_path)
    for _ in range(200):
        if get_cloud_catalog_status(vendor, tmp_path).refresh_error is not None:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0)
    assert calls == 1
    assert not refresh_cloud_catalog_in_background(vendor, _SECRET, tmp_path)
    assert CATALOG_RETRY_COOLDOWN_SECONDS > 0

    # An explicit refresh still runs, and its success lifts the cooldown.
    monkeypatch.undo()
    assert (await refresh_cloud_catalog(vendor, _SECRET, tmp_path)).error is None
    assert refresh_cloud_catalog_in_background(vendor, _SECRET, tmp_path)


async def test_an_overtaken_background_refresh_does_not_report_its_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    source = _source(vendor)
    models = await _fetch(vendor)
    release = asyncio.Event()
    started = asyncio.Event()

    async def fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        if api_key == "stale-key":
            started.set()
            await release.wait()
            raise RuntimeError("401 for the stale key")
        return models

    monkeypatch.setattr(source, "fetch", fetch)
    background = asyncio.ensure_future(refresh_cloud_catalog(vendor, "stale-key", tmp_path))
    await started.wait()
    assert (await refresh_cloud_catalog(vendor, _SECRET, tmp_path)).error is None
    release.set()
    assert (await background).error is not None
    status = get_cloud_catalog_status(vendor, tmp_path)
    assert status.refresh_error is None and status.fetched_at is not None
    assert refresh_cloud_catalog_in_background(vendor, _SECRET, tmp_path)


# ---------------------------------------------------------------------------
# Snapshot CLI
# ---------------------------------------------------------------------------


def test_cli_writes_every_vendor_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = _keys_for_every_vendor(tmp_path)
    assert run_snapshot_cli(["--keys-file", keys, "--out-dir", str(tmp_path)]) == 0
    for vendor in CATALOG_VENDORS:
        doc = json.loads((tmp_path / f"{vendor}.json").read_text(encoding="utf-8"))
        assert doc["schema"] == CATALOG_SCHEMA and doc["vendor"] == vendor
        assert doc["fetched_at"] is None and isinstance(doc["generated_at"], float)
        assert [m["model_id"] for m in doc["models"]] == [m.model_id for m in _fetched(vendor)]
    assert len(capsys.readouterr().out.splitlines()) == len(CATALOG_VENDORS)


def test_cli_never_prints_a_key_and_skips_failed_vendors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vendor = CATALOG_VENDORS[0]
    other = CATALOG_VENDORS[1]

    async def failing_fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        raise RuntimeError(f"rejected {api_key}")

    monkeypatch.setattr(_source(vendor), "fetch", failing_fetch)
    keys = tmp_path / "keys.json"
    # Both get a key, so a live second vendor is fetched rather than skipped for lack of one.
    keys.write_text(json.dumps({vendor: _SECRET, other: _SECRET}), encoding="utf-8")
    out_dir = tmp_path / "out"
    rc = run_snapshot_cli(
        ["--keys-file", str(keys), "--vendor", vendor, "--vendor", other, "--out-dir", str(out_dir)]
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert _SECRET not in out
    assert not (out_dir / f"{vendor}.json").exists()
    assert (out_dir / f"{other}.json").is_file()


def test_cli_does_not_write_an_empty_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vendor = CATALOG_VENDORS[0]

    async def empty_fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        return []

    monkeypatch.setattr(_source(vendor), "fetch", empty_fetch)
    keys = _keys_for_every_vendor(tmp_path)
    out_dir = tmp_path / "out"
    rc = run_snapshot_cli(["--keys-file", keys, "--vendor", vendor, "--out-dir", str(out_dir)])
    assert rc == 1
    assert capsys.readouterr().out.startswith(f"{vendor}: failed")
    assert not (out_dir / f"{vendor}.json").exists()


def test_cli_reports_an_unwritable_vendor_and_writes_the_others(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = CATALOG_VENDORS[0]
    (tmp_path / f"{blocked}.json").mkdir()  # a directory cannot be replaced by a file
    keys = _keys_for_every_vendor(tmp_path)
    assert run_snapshot_cli(["--keys-file", keys, "--out-dir", str(tmp_path)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(CATALOG_VENDORS)
    assert [line for line in lines if line.startswith(f"{blocked}:")] != []
    assert (tmp_path / f"{blocked}.json").is_dir()
    for vendor in CATALOG_VENDORS[1:]:
        assert (tmp_path / f"{vendor}.json").is_file(), vendor


def test_cli_live_vendor_without_a_key_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    monkeypatch.setattr(type(_source(vendor)), "live", property(lambda self: True))
    for name in os.environ:
        if name.endswith("_API_KEY"):
            monkeypatch.delenv(name)
    assert run_snapshot_cli(["--vendor", vendor, "--out-dir", str(tmp_path)]) == 1
    assert not (tmp_path / f"{vendor}.json").exists()


def test_cli_unreadable_keys_file_exits_2(tmp_path: Path) -> None:
    assert run_snapshot_cli(["--keys-file", str(tmp_path / "missing.json")]) == 2


def test_dataclass_replace_keeps_model_info_valid() -> None:
    vendor = CATALOG_VENDORS[0]
    model = dataclasses.replace(_fetched(vendor)[0], deprecated=True)
    assert CloudModelInfo.from_json(model.to_json()) == model


def test_clock_is_used_when_now_is_omitted(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    CloudCatalogStore(tmp_path).write(vendor, _fetched(vendor), time.time())
    assert not is_cloud_catalog_stale(vendor, tmp_path)


def test_an_unusable_cache_is_reported_once_per_rewrite(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vendor = CATALOG_VENDORS[0]
    path = CloudCatalogStore(tmp_path).path(vendor)
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    store = CloudCatalogStore(tmp_path)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            store.read(vendor)
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
