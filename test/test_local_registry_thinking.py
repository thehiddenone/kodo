"""Behavioral tests for the local-LLM thinking-tier lookups in :mod:`kodo.llms.local_registry`.

Each catalog family (``base_llm``) belongs to at most one reasoning-tiering
mechanism; the family decides the ordered tier list and the default tier the
chat UI offers. Custom entries (``base_llm == ""``) and unknown families have
none.
"""

from __future__ import annotations

import pytest

from kodo.llms.local_registry import (
    DS4_THINKING_FAMILIES,
    DS4_THINKING_OFF_TIER,
    GPT_OSS_REASONING_EFFORT_FAMILY,
    INKLING_REASONING_EFFORT_FAMILY,
    MUSE_GLIMMER_REASONING_STRENGTH_FAMILY,
    QWEN4_REASONING_EFFORT_FAMILY,
    QWEN4EXP_REASONING_EFFORT_FAMILY,
    QWEN_REASONING_BUDGET_FAMILY,
    QWEN_TIER_TOKEN_BUDGETS,
    UNLIMITED_THINKING_TIER,
    Ds4ThinkingFamily,
    ds4_thinking_family,
    local_thinking_default_tier,
    local_thinking_family,
    local_thinking_tiers,
)

#: (family set, family id, expected default tier) — defaults per the
#: ``local_thinking_default_tier`` contract.
_FAMILIES: tuple[tuple[frozenset[str], str, str], ...] = (
    (QWEN_REASONING_BUDGET_FAMILY, "qwen_reasoning_budget", "high"),
    (GPT_OSS_REASONING_EFFORT_FAMILY, "gpt_oss_reasoning_effort", "medium"),
    (QWEN4EXP_REASONING_EFFORT_FAMILY, "qwen4exp_reasoning_effort", "xhigh"),
    (QWEN4_REASONING_EFFORT_FAMILY, "qwen4_reasoning_effort", "high"),
    (INKLING_REASONING_EFFORT_FAMILY, "inkling_reasoning_effort", "high"),
    (MUSE_GLIMMER_REASONING_STRENGTH_FAMILY, "muse_glimmer_reasoning_strength", "high"),
    # The DwarfStar families: one row each in DS4_THINKING_FAMILIES.
    *((family.members, family.name, family.default_tier) for family in DS4_THINKING_FAMILIES),
)

_CASES: tuple[tuple[str, str, str], ...] = tuple(
    (base_llm, family, default)
    for members, family, default in _FAMILIES
    for base_llm in sorted(members)
)


def test_every_family_has_members() -> None:
    """Guards the parametrized cases below against silently running zero times."""
    for members, family, _ in _FAMILIES:
        assert members, family


def test_no_base_llm_belongs_to_two_families() -> None:
    members = [base_llm for base_llm, _, _ in _CASES]

    assert len(members) == len(set(members))


@pytest.mark.parametrize(("base_llm", "family", "default"), _CASES)
def test_a_family_member_reports_its_family_tiers_and_default(
    base_llm: str, family: str, default: str
) -> None:
    tiers = local_thinking_tiers(base_llm)

    assert local_thinking_family(base_llm) == family
    assert tiers
    assert len(tiers) == len(set(tiers))
    assert local_thinking_default_tier(base_llm) == default
    assert default in tiers


@pytest.mark.parametrize("base_llm", ["", "No-Such-Family"])
def test_a_base_llm_outside_every_family_has_no_thinking_control(base_llm: str) -> None:
    assert local_thinking_family(base_llm) is None
    assert local_thinking_tiers(base_llm) == ()
    assert local_thinking_default_tier(base_llm) == ""


@pytest.mark.parametrize("base_llm", sorted(QWEN_REASONING_BUDGET_FAMILY))
def test_qwen_budget_tiers_end_unlimited_and_have_budgets_for_the_rest(base_llm: str) -> None:
    tiers = local_thinking_tiers(base_llm)

    assert tiers[-1] == UNLIMITED_THINKING_TIER
    budgets = QWEN_TIER_TOKEN_BUDGETS.get(base_llm)
    if budgets is not None:
        assert set(budgets) == set(tiers[:-1])
        finite = [budgets[tier] for tier in tiers[:-1]]
        assert finite == sorted(finite), "tiers are ordered lowest intensity first"


@pytest.mark.parametrize(
    "members",
    [
        GPT_OSS_REASONING_EFFORT_FAMILY,
        QWEN4EXP_REASONING_EFFORT_FAMILY,
        QWEN4_REASONING_EFFORT_FAMILY,
        INKLING_REASONING_EFFORT_FAMILY,
        MUSE_GLIMMER_REASONING_STRENGTH_FAMILY,
        *(family.members for family in DS4_THINKING_FAMILIES),
    ],
)
def test_effort_families_have_no_unlimited_tier(members: frozenset[str]) -> None:
    for base_llm in members:
        assert UNLIMITED_THINKING_TIER not in local_thinking_tiers(base_llm), base_llm


