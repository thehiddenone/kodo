"""Bedrock per-region prices, read from AWS's public Price List bulk files.

Bedrock's own APIs report no price, but AWS publishes every Bedrock price,
per region, in the Price List *bulk* files
(<https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-the-aws-price-list-bulk-api-fetching-price-list-files-manually.html>):
plain HTTPS documents that need no AWS credentials, unlike the SigV4-signed
Price List query API. One file per offer per region, ~1–1.5 MB each:

* ``AmazonBedrockFoundationModels`` — the models sold through AWS Marketplace
  (Anthropic Claude, OpenAI GPT-5.x/6.x, …), priced per 1M tokens.
* ``AmazonBedrock`` — Amazon's own models and the open-weight ones (Nova,
  Llama, Mistral, gpt-oss, Qwen, …), mostly priced per 1K tokens.

Both name a model by its **display name** (``"Claude Opus 5.5"``,
``"Nova 2.0 Lite"``), never by its Bedrock model id, so a caller passes the
name → base-model-id map Kōdo's generated model table carries
(:mod:`kodo.llms.bedrock._model_table`).

What is kept, per model and per scope, is the **standard on-demand** text
price: uncached input, output, prompt-cache read and the 5-minute (or, where
that is the only one, 30-minute) prompt-cache write — the TTL Converse's
default ``cachePoint`` uses. Batch, flex, priority, ultrafast, provisioned,
custom-model, latency-optimized, 1-hour cache writes and image/audio/video
token prices are skipped: Kōdo sends none of those. A ``bedrock-mantle``
endpoint row is used only when the model has no ``bedrock-runtime`` row of
the same kind.

**Scope.** A ``global.`` cross-region inference profile is billed at the
"global" rates; an in-region call and a geographic profile (``us.``, ``eu.``,
…) at the regional rates, which AWS sets above the global ones for the models
that have both (10% for Claude).

**Long context.** A few models price a whole request higher once its prompt
passes a threshold (Claude Haiku 5.5 above 100,000 tokens, OpenAI GPT-5.x/6.x
above 272,000). The Price List marks those rows but not the threshold, which
comes from the model card, so a long-context tier is built only for a model
the caller gives a threshold for.
"""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from kodo.llms.cloud_catalog import CloudPriceTier, CloudPricing

__all__ = [
    "PRICE_LIST_OFFERS",
    "BedrockModelPrices",
    "fetch_region_prices",
    "parse_price_list",
    "price_list_url",
]

#: The Price List offers that hold Bedrock's text-model token prices, in the
#: order their rows win when both price the same model and kind.
PRICE_LIST_OFFERS: tuple[str, ...] = ("AmazonBedrockFoundationModels", "AmazonBedrock")

_PRICE_LIST_BASE = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws"
_FETCH_TIMEOUT_SECONDS = 60
_GLOBAL_PREFIX = "global."
_PER_MILLION = 1_000_000.0

#: Price List units → tokens per unit.
_UNIT_TOKENS: dict[str, float] = {"1k tokens": 1_000.0, "1m tokens": 1_000_000.0}

#: Words in a row's usage type, inference type or service tier that mark a
#: price Kōdo never pays (see the module docstring).
_SKIPPED_MARKERS: tuple[str, ...] = (
    "batch",
    "flex",
    "priority",
    "ultrafast",
    "custom-model",
    "custom model",
    "latency",
    "image",
    "video",
    "audio",
    "reserved",
    "provisioned",
    "_1h",
    "-1h",
    "1h ttl",
)

_INPUT = "input"
_OUTPUT = "output"
_CACHE_READ = "cache_read"
_CACHE_WRITE = "cache_write"
_GLOBAL = "global"
_REGIONAL = "regional"


def price_list_url(offer: str, region: str) -> str:
    """The current Price List bulk file of *offer* for *region*.

    Args:
        offer (str): A Price List offer code, e.g. ``"AmazonBedrock"``.
        region (str): An AWS region code, e.g. ``"us-east-1"``.

    Returns:
        str: The file's HTTPS URL.
    """
    return f"{_PRICE_LIST_BASE}/{offer}/current/{region}/index.json"


