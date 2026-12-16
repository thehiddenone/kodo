"""Behavior tests for kodo.server._config.Config.

The server is a machine-wide singleton rooted at ``~/.kodo``; ``from_args`` takes
no ``--workspace`` and loads a single ``~/.kodo/etc/settings.json``.  Tests redirect
``HOME`` to a temp dir so they never touch the real user settings.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from kodo.llms import CATALOG_VENDORS, get_bedrock_tier_default, get_cloud_tier_default
from kodo.runtime import CLOUD_TIERS
from kodo.server import Config


@pytest.fixture(autouse=True)
def _temp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows
    return tmp_path


def _write_settings(home: Path, settings: dict[str, object]) -> None:
    etc_dir = home / ".kodo" / "etc"
    etc_dir.mkdir(parents=True, exist_ok=True)
    (etc_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")


# ---------------------------------------------------------------------------
# port / log level
# ---------------------------------------------------------------------------


def test_from_args_default_port() -> None:
    assert Config.from_args([]).port == 9042


def test_from_args_custom_port() -> None:
    assert Config.from_args(["--port", "8080"]).port == 8080


def test_from_args_default_log_level() -> None:
    assert Config.from_args([]).log_level == "INFO"


def test_from_args_custom_log_level() -> None:
    assert Config.from_args(["--log-level", "DEBUG"]).log_level == "DEBUG"


# ---------------------------------------------------------------------------
# settings file (single ~/.kodo/etc/settings.json)
# ---------------------------------------------------------------------------


def test_settings_override_mode(_temp_home: Path) -> None:
    _write_settings(_temp_home, {"mode": "cloud"})
    assert Config.from_args([]).extra.get("mode") == "cloud"


def test_settings_override_log_level(_temp_home: Path) -> None:
    _write_settings(_temp_home, {"log_level": "WARNING"})
    assert Config.from_args([]).log_level == "WARNING"


def test_invalid_settings_json_does_not_crash(_temp_home: Path) -> None:
    etc_dir = _temp_home / ".kodo" / "etc"
    etc_dir.mkdir(parents=True)
    (etc_dir / "settings.json").write_text("{broken}", encoding="utf-8")
    # Falls back to compiled defaults rather than raising.
    assert Config.from_args([]).port == 9042


def test_extra_contains_custom_keys(_temp_home: Path) -> None:
    _write_settings(_temp_home, {"custom_key": "value"})
    assert Config.from_args([]).extra.get("custom_key") == "value"


def test_cloud_concurrency_default_present() -> None:
    # The compiled defaults expose cloud_concurrency so the gateway can read it.
    assert Config.from_args([]).extra.get("cloud_concurrency") == 2


# ---------------------------------------------------------------------------
# cloud tier defaults (doc/CLOUD_CATALOG.md §10)
# ---------------------------------------------------------------------------


def test_fresh_settings_hold_no_tier_ids_for_catalog_vendors_or_bedrock(_temp_home: Path) -> None:
    Config.from_args([])
    written = json.loads((_temp_home / ".kodo" / "etc" / "settings.json").read_text("utf-8"))
    cloud = written["models"]["cloud"]
    for vendor in (*CATALOG_VENDORS, "bedrock"):
        assert not cloud.get(vendor), vendor
    assert cloud["openrouter"]["high"] == "openrouter/auto"


def test_default_settings_fill_bedrock_tiers_with_the_regions_defaults(_temp_home: Path) -> None:
    defaults = Config.default_settings()
    region = str(defaults["bedrock_region"])
    bedrock = cast(dict[str, dict[str, str]], cast(dict[str, object], defaults["models"])["cloud"])[
        "bedrock"
    ]
    for tier in ("low", "medium", "high", "max"):
        assert bedrock[tier] == get_bedrock_tier_default(_temp_home / ".kodo", region, tier)
        assert bedrock[tier], tier


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_default_settings_carry_each_catalog_vendors_resolved_tier_defaults(
    vendor: str, _temp_home: Path
) -> None:
    models = Config.default_settings()["models"]
    assert isinstance(models, dict)
    assert models["cloud"][vendor] == {
        tier: get_cloud_tier_default(vendor, tier, _temp_home / ".kodo") for tier in CLOUD_TIERS
    }
