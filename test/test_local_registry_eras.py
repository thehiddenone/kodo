"""Behavioral tests for the modern/historical family split in :mod:`kodo.llms.local_registry`.

A family (``base_llm``) is historical when it is superseded or its base model
was released before the cutoff; kodo-vsix lists historical quants in their own
Kōdo Settings section. The tables are checked against the shipped catalog at
import, so a family added or renamed without a decision fails loudly.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from kodo.llms.local_registry import (
    FAMILY_RELEASE_DATES,
    HISTORICAL_CUTOFF,
    SUPERSEDED_FAMILIES,
    builtin_catalog_entries,
    is_historical_family,
    validate_family_eras,
)

_SHIPPED_FAMILIES: tuple[str, ...] = tuple(
    sorted({entry.base_llm for entry in builtin_catalog_entries()})
)

_PRE_CUTOFF_FAMILIES: tuple[str, ...] = tuple(
    sorted(name for name, released in FAMILY_RELEASE_DATES.items() if released < HISTORICAL_CUTOFF)
)

_MODERN_DATED_FAMILIES: tuple[str, ...] = tuple(
    sorted(
        name
        for name, released in FAMILY_RELEASE_DATES.items()
        if released >= HISTORICAL_CUTOFF and name not in SUPERSEDED_FAMILIES
    )
)

#: The maintainer's classification of the catalog as of 2026-12-13 (Qwen38-27B
#: moved back to modern the same day: it supersedes Qwen36-27B, and
#: Qwen4-35B-A3B is a size class away from it).
_HISTORICAL_TODAY: frozenset[str] = frozenset(
    {
        # superseded
        "Nanbeige4.2-3B",
        "Ornith10-9B",
        "Ornith10-35B-A3B",
        "Qwen36-27B",
        "Qwen36-35B-A3B",
        "Qwen38-35B-A3B-Distill",
        # released before 2026-02-01
        "GPT-OSS-120B",
        "GPT-OSS-20B",
        "Qwen3-Coder-Next-80B",
    }
)


def test_the_parametrized_groups_are_not_empty() -> None:
    """Guards the parametrized cases below against silently running zero times."""
    assert _SHIPPED_FAMILIES
    assert _PRE_CUTOFF_FAMILIES
    assert _MODERN_DATED_FAMILIES
    assert SUPERSEDED_FAMILIES


def test_the_shipped_catalog_passes_the_era_checks() -> None:
    validate_family_eras(_SHIPPED_FAMILIES)


@pytest.mark.parametrize("base_llm", _SHIPPED_FAMILIES)
def test_every_shipped_family_has_a_release_date(base_llm: str) -> None:
    assert base_llm in FAMILY_RELEASE_DATES


@pytest.mark.parametrize("base_llm", sorted(SUPERSEDED_FAMILIES))
def test_a_superseded_family_is_historical(base_llm: str) -> None:
    assert is_historical_family(base_llm)


@pytest.mark.parametrize("base_llm", _PRE_CUTOFF_FAMILIES)
def test_a_family_released_before_the_cutoff_is_historical(base_llm: str) -> None:
    assert is_historical_family(base_llm)


@pytest.mark.parametrize("base_llm", _MODERN_DATED_FAMILIES)
def test_a_recent_family_nobody_superseded_is_modern(base_llm: str) -> None:
    assert not is_historical_family(base_llm)


def test_the_catalog_has_exactly_the_expected_historical_families_today() -> None:
    historical = {name for name in _SHIPPED_FAMILIES if is_historical_family(name)}

    assert historical == _HISTORICAL_TODAY, (
        "this test pins the maintainer's 2026-12-13 classification (9 historical "
        "families); a family added, renamed, superseded or re-dated in _eras.py "
        "must update _HISTORICAL_TODAY here on purpose"
    )


@pytest.mark.parametrize("base_llm", ["", "My-Own-Family"])
def test_an_undated_family_nobody_superseded_is_modern(base_llm: str) -> None:
    """A ``custom_*`` entry (``base_llm == ""``) or a user-only catalog family."""
    assert not is_historical_family(base_llm)


def test_a_family_released_on_the_cutoff_day_is_modern(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(FAMILY_RELEASE_DATES, "Test-Family", HISTORICAL_CUTOFF)

    assert not is_historical_family("Test-Family")


def test_a_family_released_the_day_before_the_cutoff_is_historical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(FAMILY_RELEASE_DATES, "Test-Family", HISTORICAL_CUTOFF - timedelta(days=1))

    assert is_historical_family("Test-Family")


def test_a_shipped_family_without_a_release_date_fails_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    undated = _SHIPPED_FAMILIES[0]
    monkeypatch.delitem(FAMILY_RELEASE_DATES, undated)

    with pytest.raises(ValueError, match="no release date") as excinfo:
        validate_family_eras(_SHIPPED_FAMILIES)
    assert undated in str(excinfo.value)


def test_a_dated_slug_no_shipped_family_has_fails_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(FAMILY_RELEASE_DATES, "Ghost-Family", date(2026, 6, 1))

    with pytest.raises(ValueError, match="Ghost-Family"):
        validate_family_eras(_SHIPPED_FAMILIES)


def test_a_superseded_slug_no_shipped_family_has_fails_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A family dropped from the catalog and the date table, but not from the superseded set."""
    dropped = sorted(SUPERSEDED_FAMILIES)[0]
    monkeypatch.delitem(FAMILY_RELEASE_DATES, dropped)
    remaining = [name for name in _SHIPPED_FAMILIES if name != dropped]

    with pytest.raises(ValueError, match="no entry in the catalog has") as excinfo:
        validate_family_eras(remaining)
    assert dropped in str(excinfo.value)
