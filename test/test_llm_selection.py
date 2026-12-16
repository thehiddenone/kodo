"""Behavioral tests for :class:`kodo.runtime.LlmSelection`.

A selection is one sidebar card; the engine overlays it onto the machine-wide
settings so every existing lookup follows the session
(doc/SESSION_LLM_BINDING.md §2).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from kodo.llms import (
    CATALOG_VENDORS,
    CloudModelInfo,
    get_bedrock_tier_default,
    get_cloud_registry,
    get_cloud_tier_default,
    get_cloud_vendor_display_name,
    get_launch_choice,
    get_local_registry,
    set_active_profile,
    set_knobs,
)
from kodo.llms.cloud_catalog import CloudCatalogStore
from kodo.project import kodo_user_dir
from kodo.runtime import CLOUD_TIERS, LlmSelection, resolve_model_key

_ANTHROPIC = {
    "low": "claude-haiku-4-5-20251001",
    "medium": "claude-sonnet-5",
    "high": "claude-opus-5",
    "max": "claude-fable-5",
}


def _cloud_settings(**overrides: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "mode": "cloud",
        "active_cloud_vendor": "anthropic",
        "models": {
            "local": "some-local",
            "cloud": {"anthropic": dict(_ANTHROPIC), "openai": {"medium": "gpt-5.6-terra"}},
            "cloud_uniform": {"anthropic": {"enabled": False, "model_id": None}},
        },
    }
    settings.update(overrides)
    return settings


def _knobbed_entry(kodo_dir: Path) -> str:
    """A catalog entry with at least one knob that has two options."""
    for entry in get_local_registry(kodo_dir).values():
        for knob in entry.knobs:
            if len(knob.options) >= 2:
                return entry.name
    pytest.fail("no catalog entry has a knob with two options")


# ---------------------------------------------------------------------------
# resolve_model_key
# ---------------------------------------------------------------------------


def test_local_mode_resolves_every_capability_to_the_local_entry() -> None:
    settings = {"mode": "local", "models": {"local": "my-quant"}}
    assert {resolve_model_key(settings, c, kodo_user_dir()) for c in ("low", "max")} == {"my-quant"}


def test_cloud_mode_resolves_the_capability_tier() -> None:
    assert resolve_model_key(_cloud_settings(), "high", kodo_user_dir()) == "claude-opus-5"


def test_uniform_model_wins_over_tiers() -> None:
    settings = _cloud_settings()
    settings["models"]["cloud_uniform"]["anthropic"] = {  # type: ignore[index]
        "enabled": True,
        "model_id": "claude-sonnet-5",
    }
    assert resolve_model_key(settings, "max", kodo_user_dir()) == "claude-sonnet-5"


def test_openrouter_auto_wins_over_everything() -> None:
    settings = _cloud_settings(active_cloud_vendor="openrouter", openrouter_auto_mode=True)
    assert resolve_model_key(settings, "low", kodo_user_dir()) == "openrouter/auto"


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
@pytest.mark.parametrize("tier", CLOUD_TIERS)
def test_a_tier_without_a_stored_pick_runs_the_tier_default(
    vendor: str, tier: str, tmp_path: Path
) -> None:
    settings = _cloud_settings(active_cloud_vendor=vendor)
    settings["models"]["cloud"][vendor] = {}  # type: ignore[index]
    assert resolve_model_key(settings, tier, tmp_path) == get_cloud_tier_default(
        vendor, tier, tmp_path
    )


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_a_stored_pick_in_the_catalog_wins(vendor: str, tmp_path: Path) -> None:
    models = get_cloud_registry(tmp_path)[vendor]
    pick = models[-1].model_id
    settings = _cloud_settings(active_cloud_vendor=vendor)
    settings["models"]["cloud"][vendor] = {"low": pick}  # type: ignore[index]
    assert resolve_model_key(settings, "low", tmp_path) == pick


def test_a_stored_pick_missing_from_the_catalog_falls_back_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vendor = CATALOG_VENDORS[0]
    missing = f"retired-model-{tmp_path.name}"
    settings = _cloud_settings(active_cloud_vendor=vendor)
    settings["models"]["cloud"][vendor] = {"high": missing}  # type: ignore[index]
    with caplog.at_level(logging.WARNING):
        resolved = resolve_model_key(settings, "high", tmp_path)
    assert resolved == get_cloud_tier_default(vendor, "high", tmp_path)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert vendor in message and "high" in message and missing in message


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_a_uniform_pick_missing_from_the_catalog_falls_back_with_a_warning(
    vendor: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = f"retired-uniform-{vendor}-{tmp_path.name}"
    kept = get_cloud_registry(tmp_path)[vendor][-1].model_id
    settings = _cloud_settings(active_cloud_vendor=vendor)
    settings["models"]["cloud_uniform"][vendor] = {"enabled": True, "model_id": missing}  # type: ignore[index]
    settings["models"]["cloud"][vendor] = {"low": kept}  # type: ignore[index]
    with caplog.at_level(logging.WARNING):
        assert resolve_model_key(settings, "low", tmp_path) == kept
        assert resolve_model_key(settings, "high", tmp_path) == get_cloud_tier_default(
            vendor, "high", tmp_path
        )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert vendor in warnings[0] and missing in warnings[0]


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_a_uniform_pick_in_the_catalog_runs_every_tier(vendor: str, tmp_path: Path) -> None:
    pick = get_cloud_registry(tmp_path)[vendor][-1].model_id
    settings = _cloud_settings(active_cloud_vendor=vendor)
    settings["models"]["cloud_uniform"][vendor] = {"enabled": True, "model_id": pick}  # type: ignore[index]
    assert {resolve_model_key(settings, tier, tmp_path) for tier in CLOUD_TIERS} == {pick}


def test_a_deprecated_stored_pick_keeps_working(tmp_path: Path) -> None:
    vendor = CATALOG_VENDORS[0]
    models = [
        CloudModelInfo(vendor=vendor, model_id="old-but-alive", name="o", deprecated=True),
        CloudModelInfo(vendor=vendor, model_id="current", name="c"),
    ]
    CloudCatalogStore(tmp_path).write(vendor, models, 1.0)
    settings = _cloud_settings(active_cloud_vendor=vendor)
    settings["models"]["cloud"][vendor] = {"max": "old-but-alive"}  # type: ignore[index]
    assert resolve_model_key(settings, "max", tmp_path) == "old-but-alive"


def test_openrouter_still_falls_back_through_the_other_tiers(tmp_path: Path) -> None:
    settings = _cloud_settings(active_cloud_vendor="openrouter")
    settings["models"]["cloud"]["openrouter"] = {"medium": "some/model"}  # type: ignore[index]
    assert resolve_model_key(settings, "low", tmp_path) == "some/model"


def test_an_unpicked_bedrock_tier_runs_the_regions_default(tmp_path: Path) -> None:
    settings = _cloud_settings(active_cloud_vendor="bedrock", bedrock_region="eu-west-1")
    settings["models"]["cloud"]["bedrock"] = {"medium": "us.some-model"}  # type: ignore[index]
    expected = get_bedrock_tier_default(tmp_path, "eu-west-1", "low")
    assert expected, "this test assumes the table gives eu-west-1 a low-tier default"
    assert resolve_model_key(settings, "low", tmp_path) == expected


def test_a_bedrock_pick_runs_as_is_before_the_region_is_fetched(tmp_path: Path) -> None:
    settings = _cloud_settings(active_cloud_vendor="bedrock", bedrock_region="eu-west-1")
    settings["models"]["cloud"]["bedrock"] = {"low": "us.some-model"}  # type: ignore[index]
    assert resolve_model_key(settings, "low", tmp_path) == "us.some-model"


def test_a_bedrock_pick_the_regions_catalog_lacks_falls_back_to_its_default(
    tmp_path: Path,
) -> None:
    cache = tmp_path / "etc" / "bedrock-models.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(
        json.dumps(
            {
                "region": "eu-west-1",
                "models": [{"id": "eu.only-model", "name": "x", "base_model_id": "only-model"}],
            }
        ),
        encoding="utf-8",
    )
    settings = _cloud_settings(active_cloud_vendor="bedrock", bedrock_region="eu-west-1")
    settings["models"]["cloud"]["bedrock"] = {  # type: ignore[index]
        "low": "us.some-model",
        "high": "eu.only-model",
    }
    assert resolve_model_key(settings, "high", tmp_path) == "eu.only-model"
    assert resolve_model_key(settings, "low", tmp_path) == get_bedrock_tier_default(
        tmp_path, "eu-west-1", "low"
    )


# ---------------------------------------------------------------------------
# from_settings / overlay / JSON
# ---------------------------------------------------------------------------


def test_cloud_card_snapshots_the_vendor_tiers(tmp_path: Path) -> None:
    selection = LlmSelection.from_settings(_cloud_settings(), tmp_path)

    assert selection.kind == "cloud"
    assert selection.vendor == "anthropic"
    assert dict(selection.tiers) == _ANTHROPIC
    assert selection.uniform_enabled is False


def test_local_card_snapshots_the_entrys_stored_profile_and_knobs(tmp_path: Path) -> None:
    name = _knobbed_entry(tmp_path)
    entry = get_local_registry(tmp_path)[name]
    knob = next(k for k in entry.knobs if len(k.options) >= 2)
    other = next(
        o.id for o in knob.options if o.id != get_launch_choice(tmp_path, entry).knobs[knob.id]
    )
    set_knobs(tmp_path, name, {knob.id: other})

    selection = LlmSelection.from_settings({"mode": "local", "models": {"local": name}}, tmp_path)

    assert selection.entry == name
    assert selection.profile_id == ""
    assert selection.knobs[knob.id] == other


def test_a_snapshot_does_not_follow_later_sidebar_edits(tmp_path: Path) -> None:
    name = _knobbed_entry(tmp_path)
    entry = get_local_registry(tmp_path)[name]
    selection = LlmSelection.from_settings({"mode": "local", "models": {"local": name}}, tmp_path)
    before = dict(selection.knobs)
    knob = next(k for k in entry.knobs if len(k.options) >= 2)
    other = next(o.id for o in knob.options if o.id != before[knob.id])

    set_knobs(tmp_path, name, {knob.id: other})

    assert dict(selection.knobs) == before


def test_json_round_trip(tmp_path: Path) -> None:
    for selection in (
        LlmSelection(kind="local", entry="q", profile_id="p", knobs={"k": "v"}),
        LlmSelection.from_settings(_cloud_settings(), tmp_path),
    ):
        assert LlmSelection.from_json(selection.to_json()) == selection


def test_from_json_ignores_a_bindings_command_and_rejects_garbage() -> None:
    raw = {"kind": "local", "entry": "q", "profile_id": "", "knobs": {}, "command": ["x"]}
    assert LlmSelection.from_json(raw) == LlmSelection(kind="local", entry="q")
    assert LlmSelection.from_json(None) is None
    assert LlmSelection.from_json({"kind": "martian"}) is None


def test_overlay_moves_every_lookup_onto_the_card() -> None:
    global_settings = _cloud_settings()
    local = LlmSelection(kind="local", entry="my-quant")

    overlaid = local.overlay(global_settings)

    assert resolve_model_key(overlaid, "high", kodo_user_dir()) == "my-quant"
    assert global_settings["mode"] == "cloud"  # not mutated


def test_cloud_overlay_replaces_only_its_vendor() -> None:
    global_settings = _cloud_settings(mode="local")
    card = LlmSelection(
        kind="cloud", vendor="anthropic", tiers={"high": "claude-sonnet-5"}, uniform_enabled=False
    )

    overlaid = card.overlay(global_settings)

    assert resolve_model_key(overlaid, "high", kodo_user_dir()) == "claude-sonnet-5"
    assert overlaid["models"]["cloud"]["openai"] == {"medium": "gpt-5.6-terra"}  # type: ignore[index]


def test_cloud_label_names_the_vendor_and_the_agents_tier_model(tmp_path: Path) -> None:
    card = LlmSelection.from_settings(_cloud_settings(), tmp_path)
    entry = next(
        m for m in get_cloud_registry(kodo_user_dir())["anthropic"] if m.model_id == "claude-opus-5"
    )

    label = card.label(_cloud_settings(), "high", tmp_path)

    assert label == f"{get_cloud_vendor_display_name('anthropic')} · {entry.name}"


def test_local_label_is_the_entry_description(tmp_path: Path) -> None:
    name = _knobbed_entry(tmp_path)
    entry = get_local_registry(tmp_path)[name]

    label = LlmSelection(kind="local", entry=name).label({}, "medium", tmp_path)

    assert label == (entry.description or entry.name)


def test_profile_choice_is_carried_as_a_launch_choice(tmp_path: Path) -> None:
    card = LlmSelection(kind="local", entry="q", profile_id="tight", knobs={"ctx": "64k"})

    choice = card.launch_choice

    assert choice.profile_id == "tight"
    assert dict(choice.knobs) == {"ctx": "64k"}


def test_from_settings_reads_the_registry_active_profile(tmp_path: Path) -> None:
    from kodo.llms import add_profile

    name = _knobbed_entry(tmp_path)
    profile = add_profile(tmp_path, name, "Tight", llama_args={"--ctx-size": "4096"})
    set_active_profile(tmp_path, name, profile.id)

    selection = LlmSelection.from_settings({"mode": "local", "models": {"local": name}}, tmp_path)

    assert selection.profile_id == profile.id
