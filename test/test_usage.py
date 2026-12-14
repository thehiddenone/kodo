"""Behavior tests for Usage.usd_cost -- kodo.llms._pricing over the cloud model

catalog: each catalogued model's own price, else the vendor table's prefix rules.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kodo.llms import CloudCatalogView, CloudModelInfo, Usage, get_cloud_tier_default

_NO_KODO_DIR = Path("/nonexistent-kodo-dir")


def test_zero_tokens_costs_nothing() -> None:
    usage = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-sonnet-4-6",
    )
    assert usage.usd_cost == 0.0


def test_one_million_input_tokens_costs_three_dollars() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-sonnet-4-6",
    )
    assert abs(usage.usd_cost - 3.0) < 1e-6


def test_one_million_output_tokens_costs_fifteen_dollars() -> None:
    usage = Usage(
        input_tokens=0,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-sonnet-4-6",
    )
    assert abs(usage.usd_cost - 15.0) < 1e-6


def test_cache_read_is_cheaper_than_input() -> None:
    base = Usage(
        input_tokens=1000,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-sonnet-4-6",
    )
    cached = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=1000,
        model="claude-sonnet-4-6",
    )
    assert cached.usd_cost < base.usd_cost


def test_haiku_is_cheaper_than_sonnet() -> None:
    sonnet = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-sonnet-4-6",
    )
    haiku = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-haiku-4-5-20251001",
    )
    assert haiku.usd_cost < sonnet.usd_cost


def test_opus_is_more_expensive_than_sonnet() -> None:
    sonnet = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-sonnet-4-6",
    )
    opus = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-opus-4-7",
    )
    assert opus.usd_cost > sonnet.usd_cost


def test_an_unpriced_claude_model_costs_nothing_rather_than_a_guess() -> None:
    """An id the pricing table does not list is "price unknown" (doc D1), not Sonnet-priced."""
    unknown = Usage(
        input_tokens=500,
        output_tokens=500,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="claude-future-99-99",
    )
    assert unknown.usd_cost == 0.0


# ---------------------------------------------------------------------------
# OpenAI vendor dispatch (kodo.llms._pricing routes by model-id prefix)
# ---------------------------------------------------------------------------


def test_openai_zero_tokens_costs_nothing() -> None:
    usage = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="gpt-5.6-terra",
    )
    assert usage.usd_cost == 0.0


def test_openai_sol_more_expensive_than_terra() -> None:
    terra = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="gpt-5.6-terra",
    )
    sol = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="gpt-5.6-sol",
    )
    assert sol.usd_cost > terra.usd_cost


def test_openai_terra_more_expensive_than_luna() -> None:
    luna = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="gpt-5.6-luna",
    )
    terra = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="gpt-5.6-terra",
    )
    assert terra.usd_cost > luna.usd_cost


def test_openai_cache_read_is_cheaper_than_input() -> None:
    base = Usage(
        input_tokens=1000,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="gpt-5.6-sol",
    )
    cached = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=1000,
        model="gpt-5.6-sol",
    )
    assert 0.0 < cached.usd_cost < base.usd_cost


def test_local_model_costs_nothing() -> None:
    """A model id matching no cloud vendor's prefix (e.g. a local llama.cpp name) costs $0."""
    usage = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="llamacpp-qwen36-27b-q4-k-xl",
    )
    assert usage.usd_cost == 0.0


# ---------------------------------------------------------------------------
# Meta vendor dispatch (kodo.llms._pricing routes by model-id prefix) --
# standard vs. the discounted "contributor" tier (kodo.llms.meta._usage).
# ---------------------------------------------------------------------------


def test_meta_zero_tokens_costs_nothing() -> None:
    usage = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="muse-spark-1.2",
    )
    assert usage.usd_cost == 0.0


def test_meta_standard_tier_cost() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="muse-spark-1.2",
    )
    assert abs(usage.usd_cost - (1.25 + 4.25)) < 1e-9


