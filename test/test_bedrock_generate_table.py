"""Tests for ``kodo.llms.bedrock.generate_bedrock_tables`` — AWS pages → Kōdo's Bedrock table.

The pages are cut-down copies of AWS's markdown model cards (2026-12-15) in
their two layouts: icon tables with a "Geo: <XX>" source-region section
(Claude), and a plain-text modality table (Amazon Ergo). The run is fed by a
fake ``fetch``, so nothing touches the network.
"""

# The fixtures are AWS markdown table rows, which are one line each.
# ruff: noqa: E501

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kodo.llms.bedrock import generate_bedrock_tables

_DOCS = "https://docs.aws.amazon.com/bedrock/latest/userguide/"
_YES = (
    "![supported](https://docs.aws.amazon.com/bedrock/latest/userguide/images/icons/icon-yes.png)"
)
_NO = "![not-supported](https://docs.aws.amazon.com/bedrock/latest/userguide/images/icons/icon-no.png)"

_INDEX = """# Models at a glance
[Claude Opus 5.5](model-card-anthropic-claude-opus-5-5.md), [Ergo](model-card-amazon-ergo-1-0.md),
[Embed](model-card-cohere-embed-v4.md)
"""

_CLAUDE_CARD = f"""# Claude Opus 5.5

## ![Anthropic logo.](x.png) Anthropic — Claude Opus 5.5

+ **Model lifecycle:** Active
+ **Context window:** 1M tokens
+ **Max output tokens:** 128K
+ **Reasoning:** Supported (adaptive thinking is always on)


| **Input Modalities** | **Output Modalities** |
| --- | --- |
| {_YES} Text | {_YES} Text |
| {_NO} Video | {_NO} Video |

**APIs supported on `bedrock-runtime` endpoint**


| **Messages** | **Responses** | **Chat Completions** | **Converse** | **Invoke** |
| --- | --- | --- | --- | --- |
| {_YES} | {_NO} | {_NO} | {_YES} | {_YES} |

**Features supported using `bedrock-runtime` endpoint**


| **Supported** | **Not Supported** |
| --- | --- |
|  + {_YES} [Client-side tool calling](tool-use.html)  |  + {_NO} [Count tokens](count-tokens.html)  |

## Pricing

Long-context rates apply to the full request when input exceeds 272,000 tokens.

## Programmatic Access


| **Endpoint** | **Model ID** | **In-Region endpoint URL** | **Geo inference ID** | **Global inference ID** |
| --- | --- | --- | --- | --- |
| bedrock-runtime | anthropic.claude-opus-5-5 | https://x | `us.anthropic.claude-opus-5-5`<br />`eu.anthropic.claude-opus-5-5` | global.anthropic.claude-opus-5-5 |

## Regional Availability

**Availability using the `bedrock-runtime` endpoint**


| **Region** | **In-Region** | **Geo** | **Global** |
| --- | --- | --- | --- |
| us-east-1 (N. Virginia) | {_NO} | {_YES} | {_YES} |
| eu-west-2 (London) | {_YES} | {_YES} | {_YES} |
| eu-west-1 (Ireland) | {_NO} | {_YES} | {_NO} |

**Geo: US**

Geo inference ID: `us.anthropic.claude-opus-5-5`


| **Source Region** | **Destination Regions** |
| --- | --- |
| us-east-1 (N. Virginia) | us-east-1 (N. Virginia) |

**Geo: EU**

Geo inference ID: `eu.anthropic.claude-opus-5-5`


| **Source Region** | **Destination Regions** |
| --- | --- |
| eu-west-1 (Ireland) | eu-west-1 (Ireland) |
| eu-west-2 (London) | eu-west-2 (London) |
"""

