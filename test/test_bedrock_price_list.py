"""Tests for ``kodo.llms.bedrock.parse_price_list`` — AWS Price List rows → per-model prices.

The documents are cut-down Price List files in AWS's own shape (``products``
keyed by SKU, ``terms.OnDemand`` keyed by SKU), with attribute values copied
from the real ``AmazonBedrockFoundationModels`` / ``AmazonBedrock`` offers of
2026-12-14.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from kodo.llms.bedrock import BedrockModelPrices, parse_price_list

_REGION = "us-east-1"


class _PriceListBuilder:
    """Builds one Price List document row by row."""

    __products: dict[str, object]
    __terms: dict[str, object]

    def __init__(self) -> None:
        """Start an empty document."""
        self.__products = {}
        self.__terms = {}

    def add(
        self, model: str, unit: str, usd: str, region: str = _REGION, **attributes: str
    ) -> None:
        """Add one product with its on-demand price.

        Args:
            model (str): The ``model`` attribute.
            unit (str): The price unit, e.g. ``"1M tokens"``.
            usd (str): The price per unit, as AWS writes it.
            region (str): The ``regionCode`` attribute.
            **attributes (str): Other product attributes.
        """
        sku = f"SKU{len(self.__products)}"
        self.__products[sku] = {
            "sku": sku,
            "attributes": {"model": model, "regionCode": region, **attributes},
        }
        self.__terms[sku] = {
            f"{sku}.TERM": {
                "priceDimensions": {f"{sku}.DIM": {"unit": unit, "pricePerUnit": {"USD": usd}}}
            }
        }

    @property
    def document(self) -> Mapping[str, object]:
        """The document built so far."""
        return {"products": dict(self.__products), "terms": {"OnDemand": dict(self.__terms)}}


def _claude_rows(builder: _PriceListBuilder) -> None:
    """Claude Opus 5.5's standard rows, global and regional, plus rows Kōdo never pays."""
    for usage, inference, usd in (
        ("USE1-MP:USE1_input_tokens_global_standard-Units", "Input tokens", "4.0"),
        ("USE1-MP:USE1_output_tokens_global_standard-Units", "Output tokens", "20.0"),
        (
            "USE1-MP:USE1_cache_read_tokens_global_standard-Units",
            "Prompt cache read input tokens",
            "0.2",
        ),
        (
            "USE1-MP:USE1_cache_write_tokens_global_standard-Units",
            "Prompt cache write input tokens",
            "5.0",
        ),
        (
            "USE1-MP:USE1_cache_write_tokens_1h_global_standard-Units",
            "Prompt cache write input tokens",
            "8.0",
        ),
        ("USE1-MP:USE1_input_tokens_standard-Units", "Input tokens", "4.4"),
        ("USE1-MP:USE1_output_tokens_standard-Units", "Output tokens", "22.0"),
        ("USE1-MP:USE1_input_tokens_global_ultrafast-Units", "Input tokens ultrafast", "24.0"),
    ):
        builder.add(
            "Claude Opus 5.5",
            "1M tokens",
            usd,
            usagetype=usage,
            inferenceType=inference,
            feature="On-demand Inference",
        )


_NAMES = {"Claude Opus 5.5": "anthropic.claude-opus-5-5", "Nova Pro": "amazon.nova-pro-v1:0"}


def _parse(builder: _PriceListBuilder) -> dict[str, BedrockModelPrices]:
    return parse_price_list([builder.document], _REGION, _NAMES, {})


def test_global_and_regional_rates_are_kept_apart() -> None:
    builder = _PriceListBuilder()
    _claude_rows(builder)
    prices = _parse(builder)["anthropic.claude-opus-5-5"]
    assert prices.global_pricing is not None and prices.regional_pricing is not None
    base = prices.global_pricing.base
    assert (base.input, base.output, base.cache_read, base.cache_write) == (4.0, 20.0, 0.2, 5.0)
    assert prices.regional_pricing.base.input == pytest.approx(4.4)
    assert prices.for_model_id("global.anthropic.claude-opus-5-5") == prices.global_pricing
    assert prices.for_model_id("us.anthropic.claude-opus-5-5") == prices.regional_pricing


def test_a_scope_without_cache_rows_bills_cache_tokens_at_zero() -> None:
    builder = _PriceListBuilder()
    _claude_rows(builder)
    regional = _parse(builder)["anthropic.claude-opus-5-5"].regional_pricing
    assert regional is not None
    assert (regional.base.cache_read, regional.base.cache_write) == (0.0, 0.0)


