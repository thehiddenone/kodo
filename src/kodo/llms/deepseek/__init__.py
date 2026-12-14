"""DeepSeek LLM plugin — V4 Flash/Pro via DeepSeek's OpenAI-compatible endpoint."""

from ._catalog import CATALOG_SOURCE
from ._deepseek import DeepSeekPlugin
from ._retry import RetryExhaustedError, UnrecoverableError
from ._usage import compute_cost

__all__ = [
    "CATALOG_SOURCE",
    "DeepSeekPlugin",
    "UnrecoverableError",
    "RetryExhaustedError",
    "compute_cost",
]