_ERGO_CARD = """# Amazon Ergo-1.0

## ![Amazon logo.](x.png) Amazon — Amazon Ergo-1.0

+ **Context window:** 1M tokens
+ **Max output tokens:** 128K tokens (131,072)


| **Input modalities** | **Output modalities** | **[APIs supported](apis.html)** | **[Endpoints supported](endpoints.html)** |
| --- | --- | --- | --- |
| Text | Text |  + `Responses`<br />+ `Converse`  | bedrock-runtime |

## Programmatic Access


| **Endpoint** | **Model ID** | **Geo inference ID** | **Global inference ID** |
| --- | --- | --- | --- |
| bedrock-runtime | amazon.ergo-1.0 | us.amazon.ergo-1.0 in the US Regions | global.amazon.ergo-1.0 |
"""

_EMBED_CARD = f"""# Embed v4

| **Input Modalities** | **Output Modalities** |
| --- | --- |
| {_YES} Text | {_YES} Embedding |
"""

_COMPAT = f"""## Amazon

| Model name | Invoke | Converse | Chat Completions | Responses | Messages |
| --- | --- | --- | --- | --- | --- |
| [Amazon Ergo-1.0](model-card-amazon-ergo-1-0.md) | {_YES} | {_YES} | {_YES} | {_YES} | {_NO} |
"""

_CACHING = """| Model name | Model ID | Release Type | Minimum number of tokens per cache checkpoint | Maximum number of cache checkpoints or writes per request | Supported TTL | Fields that accept prompt cache checkpoints |
| --- | --- | --- | --- | --- | --- | --- |
| Claude Opus 5.5 | anthropic.claude-opus-5-5 | Generally Available | 512 | 4 | 5 minutes, 1 hour | `system`, `messages`, and `tools` |
| Amazon Ergo-1.0 | amazon.ergo-1.0 | Generally Available | 1,024 | 4 | 30 minutes | `system` and `tools` |
| GPT-6 Sol | openai.gpt-6-sol | Generally Available | 1,024 | 4 cache writes | 30 minutes | `prompt_cache_breakpoint` on blocks. Converse doesn't support explicit caching for this model. |
"""


def _price_list(rows: list[tuple[str, str, str, str]]) -> bytes:
    products: dict[str, object] = {}
    terms: dict[str, object] = {}
    for i, (model, usage, inference, usd) in enumerate(rows):
        sku = f"S{i}"
        products[sku] = {
            "attributes": {
                "model": model,
                "regionCode": "us-east-1",
                "usagetype": usage,
                "inferenceType": inference,
            }
        }
        terms[sku] = {
            "T": {"priceDimensions": {"D": {"unit": "1M tokens", "pricePerUnit": {"USD": usd}}}}
        }
    return json.dumps(
        {"publicationDate": "2026-12-14", "products": products, "terms": {"OnDemand": terms}}
    ).encode()


_FOUNDATION_MODELS_PRICES = _price_list(
    [
        (
            "Claude Opus 5.5",
            "USE1-MP:USE1_input_tokens_global_standard-Units",
            "Input tokens",
            "4.0",
        ),
        (
            "Claude Opus 5.5",
            "USE1-MP:USE1_output_tokens_global_standard-Units",
            "Output tokens",
            "20.0",
        ),
        ("Retired Model", "USE1-MP:USE1_input_tokens_standard-Units", "Input tokens", "1.0"),
    ]
)
_BEDROCK_PRICES = _price_list([])

_PAGES: dict[str, bytes] = {
    f"{_DOCS}model-cards.md": _INDEX.encode(),
    f"{_DOCS}models-api-compatibility.md": _COMPAT.encode(),
    f"{_DOCS}prompt-caching.md": _CACHING.encode(),
    f"{_DOCS}model-card-anthropic-claude-opus-5-5.md": _CLAUDE_CARD.encode(),
    f"{_DOCS}model-card-amazon-ergo-1-0.md": _ERGO_CARD.encode(),
    f"{_DOCS}model-card-cohere-embed-v4.md": _EMBED_CARD.encode(),
}


def _fetch(url: str) -> bytes:
    if "AmazonBedrockFoundationModels" in url:
        return _FOUNDATION_MODELS_PRICES
    if "/AmazonBedrock/" in url:
        return _BEDROCK_PRICES
    return _PAGES[url]