def test_meta_contributor_tier_is_cheaper_than_standard() -> None:
    standard = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="muse-spark-1.2",
    )
    contributor = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="muse-spark-1.2-contributor",
    )
    assert 0.0 < contributor.usd_cost < standard.usd_cost


def test_meta_cache_read_is_cheaper_than_input() -> None:
    base = Usage(
        input_tokens=1000,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="muse-spark-1.2",
    )
    cached = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=1000,
        model="muse-spark-1.2",
    )
    assert 0.0 < cached.usd_cost < base.usd_cost


# ---------------------------------------------------------------------------
# Google vendor dispatch: Usage.usd_cost prices a Gemini model by its catalog
# entry. Models and prices are read off the catalog, never hardcoded.
# ---------------------------------------------------------------------------


def _google_priced() -> list[CloudModelInfo]:
    models = [m for m in CloudCatalogView("google", _NO_KODO_DIR).models() if m.pricing]
    assert models, "premise: the shipped Google snapshot prices some models"
    return models


def _google_usage(model: str, *, inp: int = 0, out: int = 0, cache_read: int = 0) -> Usage:
    return Usage(
        input_tokens=inp,
        output_tokens=out,
        cache_write_tokens=0,
        cache_read_tokens=cache_read,
        model=model,
    )


def test_google_zero_tokens_costs_nothing() -> None:
    for model in _google_priced():
        assert _google_usage(model.model_id).usd_cost == 0.0


def test_google_cost_follows_the_catalog_price() -> None:
    for model in _google_priced():
        assert model.pricing is not None
        usage = _google_usage(model.model_id, inp=100_000, out=100_000)
        expected = model.pricing.cost(usage)
        assert expected > 0.0
        assert usage.usd_cost == pytest.approx(expected), model.model_id


def test_google_low_tier_default_is_cheaper_than_max() -> None:
    low = get_cloud_tier_default("google", "low", _NO_KODO_DIR)
    top = get_cloud_tier_default("google", "max", _NO_KODO_DIR)
    assert low != top
    cheap = _google_usage(low, inp=1000, out=1000)
    dear = _google_usage(top, inp=1000, out=1000)
    assert 0.0 < cheap.usd_cost < dear.usd_cost


def test_google_cache_read_is_cheaper_than_input() -> None:
    for model in _google_priced():
        base = _google_usage(model.model_id, inp=1000)
        cached = _google_usage(model.model_id, cache_read=1000)
        assert 0.0 < cached.usd_cost < base.usd_cost, model.model_id


# ---------------------------------------------------------------------------
# Alibaba vendor dispatch (kodo.llms._pricing routes by model-id prefix) --
# Kōdo's former lineup: qwen3.8-max and qwen3.8-flash are priced by the
# catalog; the retired qwen3.8-plus has no vendor-cited price.
# ---------------------------------------------------------------------------


def test_alibaba_zero_tokens_costs_nothing() -> None:
    usage = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="qwen3.8-max",
    )
    assert usage.usd_cost == 0.0


def test_alibaba_max_cost() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="qwen3.8-max",
    )
    assert abs(usage.usd_cost - (2.00 + 6.00)) < 1e-9


def test_alibaba_flash_is_cheaper_than_max() -> None:
    def _cost(model: str) -> float:
        return Usage(
            input_tokens=1000,
            output_tokens=1000,
            cache_write_tokens=0,
            cache_read_tokens=0,
            model=model,
        ).usd_cost

    assert 0.0 < _cost("qwen3.8-flash") < _cost("qwen3.8-max")


def test_alibaba_cache_read_is_cheaper_than_input() -> None:
    base = Usage(
        input_tokens=1000,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="qwen3.8-max",
    )
    cached = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=1000,
        model="qwen3.8-max",
    )
    assert 0.0 < cached.usd_cost < base.usd_cost


# ---------------------------------------------------------------------------
# DeepSeek vendor dispatch (kodo.llms._pricing routes by model-id prefix) --
# deepseek-v4-pro (high/max) vs. deepseek-flash (low/medium), priced at
# DeepSeek's peak rate.
# ---------------------------------------------------------------------------


