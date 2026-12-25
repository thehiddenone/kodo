"""Tests for the accessor of the ``notes.delivery`` setting."""

from __future__ import annotations

import pytest

from kodo.runtime import (
    NOTES_DELIVERY_LIST_ALL,
    NOTES_DELIVERY_MATCH_PROMPT,
    NOTES_DELIVERY_ON_DEMAND,
    notes_delivery,
)
from kodo.server import Config


@pytest.mark.parametrize(
    "value", [NOTES_DELIVERY_ON_DEMAND, NOTES_DELIVERY_MATCH_PROMPT, NOTES_DELIVERY_LIST_ALL]
)
def test_a_known_value_is_returned(value: str) -> None:
    assert notes_delivery({"notes": {"delivery": value}}) == value


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"notes": None},
        {"notes": "list_all"},
        {"notes": {}},
        {"notes": {"delivery": "sometimes"}},
        {"notes": {"delivery": ["list_all"]}},
    ],
)
def test_anything_else_is_on_demand(settings: dict[str, object]) -> None:
    assert notes_delivery(settings) == NOTES_DELIVERY_ON_DEMAND


def test_the_shipped_default_is_on_demand() -> None:
    assert Config.default_settings()["notes"] == {"delivery": NOTES_DELIVERY_ON_DEMAND}
