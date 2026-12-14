"""DeepSeek LLM plugin — the models DeepSeek's API lists, via its OpenAI-compatible endpoint."""

from ._catalog import CATALOG_SOURCE, DeepSeekCatalogSource
from ._catalog_table import DISPLAY_ORDER, RETIRED_MODELS
from ._deepseek import DeepSeekPlugin
from ._retry import RetryExhaustedError, UnrecoverableError

__all__ = [
    "CATALOG_SOURCE",
    "DISPLAY_ORDER",
    "RETIRED_MODELS",
    "DeepSeekCatalogSource",
    "DeepSeekPlugin",
    "UnrecoverableError",
    "RetryExhaustedError",
]