def test_deepseek_zero_tokens_costs_nothing() -> None:
    usage = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="deepseek-v4-pro",
    )
    assert usage.usd_cost == 0.0


def test_deepseek_pro_cost() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="deepseek-v4-pro",
    )
    assert abs(usage.usd_cost - (1.32 + 3.96)) < 1e-9


def test_deepseek_flash_is_cheaper_than_pro() -> None:
    def _cost(model: str) -> float:
        return Usage(
            input_tokens=1000,
            output_tokens=1000,
            cache_write_tokens=0,
            cache_read_tokens=0,
            model=model,
        ).usd_cost

    assert 0.0 < _cost("deepseek-flash") < _cost("deepseek-v4-pro")


def test_deepseek_cache_read_is_cheaper_than_input() -> None:
    base = Usage(
        input_tokens=1000,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="deepseek-v4-pro",
    )
    cached = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=1000,
        model="deepseek-v4-pro",
    )
    assert 0.0 < cached.usd_cost < base.usd_cost


# ---------------------------------------------------------------------------
# Kimi vendor dispatch (kodo.llms._pricing routes by model-id prefix) --
# priced by model id, whatever tier picks it (every tier's default lives in
# kodo/llms/kimi/_catalog_table.py's TIER_PREFERENCES).
# ---------------------------------------------------------------------------


def test_kimi_zero_tokens_costs_nothing() -> None:
    usage = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="kimi-k3",
    )
    assert usage.usd_cost == 0.0


def test_kimi_k3_cost() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="kimi-k3",
    )
    assert abs(usage.usd_cost - (3.00 + 15.00)) < 1e-9


def test_kimi_code_model_is_cheaper_than_k3() -> None:
    def _cost(model: str) -> float:
        return Usage(
            input_tokens=1000,
            output_tokens=1000,
            cache_write_tokens=0,
            cache_read_tokens=0,
            model=model,
        ).usd_cost

    assert 0.0 < _cost("kimi-k2.7-code") < _cost("kimi-k3")


def test_kimi_cache_read_is_cheaper_than_input() -> None:
    base = Usage(
        input_tokens=1000,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="kimi-k3",
    )
    cached = Usage(
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=0,
        cache_read_tokens=1000,
        model="kimi-k3",
    )
    assert 0.0 < cached.usd_cost < base.usd_cost


# ---------------------------------------------------------------------------
# OpenRouter -- unlike every vendor above, cost is never computed from a
# per-token table (its 400+-model dynamic catalog makes one impractical, and
# it can't price "openrouter/auto" at all). Usage.provider_reported_cost, set
# from the provider's own response, takes precedence over kodo.llms._pricing's
# model-prefix dispatch entirely (doc/LLM_REGISTRY.md §3a).
# ---------------------------------------------------------------------------


def test_openrouter_provider_reported_cost_takes_precedence() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="anthropic/claude-sonnet-4",
        provider_reported_cost=0.0042,
    )
    assert usage.usd_cost == 0.0042


def test_openrouter_without_provider_reported_cost_falls_back_to_zero() -> None:
    """No _CLOUD_VENDOR_MODEL_PREFIX entry for OpenRouter means a bare
    OpenRouter-shaped model id (no provider_reported_cost set) prices at
    $0 via the ordinary "unknown vendor" fallback, same as a local model."""
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="anthropic/claude-sonnet-4",
    )
    assert usage.usd_cost == 0.0


def test_openrouter_auto_pseudo_model_without_provider_reported_cost_is_zero() -> None:
    usage = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="openrouter/auto",
    )
    assert usage.usd_cost == 0.0


def test_openrouter_provider_reported_cost_of_zero_is_not_treated_as_unset() -> None:
    """0.0 is a real cost (e.g. a free model) -- must not be confused with
    "not set", which is what None means."""
    usage = Usage(
        input_tokens=1000,
        output_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        model="some-provider/free-model:free",
        provider_reported_cost=0.0,
    )
    assert usage.usd_cost == 0.0