def test_per_thousand_prices_become_per_million() -> None:
    builder = _PriceListBuilder()
    builder.add(
        "Nova Pro",
        "1K tokens",
        "0.0008",
        usagetype="USE1-NovaPro-input-tokens",
        inferenceType="Input tokens",
    )
    builder.add(
        "Nova Pro",
        "1K tokens",
        "0.0032",
        usagetype="USE1-NovaPro-output-tokens",
        inferenceType="Output tokens",
    )
    regional = _parse(builder)["amazon.nova-pro-v1:0"].regional_pricing
    assert regional is not None
    assert (regional.base.input, regional.base.output) == (pytest.approx(0.8), pytest.approx(3.2))


@pytest.mark.parametrize(
    ("usage", "inference", "tier"),
    [
        ("USE1-NovaPro-input-tokens-custom-model", "Input tokens", ""),
        ("USE1-nova-mantle-input-tokens-flex", "Input tokens flex", "flex"),
        ("USE1-nova-input-tokens-batch", "input tokens batch", ""),
        ("USE1-nova-mantle-input-tokens-priority", "Input tokens priority", "priority"),
    ],
)
def test_prices_kodo_never_pays_are_skipped(usage: str, inference: str, tier: str) -> None:
    builder = _PriceListBuilder()
    extra = {"service_tier": tier} if tier else {}
    builder.add("Nova Pro", "1K tokens", "9.0", usagetype=usage, inferenceType=inference, **extra)
    builder.add(
        "Nova Pro",
        "1K tokens",
        "0.0032",
        usagetype="USE1-NovaPro-output-tokens",
        inferenceType="Output tokens",
    )
    assert _parse(builder) == {}


def test_a_runtime_row_wins_over_a_mantle_row() -> None:
    builder = _PriceListBuilder()
    builder.add(
        "Nova Pro",
        "1K tokens",
        "0.0009",
        usagetype="USE1-nova-mantle-input-tokens-standard",
        inferenceType="Input tokens",
        service_tier="standard",
    )
    builder.add(
        "Nova Pro",
        "1K tokens",
        "0.0008",
        usagetype="USE1-NovaPro-input-tokens",
        inferenceType="Input tokens",
    )
    builder.add(
        "Nova Pro",
        "1K tokens",
        "0.0032",
        usagetype="USE1-NovaPro-output-tokens",
        inferenceType="Output tokens",
    )
    regional = _parse(builder)["amazon.nova-pro-v1:0"].regional_pricing
    assert regional is not None and regional.base.input == pytest.approx(0.8)


def test_other_regions_and_unknown_names_are_ignored() -> None:
    builder = _PriceListBuilder()
    builder.add(
        "Nova Pro",
        "1K tokens",
        "1",
        region="eu-west-1",
        usagetype="EU-NovaPro-input-tokens",
        inferenceType="Input tokens",
    )
    builder.add(
        "Mystery",
        "1K tokens",
        "1",
        usagetype="USE1-Mystery-input-tokens",
        inferenceType="Input tokens",
    )
    assert _parse(builder) == {}


def test_long_context_rates_form_a_second_tier_only_with_a_threshold() -> None:
    builder = _PriceListBuilder()
    for usage, inference, usd in (
        ("USE1-MP:USE1_input_tokens_global_standard-Units", "Input tokens", "0.1"),
        ("USE1-MP:USE1_output_tokens_global_standard-Units", "Output tokens", "0.5"),
        ("USE1-MP:USE1_input_tokens_long_ctx_global_standard-Units", "Input tokens", "0.5"),
        ("USE1-MP:USE1_output_tokens_long_ctx_global_standard-Units", "Output tokens", "2.5"),
    ):
        builder.add("Claude Haiku 5.5", "1M tokens", usd, usagetype=usage, inferenceType=inference)
    names = {"Claude Haiku 5.5": "anthropic.claude-haiku-5-5"}

    tiered = parse_price_list(
        [builder.document], _REGION, names, {"anthropic.claude-haiku-5-5": 100_000}
    )
    pricing = tiered["anthropic.claude-haiku-5-5"].global_pricing
    assert pricing is not None
    assert [t.above_input_tokens for t in pricing.tiers] == [0, 100_000]
    assert pricing.tier_for(150_000).input == pytest.approx(0.5)

    flat = parse_price_list([builder.document], _REGION, names, {})
    flat_pricing = flat["anthropic.claude-haiku-5-5"].global_pricing
    assert flat_pricing is not None and len(flat_pricing.tiers) == 1
    assert flat_pricing.base.input == pytest.approx(0.1)


def test_prices_round_trip_through_json() -> None:
    builder = _PriceListBuilder()
    _claude_rows(builder)
    prices = _parse(builder)["anthropic.claude-opus-5-5"]
    assert BedrockModelPrices.from_json(prices.to_json()) == prices
    assert BedrockModelPrices.from_json({}) is None