@dataclass(frozen=True)
class BedrockModelPrices:
    """One model's prices in one region.

    Attributes:
        global_pricing: For calls through a ``global.`` cross-region
            inference profile; ``None`` when AWS lists none.
        regional_pricing: For in-region calls and geographic profiles
            (``us.``, ``eu.``, …); ``None`` when AWS lists none.
    """

    global_pricing: CloudPricing | None
    regional_pricing: CloudPricing | None

    def for_model_id(self, model_id: str) -> CloudPricing | None:
        """The pricing that bills a call to *model_id*.

        Args:
            model_id (str): The id sent as Converse's ``modelId`` — a bare
                model id or an inference-profile id.

        Returns:
            CloudPricing | None: The global rates for a ``global.`` profile,
            the regional rates otherwise; the other scope's rates when AWS
            lists only that one; ``None`` when it lists neither.
        """
        if model_id.startswith(_GLOBAL_PREFIX):
            return self.global_pricing or self.regional_pricing
        return self.regional_pricing or self.global_pricing

    def to_json(self) -> dict[str, object]:
        """The JSON form.

        Returns:
            dict[str, object]: JSON-serialisable; a scope without prices is omitted.
        """
        out: dict[str, object] = {}
        if self.global_pricing is not None:
            out[_GLOBAL] = self.global_pricing.to_json()
        if self.regional_pricing is not None:
            out[_REGIONAL] = self.regional_pricing.to_json()
        return out

    @classmethod
    def from_json(cls, raw: object) -> BedrockModelPrices | None:
        """Parse :meth:`to_json`'s output.

        Args:
            raw (object): A decoded JSON value.

        Returns:
            BedrockModelPrices | None: The prices, or ``None`` when *raw* holds
            neither scope.
        """
        if not isinstance(raw, dict):
            return None
        data = cast(dict[str, object], raw)
        global_pricing = CloudPricing.from_json(data.get(_GLOBAL))
        regional_pricing = CloudPricing.from_json(data.get(_REGIONAL))
        if global_pricing is None and regional_pricing is None:
            return None
        return cls(global_pricing=global_pricing, regional_pricing=regional_pricing)


@dataclass(frozen=True)
class _Row:
    """One Price List row Kōdo keeps, classified."""

    kind: str
    scope: str
    long_context: bool
    mantle: bool


def _text(attributes: Mapping[str, object], key: str) -> str:
    raw = attributes.get(key)
    return raw.lower() if isinstance(raw, str) else ""


def _kind(usage: str, inference: str) -> str:
    """The token kind a row prices, ``""`` for none Kōdo uses."""
    text = f"{usage} {inference}"
    if "cache read" in text or "cache_read" in text or "cache-read" in text:
        return _CACHE_READ
    if "cache write" in text or "cache_write" in text or "cache-write" in text:
        return _CACHE_WRITE
    if "input" in text:
        return _INPUT
    if "output" in text:
        return _OUTPUT
    return ""


def _classify(attributes: Mapping[str, object]) -> _Row | None:
    """The row's kind, scope and flags, or ``None`` when Kōdo never pays it."""
    feature = attributes.get("feature")
    if feature is not None and feature != "On-demand Inference":
        return None
    usage = _text(attributes, "usagetype")
    inference = _text(attributes, "inferenceType")
    tier = _text(attributes, "service_tier")
    if tier and tier not in ("standard", "global-standard"):
        return None
    combined = f"{usage} {inference}"
    if any(marker in combined for marker in _SKIPPED_MARKERS):
        return None
    kind = _kind(usage, inference)
    if not kind:
        return None
    is_global = "global" in usage or "global" in inference or tier.startswith("global")
    return _Row(
        kind=kind,
        scope=_GLOBAL if is_global else _REGIONAL,
        long_context="long_ctx" in combined or "long-ctx" in combined or "long context" in combined,
        mantle="mantle" in usage,
    )


def _per_million(terms: Mapping[str, object]) -> float | None:
    """The USD price per million tokens of one product's on-demand terms."""
    for term in terms.values():
        dimensions = (
            cast(dict[str, object], term).get("priceDimensions") if isinstance(term, dict) else None
        )
        if not isinstance(dimensions, dict):
            continue
        for dimension in cast(dict[str, object], dimensions).values():
            if not isinstance(dimension, dict):
                continue
            data = cast(dict[str, object], dimension)
            unit = data.get("unit")
            per_unit = data.get("pricePerUnit")
            tokens = _UNIT_TOKENS.get(unit.lower()) if isinstance(unit, str) else None
            if tokens is None or not isinstance(per_unit, dict):
                continue
            usd = cast(dict[str, object], per_unit).get("USD")
            try:
                return float(cast(str, usd)) * _PER_MILLION / tokens
            except (TypeError, ValueError):
                continue
    return None


def _tier(prices: Mapping[str, float], above: int) -> CloudPriceTier | None:
    """One price band, or ``None`` without both an input and an output price."""
    if _INPUT not in prices or _OUTPUT not in prices:
        return None
    return CloudPriceTier(
        above_input_tokens=above,
        input=prices[_INPUT],
        output=prices[_OUTPUT],
        cache_write=prices.get(_CACHE_WRITE, 0.0),
        cache_read=prices.get(_CACHE_READ, 0.0),
    )