# ---------------------------------------------------------------------------
# DwarfStar families: one table row each
# ---------------------------------------------------------------------------

#: Every name ds4-server's ``reasoning_effort`` parser accepts for any model
#: (parse_reasoning_effort_name in the pinned ds4_server.c). It also accepts the
#: integer strings "0" to "100" (ds4_think_mode_parse_level in ds4.c), which no
#: tier sends; anything else is answered with HTTP 400.
_DS4_ACCEPTED_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


def test_every_ds4_row_is_found_by_its_name() -> None:
    for family in DS4_THINKING_FAMILIES:
        assert ds4_thinking_family(family.name) is family


@pytest.mark.parametrize("family", [None, "", "qwen4exp_reasoning_effort"])
def test_a_non_ds4_family_has_no_ds4_row(family: str | None) -> None:
    assert ds4_thinking_family(family) is None


@pytest.mark.parametrize("family", DS4_THINKING_FAMILIES, ids=lambda f: f.name)
def test_a_ds4_family_starts_off_and_sends_only_values_ds4_accepts(
    family: Ds4ThinkingFamily,
) -> None:
    assert family.tiers[0] == DS4_THINKING_OFF_TIER
    assert family.wire_value(DS4_THINKING_OFF_TIER) == "none"
    values = [family.wire_value(tier) for tier in family.tiers]
    assert set(values) <= _DS4_ACCEPTED_EFFORTS, family.name
    assert len(set(values)) == len(values), "two tiers that send the same value are one tier"


def test_deepseek_on_dwarfstar_keeps_its_tiers_wire_values_and_default() -> None:
    """The table refactor must not change what DeepSeek V4.1 sends."""
    family = ds4_thinking_family("ds4_reasoning_effort")
    assert family is not None
    assert family.tiers == ("off", "low", "high", "max")
    assert [family.wire_value(t) for t in family.tiers] == ["none", "low", "high", "max"]
    assert family.default_tier == "high"


def test_qwen38_on_dwarfstar_offers_the_levels_ds4_renders_differently() -> None:
    """ds4 renders high, xhigh and max the same for Qwen3.8, and medium as no effort line."""
    family = ds4_thinking_family("ds4_qwen38_reasoning_effort")
    assert family is not None
    assert family.tiers == ("off", "low", "medium", "xhigh")
    assert [family.wire_value(t) for t in family.tiers] == ["none", "low", "medium", "xhigh"]
    assert family.default_tier == "xhigh"


def test_glm_on_dwarfstar_offers_only_the_levels_ds4_renders_differently() -> None:
    """ds4 renders GLM's low, medium and high all as "Reasoning Effort: High"."""
    family = ds4_thinking_family("ds4_glm_reasoning_effort")
    assert family is not None
    assert family.tiers == ("off", "high", "max")
    assert [family.wire_value(t) for t in family.tiers] == ["none", "high", "max"]
    assert family.default_tier == "high"


def test_mistral5_on_dwarfstar_offers_low_high_and_max() -> None:
    """ds4 writes Mistral's settings block as low, high or max; medium would render as high."""
    family = ds4_thinking_family("ds4_mistral5_reasoning_effort")
    assert family is not None
    assert family.tiers == ("off", "low", "high", "max")
    assert [family.wire_value(t) for t in family.tiers] == ["none", "low", "high", "max"]
    assert family.default_tier == "high"


def test_ergo_on_dwarfstar_is_on_or_off() -> None:
    """ds4 writes no effort text for Ergo: every enabled level renders the same prompt."""
    family = ds4_thinking_family("ds4_ergo_reasoning")
    assert family is not None
    assert family.tiers == ("off", "on")
    assert [family.wire_value(t) for t in family.tiers] == ["none", "high"]
    assert family.default_tier == "on"


@pytest.mark.parametrize(
    ("tiers", "default", "wire_values"),
    [
        (("off", "off"), "off", ("none", "none")),
        (("off", "low"), "off", ("none",)),
        (("off", "low"), "high", ("none", "low")),
    ],
    ids=["repeated-tier", "missing-wire-value", "default-not-a-tier"],
)
def test_an_inconsistent_ds4_row_is_refused(
    tiers: tuple[str, ...], default: str, wire_values: tuple[str, ...]
) -> None:
    with pytest.raises(ValueError):
        Ds4ThinkingFamily(
            name="fake",
            members=frozenset({"Fake-1B"}),
            tiers=tiers,
            default_tier=default,
            wire_values=wire_values,
        )