@pytest.fixture
def generated(tmp_path: Path) -> tuple[dict[str, dict[str, object]], dict[str, object]]:
    report = generate_bedrock_tables(_fetch, tmp_path)
    assert report.models == 2
    assert report.unmatched_price_names == ("Retired Model",)
    table = json.loads((tmp_path / "model_table.json").read_text("utf-8"))
    snapshot = json.loads((tmp_path / "price_snapshot.json").read_text("utf-8"))
    return table["models"], snapshot


def test_only_text_models_get_rows(
    generated: tuple[dict[str, dict[str, object]], dict[str, object]],
) -> None:
    models, _ = generated
    assert sorted(models) == ["amazon.ergo-1.0", "anthropic.claude-opus-5-5"]


def test_card_facts_are_read(
    generated: tuple[dict[str, dict[str, object]], dict[str, object]],
) -> None:
    models, _ = generated
    opus = models["anthropic.claude-opus-5-5"]
    assert opus["context_window"] == 1_000_000
    assert opus["max_output_tokens"] == 128_000
    assert opus["converse"] is True
    assert opus["tool_use"] == "supported"
    assert opus["provider"] == "Anthropic"
    assert opus["long_context_above"] == 272_000
    assert opus["source"] == f"{_DOCS}model-card-anthropic-claude-opus-5-5.md"
    assert models["amazon.ergo-1.0"]["max_output_tokens"] == 131_072


def test_the_plain_text_layout_is_read(
    generated: tuple[dict[str, dict[str, object]], dict[str, object]],
) -> None:
    models, _ = generated
    ergo = models["amazon.ergo-1.0"]
    assert ergo["converse"] is True
    assert ergo["tool_use"] == "unknown"
    assert ergo["profile_ids"] == ["us.amazon.ergo-1.0", "global.amazon.ergo-1.0"]


def test_geo_profiles_get_their_listed_source_regions(
    generated: tuple[dict[str, dict[str, object]], dict[str, object]],
) -> None:
    models, _ = generated
    opus = models["anthropic.claude-opus-5-5"]
    assert opus["geo_profile_sources"] == {
        "us.anthropic.claude-opus-5-5": ["us-east-1"],
        "eu.anthropic.claude-opus-5-5": ["eu-west-1", "eu-west-2"],
    }
    assert opus["availability"] == {
        "in_region": ["eu-west-2"],
        "geo": ["us-east-1", "eu-west-2", "eu-west-1"],
        "global": ["us-east-1", "eu-west-2"],
    }


def test_converse_cache_limits_come_from_the_caching_page(
    generated: tuple[dict[str, dict[str, object]], dict[str, object]],
) -> None:
    models, _ = generated
    opus_cache = models["anthropic.claude-opus-5-5"]["prompt_cache"]
    assert isinstance(opus_cache, dict)
    assert opus_cache["min_tokens"] == 512
    assert opus_cache["fields"] == ["system", "messages", "tools"]
    ergo_cache = models["amazon.ergo-1.0"]["prompt_cache"]
    assert isinstance(ergo_cache, dict) and ergo_cache["fields"] == ["system", "tools"]


def test_prices_land_in_the_snapshot_under_the_base_id(
    generated: tuple[dict[str, dict[str, object]], dict[str, object]],
) -> None:
    models, snapshot = generated
    assert models["anthropic.claude-opus-5-5"]["price_list_names"] == ["Claude Opus 5.5"]
    regions = snapshot["regions"]
    assert isinstance(regions, dict)
    opus = regions["us-east-1"]["anthropic.claude-opus-5-5"]
    assert opus["global"]["tiers"][0]["input"] == 4.0


def test_an_index_without_cards_writes_nothing(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        generate_bedrock_tables(lambda url: b"# no cards here", tmp_path)
    assert not (tmp_path / "model_table.json").exists()
