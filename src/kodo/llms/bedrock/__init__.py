"""AWS Bedrock LLM plugin — Bedrock's whole regional model catalog via the Converse API.

Also Kōdo's Bedrock table: per-model facts generated from AWS's model cards,
hand-written reasoning rows and tier preferences, and per-region prices from
AWS's public Price List (doc/LLM_REGISTRY.md §3b).
"""

from ._bedrock import BedrockPlugin
from ._catalog_table import TIER_PREFERENCES as BEDROCK_TIER_PREFERENCES
from ._catalog_table import BedrockReasoning
from ._client import bearer_client
from ._credentials import InvalidCredentialsError, require_bedrock_token
from ._generate_table import GenerationReport, generate_bedrock_tables
from ._model_table import (
    BedrockModelFacts,
    BedrockPromptCache,
    bedrock_base_model_id,
    bedrock_long_context_thresholds,
    bedrock_model_facts,
    bedrock_price_list_names,
    bedrock_snapshot_prices,
)
from ._price_list import BedrockModelPrices, fetch_region_prices, parse_price_list
from ._retry import RetryExhaustedError, UnrecoverableError
from ._token_mint import (
    BedrockToken,
    BedrockTokenError,
    list_bedrock_profiles,
    mint_bedrock_token,
)

__all__ = [
    "BEDROCK_TIER_PREFERENCES",
    "BedrockModelFacts",
    "BedrockModelPrices",
    "BedrockPlugin",
    "BedrockPromptCache",
    "BedrockReasoning",
    "BedrockToken",
    "BedrockTokenError",
    "GenerationReport",
    "InvalidCredentialsError",
    "RetryExhaustedError",
    "UnrecoverableError",
    "bearer_client",
    "bedrock_base_model_id",
    "bedrock_long_context_thresholds",
    "bedrock_model_facts",
    "bedrock_price_list_names",
    "bedrock_snapshot_prices",
    "fetch_region_prices",
    "generate_bedrock_tables",
    "list_bedrock_profiles",
    "mint_bedrock_token",
    "parse_price_list",
    "require_bedrock_token",
]