def _pricing(
    base: Mapping[str, float], long: Mapping[str, float], above: int
) -> CloudPricing | None:
    base_tier = _tier(base, 0)
    if base_tier is None:
        return None
    long_tier = _tier(long, above) if above > 0 else None
    tiers = (base_tier, long_tier) if long_tier is not None else (base_tier,)
    return CloudPricing(tiers=tiers, source="api")


def parse_price_list(
    documents: list[Mapping[str, object]],
    region: str,
    names: Mapping[str, str],
    long_context_above: Mapping[str, int],
) -> dict[str, BedrockModelPrices]:
    """Every priced model of *region* in the given Price List documents.

    Args:
        documents (list[Mapping[str, object]]): Decoded Price List files, in
            :data:`PRICE_LIST_OFFERS` order (an earlier document's row wins
            over a later one's for the same model, scope and kind). A file may
            hold one region or all of them.
        region (str): The AWS region code to read.
        names (Mapping[str, str]): Price List model name → base model id.
            A row of any other name is ignored.
        long_context_above (Mapping[str, int]): Base model id → the prompt
            size above which its long-context rates apply.

    Returns:
        dict[str, BedrockModelPrices]: Base model id → its prices in *region*.
    """
    # (base id, scope, long, kind) -> (mantle, price): a bedrock-runtime row
    # replaces a mantle one, never the other way round.
    found: dict[tuple[str, str, bool, str], tuple[bool, float]] = {}
    for document in documents:
        products = document.get("products")
        terms = document.get("terms")
        on_demand = (
            cast(dict[str, object], terms).get("OnDemand") if isinstance(terms, dict) else None
        )
        if not isinstance(products, dict) or not isinstance(on_demand, dict):
            continue
        for sku, product in cast(dict[str, object], products).items():
            if not isinstance(product, dict):
                continue
            attributes = cast(dict[str, object], product).get("attributes")
            if not isinstance(attributes, dict):
                continue
            attrs = cast(dict[str, object], attributes)
            model = attrs.get("model")
            base_id = names.get(model.strip()) if isinstance(model, str) else None
            if base_id is None or attrs.get("regionCode") != region:
                continue
            row = _classify(attrs)
            sku_terms = cast(dict[str, object], on_demand).get(sku)
            if row is None or not isinstance(sku_terms, dict):
                continue
            price = _per_million(cast(dict[str, object], sku_terms))
            if price is None:
                continue
            key = (base_id, row.scope, row.long_context, row.kind)
            previous = found.get(key)
            if previous is None or (previous[0] and not row.mantle):
                found[key] = (row.mantle, price)

    grouped: dict[tuple[str, str, bool], dict[str, float]] = {}
    for (base_id, scope, long, kind), (_, price) in found.items():
        grouped.setdefault((base_id, scope, long), {})[kind] = price
    result: dict[str, BedrockModelPrices] = {}
    for base_id in sorted({key[0] for key in grouped}):
        above = long_context_above.get(base_id, 0)
        scoped = {
            scope: _pricing(
                grouped.get((base_id, scope, False), {}),
                grouped.get((base_id, scope, True), {}),
                above,
            )
            for scope in (_GLOBAL, _REGIONAL)
        }
        if scoped[_GLOBAL] is not None or scoped[_REGIONAL] is not None:
            result[base_id] = BedrockModelPrices(
                global_pricing=scoped[_GLOBAL], regional_pricing=scoped[_REGIONAL]
            )
    return result


def _download(url: str) -> Mapping[str, object]:
    """One Price List file, decoded."""
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT_SECONDS) as response:  # noqa: S310 — fixed https URL
        decoded = json.loads(response.read().decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError(f"Price List file is not a JSON object: {url}")
    return cast(dict[str, object], decoded)


def fetch_region_prices(
    region: str, names: Mapping[str, str], long_context_above: Mapping[str, int]
) -> dict[str, BedrockModelPrices]:
    """Download *region*'s Price List files and parse them.

    Blocking (two HTTPS downloads); run it off the event loop.

    Args:
        region (str): The AWS region code.
        names (Mapping[str, str]): Price List model name → base model id.
        long_context_above (Mapping[str, int]): Base model id → long-context
            threshold in prompt tokens.

    Returns:
        dict[str, BedrockModelPrices]: Base model id → its prices in *region*.

    Raises:
        OSError: A download failed (including a region AWS has no file for).
        ValueError: A file was not a Price List JSON object.
    """
    documents = [_download(price_list_url(offer, region)) for offer in PRICE_LIST_OFFERS]
    return parse_price_list(documents, region, names, long_context_above)
